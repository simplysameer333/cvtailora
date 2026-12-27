"""Reject oversized request bodies before they are buffered in memory."""
from starlette.responses import JSONResponse

# Largest legitimate request is a 5 MB CV upload; the rest is form overhead.
MAX_BODY_BYTES = 8 * 1024 * 1024


class _TooLarge(Exception):
    pass


class BodyLimitMiddleware:
    """Counts bytes as they arrive, so a missing or false Content-Length doesn't help."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        too_large = JSONResponse({"detail": "Request is too large."}, 413)
        declared = dict(scope["headers"]).get(b"content-length", b"0")
        if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
            return await too_large(scope, receive, send)

        seen, started, exceeded = 0, False, False

        async def limited_receive():
            nonlocal seen, exceeded
            message = await receive()
            seen += len(message.get("body", b""))
            if seen > MAX_BODY_BYTES:
                exceeded = True
                raise _TooLarge
            return message

        async def tracked_send(message):
            nonlocal started
            if exceeded:      # whatever the app makes of the aborted read, we answer 413
                return
            started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracked_send)
        except Exception:
            if not exceeded:
                raise
        if exceeded and not started:
            await too_large(scope, receive, send)
