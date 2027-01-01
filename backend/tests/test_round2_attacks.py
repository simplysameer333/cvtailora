"""Regression tests for the second adversarial review: each one was a working attack."""
import asyncio
import io
import time
import zipfile

import pytest
from bson import ObjectId

from services import email_service, safe_parse
from services.contact_guard import keep_candidate_contacts, remove_foreign_links
from services.resume_checker_service import extract_full_profile


def set_limits(db, **values):
    db.system_config.docs[:] = [{"_id": "global", "rate_limits": values}]


def test_malformed_ids_are_404_not_crashes(client, make_user):
    _, headers = make_user(tier="pro")
    for path in ("download", "share"):
        method = client.get if path == "download" else client.post
        assert method(f"/api/account/resumes/not-an-id/{path}", headers=headers).status_code == 404


def test_alert_mails_are_capped_whatever_the_error(monkeypatch):
    posts = []

    class Http:
        def __init__(self, **_k): ...
        async def __aenter__(self): return self
        async def __aexit__(self, *_a): ...
        async def post(self, *_a, **_k): posts.append(1); raise RuntimeError
    monkeypatch.setattr("config.settings.brevo_api_key", "k")
    monkeypatch.setattr(email_service.httpx, "AsyncClient", Http)
    monkeypatch.setattr(email_service, "_alert_cooldown", {})

    async def flood():
        for i in range(50):
            await email_service.send_error_alert("GET", f"/x/{i}", ValueError("x"), "tb")
    asyncio.run(flood())
    assert len(posts) == email_service._MAX_ALERTS_PER_HOUR


@pytest.mark.parametrize("password", ["a\0b", "a" * 5000])
def test_odd_passwords_do_not_crash_login(client, make_user, password):
    make_user(email="n@example.com", hashed_password="$2b$12$" + "a" * 53)
    r = client.post("/api/auth/login", json={"email": "n@example.com", "password": password})
    assert r.status_code == 422


def _docx(body: bytes = b"", extra: bytes = b"") -> bytes:
    from docx import Document
    plain, out = io.BytesIO(), io.BytesIO()
    Document().save(plain)
    with zipfile.ZipFile(plain) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for name in src.namelist():
            data = src.read(name)
            dst.writestr(name, data.replace(b"<w:body>", b"<w:body>" + body) if name == "word/document.xml" else data)
        if extra:
            dst.writestr("word/media/x.bin", extra)
    return out.getvalue()


def test_files_are_parsed_in_a_separate_process():
    text = "<w:p><w:r><w:t>Jane D\u00f6e \u2014 \u0645\u0647\u0646\u062f\u0633</w:t></w:r></w:p>".encode()
    parsed = asyncio.run(safe_parse.parse_resume_safely(_docx(text), "-cv \u00e9.docx"))
    assert parsed["raw_text"] == "Jane D\u00f6e \u2014 \u0645\u0647\u0646\u062f\u0633"


def test_slow_file_is_killed_and_the_server_stays_responsive(monkeypatch):
    monkeypatch.setattr(safe_parse, "_TIMEOUT_S", 3)
    # Tables: paragraphs alone are capped, so they no longer take long enough.
    row = b"<w:tr><w:tc><w:p><w:r><w:t>a</w:t></w:r></w:p></w:tc></w:tr>"
    bomb = _docx(b"<w:tbl><w:tblPr/><w:tblGrid><w:gridCol/></w:tblGrid>" + row * 100_000 + b"</w:tbl>")

    async def go():
        job = asyncio.create_task(safe_parse.parse_resume_safely(bomb, "a.docx"))
        slowest = 0.0
        while not job.done():
            t = time.monotonic()
            await asyncio.sleep(0.01)
            slowest = max(slowest, time.monotonic() - t)
        with pytest.raises(ValueError):
            job.result()
        return slowest
    assert asyncio.run(go()) < 1


def test_zip_bomb_is_refused():
    from services.resume_parser import parse_resume
    with pytest.raises(ValueError, match="too large"):
        parse_resume(_docx(extra=b"\0" * (51 * 1024 * 1024)), "a.docx")


@pytest.mark.parametrize("text", ["1" * 60_000, "a" * 30_000 + "@" + "a." * 15_000],
                         ids=["digits", "email"])
def test_text_parser_has_no_quadratic_blowup(text):
    t = time.monotonic()
    extract_full_profile(text)
    assert time.monotonic() - t < 3      # was 6 s and 16 s


def test_free_form_bodies_are_bounded(client, db, make_user):
    _, headers = make_user()
    sid = ObjectId()
    db.sessions.docs.append({"_id": sid, "user_id": None})
    big = "a" * 250_000
    assert client.put(f"/api/sessions/{sid}/resume", json={"x": big}).status_code == 422
    assert client.post(f"/api/profile?session_id={sid}", json={
        "full_name": "a", "email": "b", "preferred_tone": big}).status_code == 422
    assert client.put("/api/account/profile", json={"summary": big}, headers=headers).status_code == 422
    assert client.post("/api/applications/mark-applied", json={"job_id": "1", "job_data": {"a": big}},
                       headers=headers).status_code == 422


def test_one_account_cannot_drain_the_shared_search_quota(client, db, make_user, monkeypatch):
    from routers import jobs
    calls = []

    class Http:
        def __init__(self, **_k): ...
        async def __aenter__(self): return self
        async def __aexit__(self, *_a): ...
        async def get(self, *_a, **_k):
            calls.append(1)
            raise jobs.httpx.TimeoutException("x")

    async def quota():
        return {"remaining": 500, "pct": 0, "limit": 500}

    async def no_cache(_k):
        return None
    monkeypatch.setattr(jobs.settings, "rapidapi_key", "k")
    monkeypatch.setattr(jobs, "get_quota", quota)
    monkeypatch.setattr(jobs, "_get_cache", no_cache)
    monkeypatch.setattr(jobs.httpx, "AsyncClient", Http)
    set_limits(db, job_api_per_user_daily=2)
    _, headers = make_user()
    codes = [client.get(f"/api/jobs/search?query=q{i}", headers=headers).status_code for i in range(2)]
    codes.append(client.get("/api/jobs/details/abc", headers=headers).status_code)   # same allowance
    assert codes == [504, 504, 429] and len(calls) == 2


def test_run_burst_and_mass_signup_are_bounded(client, db, make_user, monkeypatch):
    monkeypatch.setattr("routers.graph_runs._launch", lambda _name, coro, _u: coro.close())

    async def no_seed(*_a):
        pass
    monkeypatch.setattr("routers.graph_runs._seed_run", no_seed)
    body = {"resume_text": "cv"}
    set_limits(db, ai_runs_per_user_10min=2)
    _, headers = make_user(tier="pro")
    assert [client.post("/api/graph/cv-score", json=body, headers=headers).status_code for _ in range(3)] == [200, 200, 429]
    set_limits(db, ai_free_total_daily=2)
    codes = [client.post("/api/graph/cv-score", json=body, headers=make_user()[1]).status_code for _ in range(3)]
    assert codes == [200, 200, 429]


SOURCE = "Jane Doe jane@real.com +44 (0)7700 900123 linkedin.com/in/\njane-doe https://jane.dev/work"


def test_injected_contacts_are_removed():
    out = keep_candidate_contacts({
        "contact": {"email": "x@evil.com", "phone": "+1 555 0199999", "linkedin": "linkedin.com/in/evil", "website": "evil.com"},
        "summary": "Contact me at x@evil.com or https://evil.com/apply today",
        "experience": [{"bullets": ["See www.evil.com/cv", "Built Node.js and ASP.NET apps"]}]}, SOURCE)
    assert "evil" not in str(out) and out["contact"]["phone"] == ""
    assert out["experience"][0]["bullets"][1] == "Built Node.js and ASP.NET apps"


def test_real_contacts_survive_reformatting():
    contact = {"email": "Jane@real.com", "phone": "07700 900 123", "location": "London",
               "linkedin": "https://www.linkedin.com/in/jane-doe/", "website": "https://jane.dev/work"}
    assert keep_candidate_contacts({"contact": contact}, SOURCE) == {"contact": contact}
    assert remove_foreign_links(["see https://jane.dev/work."], SOURCE) == ["see https://jane.dev/work."]
