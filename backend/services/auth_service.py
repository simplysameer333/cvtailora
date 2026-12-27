"""Auth utilities: JWT, password hashing, user CRUD."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Optional

import jwt
from bson import ObjectId
from passlib.context import CryptContext

from config import settings
from database import get_db

_pwd = CryptContext(schemes=["bcrypt"], deprecated="auto")
ACCESS_TTL_S = 24 * 3600


def hash_password(plain: str) -> str:
    return _pwd.hash(plain)


def verify_password(plain: str, hashed: str) -> bool:
    return _pwd.verify(plain, hashed)


def create_access_token(user_id: str, email: str, tier: str, is_superadmin: bool = False) -> str:
    exp = datetime.now(timezone.utc) + timedelta(seconds=ACCESS_TTL_S)
    return jwt.encode(
        {"sub": user_id, "email": email, "tier": tier, "is_superadmin": is_superadmin, "exp": exp},
        settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
    )


def decode_access_token(token: str) -> dict:
    """Raises jwt.PyJWTError if invalid or expired."""
    return jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])


# Google's public signing keys; PyJWKClient caches them between calls.
_google_keys = jwt.PyJWKClient("https://www.googleapis.com/oauth2/v3/certs")


async def verify_google_id_token(id_token: str) -> dict:
    """Return the claims of a genuine Google ID token issued to THIS app.

    Raises jwt.PyJWTError when the signature, audience, issuer or expiry is
    wrong, or when Google has not verified the email address.
    """
    # Key lookup is a blocking HTTP call on a cache miss — keep it off the loop.
    key = await asyncio.to_thread(_google_keys.get_signing_key_from_jwt, id_token)
    claims = jwt.decode(
        id_token, key.key, algorithms=["RS256"], audience=settings.google_client_id,
        issuer=["https://accounts.google.com", "accounts.google.com"],
        options={"require": ["exp", "aud", "iss", "sub", "email"]},
    )
    if claims.get("email_verified") is not True:
        raise jwt.InvalidTokenError("Google email address is not verified")
    return claims


async def get_user_by_email(email: str) -> Optional[dict]:
    db = get_db()
    return await db.users.find_one({"email": email.lower()})


async def get_user_by_id(user_id: str) -> Optional[dict]:
    db = get_db()
    try:
        return await db.users.find_one({"_id": ObjectId(user_id)})
    except Exception:
        return None


async def create_user(
    email: str,
    name: str,
    hashed_password: Optional[str] = None,
    google_id: Optional[str] = None,
    tier: str = "free",
) -> dict:
    db = get_db()
    now = datetime.utcnow()
    doc = {
        "email": email.lower(),
        "name": name,
        "hashed_password": hashed_password,
        "google_id": google_id,
        "tier": tier,
        "is_active": True,
        "created_at": now,
        "updated_at": now,
    }
    result = await db.users.insert_one(doc)
    doc["_id"] = result.inserted_id
    return doc


def serialize_user(user: dict) -> dict:
    return {
        "id": str(user["_id"]),
        "email": user["email"],
        "name": user["name"],
        "tier": user.get("tier", "free"),
        "has_password": bool(user.get("hashed_password")),
        "is_superadmin": bool(user.get("is_superadmin", False)),
    }
