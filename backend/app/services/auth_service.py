import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Annotated, Awaitable, Callable, NamedTuple
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import (
    HTTPAuthorizationCredentials,
    HTTPBearer,
    OAuth2PasswordBearer,
    OAuth2PasswordRequestForm,
)
import jwt
import bcrypt
import hashlib
import json
import os
import time
import uuid
import weakref

from app.db import async_session_maker, get_db
from app.models import (
    User, UserRole, Role, RolePermission, Permission, ApiClient,
    UserGroup, GroupRole,
)
from app.schemas.auth import Token, TokenData, UserResponse
from sqlalchemy import select, or_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.redis import get_redis
from redis.exceptions import RedisError
from app.logging.security import (
    mark_api_client_rejected,
    mark_authenticated,
    mark_login_failed,
    mark_login_succeeded,
    mark_permission_denied,
    mark_token_rejected,
)
from app.services import cache_service, session_service, login_throttle
from app.services.secret_validation import validate_jwt_secret_key
from app.services.record_permission_service import resolve_record_permission

ALGORITHM = "HS256"
# bcrypt work factor: one fixed cost for every hash this module creates,
# including the timing-equal dummy hash below. Moving it means moving both.
BCRYPT_COST = 12
# bcrypt is CPU-bound (a cost-12 call takes hundreds of milliseconds), so a
# burst of logins must not occupy the whole default asyncio executor, which
# also serves every other asyncio.to_thread call in the process. One semaphore
# per running loop caps concurrent bcrypt work without binding the limiter to
# a loop that is later closed (pytest gives each async test its own loop).
BCRYPT_MAX_CONCURRENCY = 4
_bcrypt_semaphores: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
# D-03: the browser keeps the long-lived credential in the HttpOnly refresh
# cookie (session_service); the bearer token is short-lived by design.
ACCESS_TOKEN_EXPIRE_MINUTES = 15
TOKEN_BLOCKLIST_PREFIX = "token_blocklist:"
SESSION_BLOCKLIST_PREFIX = "session_blocklist:"

# SEC-HARD-04 — an access credential must carry the full claim set, or omission
# becomes the bypass: PyJWT validates exp/iat only when present, a missing
# jti/sid skips the entire revocation blocklist, and a missing token_version
# used to read as version 0. Refresh credentials already enforce their set this
# way (session_service._REQUIRED_CLAIMS); this is the access-token counterpart.
REQUIRED_ACCESS_CLAIMS = ("exp", "iat", "sub", "jti", "sid", "token_version")

# SESS-03 / D-05 — an unknown username must cost exactly the same bcrypt work as
# a known one, so the comparison always runs. When no row matched, the submitted
# password is checked against this fixed digest instead. It is a real bcrypt
# hash (cost 12, the same cost `get_password_hash` uses) of a random value that
# is not stored anywhere: only the digest ships, so there is no plaintext to
# leak, in code, tests or comments.
_DUMMY_PASSWORD_HASH = (
    "$2b$12$Q./FuSUjjUOkugxgZh23IuWsB.5wWO..jSPtQLmiISmGxf2aKZhG2"
)
# Acceptance rule (D-05): the median `_authenticate` duration of an unknown
# username may differ from that of a known one by at most this many seconds.
LOGIN_TIMING_TOLERANCE_SECONDS = 0.050

# SESS-05 — the revocation store fails CLOSED: an unreachable Valkey refuses a
# token (503) instead of treating it as "not revoked". Note the deliberate
# asymmetry with the login throttle (321-02), which fails OPEN — refusing every
# login while the store is down would turn a cache outage into a lockout. The
# former boolean helper returned False on error and was exactly the fail-open
# seam removed here.


class BlocklistState(str, Enum):
    """Tri-state revocation result: an unavailable store is never "valid"."""

    REVOKED = "revoked"
    VALID = "valid"
    UNAVAILABLE = "unavailable"


_secret_key: str | None = None


def get_secret_key() -> str:
    """Lazily load and validate JWT_SECRET_KEY on first access.

    Caches the value only after a successful validation, and shares the one rule
    with the startup lifespan (`secret_validation.validate_jwt_secret_key`), so
    the lazy path and the startup path cannot drift. Raises RuntimeError naming
    the variable when it is absent or shorter than the documented minimum.
    """
    global _secret_key
    if _secret_key is None:
        value = os.environ.get("JWT_SECRET_KEY")
        validate_jwt_secret_key(value)
        _secret_key = value
    return _secret_key


def get_clock_skew_tolerance() -> int:
    """Get clock-skew tolerance in seconds. Default: 10. Prevents false rejections in distributed systems."""
    return int(os.environ.get("CLOCK_SKEW_TOLERANCE_SECONDS", "10"))


def get_max_token_age() -> int | None:
    """Get max token age in seconds. None means age check disabled (default, backward compatible)."""
    val = os.environ.get("MAX_TOKEN_AGE_SECONDS")
    return int(val) if val else None

class _LoggingOAuth2PasswordBearer(OAuth2PasswordBearer):
    """Record ``reason=missing`` before FastAPI's own 401 for an absent token.

    FastAPI raises ``make_not_authenticated_error()`` before ``get_current_user``
    ever runs, so the security record for a missing/non-Bearer header is marked
    here (D-08). No status code, detail or header changes.
    """

    def make_not_authenticated_error(self) -> HTTPException:
        mark_token_rejected("missing")
        return super().make_not_authenticated_error()


oauth2_scheme = _LoggingOAuth2PasswordBearer(tokenUrl="/api/v1/auth/login")

# D-13 — public realm bearer scheme. auto_error=False so the dependency
# raises the canonical 401 itself (matches get_current_user's error shape).
public_bearer_scheme = HTTPBearer(auto_error=False)


def _bcrypt_semaphore() -> asyncio.Semaphore:
    """Return the bcrypt concurrency limiter for the running event loop."""
    loop = asyncio.get_running_loop()
    semaphore = _bcrypt_semaphores.get(loop)
    if semaphore is None:
        semaphore = asyncio.Semaphore(BCRYPT_MAX_CONCURRENCY)
        _bcrypt_semaphores[loop] = semaphore
    return semaphore


def verify_password(plain_password: str, hashed_password: str) -> bool:
    # bcrypt 5 raises ValueError above the 72-byte input limit (it used to
    # truncate silently); a too-long candidate is simply a wrong password.
    try:
        return bcrypt.checkpw(plain_password.encode(), hashed_password.encode())
    except ValueError:
        return False


def get_password_hash(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=BCRYPT_COST)).decode()


async def verify_password_async(plain_password: str, hashed_password: str) -> bool:
    """Run one bcrypt comparison on a worker thread, off the event loop.

    A cost-12 check costs hundreds of milliseconds; running it inline in an
    ``async def`` makes every other request wait for it. This delegates to the
    module-level ``verify_password`` (looked up at call time), so it stays the
    one seam a test can patch and a non-request caller can use. Only the two
    strings cross the thread boundary — never a session, an ORM instance or a
    lazily-loaded attribute. The per-loop semaphore caps concurrent bcrypt work
    so logins cannot exhaust the default executor for other ``to_thread`` work.
    """
    async with _bcrypt_semaphore():
        return await asyncio.to_thread(verify_password, plain_password, hashed_password)


async def get_password_hash_async(password: str) -> str:
    """Run one bcrypt hash on a worker thread; same result as the sync original."""
    async with _bcrypt_semaphore():
        return await asyncio.to_thread(get_password_hash, password)


def create_access_token(data: dict, expires_delta: timedelta | None = None) -> str:
    to_encode = data.copy()
    to_encode.update({"jti": str(uuid.uuid4())})
    # D-09 — every minted token carries the user's token version (0 when the
    # caller does not know it). get_current_user compares it with the row.
    to_encode.setdefault("token_version", 0)
    # SEC-HARD-04 — the four scripts/security/it3*.py proofs,
    # backend/scripts/testenv/token.py and the test fixtures mint with "sub"
    # alone. The funnel absorbs them so the decode can require "sid";
    # setdefault keeps the refresh route's real session id.
    to_encode.setdefault("sid", str(uuid.uuid4()))
    # Add iat and nbf claims (Phase 99 — JWT-02)
    now = int(time.time())
    to_encode.update({"iat": now, "nbf": now})
    if expires_delta:
        expire = datetime.now(timezone.utc).replace(tzinfo=None) + expires_delta
    else:
        expire = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, get_secret_key(), algorithm=ALGORITHM)
    return encoded_jwt


async def blocklist_state(*keys: str) -> BlocklistState:
    """Look up revocation keys and report a tri-state result (SESS-05).

    One ``MGET`` round trip for every key: this runs on every authenticated
    request, so two sequential GETs would double Valkey latency for the whole
    API. ``UNAVAILABLE`` is a distinct outcome, never collapsed into ``VALID``.
    """
    if not keys:
        return BlocklistState.VALID
    try:
        r = await get_redis()
        values = await r.mget(*keys)
    except (RuntimeError, RedisError):
        return BlocklistState.UNAVAILABLE
    if any(value is not None for value in values):
        return BlocklistState.REVOKED
    return BlocklistState.VALID


async def get_current_user(token: Annotated[str, Depends(oauth2_scheme)]) -> UserResponse:
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(
            token,
            get_secret_key(),
            algorithms=[ALGORITHM],
            # PyJWT takes the clock-skew tolerance as its own keyword; an
            # options={"leeway": N} entry is silently ignored and would
            # collapse the tolerance to zero.
            leeway=get_clock_skew_tolerance(),
            # SEC-HARD-04 — a claim the server does not require is a bypass it
            # accepts by omission.
            options={"require": list(REQUIRED_ACCESS_CLAIMS)},
        )
        # SEC-HARD-04 — the require list is PyJWT's check, not ours: a claim
        # that is present but null must not slip past it into a falsy key (a
        # null sid skips its blocklist entry). Test `is None`, never
        # truthiness — token_version is legitimately 0.
        if any(payload.get(claim) is None for claim in REQUIRED_ACCESS_CLAIMS):
            mark_token_rejected("invalid")
            raise credentials_exception
        user_id: str = payload.get("sub")
        username: str = payload.get("username")
        if user_id is None:
            mark_token_rejected("invalid")
            raise credentials_exception
        token_data = TokenData(user_id=user_id, username=username)

        # Optional: Age-based token revocation (JWT best practice)
        max_age = get_max_token_age()
        if max_age is not None:
            iat = payload.get("iat")
            if iat is not None:
                now = int(time.time())
                token_age_seconds = now - iat
                if token_age_seconds > max_age:
                    # Token is too old, reject it
                    mark_token_rejected("expired")
                    raise credentials_exception

        # T-321-29 — access and refresh credentials share one HS256 key, so the
        # cookie value must be refused as a bearer token by its own claim.
        if payload.get("typ") == "refresh":
            mark_token_rejected("invalid")
            raise credentials_exception

        # T-321-31 — legacy cut-off: 1.0.0 minted 30-day bearer tokens. The
        # per-token lifetime ceiling (plus clock-skew leeway) refuses every one
        # of them at upgrade, at the cost of one forced re-login.
        exp_claim = payload.get("exp")
        iat_claim = payload.get("iat")
        if exp_claim is not None and iat_claim is not None:
            max_lifetime_seconds = (
                ACCESS_TOKEN_EXPIRE_MINUTES * 60 + get_clock_skew_tolerance()
            )
            if exp_claim - iat_claim > max_lifetime_seconds:
                mark_token_rejected("invalid")
                raise credentials_exception

        # SESS-05 — tri-state, fail-closed revocation check. One MGET covers the
        # token id and the session id; an unreachable store refuses the request
        # instead of silently accepting the token.
        jti = payload.get("jti")
        sid = payload.get("sid")
        blocklist_keys = []
        if jti:
            blocklist_keys.append(f"{TOKEN_BLOCKLIST_PREFIX}{jti}")
        if sid:
            blocklist_keys.append(f"{SESSION_BLOCKLIST_PREFIX}{sid}")
        state = await blocklist_state(*blocklist_keys)
        if state is BlocklistState.UNAVAILABLE:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Authentication temporarily unavailable",
                headers={"Retry-After": "5"},
            )
        if state is BlocklistState.REVOKED:
            mark_token_rejected("invalid")
            raise credentials_exception

    except jwt.ExpiredSignatureError:
        mark_token_rejected("expired")
        raise credentials_exception
    except jwt.PyJWTError:
        mark_token_rejected("invalid")
        raise credentials_exception
    
    async with async_session_maker() as session:
        result = await session.execute(
            select(User).where(User.id == token_data.user_id)
        )
        user = result.scalar_one_or_none()
    
    if user is None:
        mark_token_rejected("invalid")
        raise credentials_exception

    # D-09 — "log out everywhere" / password change. The row is already loaded
    # for the is_active check above, so this comparison costs zero queries.
    # token_version is a required claim: a bearer token minted before 1.0.2
    # carries none and is refused at decode, so the direct read cannot miss.
    token_version = payload["token_version"]
    if token_version != user.token_version:
        mark_token_rejected("invalid")
        raise credentials_exception

    if not user.is_active:
        # orchestrator resolution 3: deactivated account -> reason=invalid
        mark_token_rejected("invalid")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Account is deactivated"
        )
    
    mark_authenticated(str(user.id))
    return UserResponse(
        id=str(user.id),
        username=user.username,
        email=user.email,
        is_active=user.is_active,
        is_superuser=user.is_superuser
    )


class AuthAttempt(NamedTuple):
    """Outcome of a credential check without leaking the submitted username."""

    user: User | None
    failure: str | None
    known_user_id: str | None


async def _authenticate(username: str, password: str) -> AuthAttempt:
    """Resolve a login attempt after doing identical work for every username (D-05).

    Both branches run one ``SELECT`` and one bcrypt verification, in that order:
    an unknown username is verified against ``_DUMMY_PASSWORD_HASH``, so it costs
    a known one's cost and cannot be told apart by timing.

    ``failure`` is ``"unknown_user"`` for a name that does not exist and
    ``"invalid_password"`` for an existing user with a wrong password;
    ``known_user_id`` is the existing user's UUID string (never the username).
    """
    async with async_session_maker() as session:
        result = await session.execute(
            select(User).where(User.username == username)
        )
        user = result.scalar_one_or_none()

    hashed = user.password_hash if user is not None else _DUMMY_PASSWORD_HASH
    # H4: bcrypt runs on a worker thread — the comparison is identical, but the
    # event loop keeps serving every other request while it costs its ~250 ms.
    password_matches = await verify_password_async(password, hashed)

    if user is None:
        # A match against the dummy is impossible with a real hash; should the
        # constant ever be corrupt, fail closed instead of admitting nobody.
        return AuthAttempt(None, "unknown_user", None)
    if not password_matches:
        return AuthAttempt(None, "invalid_password", str(user.id))
    return AuthAttempt(user, None, None)


async def authenticate_user(username: str, password: str) -> User | None:
    attempt = await _authenticate(username, password)
    return attempt.user


async def login(form_data: Annotated[OAuth2PasswordRequestForm, Depends()]) -> Token:
    """Backward-compatible wrapper around ``login_with_session``.

    Every existing caller keeps the ``Token`` shape; the route uses
    ``login_with_session`` directly because it also needs the session id and the
    user row to set the refresh cookie.
    """
    outcome = await login_with_session(
        form_data, sid=session_service.new_session_id()
    )
    return outcome.token


class LoginOutcome(NamedTuple):
    """A successful login: the access token plus the row it belongs to."""

    token: Token
    user: User


async def login_with_session(
    form_data: Annotated[OAuth2PasswordRequestForm, Depends()],
    *,
    sid: str,
) -> LoginOutcome:
    """Authenticate and mint an access token carrying the caller's session id."""
    # SESS-03 — per-account delay FIRST, for every submitted username. Applying
    # it after the lookup would make the throttle itself the enumeration oracle.
    await login_throttle.apply_delay(form_data.username)
    attempt = await _authenticate(form_data.username, form_data.password)
    if attempt.user is None:
        await login_throttle.record_failure(form_data.username)
        # The submitted username is never logged (D-05): an existing user is
        # attributed by UUID, an unknown one only reason=unknown_user.
        mark_login_failed(
            attempt.failure or "invalid_password",
            user_id=attempt.known_user_id,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    user = attempt.user
    # A successful login resets the counter; combined with a delay that is never
    # a lockout, an account can never be held shut by an attacker.
    await login_throttle.clear_failures(form_data.username)

    access_token_expires = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = create_access_token(
        data={
            "sub": str(user.id),
            "username": user.username,
            "token_version": user.token_version,
            "sid": sid,
        },
        expires_delta=access_token_expires
    )
    mark_login_succeeded(str(user.id))
    return LoginOutcome(
        token=Token(access_token=access_token, token_type="bearer"),
        user=user,
    )


async def bump_token_version(db, user_id) -> int:
    """Increment a user's token version and return the new value (D-09).

    Ends every live token of that user, including the one that made the call:
    ``get_current_user`` refuses a token whose ``token_version`` claim no
    longer matches the row. Used by the password-change route and by
    ``POST /api/v1/auth/revoke-all`` ("log out everywhere").
    """
    result = await db.execute(
        update(User)
        .where(User.id == uuid.UUID(str(user_id)))
        .values(token_version=User.token_version + 1)
        .returning(User.token_version)
    )
    new_version = result.scalar_one()
    await db.commit()
    return new_version


async def add_token_to_blocklist(jti: str, expires_in_seconds: int) -> None:
    """Add a token's jti to the Redis blocklist with the given TTL.

    Called when revoking a token — the TTL should match the token's remaining lifetime
    so the blocklist entry is automatically cleaned up.
    """
    r = await get_redis()
    await r.set(
        f"{TOKEN_BLOCKLIST_PREFIX}{jti}",
        "revoked",
        ex=expires_in_seconds
    )


async def add_session_to_blocklist(sid: str, expires_in_seconds: int) -> None:
    """Blocklist a whole session id (SESS-01/SESS-05).

    Every rotation keeps the same ``sid``, so one entry ends the entire cookie
    chain; the TTL is the session's remaining absolute lifetime.
    """
    r = await get_redis()
    await r.set(
        f"{SESSION_BLOCKLIST_PREFIX}{sid}",
        "revoked",
        ex=expires_in_seconds
    )


async def require_superuser(
    current_user: UserResponse = Depends(get_current_user)
) -> UserResponse:
    """FastAPI dependency that requires the authenticated user to be a superuser.

    Chains on get_current_user (which validates JWT, checks is_active, and checks
    blocklist), then additionally requires is_superuser=True.
    Returns the UserResponse on success.
    Raises HTTPException 403 if the user is not a superuser.
    """
    if not current_user.is_superuser:
        mark_permission_denied(None, reason="superuser_required")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized. Superuser access required."
        )
    return current_user


async def resolve_user_permissions(user_id: str) -> set[str]:
    """Resolve the effective permission set for a user across all of their roles.

    Deny-wins-globally (D-07): a permission granted by one role but denied by
    another (is_deny=True) is excluded, regardless of role ordering. Reads
    through the Redis permission cache (60s TTL, D-02) via cache_service, and
    falls back to a single joined DB query on cache miss/Redis error
    (cache_service.get_cached/set_cached are already fail-open).
    """
    cache_key = cache_service.build_cache_key("user_permissions", user_id)
    cached = await cache_service.get_cached(cache_key)
    if cached is not None:
        return set(cached)

    async with async_session_maker() as session:
        # D-18 (246-03): resolve permissions across BOTH the user's direct
        # user_roles AND roles inherited via group membership
        # (users_groups -> groups_roles). Deny-wins (D-07) is computed over
        # the union below — a permission granted via one role but denied via
        # another (direct or group) is excluded. Duplicate rows from the
        # outer-join union are harmless — consumed into the granted/denied
        # sets.
        result = await session.execute(
            select(Permission.name, RolePermission.is_deny)
            .join(RolePermission, RolePermission.permission_id == Permission.id)
            .join(Role, Role.id == RolePermission.role_id)
            .outerjoin(UserRole, UserRole.role_id == Role.id)
            .outerjoin(GroupRole, GroupRole.role_id == Role.id)
            .outerjoin(UserGroup, UserGroup.group_id == GroupRole.group_id)
            .where(or_(UserRole.user_id == user_id, UserGroup.user_id == user_id))
        )
        rows = result.all()

    granted = {name for name, is_deny in rows if not is_deny}
    denied = {name for name, is_deny in rows if is_deny}
    resolved = granted - denied

    await cache_service.set_cached(cache_key, sorted(resolved), entity_type="user_permissions")
    return resolved


# Phase 303 (SEAM-02): the attribute name of the Core-owned permission marker
# attached to every dependency ``require_permission()`` returns. The mount-time
# route gate walks the ACTUAL effective dependency tree for these markers —
# never a function name and never a source-text occurrence of
# ``require_permission`` (which a plugin could satisfy with a no-op).
PERMISSION_MARKER_ATTR = "__indramesh_permission_marker__"


@dataclass(frozen=True)
class PermissionMarker:
    """The immutable ``resource``/``action`` pair a dependency enforces.

    Attached to the dependency function itself (not a wrapping closure), so the
    factory's identity export to plugins (``indramesh.sdk`` re-exports the
    returned callable unchanged) is preserved.
    """

    resource: str
    action: str

    @property
    def name(self) -> str:
        return f"{self.resource}:{self.action}"


async def assert_permission(
    current_user: UserResponse, resource: str, action: str
) -> None:
    """Refuse the caller unless it holds `{resource}:{action}`.

    The single source of the 403 text and the denial metric: the dependency
    factories and every route-level part gate raise through here, so a route
    that splits one payload into several authorities cannot drift from the
    dependency's answer. A superuser returns with zero DB/cache queries
    (PERM-05) — the is_superuser check is the first statement.
    """
    if current_user.is_superuser: return  # PERM-05: zero DB/cache queries for superusers

    permission_name = f"{resource}:{action}"
    user_permissions = await resolve_user_permissions(current_user.id)
    if permission_name not in user_permissions:
        mark_permission_denied(permission_name)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Not authorized. Missing permission: {permission_name}."
        )


def require_permission(resource: str, action: str) -> Callable[..., Awaitable[UserResponse]]:
    """FastAPI dependency factory requiring the authenticated user to hold
    the `{resource}:{action}` permission.

    Chains on get_current_user and delegates the actual check to
    ``assert_permission`` (one source for the 403 text, the denial metric and
    the superuser bypass). Raises HTTPException 403 if the permission is
    missing.
    """
    async def _check(
        current_user: UserResponse = Depends(get_current_user)
    ) -> UserResponse:
        await assert_permission(current_user, resource, action)
        return current_user
    # SEAM-02: attach the Core-owned, immutable marker. Setting an attribute on
    # the returned callable leaves its identity unchanged, so plugins importing
    # the factory through the SDK see exactly the same object.
    setattr(_check, PERMISSION_MARKER_ATTR, PermissionMarker(resource=resource, action=action))
    return _check


def require_record_permission(
    resource: str,
    action: str,
    entity_type: str,
    id_param: str,
    require_type_level: bool = True,
) -> Callable[..., Awaitable[UserResponse]]:
    """FastAPI dependency factory requiring record-level permission.

    Composes type-level RBAC (require_permission) with record-level resolution
    (resolve_record_permission). Resolution order (D-05, D-06):

    1. RLR-05: Superuser bypass — zero DB/cache queries
    2. Type-level check (D-06): if type-level denies, 403 immediately
    3. Record-level check: resolve_record_permission()
    4. Interpret result:
       - False (explicit DENY) -> 403 Forbidden
       - True (explicit ALLOW) -> return current_user
       - None (no record entry) -> return current_user (permissive default)

    The id_param is read from request.path_params (e.g. 'source_id', 'object_id').

    The record-level check runs on the request's own ``get_db`` session (resolved
    through ``Depends``, so a route that already depends on it shares the same
    instance and no second connection is checked out). On a cache hit the session
    is never used, and a superuser still costs zero queries.

    require_type_level=False skips step 2 (used for `sources` GET, which is
    intentionally open to every authenticated user — see
    TestRbacSourcesReadWriteSplit in test_rbac.py, "sources" is an
    admin-only resource with zero Editor/Viewer type-level grants, D-02 in
    init_service.py — while still enforcing record-level DENY overrides).
    """
    async def _check(
        current_user: UserResponse = Depends(get_current_user),
        request: Request = None,
        db: AsyncSession = Depends(get_db),
    ) -> UserResponse:
        # RLR-05: Superuser bypass — zero DB/cache queries
        if current_user.is_superuser:
            return current_user

        # D-06: Type-level check first — type-level DENY is final
        permission_name = f"{resource}:{action}"
        if require_type_level:
            await assert_permission(current_user, resource, action)

        # Resolve entity_id from route path parameters
        try:
            entity_id = uuid.UUID(request.path_params[id_param])
        except (KeyError, ValueError, TypeError, AttributeError):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid or missing path parameter: {id_param}."
            )

        # Record-level check — on the request's own session
        record_result = await resolve_record_permission(
            user_id=current_user.id,
            entity_type=entity_type,
            record_id=entity_id,
            action=action,
            db=db,
        )

        # Interpret result (RLR-04)
        if record_result is False:
            # Explicit DENY — 403 Forbidden
            mark_permission_denied(permission_name, reason="record_permission_denied")
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Not authorized. Record-level permission denied for {entity_type}:{entity_id}."
            )

        # True or None: permissive default — type-level result stands
        return current_user
    return _check


def _is_expired(exp) -> bool:
    # CR-01/D-15 — corrupt-but-parseable expires_at must fail open, never 500.
    # A malformed string (e.g. "") raises ValueError; a non-str value (e.g. an
    # int) raises TypeError from fromisoformat — both degrade to "not expired"
    # here, matching the identity guard's fail-open idiom below.
    if exp is None:
        return False
    try:
        return datetime.fromisoformat(exp) < datetime.now(timezone.utc).replace(tzinfo=None)
    except (ValueError, TypeError):
        return False


# D-13 / AUTH-02 — public realm auth: resolves a static service-account
# bearer token (imsh_...) to the ApiClient's synthetic service User via
# exact-match on the SHA-256 token_hash. After this, the entire existing
# permission stack (require_permission, resolve_user_permissions, record
# permission filter, audit actor) works unchanged (D-200-01 bridge).
#
# SEC-HARD-02 (D-01/D-02): the token lookup itself lives in
# _resolve_public_api_consumer; get_public_api_consumer below puts the two
# always-on per-IP gates in front of it.
async def _resolve_public_api_consumer(
    credentials: HTTPAuthorizationCredentials | None,
) -> UserResponse:
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if credentials is None or credentials.scheme.lower() != "bearer":
        mark_api_client_rejected("missing")
        raise credentials_exception
    token = credentials.credentials
    # Fast path: public tokens always carry the imsh_ prefix (D-02).
    # A JWT or any other token cannot match a public client.
    if not token.startswith("imsh_"):
        mark_api_client_rejected("invalid")
        raise credentials_exception

    token_hash = hashlib.sha256(token.encode()).hexdigest()

    # Redis lookup cache: key shape cache:public:token:{hash}, TTL 300s.
    # LOCKED decision (not executor discretion — see note below): the
    # cache is implemented. On miss or Redis error, fall through to DB
    # (fail-open).
    from app.db.redis import get_redis
    from redis.exceptions import RedisError
    cache_key = f"cache:public:token:{token_hash}"
    client_data = None
    try:
        redis = await get_redis()
        cached = await redis.get(cache_key)
        if cached is not None:
            try:
                client_data = json.loads(cached)
            except (ValueError, TypeError):
                # WR-05 — a corrupt/truncated cache value (JSONDecodeError is
                # a ValueError subclass) must fail open to the DB path, never
                # 500 the public auth dependency.
                client_data = None
    except (RuntimeError, RedisError):
        client_data = None

    # D-12 / D-15 fast path: a cache hit whose entry carries the full
    # service-user identity returns with ZERO DB queries and ZERO session
    # opens. Client-level revocation/expiry checks still gate the fast
    # path; a missing (old-format entry), corrupt, or inactive identity
    # falls through to the DB path (fail-open).
    if client_data is not None:
        is_revoked = client_data.get("revoked_at") is not None
        exp = client_data.get("expires_at")
        is_expired = _is_expired(exp)
        if is_revoked or is_expired:
            mark_api_client_rejected("expired" if is_expired else "invalid")
            raise credentials_exception
        identity_data = client_data.get("identity")
        if isinstance(identity_data, dict):
            try:
                # Pydantic re-coerces the JSON round-tripped fields; a
                # validation failure (corrupt identity) degrades to the
                # DB path, never a 500.
                user = UserResponse(**identity_data)
            except (ValueError, TypeError):
                user = None
            if user is not None and user.is_active:
                # Staleness bounded by the 300s token-cache TTL (D-13);
                # downstream permission checks re-validate per request.
                mark_authenticated(str(user.id))
                return user

    # Session 1: ApiClient lookup — entered ONLY on a full cache miss.
    # A cache hit without a usable identity skips this block (no session
    # opens) and goes straight to the User query below.
    if client_data is None:
        async with async_session_maker() as session:
            result = await session.execute(
                select(ApiClient).where(ApiClient.token_hash == token_hash)
            )
            api_client = result.scalar_one_or_none()
    else:
        api_client = None

    if client_data is None and api_client is None:
        mark_api_client_rejected("invalid")
        raise credentials_exception

    # Resolve effective state (from cache dict or ORM row)
    if api_client is not None:
        client_id = str(api_client.id)
        is_revoked = api_client.revoked_at is not None
        is_expired = (
            api_client.expires_at is not None and api_client.expires_at < datetime.now(timezone.utc).replace(tzinfo=None)
        )
        service_user_id = str(api_client.service_user_id)
    else:
        client_id = client_data.get("id")
        is_revoked = client_data.get("revoked_at") is not None
        exp = client_data.get("expires_at")
        is_expired = _is_expired(exp)
        service_user_id = client_data.get("service_user_id")

    if is_revoked or is_expired:
        mark_api_client_rejected("expired" if is_expired else "invalid")
        raise credentials_exception

    async with async_session_maker() as session:
        result = await session.execute(select(User).where(User.id == service_user_id))
        user = result.scalar_one_or_none()

    if user is None or not user.is_active:
        mark_api_client_rejected("invalid")
        raise credentials_exception

    # Seed the token lookup cache on DB-miss (best effort — fail-open)
    if client_data is None and api_client is not None:
        try:
            redis = await get_redis()
            await redis.set(
                cache_key,
                json.dumps({
                    "id": client_id,
                    "revoked_at": api_client.revoked_at.isoformat() if api_client.revoked_at else None,
                    "expires_at": api_client.expires_at.isoformat() if api_client.expires_at else None,
                    "service_user_id": service_user_id,
                    # D-14: identity serialized via the Pydantic response
                    # model (model_dump with mode="json" — jsonable_encoder
                    # would drop @property fields on ORM instances). Built
                    # explicitly because UserResponse.id is EscapedStr and
                    # model_validate(orm_user) rejects the UUID id value.
                    "identity": UserResponse(
                        id=str(user.id), username=user.username, email=user.email,
                        is_active=user.is_active, is_superuser=user.is_superuser
                    ).model_dump(mode="json"),
                }),
                ex=300,
            )
        except (RuntimeError, RedisError):
            pass

    mark_authenticated(str(user.id))
    return UserResponse(
        id=str(user.id), username=user.username, email=user.email,
        is_active=user.is_active, is_superuser=user.is_superuser
    )


async def get_public_api_consumer(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(public_bearer_scheme),
) -> UserResponse:
    """Public-realm auth dependency — two always-on per-IP gates, then resolution.

    SEC-HARD-02 (D-01/D-02). ``request`` comes first and without a default:
    Python forbids a non-default parameter after a default one, and
    ``request: Request = None`` would let a direct call skip both gates
    silently. FastAPI injects ``Request`` by annotation, so the dependency's
    wire behaviour is unchanged.

    The failed-authentication gate runs BEFORE the token lookup, which is what
    keeps an invented-token flood cheap. ``/public/api/v1/graphql`` reaches this
    same dependency through ``require_public_hierarchy_read(...)`` in its
    context getter, so both gates already cover the public GraphQL path — do
    NOT add a second call in ``public_api/graphql.py``.
    """
    # Function-local import, like get_redis in the resolution body below:
    # rate_limit imports this module lazily inside get_rate_limit_key, so a
    # module-level import here would invite a cycle.
    from app.services.rate_limit import (
        enforce_public_api_auth_failure_limit,
        enforce_public_api_ip_limit,
        record_public_api_auth_failure,
    )

    await enforce_public_api_ip_limit(request)
    await enforce_public_api_auth_failure_limit(request)

    try:
        return await _resolve_public_api_consumer(credentials)
    except HTTPException as exc:
        # D-02 counts failed imsh_ authentications only: a request that never
        # reached the token lookup cannot have caused one. A missing header, a
        # non-imsh_ token (e.g. a JWT sent to the public realm by mistake) and
        # any 401 that did not touch the lookup therefore leave the counter
        # alone — otherwise one misconfigured client behind a shared egress
        # address would trip the lockout for every other ApiClient behind it.
        # A 403 from a downstream permission gate happens after resolution and
        # is never recorded here either.
        if (
            exc.status_code == status.HTTP_401_UNAUTHORIZED
            and credentials is not None
            and credentials.credentials.startswith("imsh_")
        ):
            await record_public_api_auth_failure(request)
        raise


def require_public_object_read(
    id_param: str = "object_id",
) -> Callable[..., Awaitable[UserResponse]]:
    """Public-realm read dependency for GET /object/{id} (Phase 201).

    Mirrors require_record_permission's resolution order but chains
    get_public_api_consumer and maps record-level DENY to 404 (invisible,
    READ-05) instead of the internal realm's 403.
    """
    async def _check(
        current_user: UserResponse = Depends(get_public_api_consumer),
        request: Request = None,
    ) -> UserResponse:
        # RLR-05 parity: superuser bypass — zero DB/cache queries
        if current_user.is_superuser:
            return current_user
        # Type-level: objects:read must be granted (else 403)
        user_permissions = await resolve_user_permissions(current_user.id)
        if "objects:read" not in user_permissions:
            mark_permission_denied("objects:read")
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized. Missing permission: objects:read."
            )
        # Record-level: explicit DENY → 404 (invisible — READ-05 deviation)
        try:
            entity_id = uuid.UUID(request.path_params[id_param])
        except (KeyError, ValueError, TypeError, AttributeError):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid or missing path parameter: {id_param}."
            )
        record_result = await resolve_record_permission(
            user_id=current_user.id,
            entity_type="object",
            record_id=entity_id,
            action="read",
        )
        if record_result is False:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Object not found"
            )
        # True or None: permissive default — type-level result stands
        return current_user
    return _check


_PUBLIC_HIERARCHY_RECORD_ENTITIES: dict[str, tuple[str, str]] = {
    "schemas": ("schema", "Schema not found"),
    "object-types": ("object_type", "Object type not found"),
}


def require_public_hierarchy_read(
    resource: str, id_param: str | None = None
) -> Callable[..., Awaitable[UserResponse]]:
    """Public-realm read gate for hierarchy entities (Phase 202, quick 261011-tv1).

    Chains get_public_api_consumer. Superuser bypass (PERM-05, zero DB/cache
    queries). Non-superusers need the {resource}:read permission else 403.
    id_param: optional path-param name to validate as a UUID (400 on invalid).
    By-id routes of record-modelled hierarchy entities (schemas, object types)
    get a record-level read step, including an ancestor DENY; a DENY returns
    the route's own 404 detail (invisible, like require_public_object_read).
    Icons and statuses have no record model, and the id-less AQL gate is
    unaffected.
    """
    async def _check(
        current_user: UserResponse = Depends(get_public_api_consumer),
        request: Request = None,
    ) -> UserResponse:
        if current_user.is_superuser:
            return current_user
        user_permissions = await resolve_user_permissions(current_user.id)
        if f"{resource}:read" not in user_permissions:
            mark_permission_denied(f"{resource}:read")
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Not authorized. Missing permission: {resource}:read."
            )
        if id_param is not None:
            try:
                entity_id = uuid.UUID(request.path_params[id_param])
            except (KeyError, ValueError, TypeError, AttributeError):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Invalid or missing path parameter: {id_param}."
                )
            record_entity = _PUBLIC_HIERARCHY_RECORD_ENTITIES.get(resource)
            if record_entity is not None:
                entity_type, not_found_detail = record_entity
                record_result = await resolve_record_permission(
                    user_id=current_user.id,
                    entity_type=entity_type,
                    record_id=entity_id,
                    action="read",
                )
                if record_result is False:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=not_found_detail
                    )
        return current_user
    return _check


def require_public_permission(resource: str, action: str) -> Callable[..., Awaitable[UserResponse]]:
    """Public-realm generic type-level gate (quick 261011-sww).

    Chains get_public_api_consumer, so a user JWT is rejected with 401.
    Superuser bypass (PERM-05, zero DB/cache queries). Non-superusers need the
    {resource}:{action} permission else 403. No record-level step.
    """
    async def _check(
        current_user: UserResponse = Depends(get_public_api_consumer),
    ) -> UserResponse:
        if current_user.is_superuser:
            return current_user
        permission_name = f"{resource}:{action}"
        user_permissions = await resolve_user_permissions(current_user.id)
        if permission_name not in user_permissions:
            mark_permission_denied(permission_name)
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Not authorized. Missing permission: {permission_name}."
            )
        return current_user
    return _check


def require_public_object_create() -> Callable[..., Awaitable[UserResponse]]:
    """Public-realm create gate for POST /object/create (Phase 203).

    D-13/D-17: type-level objects:create only — no record-level step
    (the object does not exist yet). D-16: superuser bypass, zero queries.
    """
    async def _check(
        current_user: UserResponse = Depends(get_public_api_consumer),
    ) -> UserResponse:
        if current_user.is_superuser:  # D-16 — RLR-05 parity
            return current_user
        user_permissions = await resolve_user_permissions(current_user.id)
        if "objects:create" not in user_permissions:
            mark_permission_denied("objects:create")
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized. Missing permission: objects:create.",
            )
        return current_user
    return _check


def require_public_object_write(
    action: str, id_param: str = "object_id",
) -> Callable[..., Awaitable[UserResponse]]:
    """Public-realm write gate for PUT/DELETE /object/{id} (Phase 203).

    D-13: type-level objects:{action} + record-level DENY → 404 (D-14,
    invisible — same detail as a nonexistent object). D-15: used via
    Depends() so it resolves before the route body. D-16: superuser
    bypass, zero queries.
    """
    async def _check(
        current_user: UserResponse = Depends(get_public_api_consumer),
        request: Request = None,
    ) -> UserResponse:
        if current_user.is_superuser:  # D-16
            return current_user
        user_permissions = await resolve_user_permissions(current_user.id)
        if f"objects:{action}" not in user_permissions:
            mark_permission_denied(f"objects:{action}")
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Not authorized. Missing permission: objects:{action}.",
            )
        try:
            entity_id = uuid.UUID(request.path_params[id_param])
        except (KeyError, ValueError, TypeError, AttributeError):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid or missing path parameter: {id_param}.",
            )
        record_result = await resolve_record_permission(
            user_id=current_user.id,
            entity_type="object",
            record_id=entity_id,
            action=action,
        )
        if record_result is False:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Object not found",  # D-14: invisible DENY
            )
        return current_user
    return _check
