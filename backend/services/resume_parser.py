import io
import zipfile
import re
from typing import Optional
import pdfplumber
from docx import Document

from services.llm.untrusted import strip_hidden


_MAX_PAGES = 30                      # no CV is longer; books and bombs are
_MAX_PARAGRAPHS = 5000               # a 10-page CV has ~400
_MAX_UNZIPPED = 50 * 1024 * 1024     # uploads are capped at 5 MB compressed


def parse_resume(file_bytes: bytes, filename: str) -> dict:
    ext = filename.rsplit(".", 1)[-1].lower()
    if ext == "pdf":
        text = _extract_pdf_text(file_bytes)
    elif ext == "docx":
        text = _extract_docx_text(file_bytes)
    else:
        raise ValueError(f"Unsupported file type: {ext}")
    return {"raw_text": strip_hidden(text), "filename": filename}


def _extract_pdf_text(file_bytes: bytes) -> str:
    text_parts = []
    with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
        for page in pdf.pages[:_MAX_PAGES]:
            page_text = page.extract_text()
            if page_text:
                text_parts.append(page_text)
    text = "\n".join(text_parts)

    # Under 100 chars a real resume text layer is implausible — the PDF is a
    # scan / image export (Canva, photographed page). Fall back to OCR.
    if len(text.strip()) < 100:
        from services.ocr_service import ocr_available, ocr_pdf_text
        from services.safe_parse import lift_memory_limit
        lift_memory_limit()
        if ocr_available():
            ocr_text = ocr_pdf_text(file_bytes)
            if len(ocr_text.strip()) > len(text.strip()):
                return ocr_text

    return text


def _extract_docx_text(file_bytes: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(file_bytes)) as z:
        if sum(i.file_size for i in z.infolist()) > _MAX_UNZIPPED:
            raise ValueError("document is too large when unpacked")
    doc = Document(io.BytesIO(file_bytes))
    paragraphs = [p.text for p in doc.paragraphs[:_MAX_PARAGRAPHS] if p.text.strip()]
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                if cell.text.strip():
                    paragraphs.append(cell.text.strip())
    return "\n".join(paragraphs)
