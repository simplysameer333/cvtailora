"""Parse uploaded files in a separate, killable process.

A small crafted PDF or DOCX can expand to gigabytes or minutes of work. In here
that costs one child process, never the web server.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

_BACKEND = Path(__file__).resolve().parent.parent
_TIMEOUT_S = 90                      # 5 scanned pages take ~25 s on a fast machine
_TEXT_MEMORY_BYTES = 1024 ** 3       # address space while extracting text, where bombs unpack
_slots = asyncio.Semaphore(2)        # parsing is CPU-bound; more would starve requests


def _limit_memory(max_bytes: int | None) -> None:
    try:
        import resource              # Linux (production) only
    except ImportError:
        return
    _, hard = resource.getrlimit(resource.RLIMIT_AS)
    resource.setrlimit(resource.RLIMIT_AS, (max_bytes or hard, hard))


def lift_memory_limit() -> None:
    """For OCR: its runtime reserves memory per CPU core, so no fixed limit fits.
    ocr_service bounds the page size and count instead."""
    _limit_memory(None)


def _run(file_bytes: bytes, filename: str) -> dict:
    try:
        done = subprocess.run([sys.executable, "-m", "services.safe_parse", filename], input=file_bytes,
                              capture_output=True, timeout=_TIMEOUT_S, cwd=_BACKEND)
    except subprocess.TimeoutExpired:
        raise ValueError("file took too long to read")
    if done.returncode != 0:
        raise ValueError(f"parser failed: {done.stderr[-300:].decode(errors='replace')}")
    return json.loads(done.stdout)


async def parse_resume_safely(file_bytes: bytes, filename: str | None) -> dict:
    async with _slots:
        # NUL can't be passed to a process; only the extension matters to the parser.
        return await asyncio.to_thread(_run, file_bytes, (filename or "").replace("\0", ""))


if __name__ == "__main__":
    _limit_memory(_TEXT_MEMORY_BYTES)
    from services.resume_parser import parse_resume
    out = sys.stdout                 # libraries may print; keep the reply clean
    sys.stdout = sys.stderr
    out.write(json.dumps(parse_resume(sys.stdin.buffer.read(), sys.argv[1])))
