"""End-to-end API tests over HTTP: production image + real MongoDB (see docker-compose.yml)."""
import io
import os
import time
import uuid

import httpx
import pytest
from bson import ObjectId

if not os.getenv("INTEGRATION"):
    pytest.skip("needs the containers in docker-compose.yml and INTEGRATION=1", allow_module_level=True)

URL = "http://127.0.0.1:19000"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
RESUME = {
    "name": "Jane Döe", "contact": {"email": "jane@example.com", "phone": "+44 7700 900123", "location": "London"},
    "summary": "Engineer who ships.", "skills": ["Python", "SQL"], "certifications": [],
    "experience": [{"company": "Acme", "role": "Engineer", "dates": "2020-2024", "bullets": ["Built the billing system"]}],
    "education": [{"institution": "UCL", "degree": "BSc", "dates": "2016-2019"}],
}


@pytest.fixture(scope="module")
def mongo():
    from pymongo import MongoClient
    return MongoClient("mongodb://127.0.0.1:27117").cvtailora


@pytest.fixture
def web():
    """A visitor on their own address, so tests don't share rate limits."""
    ip = f"test-{uuid.uuid4().hex}"
    with httpx.Client(base_url=URL, timeout=90, headers={"X-Real-IP": ip}) as c:
        yield c


@pytest.fixture
def account(mongo):
    clients = []

    def make(tier="free", **fields):
        c = httpx.Client(base_url=URL, timeout=90, headers={"X-Real-IP": f"test-{uuid.uuid4().hex}"})
        clients.append(c)
        email = f"{uuid.uuid4().hex}@example.com"
        r = c.post("/api/auth/register", json={"email": email, "name": "Jane", "password": "correct horse"})
        assert r.status_code == 201, r.text
        c.headers["Authorization"] = f"Bearer {r.json()['access_token']}"
        c.email, c.uid = email, ObjectId(r.json()["user"]["id"])
        mongo.users.update_one({"_id": c.uid}, {"$set": {"tier": tier, **fields}})
        return c
    yield make
    for c in clients:
        c.close()


def make_docx(text="Jane Döe\njane@example.com\nEngineer at Acme") -> bytes:
    from docx import Document
    doc, out = Document(), io.BytesIO()
    for line in text.split("\n"):
        doc.add_paragraph(line)
    doc.save(out)
    return out.getvalue()


def make_pdf(text="Jane Doe jane@example.com") -> bytes:
    from reportlab.pdfgen import canvas
    out = io.BytesIO()
    c = canvas.Canvas(out)
    c.drawString(72, 720, text)
    c.save()
    return out.getvalue()


def pdf_text(data: bytes) -> str:
    import pdfplumber
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        return "\n".join(p.extract_text() or "" for p in pdf.pages)


def docx_text(data: bytes) -> str:
    from docx import Document
    doc = Document(io.BytesIO(data))
    cells = [c.text for t in doc.tables for row in t.rows for c in row.cells]
    return "\n".join([p.text for p in doc.paragraphs] + cells)


def new_session(client, resume=RESUME) -> str:
    r = client.post("/api/resume/upload", files={"file": ("cv.docx", make_docx(), DOCX)})
    assert r.status_code == 200, r.text
    sid = r.json()["session_id"]
    if resume:
        assert client.put(f"/api/sessions/{sid}/resume", json=resume).status_code == 200
    return sid


# ── Platform ──────────────────────────────────────────────────────────────────

def test_deployed_server_is_locked_down(web):
    r = web.get("/health")
    assert r.status_code == 200 and r.headers["x-content-type-options"] == "nosniff"
    assert [web.get(p).status_code for p in ("/docs", "/redoc", "/openapi.json")] == [404] * 3


def test_cors_allows_only_our_site(web):
    ask = {"Access-Control-Request-Method": "POST"}
    ours = web.options("/api/auth/login", headers={"Origin": "https://www.cvtailora.com", **ask})
    other = web.options("/api/auth/login", headers={"Origin": "https://evil.example", **ask})
    assert ours.headers["access-control-allow-origin"] == "https://www.cvtailora.com"
    assert "access-control-allow-origin" not in other.headers


def test_public_pages_have_their_data(web):
    assert len(web.get("/api/cv-templates").json()) >= 20
    for path in ("/api/config/tiers", "/api/config/app",
                 "/api/catalog/roles?q=eng", "/api/catalog/skills?q=(py"):
        assert web.get(path).status_code == 200, path


def test_every_endpoint_survives_bad_input_and_private_ones_need_login(web, account, mongo):
    """Any 5xx is a crash; any 2xx without a login on a private route is a leak."""
    from tests.conftest import api_routes
    user = account("pro")
    crashed, open_ = [], []
    for path, route in api_routes():
        url = path
        for name in route.param_convertors:
            url = url.replace("{%s}" % name, "not-an-id")
        for method in route.methods - {"HEAD"}:
            anonymous = web.request(method, url)
            private = path.startswith(("/api/account", "/api/admin", "/api/applications", "/api/jobs/"))
            if private and anonymous.status_code != 401:
                open_.append((method, path, anonymous.status_code))
            mongo.rate_limits.delete_many({})
            for r in (anonymous, user.request(method, url, params={"session_id": "x"})):
                if r.status_code == 500:
                    crashed.append((method, path))
    assert not crashed and not open_


# ── Accounts ──────────────────────────────────────────────────────────────────

def test_sign_up_sign_in_and_profile(web):
    creds = {"email": f"{uuid.uuid4().hex}@example.com", "password": "correct horse"}
    r = web.post("/api/auth/register", json={**creds, "name": "Jane", "tier": "pro", "is_superadmin": True})
    assert r.status_code == 201 and r.json()["user"]["tier"] == "free"
    assert web.post("/api/auth/register", json={**creds, "name": "x"}).status_code == 409
    assert web.post("/api/auth/login", json={**creds, "password": "wrong"}).status_code == 401
    token = web.post("/api/auth/login", json=creds).json()["access_token"]
    web.headers["Authorization"] = f"Bearer {token}"
    assert web.get("/api/auth/me").json()["email"] == creds["email"]
    assert web.put("/api/account/profile", json={"full_name": "Jane Döe"}).status_code == 200
    assert web.get("/api/account/profile").json()["full_name"] == "Jane Döe"
    for path in ("me", "usage", "stats", "analytics"):
        assert web.get(f"/api/account/{path}").status_code == 200, path


def test_password_guessing_is_stopped(web, account):
    email = account().email
    codes = [web.post("/api/auth/login", json={"email": email, "password": "no"}).status_code for _ in range(12)]
    assert codes[0] == 401 and codes[-1] == 429


def test_forged_logins_are_refused(web):
    assert web.post("/api/auth/sync", json={"id_token": "a.b.c"}).status_code in (401, 503)
    assert web.get("/api/auth/me", headers={"Authorization": "Bearer a.b.c"}).status_code == 401


# ── Builder ───────────────────────────────────────────────────────────────────

def test_guest_builds_and_downloads_a_cv(web):
    sid = new_session(web)
    p = {"session_id": sid}
    assert web.post("/api/profile", params=p, json={"full_name": "Jane", "email": "jane@example.com"}).status_code == 200
    assert web.get("/api/profile/session", params=p).status_code == 200
    assert web.post("/api/job-description", params=p, json={"job_description": "Engineer " * 30}).status_code == 200
    key = web.get("/api/cv-templates").json()[0]["key"]
    assert web.patch(f"/api/sessions/{sid}/template", json={"template_id": key, "accent": "#1d4ed8"}).status_code == 200
    out = web.post("/api/export", params=p, json={})
    assert out.status_code == 200, out.text
    text = docx_text(web.get(f"/api/download/{out.json()['docx_file_id']}").content)
    assert "Built the billing system" in text
    assert web.post("/api/export", params=p, json={"include_pdf": True}).status_code == 403


def test_every_template_exports_to_word(web):
    sid = new_session(web)
    for key in [t["key"] for t in web.get("/api/cv-templates").json()]:
        web.patch(f"/api/sessions/{sid}/template", json={"template_id": key})
        r = web.post("/api/export", params={"session_id": sid}, json={})
        assert r.status_code == 200, key
        assert "Acme" in docx_text(web.get(f"/api/download/{r.json()['docx_file_id']}").content), key


def test_pdf_export_prints_the_page_but_runs_no_scripts(account):
    pro = account("pro")
    sid = new_session(pro)
    html = "<html><body><h1>Jane Page</h1><p id=x>static</p><script>x.textContent='HACKED'</script></body></html>"
    for body, expected in (({"include_pdf": True, "rendered_html": html}, "Jane Page"), ({"include_pdf": True}, "Acme")):
        out = pro.post("/api/export", params={"session_id": sid}, json=body).json()
        assert "pdf_error" not in out
        text = pdf_text(pro.get(f"/api/download/{out['pdf_file_id']}").content)
        assert expected in text and "HACKED" not in text


def test_sessions_are_private(web, account):
    sid = new_session(account())
    other = account()
    assert other.put(f"/api/sessions/{sid}/resume", json=RESUME).status_code == 404
    assert other.post("/api/export", params={"session_id": sid}, json={}).status_code == 404
    assert web.get("/api/profile/session", params={"session_id": sid}).status_code == 401


def test_uploads(web):
    def upload(name, data, kind):
        return web.post("/api/resume/upload", files={"file": (name, data, kind)}).status_code
    assert upload("a.pdf", make_pdf(), "application/pdf") == 200
    assert upload("a.txt", b"hi", "text/plain") == 400
    assert upload("a.pdf", b"not a pdf", "application/pdf") == 422
    assert upload("a.pdf", b"0" * (6 * 1024 * 1024), "application/pdf") == 400
    assert web.post("/api/resume/upload", files={"file": ("a", b"0" * (9 * 1024 * 1024), "x/y")}).status_code == 413


def test_scanned_cv_is_read(web, mongo):
    from PIL import Image, ImageDraw, ImageFont
    im, out = Image.new("RGB", (1240, 1754), "white"), io.BytesIO()
    ImageDraw.Draw(im).text((80, 200), "Alex Johnson Engineer", fill="black", font=ImageFont.load_default(size=60))
    im.save(out, "PDF", resolution=150)
    r = web.post("/api/resume/upload", files={"file": ("scan.pdf", out.getvalue(), "application/pdf")})
    assert r.status_code == 200, r.text
    text = mongo.sessions.find_one({"_id": ObjectId(r.json()["session_id"])})["resume_parsed"]["raw_text"]
    assert "johnson" in text.lower()


def test_word_bomb_does_not_stall_other_visitors(web):
    from concurrent.futures import ThreadPoolExecutor
    row = "<w:tr><w:tc><w:p><w:r><w:t>a</w:t></w:r></w:p></w:tc></w:tr>"
    import zipfile
    src, out = zipfile.ZipFile(io.BytesIO(make_docx())), io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for n in src.namelist():
            data = src.read(n)
            if n == "word/document.xml":
                data = data.replace(b"<w:body>", b"<w:body><w:tbl><w:tblPr/><w:tblGrid/>" + row.encode() * 20_000 + b"</w:tbl>")
            dst.writestr(n, data)
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(web.post, "/api/resume/upload", files={"file": ("a.docx", out.getvalue(), DOCX)})
        slowest = 0.0
        while not job.done():
            t = time.monotonic()
            assert httpx.get(f"{URL}/health", timeout=30).status_code == 200
            slowest = max(slowest, time.monotonic() - t)
            time.sleep(0.05)
    assert job.result().status_code in (200, 422) and slowest < 2


# ── Library, sharing, jobs ────────────────────────────────────────────────────

def test_library_and_sharing(web, account):
    pro, other, pdf = account("pro"), account("pro"), make_pdf()
    r = pro.post("/api/account/resumes/upload", files={"file": ("my cv.pdf", pdf, "application/pdf")}, data={"name": "Main"})
    assert r.status_code == 201, r.text
    base = f"/api/account/resumes/{r.json()['id']}"
    assert pro.get(f"{base}/download").content == pdf
    assert [d["name"] for d in pro.get("/api/account/resumes").json()] == ["Main"]
    assert pro.patch(base, json={"name": "Renamed"}).status_code == 200
    assert pro.post(f"{base}/create-session", json={}).status_code == 201
    assert other.get(f"{base}/download").status_code == 404
    assert other.post(f"{base}/share").status_code == 404

    token = pro.post(f"{base}/share").json()["token"]
    assert web.get(f"/api/share/{token}").json()["name"] == "Renamed"
    shared = web.get(f"/api/share/{token}/file")
    assert shared.content == pdf and "default-src" not in shared.headers["content-security-policy"]
    assert pro.delete(f"{base}/share").status_code == 204
    assert web.get(f"/api/share/{token}").status_code == 404
    assert pro.delete(base).status_code == 204
    assert pro.get(f"{base}/download").status_code == 404


def test_save_generated_cv_to_library(account):
    pro = account("pro")
    sid = new_session(pro)
    r = pro.post("/api/account/resumes/from-session", json={"session_id": sid, "name": "Tailored"})
    assert r.status_code == 201 and r.json()["resume_data"]["name"] == "Jane Döe"


def test_job_tracker_and_alerts(account):
    pro = account("pro")
    job = {"job_id": "j1", "job_data": {"job_title": "Engineer"}}
    assert pro.post("/api/jobs/save", json=job).status_code == 201
    assert pro.post("/api/applications/mark-applied", json=job).json()["status"] == "applied"
    assert pro.patch("/api/applications/j1/status", json={"status": "interview"}).status_code == 200
    assert pro.get("/api/applications/stats").json()["interview"] == 1
    assert len(pro.get("/api/jobs/saved").json()) == 1
    assert pro.delete("/api/jobs/saved/j1").status_code < 300

    r = pro.post("/api/jobs/alerts", json={"name": "Eng", "query_tags": ["python"], "location_tags": ["London"]})
    assert r.status_code == 201, r.text
    url = f"/api/jobs/alerts/{r.json()['id']}"
    assert pro.patch(url, json={"name": "Eng 2"}).status_code == 200
    assert pro.patch(f"{url}/toggle").json() == {"is_active": False}
    assert pro.delete(url).status_code == 204


# ── Admin ─────────────────────────────────────────────────────────────────────

def test_admin_only_and_user_erasure(account, mongo):
    admin, victim = account(is_superadmin=True), account("pro")
    assert victim.get("/api/admin/users").status_code == 403
    assert admin.get("/api/admin/users").status_code == 200
    for path in ("audit", "prompts", "system-config", "professions"):
        assert admin.get(f"/api/admin/{path}").status_code == 200, path

    new_session(victim)
    victim.put("/api/account/profile", json={"full_name": "Gone"})
    victim.post("/api/account/resumes/upload", files={"file": ("a.pdf", make_pdf(), "application/pdf")})
    assert mongo.stored_files.count_documents({"_id": {"$regex": str(victim.uid)}}) == 1
    assert admin.delete(f"/api/admin/users/{victim.uid}").status_code == 204
    assert victim.get("/api/auth/me").status_code == 401
    left = [c for c in mongo.list_collection_names()
            if mongo[c].count_documents({"$or": [{"user_id": {"$in": [victim.uid, str(victim.uid)]}}, {"_id": victim.uid}]})]
    assert left in ([], ["audit_log"]) and mongo.stored_files.count_documents({"_id": {"$regex": str(victim.uid)}}) == 0


def test_files_and_logins_survive_a_redeploy(account):
    import subprocess
    from pathlib import Path
    pro, pdf = account("pro"), make_pdf()
    rid = pro.post("/api/account/resumes/upload", files={"file": ("a.pdf", pdf, "application/pdf")}).json()["id"]
    # A new container, like a deploy: the old one's disk is gone.
    subprocess.run(["docker", "compose", "-f", str(Path(__file__).with_name("docker-compose.yml")),
                    "up", "-d", "--force-recreate", "--no-deps", "--wait", "api"], check=True, capture_output=True)
    assert pro.get(f"/api/account/resumes/{rid}/download").content == pdf
