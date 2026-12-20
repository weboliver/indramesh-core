import logging
import uuid
from typing import Callable

from prometheus_fastapi_instrumentator.routing import get_route_name
from starlette.exceptions import HTTPException
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse, Response

from app.crypto import SECRET_DECRYPTION_MESSAGE, SecretDecryptionError
from app.logging.context import get_request_state
from app.middleware.request_context import internal_error_response

logger = logging.getLogger(__name__)


def _route_for_pool_timeout(scope: dict) -> str | None:
    """The matched route name, or ``None`` when routing never completed."""
    try:
        return get_route_name(HTTPConnection(scope), False)
    except Exception:
        return None


class ExceptionHandlerMiddleware:
    """Catches unhandled exceptions and returns a consistent 500 JSON response.

    Registered *inside* RequestContextMiddleware, not outermost: the outer
    layer is the one that sees every status (413/429/500) for the access
    record and 500 fallback. An HTTPException that reaches this layer is
    rendered as its own response instead of being re-raised: a re-raise would
    hand it to the outer RequestContextMiddleware's generic 500 fallback and
    turn a 4xx into a 500. In practice route/dependency HTTPExceptions are
    handled by Starlette's innermost ExceptionMiddleware before they arrive
    here. The fixed 500 envelope carrying ``request_id`` is shared with the
    outer layer through ``internal_error_response`` (D-12).
    """

    def __init__(self, app: Callable) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        try:
            await self.app(scope, receive, send)
        except HTTPException as exc:
            # Preserve the HTTPException's status/detail (per D-03) by sending
            # its own response, instead of re-raising it through the outer 500
            # fallback.
            if exc.status_code in (204, 304):
                response = Response(status_code=exc.status_code, headers=exc.headers)
            else:
                response = JSONResponse(
                    {"detail": exc.detail},
                    status_code=exc.status_code,
                    headers=exc.headers,
                )
            await response(scope, receive, send)
        except Exception as exc:
            # A stored secret the configured key cannot decrypt is a bounded
            # configuration answer: fixed detail names the cause and the
            # diagnosis command, and one log line names the table and column.
            # Neither the response nor the log carries a value or exception text.
            if isinstance(exc, SecretDecryptionError):
                logger.error(
                    "secret decryption failed: table=%s column=%s — run "
                    "python -m app.maintenance rotate-fernet-key --check",
                    exc.table or "unknown",
                    exc.column or "unknown",
                )
                await JSONResponse(
                    {"detail": SECRET_DECRYPTION_MESSAGE}, status_code=500
                )(scope, receive, send)
                return

            # 331.2-13 (PERF-FIX-08): work that targets a container whose delete
            # task is active is refused with 409 at task admission. One mapping
            # for every admission surface (imports, exports, reindex, tasks).
            from app.services.container_delete_service import (
                ContainerDeleteConflict,
            )

            if isinstance(exc, ContainerDeleteConflict):
                await JSONResponse(
                    {"detail": str(exc)}, status_code=409
                )(scope, receive, send)
                return

            # 331.2-13 (PERF-FIX-08): a request session's bounded lock wait
            # (app.db.REQUEST_LOCK_TIMEOUT_MS) answers 409 with one fixed
            # message — the record is locked or being deleted. This is the ONE
            # place that mapping lives, so every write route shares it.
            from app.db import LOCK_TIMEOUT_MESSAGE, is_lock_timeout_error

            if is_lock_timeout_error(exc):
                await JSONResponse(
                    {"detail": LOCK_TIMEOUT_MESSAGE}, status_code=409
                )(scope, receive, send)
                return

            # 331.4 (PERF-POOL-01, D-01..D-04): a request that cannot obtain a
            # database connection within DB_POOL_TIMEOUT is a bounded overload
            # answer, never a 500. One seam for every get_db route, read and
            # write alike, so no per-verb exception exists. The retry hint is the
            # literal integer seconds of D-03, not a computed backoff.
            from app.db import (
                POOL_EXHAUSTED_MESSAGE,
                is_pool_timeout_error,
                note_pool_timeout,
            )

            if is_pool_timeout_error(exc):
                note_pool_timeout(_route_for_pool_timeout(scope))
                await JSONResponse(
                    {"detail": POOL_EXHAUSTED_MESSAGE},
                    status_code=503,
                    headers={"Retry-After": "5"},
                )(scope, receive, send)
                return

            # The traceback is rendered without frame locals and redacted by the
            # logging pipeline (LOG-07, D-19).
            logger.error("unhandled exception", exc_info=exc)

            state = get_request_state()
            request_id = (
                state.request_id if state is not None else uuid.uuid4().hex
            )
            await internal_error_response(request_id)(scope, receive, send)
