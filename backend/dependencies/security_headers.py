"""Response headers for every API reply, plus safe download names."""
import re
from urllib.parse import quote

from config import settings

# The API serves data, never pages: nothing may run or load from it. The site
# itself frames shared PDFs, so it is the one allowed parent.
FRAME_ANCESTORS = f"frame-ancestors {' '.join(settings.allowed_origins.split(','))}"
_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    "Content-Security-Policy": f"default-src 'none'; {FRAME_ANCESTORS}",
}


async def add_security_headers(request, call_next):
    response = await call_next(request)
    if request.url.path in ("/docs", "/redoc"):   # local development only; they need scripts
        return response
    for name, value in _HEADERS.items():
        response.headers.setdefault(name, value)
    return response


def content_disposition(kind: str, filename: str) -> str:
    """RFC 6266 header; a user-chosen name can't break out of the quotes or the line."""
    ascii_name = re.sub(r"[^A-Za-z0-9._ -]", "_", filename)
    return f"{kind}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename, safe='')}"
