from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.logging.levels import DISCOVERY_KEY_PREFIX, LOGGING_LEVELS_KEY
from app.schemas.auth import UserResponse
from app.services.auth_service import require_permission
from app.services.settings_service import get_all_settings, set_setting
from app.services.audit_service import set_history_enabled, HISTORY_SETTING_KEY
from app.services.password_policy_service import (
    PASSWORD_POLICY_SETTING,
    save_password_policy,
)
from app.services.object_file_service import (
    OBJECT_FILE_MAX_SIZE_MB_CAP,
    OBJECT_FILE_MAX_SIZE_MB_SETTING,
)
from app.services.import_job_budget import (
    IMPORT_JOB_TIMEOUT_SETTING,
    MAX_IMPORT_JOB_TIMEOUT_SECONDS,
    MIN_IMPORT_JOB_TIMEOUT_SECONDS,
    parse_import_job_timeout,
)
from app.services.index_outbox_settings import (
    INDEX_OUTBOX_BUNDLE_SIZE_SETTING,
    INDEX_OUTBOX_RETENTION_DAYS_SETTING,
    MAX_BUNDLE_SIZE,
    MAX_RETENTION_DAYS,
    MIN_BUNDLE_SIZE,
    MIN_RETENTION_DAYS,
    parse_bundle_size,
    parse_retention_days,
)

router = APIRouter(prefix="/settings", tags=["system-settings"])

OBJECT_FILE_LIMIT_ERROR = (
    f"object_file_max_size_mb must be a whole MB value between 1 and "
    f"{OBJECT_FILE_MAX_SIZE_MB_CAP}"
)

IMPORT_JOB_TIMEOUT_ERROR = (
    f"{IMPORT_JOB_TIMEOUT_SETTING} must be a whole number of seconds between "
    f"{MIN_IMPORT_JOB_TIMEOUT_SECONDS} and {MAX_IMPORT_JOB_TIMEOUT_SECONDS}"
)

INDEX_OUTBOX_BUNDLE_SIZE_ERROR = (
    f"{INDEX_OUTBOX_BUNDLE_SIZE_SETTING} must be a whole number of outbox rows "
    f"per job between {MIN_BUNDLE_SIZE} and {MAX_BUNDLE_SIZE}"
)

INDEX_OUTBOX_RETENTION_DAYS_ERROR = (
    f"{INDEX_OUTBOX_RETENTION_DAYS_SETTING} must be a whole number of days "
    f"between {MIN_RETENTION_DAYS} and {MAX_RETENTION_DAYS}"
)


def _parse_whole_positive_mb(value) -> int:
    """Canonical integer for a whole positive MB setting input (D-06, T-279-12).

    Accepts int, integral float, and integer-valued string input; zero,
    negative, fractional, malformed, nonnumeric, and above-cap shapes get
    HTTP 422 and never reach persistence. Booleans are rejected explicitly —
    `int(True)` would otherwise parse as the valid value 1.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise HTTPException(status_code=422, detail=OBJECT_FILE_LIMIT_ERROR)
    if isinstance(value, float):
        if not value.is_integer():
            raise HTTPException(status_code=422, detail=OBJECT_FILE_LIMIT_ERROR)
        value = int(value)
    elif isinstance(value, str):
        try:
            value = int(value)
        except ValueError:
            raise HTTPException(status_code=422, detail=OBJECT_FILE_LIMIT_ERROR)
    if value < 1 or value > OBJECT_FILE_MAX_SIZE_MB_CAP:
        raise HTTPException(status_code=422, detail=OBJECT_FILE_LIMIT_ERROR)
    return value


def _parse_import_job_timeout(value) -> int:
    """Canonical whole-second job maximum for the import timeout setting.

    Shares the accepted shapes with ``parse_import_job_timeout`` (int, integral
    float, integer-valued string; booleans rejected explicitly) so the route and
    the reader never disagree about what a valid value is, then enforces the
    administrator range. Out-of-range and malformed shapes get HTTP 422 and
    never reach persistence (T-327-26).
    """
    seconds = parse_import_job_timeout(value)
    if seconds is None:
        raise HTTPException(status_code=422, detail=IMPORT_JOB_TIMEOUT_ERROR)
    if seconds < MIN_IMPORT_JOB_TIMEOUT_SECONDS or seconds > MAX_IMPORT_JOB_TIMEOUT_SECONDS:
        raise HTTPException(status_code=422, detail=IMPORT_JOB_TIMEOUT_ERROR)
    return seconds


def _parse_outbox_bundle_size(value) -> int:
    """Canonical whole-row bundle size for the index outbox setting.

    Shares the accepted shapes with ``parse_bundle_size`` (int, integral float,
    integer-valued string; booleans rejected explicitly) so the route and the
    reader never disagree about what a valid value is, then enforces the
    administrator range. Out-of-range and malformed shapes get HTTP 422 and
    never reach persistence (T-331.2-03).
    """
    size = parse_bundle_size(value)
    if size is None or size < MIN_BUNDLE_SIZE or size > MAX_BUNDLE_SIZE:
        raise HTTPException(status_code=422, detail=INDEX_OUTBOX_BUNDLE_SIZE_ERROR)
    return size


def _parse_outbox_retention_days(value) -> int:
    """Canonical whole-day window for the index outbox retention setting.

    Shares the accepted shapes with ``parse_retention_days`` (int, integral
    float, integer-valued string; booleans rejected explicitly) so the route and
    the reader never disagree about what a valid value is, then enforces the
    administrator range. Out-of-range and malformed shapes get HTTP 422 and
    never reach persistence — a stored ``0`` would otherwise delete every
    finished row on the next purge run.
    """
    days = parse_retention_days(value)
    if days is None or days < MIN_RETENTION_DAYS or days > MAX_RETENTION_DAYS:
        raise HTTPException(status_code=422, detail=INDEX_OUTBOX_RETENTION_DAYS_ERROR)
    return days


@router.get("/")
async def list_settings(
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_permission("settings", "read"))
):
    return await get_all_settings(db)


@router.put("/{key}")
async def update_setting(
    key: str,
    body: dict,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_permission("settings", "update"))
):
    # D-08 / T-299-02: the logging-level keys have a dedicated, validated,
    # audited write path. The generic seam must never accept them — otherwise
    # an unvalidated JSON blob (no TTL, no security record) could be stored.
    if key == LOGGING_LEVELS_KEY or key.startswith(DISCOVERY_KEY_PREFIX):
        raise HTTPException(
            status_code=422,
            detail=(
                f"setting key {key!r} is reserved; use "
                "PUT /api/v1/logging/levels for logging-level changes"
            ),
        )

    value = body.get("value")
    if value is None:
        raise HTTPException(status_code=422, detail="value is required")

    if key == HISTORY_SETTING_KEY:
        enabled = str(value).lower() == "true"
        await set_history_enabled(db, enabled, current_user.id)
        return {"key": key, "value": enabled}

    if key == PASSWORD_POLICY_SETTING:
        try:
            policy = await save_password_policy(db, value, current_user.id)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
        return {"key": key, "value": policy}

    if key == OBJECT_FILE_MAX_SIZE_MB_SETTING:
        mb = _parse_whole_positive_mb(value)
        await set_setting(db, key, str(mb), actor_id=current_user.id)
        return {"key": key, "value": mb}

    if key == IMPORT_JOB_TIMEOUT_SETTING:
        seconds = _parse_import_job_timeout(value)
        await set_setting(db, key, str(seconds), actor_id=current_user.id)
        return {"key": key, "value": seconds}

    if key == INDEX_OUTBOX_BUNDLE_SIZE_SETTING:
        size = _parse_outbox_bundle_size(value)
        await set_setting(db, key, str(size), actor_id=current_user.id)
        return {"key": key, "value": size}

    if key == INDEX_OUTBOX_RETENTION_DAYS_SETTING:
        days = _parse_outbox_retention_days(value)
        await set_setting(db, key, str(days), actor_id=current_user.id)
        return {"key": key, "value": days}

    await set_setting(db, key, str(value), actor_id=current_user.id)
    return {"key": key, "value": value}
