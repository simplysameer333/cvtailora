"""Route guards that bound AI spend and abuse."""
from __future__ import annotations

from fastapi import Depends, HTTPException, Request

from config import is_deployed
from database import get_db
from dependencies.auth import get_optional_user
from services import rate_limit as rl
from services.usage_service import check_budget


def client_ip(request: Request) -> str:
    """Caller's address. X-Real-IP is set by Railway's edge; anywhere else a
    client could forge it, so the socket address is used instead."""
    if is_deployed():
        real_ip = request.headers.get("x-real-ip")
        if real_ip:
            return real_ip
    return request.client.host if request.client else "unknown"


async def ai_guard(request: Request, user: dict | None = Depends(get_optional_user)) -> None:
    """Required on every route that can trigger an LLM call.

    Signed-in: the plan's cost budget, plus a per-minute cap (budgets are charged
    AFTER a call, so a parallel burst could otherwise overrun them).
    Anonymous: a daily cap per address, and one across all anonymous visitors so
    rotating addresses cannot run up an unbounded bill.
    """
    db = get_db()
    limits = await rl.limits(db)
    if user:
        await rl.enforce(db, f"ai:user:{user['_id']}", 60, limits["ai_user_per_minute"],
                         "Too many requests — please wait a minute and try again.")
        await check_budget(db, user, user.get("tier", "free"))
        return
    message = "You've reached today's limit for guests. Create a free account to continue."
    await rl.enforce(db, f"ai:ip:{client_ip(request)}", rl.DAY, limits["ai_guest_per_ip_daily"], message)
    await rl.enforce(db, "ai:guests", rl.DAY, limits["ai_guest_total_daily"], message)


async def upload_guard(request: Request) -> None:
    """File parsing (and OCR) is CPU-heavy, so bound uploads per address."""
    db = get_db()
    await rl.enforce(db, f"upload:{client_ip(request)}", rl.HOUR, (await rl.limits(db))["uploads_per_ip_hourly"],
                     "Too many uploads — please try again later.")


async def signup_guard(request: Request) -> None:
    db = get_db()
    await rl.enforce(db, f"signup:{client_ip(request)}", rl.HOUR, (await rl.limits(db))["signups_per_ip_hourly"],
                     "Too many sign-ups from this network — please try again later.")


# Counted per account, not per address: NextAuth calls the API from the frontend
# server, so every user's login arrives from the same address.
_LOGIN_WINDOW_S = 15 * 60


async def login_guard(db, email: str) -> None:
    """Counts the attempt BEFORE the password is checked, so a parallel burst of
    guesses can't slip through together. A successful login clears the count."""
    await rl.enforce(db, f"login:{email.lower()}", _LOGIN_WINDOW_S, (await rl.limits(db))["login_failures_per_15min"],
                     "Too many failed sign-in attempts. Please wait 15 minutes and try again.")


async def clear_login_attempts(db, email: str) -> None:
    await rl.clear(db, f"login:{email.lower()}", _LOGIN_WINDOW_S)
