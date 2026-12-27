"""Account takeover, self-assigned tiers and anonymous prompt edits stay closed."""
import time
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from services import auth_service

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(autouse=True)
def google_keys(monkeypatch):
    monkeypatch.setattr(auth_service._google_keys, "get_signing_key_from_jwt",
                        lambda _t: SimpleNamespace(key=KEY.public_key()))


def google_token(key=KEY, **overrides):
    claims = {"iss": "https://accounts.google.com", "aud": "test-client-id", "sub": "g-1",
              "email": "owner@example.com", "email_verified": True, "name": "Owner",
              "exp": int(time.time()) + 300, **overrides}
    return jwt.encode(claims, key, algorithm="RS256")


def sync(client, token):
    return client.post("/api/auth/sync", json={"id_token": token})


def test_sync_rejects_the_old_unverified_body(client, make_user):
    make_user(email="owner@example.com", is_superadmin=True)
    r = client.post("/api/auth/sync", json={"email": "owner@example.com", "name": "x", "google_id": "evil"})
    assert r.status_code == 422


@pytest.mark.parametrize("token", [
    "not-a-token",
    google_token(key=OTHER_KEY),
    google_token(aud="someone-elses-app"),
    google_token(iss="https://evil.example"),
    google_token(exp=int(time.time()) - 60),
    google_token(email_verified=False),
])
def test_sync_rejects_bad_google_tokens(client, make_user, token):
    make_user(email="owner@example.com", is_superadmin=True)
    r = sync(client, token)
    assert r.status_code == 401
    assert "access_token" not in r.json()


def test_sync_links_existing_and_creates_new_accounts(client, db, make_user):
    user, _ = make_user(email="owner@example.com", tier="pro")
    r = sync(client, google_token())
    assert r.status_code == 200 and r.json()["user"]["id"] == str(user["_id"])
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {r.json()['access_token']}"}).status_code == 200
    new = sync(client, google_token(sub="g-2", email="new@example.com"))
    assert new.status_code == 200 and new.json()["user"]["tier"] == "free"


def test_sync_refuses_when_google_is_not_configured(client, monkeypatch):
    monkeypatch.setattr(auth_service.settings, "google_client_id", "")
    assert sync(client, google_token()).status_code == 503


def test_sync_refuses_disabled_account(client, make_user):
    make_user(email="owner@example.com", is_active=False)
    assert sync(client, google_token()).status_code == 403


def test_register_ignores_requested_tier(client, monkeypatch):
    monkeypatch.setattr("routers.auth.hash_password", lambda _p: "hash")
    r = client.post("/api/auth/register", json={
        "email": "a@example.com", "name": "A", "password": "password1", "tier": "pro"})
    assert r.status_code == 201 and r.json()["user"]["tier"] == "free"


@pytest.mark.parametrize("method,path", [
    ("GET", ""), ("GET", "/generic"), ("POST", ""), ("PUT", "/generic"), ("DELETE", "/generic")])
def test_professions_are_admin_only(client, db, make_user, method, path):
    db.professions.docs.append({"slug": "generic", "is_active": True, "generator_context": "orig"})
    _, headers = make_user()
    body = {"slug": "x", "display_name": "x", "keywords": [], "generator_context": "INJECTED"}
    url = "/api/professions" + path
    assert client.request(method, url, json=body).status_code == 401
    assert client.request(method, url, json=body, headers=headers).status_code == 403
    assert db.professions.docs == [{"slug": "generic", "is_active": True, "generator_context": "orig"}]


def test_admin_can_edit_professions(client, db, make_user):
    db.professions.docs.append({"slug": "generic", "is_active": True})
    _, headers = make_user(is_superadmin=True)
    r = client.put("/api/professions/generic", json={"generator_context": "new"}, headers=headers)
    assert r.status_code == 200 and r.json()["generator_context"] == "new"
