"""User-supplied HTML must not run scripts or reach the network from our server."""
import asyncio
import http.server
import threading

import pytest

pytest.importorskip("playwright")
from services import pdf_renderer
from services.cv_template_seed_data import _doc


def _render(html: str) -> bytes:
    async def go():
        try:
            return await pdf_renderer.render_html_to_pdf(html)
        finally:
            if pdf_renderer._browser:
                await pdf_renderer._browser.close()
                await pdf_renderer._playwright.stop()
                pdf_renderer._browser = None
    try:
        return asyncio.run(go())
    except Exception as exc:
        if "Executable doesn't exist" in str(exc):
            pytest.skip("Chromium is not installed here")
        raise


@pytest.fixture
def internal_service():
    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_a):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", hits
    server.shutdown()


def test_no_network_and_no_scripts(internal_service):
    url, hits = internal_service
    pdf = _render(f"""<html><head><link rel=stylesheet href="{url}/css">
      <style>@import url({url}/import); body{{background:url({url}/bg)}}</style></head><body>Jane
      <img src="{url}/img"><iframe src="{url}/frame"></iframe><object data="{url}/obj"></object>
      <script>document.body.innerText='SCRIPT-RAN'; fetch('{url}/js')</script>
      <img src=x onerror="fetch('{url}/onerror')"></body></html>""")
    assert pdf.startswith(b"%PDF")
    assert hits == []
    import pypdfium2
    text = pypdfium2.PdfDocument(pdf)[0].get_textpage().get_text_range()
    assert "Jane" in text and "SCRIPT-RAN" not in text


def test_redirect_never_leaves_the_server(internal_service):
    url, hits = internal_service
    try:
        _render(f'<html><head><meta http-equiv="refresh" content="0;url={url}/refresh"></head><body>x</body></html>')
    except pytest.skip.Exception:
        raise
    except Exception:
        pass   # refusing to render is fine: export falls back to the basic PDF
    assert hits == []


def test_pagination_still_applies():
    """A bullet that straddles page 1 is pushed whole onto page 2."""
    import pypdfium2
    bullet = "<br>".join(f"line{i}" for i in range(6))
    pdf = pypdfium2.PdfDocument(_render(_doc("", f'<div style="height:1080px"></div><ul><li>{bullet}</li></ul>')))
    first, second = (pdf[i].get_textpage().get_text_range() for i in range(2))
    assert "line" not in first and all(f"line{i}" in second for i in range(6))


def test_basic_pdf_treats_markup_in_every_field_as_text(internal_service):
    """ReportLab paragraphs honour <img src=...>, so all fields must be escaped."""
    from services.file_generator import generate_pdf
    url, hits = internal_service
    x = f'<img src="{url}/x" width="9" height="9"/>'
    pdf = generate_pdf({
        "name": x, "summary": x,
        "contact": {k: x for k in ("email", "phone", "location", "linkedin", "github", "website")},
        "experience": [{"role": x, "company": x, "dates": x, "bullets": [x]}],
        "education": [{"degree": x, "institution": x, "dates": x}],
        "sections": [{"title": x, "items": [x]}],
    })
    assert pdf.startswith(b"%PDF") and hits == []
