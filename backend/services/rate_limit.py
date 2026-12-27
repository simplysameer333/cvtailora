"""Fixed-window request counters in MongoDB (shared by all replicas, survive restarts).

The limits themselves are data: system_config["rate_limits"].
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import HTTPException

from services.system_config_service import get_system_config

HOUR, DAY = 3600, 86400


def _window(bucket: str, window_s: int) -> tuple[str, datetime]:
    now = datetime.now(timezone.utc)
    return f"{bucket}:{window_s}:{int(now.timestamp()) // window_s}", now + timedelta(seconds=window_s)


async def limits(db) -> dict:
    return (await get_system_config(db))["rate_limits"]


async def count(db, bucket: str, window_s: int) -> int:
    """Hits already recorded in the current window."""
    doc = await db.rate_limits.find_one({"_id": _window(bucket, window_s)[0]})
    return (doc or {}).get("hits", 0)


async def record(db, bucket: str, window_s: int) -> int:
    """Record one hit; returns the total for the current window."""
    key, expires = _window(bucket, window_s)
    await db.rate_limits.update_one(
        {"_id": key}, {"$inc": {"hits": 1}, "$set": {"expires_at": expires}}, upsert=True)
    return await count(db, bucket, window_s)


async def enforce(db, bucket: str, window_s: int, maximum: int, message: str) -> None:
    """Record one hit and raise 429 once the window's maximum is exceeded."""
    if await record(db, bucket, window_s) > maximum:
        raise HTTPException(429, message)
