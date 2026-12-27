"""Authentication router.

POST /api/auth/register  — email/password sign-up
POST /api/auth/login     — email/password sign-in → access token
POST /api/auth/sync      — called by NextAuth after Google OAuth → access token
GET  /api/auth/me        — returns current user (requires Bearer token)
"""
from __future__ import annotations

import time
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from jwt import PyJWKClientConnectionError, PyJWTError
from pydantic import BaseModel, EmailStr, StringConstraints

from config import settings
from database import get_db
from dependencies.auth import get_current_user
from dependencies.limits import clear_login_attempts, login_guard, signup_guard
from models.text_limits import ShortText
from services.auth_service import (
    create_access_token,
    create_user,
    get_user_by_email,
    hash_password,
    serialize_user,
    verify_google_id_token,
    verify_password,
)

router = APIRouter()


# ── Request bodies ────────────────────────────────────────────────────────────

# bcrypt can't take NUL and passlib refuses anything over 4096.
Password = Annotated[str, StringConstraints(max_length=1024, pattern=r"^[^\x00]*$")]


class RegisterBody(BaseModel):
    email: EmailStr
    name: ShortText
    password: Password


class LoginBody(BaseModel):
    email: EmailStr
    password: Password


class OAuthSyncBody(BaseModel):
    id_token: str


# ── Endpoints ─────────────────────────────────────────────────────────────────

@router.post("/auth/register", status_code=201, dependencies=[Depends(signup_guard)])
async def register(body: RegisterBody):
    if len(body.password) < 8:
        raise HTTPException(400, "Password must be at least 8 characters.")
    if await get_user_by_email(body.email):
        raise HTTPException(409, "An account with this email already exists.")
    # New accounts are always Free — paid tiers are granted by an admin, never self-assigned.
    user = await create_user(body.email, body.name.strip(), hashed_password=hash_password(body.password))
    token = create_access_token(str(user["_id"]), user["email"], user["tier"], bool(user.get("is_superadmin")))
    return {"access_token": token, "user": serialize_user(user)}


@router.post("/auth/login")
async def login(body: LoginBody):
    db = get_db()
    await login_guard(db, body.email)
    user = await get_user_by_email(body.email)
    if not user or not user.get("hashed_password") or not verify_password(body.password, user["hashed_password"]):
        raise HTTPException(401, "Invalid email or password.")
    if not user.get("is_active", True):
        raise HTTPException(403, "Account is disabled.")
    await clear_login_attempts(db, body.email)
    token = create_access_token(str(user["_id"]), user["email"], user["tier"], bool(user.get("is_superadmin")))
    return {"access_token": token, "user": serialize_user(user)}


@router.post("/auth/sync")
async def sync_oauth_user(body: OAuthSyncBody):
    """Called by NextAuth after a successful Google OAuth flow.

    Finds an existing account by google_id or email, links the google_id to
    an existing email/password account if one exists, or creates a brand-new
    account. Returns our own JWT so the client only manages one token.

    Identity comes ONLY from the verified Google ID token — this endpoint is
    public, so nothing else in the request may be trusted.
    """
    if not settings.google_client_id:
        # Without it the token audience can't be checked — refuse, never skip.
        raise HTTPException(503, "Google sign-in is not configured.")
    try:
        claims = await verify_google_id_token(body.id_token)
    except PyJWKClientConnectionError:
        raise HTTPException(503, "Google sign-in is temporarily unavailable.")
    except PyJWTError:
        raise HTTPException(401, "Invalid Google sign-in.")
    google_id = claims["sub"]
    email = claims["email"].lower()

    db = get_db()

    user = await db.users.find_one({"google_id": google_id})

    if not user:
        user = await db.users.find_one({"email": email})
        if user:
            updates = {"google_id": google_id, "updated_at": datetime.utcnow()}
            if user.get("hashed_password"):
                # Sign-up never proved who owns this address, but Google just did. Whoever
                # set the password may have been squatting on it, so lock them out.
                updates |= {"hashed_password": None, "sessions_valid_from": int(time.time())}
            await db.users.update_one({"_id": user["_id"]}, {"$set": updates})
            user = await db.users.find_one({"_id": user["_id"]})

    if not user:
        user = await create_user(email, claims.get("name") or email, google_id=google_id)

    if not user.get("is_active", True):
        raise HTTPException(403, "Account is disabled.")
    token = create_access_token(str(user["_id"]), user["email"], user["tier"], bool(user.get("is_superadmin")))
    return {"access_token": token, "user": serialize_user(user)}


@router.get("/auth/me")
async def get_me(user: dict = Depends(get_current_user)):
    return serialize_user(user)
