"""Startup safety, headers, uploads, emails, erasure and the email-squatting takeover."""
import asyncio

import pytest
from bson import ObjectId
from fastapi import HTTPException

import config
from config import check_production_safety, settings
from dependencies.security_headers import content_disposition
from services import email_service
from services.storage import file_ext
from services.storage.local import LocalStorageBackend

XSS = '<img src=x onerror=alert(1)>"\''


# ── Startup ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("field,value", [
    ("dev_bypass_auth", True), ("jwt_secret", "change-me-in-production"), ("jwt_secret", ""), ("jwt_secret", "short")])
def test_unsafe_settings_stop_a_deployed_server(monkeypatch, field, value):
    monkeypatch.setattr(settings, field, value)
    monkeypatch.delenv("RAILWAY_ENVIRONMENT", raising=False)
    check_production_safety()   # local development is unaffected
    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    with pytest.raises(RuntimeError):
        check_production_safety()


def test_safe_settings_start(monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    check_production_safety()


# ── Responses ────────────────────────────────────────────────────────────────

def test_security_headers_on_success_and_error(client):
    for path in ("/health", "/api/nope"):
        h = client.get(path).headers
        assert h["x-content-type-options"] == "nosniff"
        assert "frame-ancestors http://localhost:4000" in h["content-security-policy"]


def test_oversized_bodies_are_refused(client):
    big = b"x" * (8 * 1024 * 1024 + 1)
    assert client.post("/api/auth/login", content=big).status_code == 413

    def chunks():   # chunked: no Content-Length to check
        for _ in range(9):
            yield b"x" * (1024 * 1024)
    assert client.post("/api/auth/login", content=chunks()).status_code == 413


def test_download_name_cannot_inject_headers():
    v = content_disposition("inline", 'a".html\r\nSet-Cookie: x=1; é.pdf')
    assert "\r" not in v and "\n" not in v and v.count('"') == 2


def test_internal_errors_are_not_shown(client, monkeypatch):
    async def boom(*_a, **_k):
        raise RuntimeError("mongodb://user:pass@host")
    monkeypatch.setattr("services.cover_letter_service.generate_cover_letter", boom)
    r = client.post("/api/cover-letter/generate", json={"resume_text": "a", "job_description": "b"})
    assert r.status_code == 500 and "mongodb" not in r.text


# ── Uploads ──────────────────────────────────────────────────────────────────

def test_stored_name_ignores_the_uploaders_path():
    assert file_ext("../../resume-library/victim/cv.pdf") == ".pdf"
    assert file_ext("x.html") == file_ext(None) == ".docx"


def test_local_storage_cannot_escape_to_a_sibling_folder(tmp_path):
    store = LocalStorageBackend(str(tmp_path / "uploads"))
    with pytest.raises(ValueError):
        asyncio.run(store.save("../uploads-secret/x", b"x"))


# ── Emails ───────────────────────────────────────────────────────────────────

def test_alert_email_escapes_everything():
    job = {k: XSS for k in ("job_title", "employer_name", "job_publisher", "job_city", "job_salary_currency")}
    job |= {"job_apply_link": "javascript:alert(1)", "employer_logo": 'https://x/"onload="y',
            "job_required_skills": [XSS], "job_min_salary": 1000}
    html = email_service._render_alert_email(XSS, XSS, [job], "https://site")
    assert "<img src=x" not in html and "javascript:" not in html and '"onload="' not in html


def test_interview_email_escapes_everything(monkeypatch):
    sent = {}

    class Http:
        def __init__(self, **_k): ...
        async def __aenter__(self): return self
        async def __aexit__(self, *_a): ...
        async def post(self, _url, json, headers):
            sent.update(json)
            raise RuntimeError("stop")
    monkeypatch.setattr(settings, "brevo_api_key", "k")
    monkeypatch.setattr(email_service.httpx, "AsyncClient", Http)
    q = {"category": XSS, "question": XSS, "why_asked": XSS, "key_points": [XSS]}
    with pytest.raises(RuntimeError):
        asyncio.run(email_service.send_interview_prep_email("a@b.c", XSS, XSS, [q], XSS))
    assert "<img src=x" not in sent["htmlContent"]


def test_prep_emails_are_capped(client, db, make_user, monkeypatch):
    async def ok(**_k): ...
    monkeypatch.setattr(email_service, "send_interview_prep_email", ok)
    db.system_config.docs[:] = [{"_id": "global", "rate_limits": {"emails_per_user_daily": 1}}]
    _, headers = make_user()
    body = {"questions": [{"question": "q", "key_points": ["a"]}]}
    codes = [client.post("/api/interview-prep/email", json=body, headers=headers).status_code for _ in range(2)]
    assert codes == [204, 429]


# ── Erasure ──────────────────────────────────────────────────────────────────

def test_deleting_a_user_removes_all_their_data(client, db, make_user, monkeypatch):
    from services import user_deletion
    deleted = []

    class Store:
        async def delete(self, key):
            deleted.append(key)
    monkeypatch.setattr(user_deletion, "get_storage", lambda: Store())
    _, admin = make_user(is_superadmin=True)
    victim, _ = make_user()
    other, _ = make_user()
    for user in (victim, other):
        sid = ObjectId()
        for i, name in enumerate(user_deletion.USER_COLLECTIONS):
            uid = user["_id"] if i % 2 else str(user["_id"])     # both id styles
            db[name].docs.append({"_id": sid if name == "sessions" else ObjectId(), "user_id": uid,
                                  "file_key": f"lib/{user['_id']}", "resume_file_key": f"prof/{user['_id']}"})
        db.generation_jobs.docs.append({"_id": ObjectId(), "session_id": str(sid)})
    assert client.delete(f"/api/admin/users/{victim['_id']}", headers=admin).status_code == 204
    for name in user_deletion.USER_COLLECTIONS:
        left = [d for d in db[name].docs if d.get("action") != "user.delete"]
        assert [str(d["user_id"]) for d in left] == [str(other["_id"])], name
    assert len(db.generation_jobs.docs) == 1
    assert sorted(deleted) == [f"lib/{victim['_id']}", f"prof/{victim['_id']}"]
    assert victim["_id"] not in [u["_id"] for u in db.users.docs]


# ── Email squatting ──────────────────────────────────────────────────────────

def test_google_owner_evicts_whoever_squatted_on_their_email(client, db, make_user, monkeypatch):
    squatted, squatter = make_user(email="victim@example.com", hashed_password="attackers")
    assert client.get("/api/auth/me", headers=squatter).status_code == 200

    async def claims(_t):
        return {"sub": "g1", "email": "victim@example.com"}
    monkeypatch.setattr("routers.auth.verify_google_id_token", claims)
    monkeypatch.setattr("routers.auth.time.time", lambda: __import__("time").time_ns() / 1e9 + 2)
    r = client.post("/api/auth/sync", json={"id_token": "t"})
    assert r.status_code == 200 and r.json()["user"]["id"] == str(squatted["_id"])
    assert client.get("/api/auth/me", headers=squatter).status_code == 401
    assert client.post("/api/auth/login", json={"email": "victim@example.com", "password": "x"}).status_code == 401
