"""AI spend, uploads, sign-ups and password guessing are all bounded."""
import pytest

from models.text_limits import MAX_JOB_CHARS
from services.system_config_service import DEFAULTS, update_system_config

LETTER = "/api/cover-letter/generate"
BODY = {"resume_text": "cv", "job_description": "jd"}

# Every route that can reach an LLM. Admin template tools are superadmin-only.
AI_ROUTES = {
    "/api/cover-letter/generate", "/api/sessions/{session_id}/cover-letter", "/api/generate",
    "/api/sessions/{session_id}/autofix", "/api/sessions/{session_id}/skill-gaps",
    "/api/sessions/{session_id}/fit-score", "/api/sessions/{session_id}/interview-prep",
    "/api/interview-prep/generate", "/api/sessions/{session_id}/salary-benchmark",
    "/api/salary/estimate", "/api/profile/prefill", "/api/account/profile/resume",
    "/api/account/resumes/{resume_id}/prefill-profile", "/api/resume/check",
    "/api/graph/cv-score", "/api/graph/cv-build",
}


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    async def letter(*_a, **_k):
        return {"detected_role": "x"}
    monkeypatch.setattr("services.cover_letter_service.generate_cover_letter", letter)


def set_limits(db, **values):
    db.system_config.docs[:] = [{"_id": "global", "rate_limits": values}]


def test_every_ai_route_is_guarded():
    import main
    from dependencies.limits import ai_guard
    guarded = {r.path for r in main.app.routes
               if ai_guard in [d.call for d in getattr(getattr(r, "dependant", None), "dependencies", [])]}
    assert guarded == AI_ROUTES


def test_guest_is_capped_per_address(client, db):
    set_limits(db, ai_guest_per_ip_daily=2)
    assert [client.post(LETTER, json=BODY).status_code for _ in range(3)] == [200, 200, 429]


def test_guest_total_cap_survives_address_rotation(client, db, monkeypatch):
    set_limits(db, ai_guest_total_daily=2)
    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    codes = [client.post(LETTER, json=BODY, headers={"X-Real-IP": f"10.0.0.{i}"}).status_code for i in range(3)]
    assert codes == [200, 200, 429]


def test_forged_address_headers_are_ignored(client, db, monkeypatch):
    set_limits(db, ai_guest_per_ip_daily=1)
    monkeypatch.delenv("RAILWAY_ENVIRONMENT", raising=False)
    codes = [client.post(LETTER, json=BODY, headers={"X-Real-IP": f"10.0.0.{i}", "X-Forwarded-For": f"10.0.0.{i}"}).status_code
             for i in range(2)]
    assert codes == [200, 429]


def test_signed_in_burst_and_budget(client, db, make_user):
    user, headers = make_user()
    set_limits(db, ai_user_per_minute=2)
    assert [client.post(LETTER, json=BODY, headers=headers).status_code for _ in range(3)] == [200, 200, 429]
    other, headers = make_user()
    from services.usage_service import _doc_id, _day, _month
    db.ai_usage.docs.append({"_id": _doc_id(str(other["_id"]), _month()), "month_cost": 0.0,
                             "days": {_day(): {"cost": 99.0}}})
    r = client.post(LETTER, json=BODY, headers=headers)
    assert r.status_code == 429 and "budget" in r.json()["detail"]


def test_password_guessing_is_capped_per_account(client, db, make_user, monkeypatch):
    set_limits(db, login_failures_per_15min=3)
    make_user(email="a@example.com", hashed_password="h")
    make_user(email="b@example.com", hashed_password="h")
    monkeypatch.setattr("routers.auth.verify_password", lambda p, _h: p == "right")
    login = lambda e, p: client.post("/api/auth/login", json={"email": e, "password": p}).status_code
    assert [login("a@example.com", "wrong") for _ in range(4)] == [401, 401, 401, 429]
    assert login("A@example.com", "right") == 429      # case can't dodge the lock
    assert login("b@example.com", "right") == 200      # other accounts unaffected


def test_signup_is_capped(client, db, monkeypatch):
    set_limits(db, signups_per_ip_hourly=1)
    monkeypatch.setattr("routers.auth.hash_password", lambda _p: "h")
    reg = lambda i: client.post("/api/auth/register", json={
        "email": f"u{i}@example.com", "name": "x", "password": "password1"}).status_code
    assert [reg(0), reg(1)] == [201, 429]


def test_oversized_input_is_rejected(client):
    r = client.post(LETTER, json={**BODY, "job_description": "x" * (MAX_JOB_CHARS + 1)})
    assert r.status_code == 422


def test_admin_limits_are_validated_and_merged(db):
    import asyncio
    for bad in ({"nope": 1}, {"signups_per_ip_hourly": -1}):
        with pytest.raises(ValueError):
            asyncio.run(update_system_config({"rate_limits": bad}, db))
    cfg = asyncio.run(update_system_config({"rate_limits": {"signups_per_ip_hourly": 3}}, db))
    assert cfg["rate_limits"] == {**DEFAULTS["rate_limits"], "signups_per_ip_hourly": 3}
