"""Export router — generates DOCX and PDF using pure Python (no LibreOffice)."""
import io
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from bson import ObjectId
from pydantic import BaseModel, Field
from datetime import datetime
import asyncio
from database import get_db, get_fs, random_id
from dependencies.auth import get_optional_user, require_session_access
from dependencies.limits import export_guard
from models.text_limits import MAX_HTML_CHARS, JsonObject
from services.audit import log_audit
from services.file_generator import generate_docx, generate_pdf
from services.docx_templates import generate_docx_from_key, KNOWN_TEMPLATE_KEYS

router = APIRouter()


class ExportBody(BaseModel):
    include_pdf: bool = False
    resume_data: JsonObject | None = None  # fallback when session lacks generated_resume
    bold_keywords: bool = True        # bold key skills extracted from JD in the output
    # The EXACT template HTML the client previews (rendered once, client-side,
    # in lib/cvTemplates.ts). When present the PDF is printed from it with
    # headless Chromium — pixel-identical to the preview for every template.
    rendered_html: str | None = Field(default=None, max_length=MAX_HTML_CHARS)


@router.post("/export", dependencies=[Depends(require_session_access), Depends(export_guard)])
async def export_resume(
    session_id: str,
    body: ExportBody = ExportBody(),
    user: dict | None = Depends(get_optional_user),
):
    db = get_db()
    fs = get_fs()
    session = await db.sessions.find_one({"_id": ObjectId(session_id)})
    if not session:
        raise HTTPException(404, "Session not found.")

    resume_data = session.get("generated_resume") or body.resume_data
    if not resume_data:
        raise HTTPException(422, "No generated resume in session. Run /generate first.")
    if not session.get("generated_resume") and resume_data:
        await db.sessions.update_one(
            {"_id": ObjectId(session_id)},
            {"$set": {"generated_resume": resume_data}},
        )

    template_id = session.get("selected_template_id")
    selected_accent = session.get("selected_accent")  # colour variant, may be None

    # Resolve key_skills for bold-keyword rendering
    bold_keywords: list[str] = []
    if body.bold_keywords:
        bold_keywords = session.get("key_skills") or []

    if body.include_pdf:
        from services.tier_config_service import has_feature as _hf
        if not _hf((user or {}).get("tier", "free"), "pdf_export"):
            raise HTTPException(403, "PDF export is not available on your plan. Visit /settings/plan to upgrade.")

    output_files = {}

    # ── DOCX generation ────────────────────────────────────────────────────────
    # Resume templates live in the `cv_templates` collection (incl. AI-generated).
    # DOCX is rendered from the template's docx_config knobs — no per-template code;
    # honours admin edits, falls back to the in-code config for the built-ins, then
    # to a clean default for an unknown / unset template.
    docx_bytes: bytes | None = None

    if template_id:
        cv_tmpl = await db.cv_templates.find_one({"key": template_id})
        if cv_tmpl is not None:
            docx_bytes = await asyncio.to_thread(
                generate_docx_from_key, resume_data, template_id, bold_keywords=bold_keywords,
                docx_config=cv_tmpl.get("docx_config"),
                accent_override=selected_accent,
            )
        elif template_id in KNOWN_TEMPLATE_KEYS:
            docx_bytes = await asyncio.to_thread(
                generate_docx_from_key, resume_data, template_id, bold_keywords=bold_keywords,
                accent_override=selected_accent,
            )

    if docx_bytes is None:
        docx_bytes = await asyncio.to_thread(generate_docx, resume_data, "", bold_keywords=bold_keywords)

    # /download has no login (plain browser link), so the file id must be unguessable.
    docx_id = random_id()
    await fs.upload_from_stream_with_id(
        docx_id,
        f"resume_{session_id}.docx",
        io.BytesIO(docx_bytes),
        metadata={"session_id": session_id, "uploadDate": datetime.utcnow()},
    )
    output_files["docx_file_id"] = str(docx_id)

    # ── PDF generation (optional) ──────────────────────────────────────────────
    if body.include_pdf:
        try:
            pdf_bytes: bytes | None = None
            # Template-faithful path: print the exact preview HTML with headless
            # Chromium. Falls back to the legacy generic PDF on ANY failure —
            # the user always gets a file.
            if body.rendered_html:
                from services import pdf_renderer
                if pdf_renderer.is_available():
                    try:
                        pdf_bytes = await pdf_renderer.render_html_to_pdf(body.rendered_html)
                    except Exception as render_exc:
                        import logging
                        logging.getLogger("cvtailora").warning(
                            "[export] template-faithful PDF failed (%s) — using legacy layout.",
                            render_exc,
                        )
            if pdf_bytes is None:
                pdf_bytes = await asyncio.to_thread(generate_pdf, resume_data, bold_keywords=bold_keywords)
            pdf_id = random_id()
            await fs.upload_from_stream_with_id(
                pdf_id,
                f"resume_{session_id}.pdf",
                io.BytesIO(pdf_bytes),
                metadata={"session_id": session_id, "uploadDate": datetime.utcnow()},
            )
            output_files["pdf_file_id"] = str(pdf_id)
        except Exception as e:
            import traceback
            traceback.print_exc()
            output_files["pdf_error"] = "PDF export failed. Please try again."

    await db.sessions.update_one(
        {"_id": ObjectId(session_id)},
        {"$set": {"output_files": output_files}},
    )

    if user:
        log_audit(user, "resume.export", {
            "session_id": session_id,
            "template": template_id,
            "pdf": "pdf_file_id" in output_files,
        })

    return output_files



@router.get("/download/{file_id}")
async def download_file(file_id: str, filename: str = "resume"):
    fs = get_fs()
    try:
        grid_out = await fs.open_download_stream(ObjectId(file_id))
    except Exception:
        raise HTTPException(404, "File not found.")

    content = await grid_out.read()
    fname = grid_out.filename or filename
    media_type = "application/pdf" if fname.endswith(".pdf") else "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

    return StreamingResponse(
        io.BytesIO(content),
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )
