"""Index outbox knobs: the ``system_settings`` keys and their readers.

How many staged outbox rows one ``index_objects_bundle_job`` carries is
operator-facing configuration, not a build-time constant: ``arq`` 0.28 has no
plural enqueue, so the job size is the only lever over the per-call cost of the
index path. ``resolve_bundle_size`` reads the value from ``system_settings``
once per imported block, so a changed value applies to the next block without a
rebuild or a restarted container.

How long a finished row stays is the second knob: ``resolve_retention_days`` is
read on every purge run, so a changed window applies to the next hourly run
without a restart (the purge itself lives in ``index_outbox_purge``).

This module is the single source of both key names, their units (outbox rows per
job, days of retention) and their valid ranges: the settings route
(``app/api/settings.py``), the import path and the purge job import the
constants from here instead of repeating the numbers. A key is created lazily by
its first write — there is no Core migration and no seed row, and an absent row
simply means the default.
"""

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.settings_service import get_setting

#: Administrator setting key holding the rows one bundle job carries.
INDEX_OUTBOX_BUNDLE_SIZE_SETTING = "index.outbox_bundle_size"

#: Default bundle size when the setting is absent.
DEFAULT_BUNDLE_SIZE = 500

#: Lower bound of the administrator-settable range, in outbox rows per job.
MIN_BUNDLE_SIZE = 1

#: Upper bound of the administrator-settable range, in outbox rows per job.
MAX_BUNDLE_SIZE = 5000

#: Administrator setting key holding how many days a finished row stays.
INDEX_OUTBOX_RETENTION_DAYS_SETTING = "index.outbox_retention_days"

#: Default retention window, in days, when the setting is absent.
DEFAULT_RETENTION_DAYS = 7

#: Lower bound of the administrator-settable range, in days.
MIN_RETENTION_DAYS = 1

#: Upper bound of the administrator-settable range, in days.
MAX_RETENTION_DAYS = 365

#: Rows one purge batch deletes at most; every batch is its own transaction.
PURGE_BATCH_SIZE = 1000


def _parse_whole_count(raw: object) -> int | None:
    """Parse a stored or submitted whole-number setting into an ``int``.

    Accepts an ``int``, an integral ``float`` and an integer-valued string
    (surrounding whitespace and leading zeros included). Booleans, fractional
    numbers, non-numeric strings and ``None`` return ``None`` rather than
    raising — the settings route turns that into HTTP 422 and the reader falls
    back to the default. Booleans are rejected explicitly because
    ``int(True)`` would otherwise parse as the valid value 1.

    Ranges are deliberately **not** checked here: the route rejects an
    out-of-range input while the reader clamps a stored value, so a row written
    before the range existed can never make one job unbounded.
    """
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, float):
        if not raw.is_integer():
            return None
        return int(raw)
    if isinstance(raw, str):
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None
    if isinstance(raw, int):
        return raw
    return None


def parse_bundle_size(raw: object) -> int | None:
    """Parse a stored or submitted bundle size into a whole row count."""
    return _parse_whole_count(raw)


def parse_retention_days(raw: object) -> int | None:
    """Parse a stored or submitted retention window into a whole day count.

    Same accepted shapes and rejection rules as ``parse_bundle_size``; the
    range check belongs to the route (422) and the reader (clamp), not here.
    """
    return _parse_whole_count(raw)


async def resolve_bundle_size(db: AsyncSession) -> int:
    """The effective bundle size, clamped to the valid range.

    Never raises: a missing row, a non-numeric value or a value outside
    1–5000 falls back to the 500-row default. The read happens once per
    imported block, which is what makes a stored change apply to the next block
    without a restart.
    """
    raw = await get_setting(db, INDEX_OUTBOX_BUNDLE_SIZE_SETTING)
    size = parse_bundle_size(raw)
    if size is None:
        return DEFAULT_BUNDLE_SIZE
    if size < MIN_BUNDLE_SIZE:
        return MIN_BUNDLE_SIZE
    if size > MAX_BUNDLE_SIZE:
        return MAX_BUNDLE_SIZE
    return size


async def resolve_retention_days(db: AsyncSession) -> int:
    """The effective retention window in days, clamped to the valid range.

    Never raises: a missing row, a non-numeric value or a value outside 1–365
    falls back to the 7-day default. The read happens on every purge run, which
    is what makes a stored change apply to the next run without a restart.
    """
    raw = await get_setting(db, INDEX_OUTBOX_RETENTION_DAYS_SETTING)
    days = parse_retention_days(raw)
    if days is None:
        return DEFAULT_RETENTION_DAYS
    if days < MIN_RETENTION_DAYS:
        return MIN_RETENTION_DAYS
    if days > MAX_RETENTION_DAYS:
        return MAX_RETENTION_DAYS
    return days
