"""Byte-counting request-body ceiling.

Pure ASGI so the limit applies to the bytes actually received, never to the
declared ``Content-Length`` header alone: a chunked body or a body with no
``Content-Length`` at all is bounded by the same ceiling, and a malformed
header is answered as a 400 client error instead of surfacing as a 500.
"""

import re
from typing import Callable

from starlette.responses import JSONResponse

MAX_CONTENT_LENGTH = 1_048_576  # 1 MB

BODY_TOO_LARGE_DETAIL = "Request body too large"
INVALID_CONTENT_LENGTH_DETAIL = "Invalid Content-Length"

# Phase 279 (R-01): the object-file upload POST is exempt from the generic 1 MiB
# ceiling — its bounded chunk counter in object_file_service is the authoritative
# per-file limit (D-09, T-279-01). Nginx's matching location-level
# `client_max_body_size 0` is this middleware's gateway twin (nginx/nginx.conf).
_OBJECT_FILE_UPLOAD_PATH = re.compile(r"^/api/v1/objects/[^/]+/files/upload$")

# Phase 317 (CR314-24): the two CSV import uploads are exempt for the same
# reason, one layer down — both stream into the handler, whose own
# `IMPORT_MAX_FILE_SIZE` check (default 50 MiB, `imports.py` / the folder-upload
# route) is the authoritative limit. Without this, every import between 1 MiB
# and the documented 50 MiB was refused here before the route ran.
# Everything else keeps the global guard: this tuple is exact, anchored,
# POST-only paths — never a prefix and never method-agnostic, because a prefix
# would exempt GET/PATCH/DELETE on /api/v1/imports/* as well and the guard is
# the only body ceiling most routes have.
_IMPORT_CSV_UPLOAD_PATH = re.compile(r"^/api/v1/imports/csv/upload$")
_IMPORT_FOLDER_UPLOAD_PATH = re.compile(r"^/api/v1/import-definitions/[^/]+/folder-files$")

_BODY_LIMIT_EXEMPT_POST_PATHS = (
    _OBJECT_FILE_UPLOAD_PATH,
    _IMPORT_CSV_UPLOAD_PATH,
    _IMPORT_FOLDER_UPLOAD_PATH,
)


class MaximumBodySizeMiddleware:
    """Reject request bodies exceeding ``max_bytes`` with HTTP 413.

    The authoritative size is the number of bytes received, not the declared
    ``Content-Length``: the header is validated first (an ASCII-digit-only value
    or a 400), then the stream is prefetched until it ends or crosses the
    ceiling. The buffer is bounded by ``max_bytes`` plus one chunk, so a
    non-exempt route can never accumulate an unbounded body.

    The three exempt POST paths are passed straight through with the original
    ``receive`` — no wrapping, no counting, no buffering — because their own
    bounded counters stay the authoritative limits.
    """

    def __init__(
        self,
        app: Callable,
        *,
        max_bytes: int = MAX_CONTENT_LENGTH,
        exempt_post_paths: tuple[re.Pattern[str], ...] = _BODY_LIMIT_EXEMPT_POST_PATHS,
    ) -> None:
        self.app = app
        self.max_bytes = max_bytes
        self.exempt_post_paths = exempt_post_paths

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        if scope.get("method") == "POST" and any(
            pattern.match(scope.get("path", ""))
            for pattern in self.exempt_post_paths
        ):
            await self.app(scope, receive, send)
            return

        content_length = None
        for name, value in scope.get("headers", []):
            if name.lower() == b"content-length":
                content_length = value.decode("latin-1").strip()
                break

        if content_length is not None:
            # ASCII digits only: ``"²".isdigit()`` is True in Python while
            # ``int("²")`` raises, so ``isdigit()`` alone would keep the 500.
            if not (content_length.isascii() and content_length.isdigit()):
                await JSONResponse(
                    {"detail": INVALID_CONTENT_LENGTH_DETAIL}, status_code=400
                )(scope, receive, send)
                return
            if int(content_length) > self.max_bytes:
                await JSONResponse(
                    {"detail": BODY_TOO_LARGE_DETAIL}, status_code=413
                )(scope, receive, send)
                return

        messages: list[dict] = []
        received = 0
        disconnected = False
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                disconnected = True
                break
            if message["type"] != "http.request":
                break
            received += len(message.get("body", b""))
            messages.append(message)
            if received > self.max_bytes:
                await JSONResponse(
                    {"detail": BODY_TOO_LARGE_DETAIL}, status_code=413
                )(scope, receive, send)
                return
            if not message.get("more_body", False):
                break

        position = 0

        async def replay() -> dict:
            nonlocal position
            if position < len(messages):
                message = dict(messages[position])
                position += 1
                message["more_body"] = position < len(messages)
                return message
            if disconnected:
                return {"type": "http.disconnect"}
            return await receive()

        await self.app(scope, replay, send)
