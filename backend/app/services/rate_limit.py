import asyncio
import hashlib
import logging
import os

from fastapi import HTTPException, Request
from limits import RateLimitItem, parse
from limits.aio.storage import MemoryStorage, RedisStorage
from limits.aio.strategies import FixedWindowRateLimiter
from limits.errors import StorageError
from redis.exceptions import RedisError
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from slowapi.wrappers import Limit

logger = logging.getLogger(__name__)


def get_rate_limit_key(request) -> str:
    """Per-user for authenticated requests, per-IP for anonymous.

    Public-realm (imsh_) requests key on SHA-256 of the full presented token
    (D-12): per-token buckets, so two ApiClients behind one egress IP are
    limited independently (AUTH-06). Plaintext tokens never enter nginx shared
    memory — nginx keys on $binary_remote_addr only (D-09); the exact control
    happens here on a hash.

    IP resolution relies entirely on ProxyHeadersMiddleware (registered in main.py)
    having already corrected request.client.host from a *trusted* proxy's
    X-Forwarded-For header. This function must not re-parse X-Forwarded-For itself.
    """
    auth_header = request.headers.get("Authorization", "")
    parts = auth_header.split(None, 1)
    # D-10: the scheme word is matched case-insensitively — a lowercase
    # "bearer imsh_..." / "bearer <jwt>" header previously fell through both
    # startswith("Bearer ") branches into ip: keying (per-token isolation
    # bypass: N per-token buckets collapsed into one shared per-IP bucket).
    if len(parts) == 2 and parts[0].lower() == "bearer":
        token = parts[1]
        # D-12: imsh_ branch must come BEFORE the generic "Bearer " branch —
        # "Bearer imsh_..." also matches the generic bearer branch. The hash is
        # computed over the FULL presented token string (scheme stripped only),
        # so the Plan 03 auth lookup agrees on the same hash. The imsh_ prefix
        # check itself stays exact-lowercase (D-11): an IMSH_ token falls
        # through to the JWT attempt below, then to ip: keying.
        if token.startswith("imsh_"):
            return f"public:{hashlib.sha256(token.encode()).hexdigest()}"
        try:
            import jwt
            from app.services.auth_service import get_secret_key, ALGORITHM

            payload = jwt.decode(token, get_secret_key(), algorithms=[ALGORITHM])
            return f"user:{payload.get('sub', 'unknown')}"
        except Exception:
            pass
    return f"ip:{get_remote_address(request)}"


_RATE_LIMIT_ENABLED = os.getenv("RATE_LIMIT_ENABLED", "true").lower() == "true"
# Phase 312.1 (D-15/D-16): operator-visible name renamed; the `redis://` scheme (protocol
# name) and the limiter's storage-URI contract are unchanged.
_VALKEY_URL = os.getenv("VALKEY_URL", "redis://valkey:6379/0")

# D-10: per-token default for the public realm; consumed by the global
# middleware default (D-17) and exported for tests.
PUBLIC_API_RATE_LIMIT = os.getenv("PUBLIC_API_RATE_LIMIT", "200/minute")

# D-17: the global middleware default is pinned to the public limit —
# both surfaces must enforce the same bucket (default 200/minute).
# RATE_LIMIT_GLOBAL may still be overridden by env (operators can raise it
# explicitly); the pin is only the DEFAULT, so an unset env can never
# silently diverge from the public limit.
limiter = Limiter(
    key_func=get_rate_limit_key,
    default_limits=[os.getenv("RATE_LIMIT_GLOBAL", PUBLIC_API_RATE_LIMIT)],
    headers_enabled=True,
    storage_uri=os.getenv("RATE_LIMIT_STORAGE_URI", _VALKEY_URL),
    strategy="fixed-window",
    enabled=_RATE_LIMIT_ENABLED,
    in_memory_fallback=[os.getenv("RATE_LIMIT_FALLBACK", "50/minute")],
    in_memory_fallback_enabled=True,
)

# Phase 96 — Login-only limiter: ALWAYS active regardless of RATE_LIMIT_ENABLED.
# Closes the security gap where rate limiting was bypassed on backend-direct port :8000
# (RATELIMIT-01). Uses get_remote_address (pre-auth) rather than get_rate_limit_key
# (which tries JWT decode first — irrelevant for login where there is no bearer token).
# No default_limits — only used via @login_limiter.limit() on specific routes.
login_limiter = Limiter(
    key_func=get_remote_address,
    headers_enabled=True,
    storage_uri=os.getenv("RATE_LIMIT_STORAGE_URI", _VALKEY_URL),
    enabled=True,  # Always on — RATE_LIMIT_ENABLED has no effect here
)


# SEC-HARD-02 (D-01) — per-IP request bucket for the public realm. Import-time
# default exactly like PUBLIC_API_RATE_LIMIT; the ENFORCED value is re-read at
# call time below, so an operator change or a test monkeypatch takes effect
# without a code change. Deliberately ~5x the per-token default (200/minute): two
# ApiClients behind one egress address keep separate per-token buckets while a
# flood from that address stays bounded.
#
# The fallback is a literal beside the env read (not the env-read constant) so a
# malformed PUBLIC_API_IP_RATE_LIMIT cannot poison the fallback as well; the
# parse helper below re-parses exactly this value.
_PUBLIC_API_IP_RATE_LIMIT_FALLBACK = "5000/minute"
PUBLIC_API_IP_RATE_LIMIT = os.getenv(
    "PUBLIC_API_IP_RATE_LIMIT", _PUBLIC_API_IP_RATE_LIMIT_FALLBACK
)

# SEC-HARD-02 (D-02) — per-IP failed-authentication counter for the public
# realm. Evaluated before the first token lookup, so invented imsh_ tokens cost
# one counter read instead of a Valkey GET plus a SELECT. Fixed 60-second window
# anchored at the first failure (see record_public_api_auth_failure).
PUBLIC_API_AUTH_FAILURE_LIMIT = os.getenv("PUBLIC_API_AUTH_FAILURE_LIMIT", "30/minute")
PUBLIC_API_AUTH_FAILURE_PREFIX = "public_fail:"
PUBLIC_API_AUTH_FAILURE_WINDOW_SECONDS = 60

# SEC-HARD-02 (D-01) — the second always-on limiter, mirroring login_limiter:
# D-01 requires the per-IP bound also where RATE_LIMIT_ENABLED=false (the
# disposable test project runs with the global limiter off). No default_limits —
# it is enforced from a dependency, never from middleware, so its rule is an
# explicit hit() item below.
public_ip_limiter = Limiter(
    key_func=get_remote_address,
    headers_enabled=True,
    storage_uri=os.getenv("RATE_LIMIT_STORAGE_URI", _VALKEY_URL),
    enabled=True,  # Always on — RATE_LIMIT_ENABLED has no effect here
)


# SEC-HARD-02 follow-up (341.2 / OPS-03 / D-10): the public gates hit an ASYNC ``limits`` storage.
# ``Limiter.limiter.hit`` is synchronous and blocked the event loop for one Valkey round trip per
# public request; the async storage yields it instead. Lazy per-process singleton: the storage
# builds without a network call and is closed from ``app.main``'s lifespan shutdown.
#
# ``_async_limiter_loop`` records the event loop that built the storage (the ``_arq_pool_loop``
# pattern of ``app/db/redis.py``): ``pytest.ini`` uses a function-scoped event loop, so a limiter
# built in an earlier test would raise "attached to a different loop" in the next — and
# ``hit_with_fail_open`` catches ``RuntimeError`` and allows, which would silently turn a real hit
# into a fail-open. Production never changes loops, so the rebuild is a no-op there.
_async_storage = None
_async_limiter = None
_async_limiter_loop: asyncio.AbstractEventLoop | None = None


class _AsyncStorageUnsupported(RuntimeError):
    """``RATE_LIMIT_STORAGE_URI`` names a scheme the async gate cannot build.

    Deliberately a ``RuntimeError``: a caller that only knows the fail-open contract still allows,
    while ``hit_with_fail_open`` catches this class first so the one warning fired at build time is
    not repeated per request.
    """


# One warning per process (not per request) for an unsupported storage scheme: the throttle must
# never be disabled silently, and a busy public realm must not flood its own log while the
# misconfiguration lasts.
_ASYNC_UNSUPPORTED_SCHEME_WARNED = False


def _get_async_limiter() -> FixedWindowRateLimiter:
    """Build the async fixed-window limiter lazily, owned by the calling event loop.

    Scheme branch: there is no async ``storage_from_string`` in ``limits`` 5.8.0, and the async
    ``RedisStorage`` registers only ``async+redis…`` schemes while the global registry maps plain
    ``redis://`` to the sync class. ``coredis`` is not installed, so ``implementation="redispy"``
    is required. Any other scheme logs once and raises ``_AsyncStorageUnsupported``, which the
    caller answers as "allowed".
    """
    global _async_storage, _async_limiter, _async_limiter_loop
    global _ASYNC_UNSUPPORTED_SCHEME_WARNED
    loop = asyncio.get_running_loop()
    if _async_limiter is not None and _async_limiter_loop is not loop:
        # The storage's redis.asyncio connections are bound to their creating loop; a stale one
        # cannot answer a command. Its loop is gone, so there is nothing to close — drop and
        # rebuild for this loop (``_arq_pool_loop`` does the same).
        _async_storage = None
        _async_limiter = None
    if _async_limiter is None:
        uri = os.getenv("RATE_LIMIT_STORAGE_URI", _VALKEY_URL)
        if uri.startswith(("redis://", "rediss://")):
            _async_storage = RedisStorage(
                uri, implementation="redispy", wrap_exceptions=True
            )
        elif uri.startswith("memory://"):
            _async_storage = MemoryStorage()
        else:
            scheme = uri.split(":", 1)[0]
            if not _ASYNC_UNSUPPORTED_SCHEME_WARNED:
                _ASYNC_UNSUPPORTED_SCHEME_WARNED = True
                logger.warning(
                    "RATE_LIMIT_STORAGE_URI scheme %r is not supported by the async "
                    "rate-limit gate; every public hit fails open until it names "
                    "redis://, rediss:// or memory://",
                    scheme,
                )
            raise _AsyncStorageUnsupported(
                f"async rate-limit storage does not support the {scheme!r} scheme"
            )
        _async_limiter = FixedWindowRateLimiter(_async_storage)
        _async_limiter_loop = loop
    return _async_limiter


async def _async_hit(item: RateLimitItem, key: str) -> bool:
    """One async fixed-window hit — the single seam the unit tests patch."""
    return await _get_async_limiter().hit(item, key, cost=1)


async def close_async_rate_limit_storage() -> None:
    """Close the async storage's connection pool and drop both globals.

    Called from the lifespan shutdown before ``close_redis()``: the storage owns a separate pool,
    and leaving it open leaks connections per test process and prints "Task was destroyed" noise.
    ``MemoryStorage`` has no ``bridge`` (nothing to close); a storage from a dead loop raises on
    ``aclose`` and is swallowed, mirroring ``close_redis``.
    """
    global _async_storage, _async_limiter, _async_limiter_loop
    storage, _async_storage = _async_storage, None
    _async_limiter = None
    _async_limiter_loop = None
    if storage is None:
        return
    client = getattr(getattr(storage, "bridge", None), "storage", None)
    if client is None:
        return
    try:
        await client.aclose()
    except RuntimeError:
        pass


# A malformed limit is re-read on every public request (both gates parse at
# call time, D-01/D-02). Without a latch one operator typo would write one
# warning per request, and a busy public realm would flood its own json-file and
# Loki logs. Keyed by (variable, configured value), so the notice belongs to the
# operator once per distinct value and a later value that is malformed in its
# own way warns again.
_WARNED_MALFORMED_LIMITS: set[tuple[str, str]] = set()


def _warn_malformed_limit_once(
    variable: str, configured: str, message: str, *args
) -> None:
    """Log a malformed-limit warning once per distinct (variable, value)."""
    key = (variable, configured)
    if key in _WARNED_MALFORMED_LIMITS:
        return
    _WARNED_MALFORMED_LIMITS.add(key)
    logger.warning(message, *args)


def _parse_auth_failure_amount() -> int:
    """The configured failed-authentication allowance, read at call time.

    ``PUBLIC_API_AUTH_FAILURE_LIMIT`` is written in slowapi syntax
    (``30/minute``) but enforced as a plain counter over a fixed 60-second
    window, so only a ``minute`` granularity is honoured: anything else would
    silently mean something the counter does not do. An empty value is the
    documented "not configured" state (Compose passes the variable through empty
    unless an operator set it) and falls back silently; an unparsable or
    non-minute value logs one warning naming the variable (once per distinct
    value) and falls back to 30.
    """
    configured = os.getenv(
        "PUBLIC_API_AUTH_FAILURE_LIMIT", PUBLIC_API_AUTH_FAILURE_LIMIT
    ).strip()
    if not configured:
        return parse("30/minute").amount
    try:
        item = parse(configured)
    except ValueError:
        _warn_malformed_limit_once(
            "PUBLIC_API_AUTH_FAILURE_LIMIT",
            configured,
            "PUBLIC_API_AUTH_FAILURE_LIMIT=%r is not a slowapi limit; using 30/minute",
            configured,
        )
        return parse("30/minute").amount
    if item.GRANULARITY is None or item.GRANULARITY.name != "minute":
        _warn_malformed_limit_once(
            "PUBLIC_API_AUTH_FAILURE_LIMIT",
            configured,
            "PUBLIC_API_AUTH_FAILURE_LIMIT=%r is not a per-minute limit; using 30/minute",
            configured,
        )
        return parse("30/minute").amount
    return item.amount


def _public_ip_limit_item() -> RateLimitItem:
    """The enforced per-IP item, read at call time.

    Parsed per request like the failed-auth allowance above, so an operator
    change or a test monkeypatch takes effect without a restart. A value that is
    not slowapi syntax (a bare number, a missing unit) or an empty pass-through
    must never 500 every public request: empty is the documented "not
    configured" state and falls back silently, anything else logs one warning
    naming the variable (once per distinct value) and falls back to
    ``5000/minute``, so an operator typo is handled exactly like the sibling gate
    handles its own variable.
    """
    configured = os.getenv(
        "PUBLIC_API_IP_RATE_LIMIT", PUBLIC_API_IP_RATE_LIMIT
    ).strip()
    if not configured:
        return parse(_PUBLIC_API_IP_RATE_LIMIT_FALLBACK)
    try:
        return parse(configured)
    except ValueError:
        _warn_malformed_limit_once(
            "PUBLIC_API_IP_RATE_LIMIT",
            configured,
            "PUBLIC_API_IP_RATE_LIMIT=%r is not a slowapi limit; using %s",
            configured,
            _PUBLIC_API_IP_RATE_LIMIT_FALLBACK,
        )
        return parse(_PUBLIC_API_IP_RATE_LIMIT_FALLBACK)


async def hit_with_fail_open(item: RateLimitItem, key: str, *, gate: str) -> bool:
    """One raw async ``limits`` hit that fails OPEN on a storage error.

    ``_async_hit`` goes through the async ``limits`` storage (see ``_get_async_limiter``), so the
    request coroutine yields to the event loop during the Valkey round trip instead of blocking it.
    The public per-IP bucket and the public GraphQL per-token bucket share this helper
    (SEC-HARD-02/CR-01/IN-03), so their outage behaviour cannot drift apart.

    Every gate that calls the raw strategy must guard the call itself — a Valkey restart must never
    turn the throttle into a 500 on every request. ``StorageError`` (with ``wrap_exceptions=True``),
    ``RedisError`` (the unwrapped async client) and the previous ``RuntimeError`` all log at debug
    and answer "allowed". An unsupported ``RATE_LIMIT_STORAGE_URI`` scheme is caught first: its one
    warning already fired in ``_get_async_limiter``, so it must not log per request.

    ``gate`` only labels the debug line (a constant, never a request value). The in-process
    fallback bucket is deliberately not substituted: it is per process, so during an outage the
    limit would be multiplied by the worker count instead of bounding anything.
    """
    try:
        return await _async_hit(item, key)
    except _AsyncStorageUnsupported:
        return True
    except (StorageError, RedisError, RuntimeError) as exc:
        logger.debug("%s failing open (storage unavailable): %s", gate, exc)
        return True


async def enforce_public_api_ip_limit(request: Request) -> None:
    """SEC-HARD-02 (D-01) — per-IP bucket every public-realm request pays.

    Runs before the token is even inspected, so a valid token cannot opt out of
    the bound; the per-token bucket (AUTH-06) still applies beside it. Always
    on — D-01 requires the limit also where RATE_LIMIT_ENABLED=false.

    The address is ``get_remote_address(request)``, i.e. ``request.client.host``
    after ``ProxyHeadersMiddleware`` corrected it from a *trusted* proxy's
    ``X-Forwarded-For``; this module never parses the header itself. A direct
    ``backend:8000`` call therefore keys on the real peer and stays bounded.

    ``request.state.view_rate_limit`` and ``request.state.rate_limit_enforcer``
    are stashed BEFORE the raise: main.py's 429 handler reads them to inject the
    standard ``X-RateLimit-*`` headers through the limiter that actually
    blocked — ``public_ip_limiter`` stays enabled while the global limiter may
    be off.

    A storage error fails OPEN and logs at debug — the throttle must never
    become an outage, the same asymmetry as the failed-auth gate below. The hit
    goes through :func:`hit_with_fail_open`, which owns the guard on the raw
    ``limits`` strategy (the same helper the public GraphQL gate uses).
    """
    item = _public_ip_limit_item()
    key = get_remote_address(request)
    request.state.view_rate_limit = (item, [key])
    request.state.rate_limit_enforcer = public_ip_limiter
    allowed = await hit_with_fail_open(item, key, gate="public per-IP gate")
    if not allowed:
        raise RateLimitExceeded(
            Limit(
                item,
                get_remote_address,
                None,
                False,
                None,
                None,
                None,
                1,
                False,
            )
        )


async def enforce_public_api_auth_failure_limit(request: Request) -> None:
    """SEC-HARD-02 (D-02) — refuse once this address filled its failure window.

    Evaluated before the ``cache:public:token:`` GET and before any database
    query, so an invented-token flood costs one counter read per request instead
    of a Valkey GET plus a ``SELECT``. Always on — ``RATE_LIMIT_ENABLED`` has no
    effect here.

    The counter is a fixed 60-second window anchored at the first failure
    (``record_public_api_auth_failure`` increments and sets ``EXPIRE NX`` in
    one transaction), so the lockout is bounded and heals itself. A key found
    with ``TTL == -1`` (a counter poisoned before the atomic path or by an
    older release) is healed here by setting the window before the check, so
    no address can be locked out forever.

    The 429 uses the plain ``{"detail": ...}`` envelope, deliberately NOT the
    window-derived ``{"error": "Rate limit exceeded: ..."}`` plus
    ``X-RateLimit-*`` headers: this is a lockout, not a window-derived rate, so
    fabricating those numbers would be wrong.

    Check-then-increment is not atomic: a concurrent burst can overshoot the
    configured count by at most the number of in-flight requests. The per-IP
    bucket above, whose storage increment IS atomic, still bounds the burst.
    A Redis error fails OPEN and logs at warning without the key or address
    value — the throttle must never become an outage (the same asymmetry as
    the login throttle).
    """
    key = f"{PUBLIC_API_AUTH_FAILURE_PREFIX}{get_remote_address(request)}"
    amount = _parse_auth_failure_amount()
    # Function-local import binds at call time, so a test that monkeypatches
    # app.db.redis.get_redis is honoured (a module-level import would bind the
    # original object at import time and reach the real Valkey).
    from app.db.redis import get_redis
    from redis.exceptions import RedisError

    try:
        redis = await get_redis()
        value = await redis.get(key)
        if value is not None:
            ttl = await redis.ttl(key)
            if ttl == -1:
                await redis.expire(key, PUBLIC_API_AUTH_FAILURE_WINDOW_SECONDS)
    except (RuntimeError, RedisError) as exc:
        logger.warning(
            "public failed-auth gate failing open (Valkey unavailable): %s",
            type(exc).__name__,
        )
        return
    if int(value or 0) >= amount:
        raise HTTPException(
            status_code=429,
            detail="Too many failed authentications",
            headers={"Retry-After": str(PUBLIC_API_AUTH_FAILURE_WINDOW_SECONDS)},
        )


async def record_public_api_auth_failure(request: Request) -> int | None:
    """SEC-HARD-02 (D-02) — count one failed imsh_ authentication for this address.

    Called only after the token lookup raised 401 for a presented ``imsh_``
    bearer; a successful resolution never reaches this function (a counter that
    also counted successes would lock out an ordinary integration). ``INCR``
    and ``EXPIRE ... NX`` run in one pipeline transaction: the first failure
    sets the fixed 60-second window, later increments never extend it, and a
    lost reply can neither leave a key without expiry nor drop the expiry on
    an existing key (``EXPIRE NX`` also heals a key left at ``TTL == -1``).

    Same function-local import and fail-open rule as the gate: a Redis error
    logs at warning without key or address values and must never turn
    authentication into an outage. Returns the counter value on success.
    """
    key = f"{PUBLIC_API_AUTH_FAILURE_PREFIX}{get_remote_address(request)}"
    # Function-local import binds at call time — see the gate above.
    from app.db.redis import get_redis
    from redis.exceptions import RedisError

    try:
        redis = await get_redis()
        pipe = redis.pipeline(transaction=True)
        pipe.incr(key)
        pipe.expire(key, PUBLIC_API_AUTH_FAILURE_WINDOW_SECONDS, nx=True)
        results = await pipe.execute()
        return int(results[0])
    except (RuntimeError, RedisError) as exc:
        logger.warning(
            "public failed-auth counter skipping (Valkey unavailable): %s",
            type(exc).__name__,
        )
        return None
