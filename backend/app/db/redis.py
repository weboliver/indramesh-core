import asyncio
import json
from redis.asyncio import BlockingConnectionPool, Redis
from arq.connections import RedisSettings as ArqRedisSettings, ArqRedis
from arq import create_pool as arq_create_pool
import os


redis_client: Redis | None = None
_arq_pool: ArqRedis | None = None
# The pool's connections are bound to the event loop that created them. The worker
# process has exactly one loop for its lifetime, but a host-side pytest session gets
# a new loop per test (pytest-asyncio), so a cached pool from an earlier test cannot
# be reused — using it raises "attached to a different loop", which every caller
# would see as "queue unreadable". Remember the owner loop and detach a stale pool.
_arq_pool_loop: asyncio.AbstractEventLoop | None = None
# Phase 312.1 (D-15/D-16): the operator-visible name is VALKEY_URL and the default host is the
# renamed service. The `redis://` scheme and this module's name are protocol-level and stay.
VALKEY_URL = os.getenv("VALKEY_URL", "redis://valkey:6379/0")

#: Cache pool size when VALKEY_MAX_CONNECTIONS is absent (1M `mixed` exhausted 10).
DEFAULT_VALKEY_MAX_CONNECTIONS = 50
#: Lower bound of the accepted pool size.
MIN_VALKEY_MAX_CONNECTIONS = 1
#: Upper bound of the accepted pool size — a burst waits for a connection above it.
MAX_VALKEY_MAX_CONNECTIONS = 500
#: How long a request-path cache call waits for a free connection (seconds).
DEFAULT_VALKEY_POOL_TIMEOUT_SECONDS = 5.0
MIN_VALKEY_POOL_TIMEOUT_SECONDS = 0.1
MAX_VALKEY_POOL_TIMEOUT_SECONDS = 60.0


def _parse_valkey_max_connections(raw: object) -> int:
    """Parse ``VALKEY_MAX_CONNECTIONS`` into an accepted pool size.

    A non-numeric or fractional value falls back to the default, and a value
    outside 1–500 clamps to the nearer bound: an operator typo must never leave
    the cache with no usable pool. The reader is pure so the bounds are testable
    without a live Valkey.
    """
    if raw is None:
        return DEFAULT_VALKEY_MAX_CONNECTIONS
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return DEFAULT_VALKEY_MAX_CONNECTIONS
    return max(MIN_VALKEY_MAX_CONNECTIONS, min(MAX_VALKEY_MAX_CONNECTIONS, value))


def _resolve_valkey_max_connections() -> int:
    """The configured pool size, read at client construction."""
    return _parse_valkey_max_connections(os.environ.get("VALKEY_MAX_CONNECTIONS"))


def _parse_valkey_pool_timeout(raw: object) -> float:
    """Parse ``VALKEY_POOL_TIMEOUT_SECONDS``; invalid values fall back, range clamps."""
    if raw is None:
        return DEFAULT_VALKEY_POOL_TIMEOUT_SECONDS
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return DEFAULT_VALKEY_POOL_TIMEOUT_SECONDS
    return max(
        MIN_VALKEY_POOL_TIMEOUT_SECONDS,
        min(MAX_VALKEY_POOL_TIMEOUT_SECONDS, value),
    )


def _resolve_valkey_pool_timeout() -> float:
    """The configured wait-for-a-connection timeout, read at client construction."""
    return _parse_valkey_pool_timeout(os.environ.get("VALKEY_POOL_TIMEOUT_SECONDS"))


async def init_redis() -> Redis:
    """Build the shared async client on a blocking pool.

    ``max_connections`` is configuration (``VALKEY_MAX_CONNECTIONS``), not a
    constant: the hard-coded 10 answered `Too many connections` to 11 of 7 700
    and 15 of ~7 500 requests in the 1M `mixed` load. ``BlockingConnectionPool``
    is the other half — over the ceiling a burst waits up to
    ``VALKEY_POOL_TIMEOUT_SECONDS`` for a free connection instead of failing
    immediately, which is what a request-path cache call needs.
    """
    global redis_client
    pool = BlockingConnectionPool.from_url(
        VALKEY_URL,
        max_connections=_resolve_valkey_max_connections(),
        timeout=_resolve_valkey_pool_timeout(),
        decode_responses=True,
    )
    redis_client = Redis(connection_pool=pool)
    return redis_client


async def close_redis():
    global redis_client
    # Detach the module-global first: pytest-asyncio gives every test its own
    # event loop, so a client created in an earlier test's loop can outlive it.
    # aclose() on such a client raises RuntimeError("Event loop is closed") —
    # clearing the reference unconditionally keeps that stale, loop-bound
    # client from leaking into subsequent tests (full-suite cascade).
    client, redis_client = redis_client, None
    if client is None:
        return
    try:
        await client.aclose()
    except RuntimeError:
        pass


async def get_redis() -> Redis:
    if redis_client is None:
        raise RuntimeError("Redis not initialized")
    return redis_client


async def get_arq_pool() -> ArqRedis:
    global _arq_pool, _arq_pool_loop
    loop = asyncio.get_running_loop()
    if _arq_pool is not None and _arq_pool_loop is not loop:
        # A pool from a loop that is no longer running cannot answer a command
        # ("attached to a different loop"); drop it and build one for this loop.
        # Production never changes loops, so this is a no-op there.
        _arq_pool = None
    if _arq_pool is None:
        rest = VALKEY_URL[8:] if VALKEY_URL.startswith("redis://") else VALKEY_URL
        user_info = None
        host_part = rest
        if "@" in rest:
            user_info, host_part = rest.split("@", 1)
        host = "localhost"
        port = 6379
        db = 0
        password = None
        username = None
        if ":" in host_part and host_part.count(":") == 1:
            host_port, *db_part = host_part.split("/", 1)
            host, port_str = host_port.split(":", 1)
            port = int(port_str)
            if db_part:
                try:
                    db = int(db_part[0])
                except ValueError:
                    pass
        elif "/" in host_part:
            host, db_str = host_part.split("/", 1)
            if db_str:
                try:
                    db = int(db_str)
                except ValueError:
                    pass
        else:
            host = host_part if host_part else "localhost"
        if user_info:
            if ":" in user_info:
                username, password = user_info.split(":", 1)
            else:
                username = user_info
        settings = ArqRedisSettings(
            host=host, port=port, database=db,
            username=username, password=password if password else None,
        )
        _arq_pool = await arq_create_pool(settings, job_serializer=json.dumps, job_deserializer=json.loads)
        _arq_pool_loop = loop
    return _arq_pool


async def close_arq_pool():
    global _arq_pool, _arq_pool_loop
    if _arq_pool:
        await _arq_pool.aclose()
        _arq_pool = None
    _arq_pool_loop = None
