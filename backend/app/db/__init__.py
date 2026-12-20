from typing import AsyncGenerator
import logging
import time

import sqlalchemy.exc
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase
import os

from app.env_reader import read_positive_int_env

# Phase 98 — DATABASE_URL construction from component env vars (CONFIG-01)
# Separates secrets (credentials) from deployment artifacts (docker-compose.yml).
# Component vars allow dynamic reconfiguration without rebuilding containers.
# Shared with backend/alembic/env.py so there is exactly one place that knows how
# to build this URL — Alembic's own os.getenv("DATABASE_URL") read must not regress
# to alembic.ini's placeholder once the literal DATABASE_URL env var is removed.
#
# Phase 322 (DEPL-02, D-04/D-08) — two identities:
#   * get_database_url()            — the RUNTIME identity (DB_APP_*, DML only).
#   * get_maintenance_database_url() — the DB_USER identity for DDL/DCL paths
#     (Alembic, bootstrap_role, the plugin migration parent, app.db.roles).
# An explicit DATABASE_URL still wins for both, exactly as before; it is the
# documented escape hatch for an externally managed database.
def _component_database_url(db_user: str, db_password: str) -> str:
    """Assemble the async URL from the shared DB_* component variables."""
    db_host = os.getenv("DB_HOST", "postgres")
    db_port = os.getenv("DB_PORT", "5432")
    db_name = os.getenv("DB_NAME", "app")
    return f"postgresql+asyncpg://{db_user}:{db_password}@{db_host}:{db_port}/{db_name}"


def get_database_url() -> str:
    """The RUNTIME URL: DB_APP_* when configured, otherwise the DB_USER fallback.

    ``DB_APP_USER`` empty is the documented fallback for externally managed
    databases that already connect with a restricted user (D-04), not an error.
    """
    explicit_url = os.getenv("DATABASE_URL")
    if explicit_url:
        return explicit_url
    app_user = os.getenv("DB_APP_USER", "")
    if app_user:
        return _component_database_url(app_user, os.getenv("DB_APP_PASSWORD", ""))
    # No credential default: an unset DB_PASSWORD must leave the URL empty-password (the
    # server rejects it) instead of silently becoming a working credential. Compose and the
    # Helm chart both inject it from their secret source, and the DB_PASSWORD guard in
    # docker-compose.yml aborts interpolation long before this line runs.
    return _component_database_url(
        os.getenv("DB_USER", "postgres"), os.getenv("DB_PASSWORD", "")
    )


def get_maintenance_database_url() -> str:
    """The DB_USER URL used ONLY by DDL/DCL paths (D-08).

    Alembic, ``bootstrap_role``, the privileged plugin-migration parent and
    ``app.db.roles`` need ownership/CREATEROLE rights. Nothing in the request or
    worker path may use this builder — the runtime identity stays DML-only.
    """
    explicit_url = os.getenv("DATABASE_URL")
    if explicit_url:
        return explicit_url
    return _component_database_url(
        os.getenv("DB_USER", "postgres"), os.getenv("DB_PASSWORD", "")
    )


# D-08 / Pitfall 10: an explicit DATABASE_URL outranks DB_APP_* and therefore
# disables the runtime/maintenance split. The weakened state must be visible at
# startup, and the process is never aborted. Fixed sentence: no URL, user or
# password is ever interpolated into it (T-322-04).
DATABASE_URL_SPLIT_DISABLED_WARNING = (
    "DATABASE_URL is set, so the runtime/maintenance database identity split is "
    "disabled: the application connects with the identity carried by that URL. "
    "Remove DATABASE_URL to run the application as DB_APP_USER."
)


def runtime_identity_source() -> str:
    """Which variable currently selects the runtime identity (D-08).

    ``"database_url"`` — an explicit URL wins and disables the split.
    ``"app_user"``     — the least-privilege runtime role (``DB_APP_USER``).
    ``"db_user"``      — the documented fallback to the maintenance identity.
    """
    if os.getenv("DATABASE_URL"):
        return "database_url"
    if os.getenv("DB_APP_USER", ""):
        return "app_user"
    return "db_user"


def log_identity_split_warning(logger) -> None:
    """Emit the split-disabled warning when, and only when, ``DATABASE_URL`` wins.

    Deliberately a helper rather than a log statement inside the URL builders:
    those run at import time, before logging is configured (Open Question 5).
    """
    if runtime_identity_source() == "database_url":
        logger.warning(DATABASE_URL_SPLIT_DISABLED_WARNING)


DATABASE_URL = get_database_url()


def get_pool_config() -> tuple[int, int, int, bool]:
    """
    Return (pool_size, max_overflow, pool_recycle, pool_pre_ping).

    Development defaults: pool_size=10, max_overflow=20, pool_recycle=1800, pool_pre_ping=True
    Override via environment: DB_POOL_SIZE, DB_MAX_OVERFLOW, DB_POOL_RECYCLE, DB_POOL_PRE_PING
    """
    pool_size = int(os.getenv("DB_POOL_SIZE", "10"))
    max_overflow = int(os.getenv("DB_MAX_OVERFLOW", "20"))
    pool_recycle = int(os.getenv("DB_POOL_RECYCLE", "1800"))
    pool_pre_ping = os.getenv("DB_POOL_PRE_PING", "true").lower() == "true"
    return pool_size, max_overflow, pool_recycle, pool_pre_ping


pool_size, max_overflow, pool_recycle, pool_pre_ping = get_pool_config()


def get_pool_timeout() -> int:
    """Seconds a process waits for a pooled connection before it is refused (D-01).

    Override via ``DB_POOL_TIMEOUT``. It applies to every process that imports
    ``app.db``: ``get_db`` holds one connection per request, so an exhausted pool
    must answer promptly instead of parking the request for SQLAlchemy's 30 s
    default. The worker (``app.worker_entry``) and the maintenance/cut-over
    entrypoint (``app.maintenance.__main__``) pin their own value through
    ``WORKER_DB_POOL_TIMEOUT`` and ``MAINTENANCE_DB_POOL_TIMEOUT`` before that
    import, because a job or a cut-over step that waits for a connection must keep
    waiting. Non-integer, empty, zero and negative values fall back to this default
    with one warning that names the variable (``app.env_reader``).
    """
    return read_positive_int_env("DB_POOL_TIMEOUT", 5)


#: The bounded request-side pool wait (331.4, PERF-POOL-01, D-01). Used in the
#: engine's ``pool_timeout`` and quoted in ``note_pool_timeout``'s log line.
POOL_TIMEOUT_SECONDS = get_pool_timeout()

#: 331.2-13 (PERF-FIX-08, T-331.2-13-04): bounded row-lock wait for REQUEST

#: sessions, in milliseconds. A container delete holds row locks for the whole
#: transaction (up to 2 067.188 s at 1M in Plan 11), so a write that meets one of
#: those rows must fail after a few seconds instead of hanging for the delete's
#: duration. 331.2-16 (WR-04): the bound is applied with ``SET LOCAL`` inside the
#: request's transaction — never as a session setting. Worker sessions use
#: ``async_session_maker`` directly and are never bounded by this value — a
#: worker must keep waiting.
REQUEST_LOCK_TIMEOUT_MS = 5000

engine = create_async_engine(
    DATABASE_URL,
    pool_size=pool_size,
    max_overflow=max_overflow,
    pool_recycle=pool_recycle,
    pool_pre_ping=pool_pre_ping,
    pool_timeout=POOL_TIMEOUT_SECONDS,
    echo=False,
    # D-19: bound parameters disappear from StatementError texts.
    hide_parameters=True,
)
async_session_maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """The HTTP request session: bounded row-lock wait, then the session.

    ``lock_timeout`` is a PostgreSQL *connection* setting, so where the bound is
    issued decides what it outlives (331.2-16, WR-04). A plain ``SET`` is only
    undone when its transaction aborts: a request that commits — every write
    route, the container-delete admission included through ``create_task`` —
    returned its connection to the pool with 5 s still set, and the plugin SDK
    adapters, the auth lookups, the audit-log writer and the log writer all take
    their connections from that same pool. A plugin or background write that
    legitimately waited on a lock then died after five seconds with SQLSTATE
    55P03.

    ``SET LOCAL`` is transaction-scoped instead: it is in effect for the
    request's work, and commit or rollback ends it before the connection goes
    back to the pool. ``async_session_maker`` (the worker's maker) never sets it,
    so a worker job keeps waiting on a lock.

    The bound is issued when a transaction of the request session begins, not
    when the session is created (335, pool hold-and-wait). An eager ``SET LOCAL``
    checked a connection out before FastAPI resolved the auth dependencies,
    which open their own sessions: every request then held two connections at
    once, and with more concurrent requests than half the pool all of them held
    one and waited for the second until the pool timeout broke the deadlock.
    Every transaction of the request carries it — the one after a mid-request
    commit and the one after ``release_request_connection`` included — and each
    ``SET LOCAL`` still ends with its own transaction (335 review WR-04).
    """
    async with async_session_maker() as session:
        event.listen(session.sync_session, "after_begin", _bound_request_lock_wait)
        yield session


def _bound_request_lock_wait(_session, _transaction, connection) -> None:
    # No bind parameter: PostgreSQL's SET does not accept one. The value is an
    # int constant defined in this module. SET LOCAL ends with the transaction
    # that has just begun on this connection.
    connection.exec_driver_sql(f"SET LOCAL lock_timeout = '{REQUEST_LOCK_TIMEOUT_MS}ms'")


def is_lock_timeout_error(exc: BaseException) -> bool:
    """True when ``exc`` is PostgreSQL's ``lock_not_available`` (SQLSTATE 55P03).

    SQLAlchemy wraps the driver error in a ``DBAPIError``, so the check reads
    ``orig`` first. Matched by class name and SQLSTATE rather than an isinstance
    against asyncpg so this module keeps no import-time dependency on the driver.
    """
    original = getattr(exc, "orig", exc)
    if type(original).__name__ == "LockNotAvailableError":
        return True
    return getattr(original, "sqlstate", None) == "55P03"


def is_statement_timeout_error(exc: object) -> bool:
    """True when ``exc`` is PostgreSQL's ``query_canceled`` (SQLSTATE 57014).

    A ``statement_timeout`` cancel reaches the application as an OUTER
    SQLAlchemy ``DBAPIError`` whose own ``sqlstate`` is ``None``; the ``57014``
    marker and the asyncpg ``QueryCanceledError`` class live one level down
    (``DBAPIError`` -> asyncpg error -> ``QueryCanceledError``), which is why
    matching the outer object never fires. The check therefore reads ``orig``
    first and then walks the ``__cause__``/``__context__`` chain with a cycle
    guard — the same chain the GraphQL limit layer reads, kept here as a
    sibling of ``is_lock_timeout_error`` so the two request bounds share one
    module. Matched by class name and SQLSTATE, never an isinstance against
    asyncpg, so this module keeps no import-time dependency on the driver.
    """
    original = getattr(exc, "orig", None)
    if getattr(original, "sqlstate", None) == "57014":
        return True
    if type(original).__name__ == "QueryCanceledError":
        return True
    seen: set[int] = set()
    current: object | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if getattr(current, "sqlstate", None) == "57014":
            return True
        if type(current).__name__ == "QueryCanceledError":
            return True
        current = getattr(current, "__cause__", None) or getattr(
            current, "__context__", None
        )
    return False


#: The one wording a bounded lock wait answers with (331.2-13). Names the
#: situation, never the lock holder, a table name or the SQL.
LOCK_TIMEOUT_MESSAGE = (
    "The record is locked or being deleted; retry shortly"
)


def is_pool_timeout_error(exc: BaseException) -> bool:
    """True when ``exc`` is SQLAlchemy's pool checkout timeout (331.4, D-01).

    Matched by class, never by name: in Python 3.11+ ``asyncio.TimeoutError``
    *is* the builtin ``TimeoutError``, so a name-based check would also catch
    unrelated timeouts (an OpenSearch or Valkey read timeout, for example) and
    answer them with a database-overload message. The SQLSTATE-style ``code``
    check keeps working if a wrapper forwards the original error.
    """
    if isinstance(exc, sqlalchemy.exc.TimeoutError):
        return True
    return getattr(exc, "code", None) == "3o7r"


#: The one wording an exhausted pool answers with (331.4, D-02/D-03). Names the
#: situation only: no pool size, no host, no DSN, no principal (T-331.4-02).
POOL_EXHAUSTED_MESSAGE = "The database is busy; retry in a few seconds"

#: Process-local count of pool timeouts (D-04). The access log and the
#: Prometheus status label carry every 503 across restarts; this is an aid.
POOL_TIMEOUT_COUNT = 0

#: At most one pool-timeout WARNING per this many seconds (D-04). The count is
#: never rate-limited — only the log line.
POOL_TIMEOUT_LOG_INTERVAL_SECONDS = 30

_pool_timeout_last_log_at = 0.0

_db_logger = logging.getLogger(__name__)


def _pool_state() -> tuple[int, int, int]:
    """``(checked out, pool size, overflow)`` — never raises on a foreign pool."""
    pool = engine.pool
    try:
        return pool.checkedout(), pool.size(), pool.overflow()
    except Exception:  # pragma: no cover - a non-QueuePool pool cannot report this
        return -1, -1, -1


def note_pool_timeout(route_name: str | None) -> None:
    """Count one pool timeout and, rate-limited, log it once (331.4, D-04).

    The warning message starts with the literal marker ``pool_timeout_503
    route=`` so an operator (and the after-round verdict of this phase) can grep
    it without matching the SQLAlchemy text, which after D-01 only survives
    inside an unhandled 500. The line carries the route, the configured wait and
    three pool integers — never a connection string, credentials or a principal
    (T-331.4-03).
    """
    global POOL_TIMEOUT_COUNT, _pool_timeout_last_log_at
    POOL_TIMEOUT_COUNT += 1
    now = time.monotonic()
    if now - _pool_timeout_last_log_at < POOL_TIMEOUT_LOG_INTERVAL_SECONDS:
        return
    _pool_timeout_last_log_at = now
    checkedout, size, overflow = _pool_state()
    _db_logger.warning(
        "pool_timeout_503 route=%s timeout=%s checkedout=%s size=%s overflow=%s observed=%s",
        route_name or "none",
        POOL_TIMEOUT_SECONDS,
        checkedout,
        size,
        overflow,
        POOL_TIMEOUT_COUNT,
    )


async def release_request_connection(session: AsyncSession) -> None:
    """Return this request's pooled connection before an external call (331.4, D-06).

    ``reset()`` ends the request's transaction, so the ``SET LOCAL
    lock_timeout`` bound that ``get_db`` applied ends with it — and a caller's
    uncommitted work is discarded with the transaction. Use this only on a
    read-only path where no row-lock wait can follow — a write that still has
    a lock wait pending must keep its transaction and its bound. The session
    stays usable: its next statement checks a connection out again.
    """
    await session.reset()