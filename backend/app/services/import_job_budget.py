"""Import job time budget: the one ``system_settings`` key and its reader.

The maximum run time of a CSV import job is operator-facing configuration, not
a build-time constant: ``resolve_import_job_timeout`` reads it from the
``system_settings`` row at job start, so a changed value applies to the next job
without a rebuild or a restarted container (D-12). The key is created lazily by
the first write — there is no Core migration and no seed row, and an absent row
simply means the default.

This module is the single source of the key name, the unit (whole seconds) and
the valid range: the settings route (``app/api/settings.py``) and the worker
import the constants from here instead of repeating the numbers.
"""

import time
from typing import Callable

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.settings_service import get_setting

#: Administrator setting key holding the integral job maximum in seconds (D-12).
IMPORT_JOB_TIMEOUT_SETTING = "import.job_timeout_seconds"

#: Default maximum run time when the setting is absent (30 minutes).
DEFAULT_IMPORT_JOB_TIMEOUT_SECONDS = 1800

#: Lower bound of the administrator-settable range, in seconds.
MIN_IMPORT_JOB_TIMEOUT_SECONDS = 60

#: Upper bound of the administrator-settable range, in seconds (24 hours).
MAX_IMPORT_JOB_TIMEOUT_SECONDS = 86400

#: Outer ARQ bound of the two CSV import functions (D-13a). The inner limit is
#: checked only at block boundaries, so an outer bound equal to the inner
#: maximum would always cut the run first and no report naming the setting
#: would be written — this reserve keeps the inner limit reachable.
IMPORT_JOB_OUTER_TIMEOUT_SECONDS = MAX_IMPORT_JOB_TIMEOUT_SECONDS + 900


def parse_import_job_timeout(raw: object) -> int | None:
    """Parse a stored or submitted job-timeout value into whole seconds.

    Accepts an ``int``, an integral ``float`` and an integer-valued string
    (surrounding whitespace and leading zeros included). Booleans, fractional
    numbers, non-numeric strings and ``None`` return ``None`` rather than
    raising — the settings route turns that into HTTP 422 and the reader falls
    back to the default. Booleans are rejected explicitly because
    ``int(True)`` would otherwise parse as the valid value 1.

    The range is deliberately **not** checked here: the route rejects an
    out-of-range input (T-327-26) while the reader clamps a stored value, so a
    row written before the range existed never disables the import.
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


async def resolve_import_job_timeout(db: AsyncSession) -> int:
    """The effective job maximum in whole seconds, clamped to the valid range.

    Never raises: a missing row, a non-numeric value or a value outside
    60–86 400 falls back to the 1800 s default. The read happens once at job
    start, which is what makes a stored change apply to the next job without a
    restart.
    """
    raw = await get_setting(db, IMPORT_JOB_TIMEOUT_SETTING)
    seconds = parse_import_job_timeout(raw)
    if seconds is None:
        return DEFAULT_IMPORT_JOB_TIMEOUT_SECONDS
    if seconds < MIN_IMPORT_JOB_TIMEOUT_SECONDS:
        return MIN_IMPORT_JOB_TIMEOUT_SECONDS
    if seconds > MAX_IMPORT_JOB_TIMEOUT_SECONDS:
        return MAX_IMPORT_JOB_TIMEOUT_SECONDS
    return seconds


class ImportJobBudget:
    """Elapsed/remaining time of one import job against its resolved limit.

    ``clock`` is the only test seam: the production path uses
    ``time.monotonic`` unchanged, while a test injects a controllable clock to
    prove that a stored value drives the enforced limit without waiting.
    """

    def __init__(
        self,
        seconds: int,
        started: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.seconds = int(seconds)
        self._clock = clock
        self.started = clock() if started is None else started

    def elapsed(self) -> float:
        return self._clock() - self.started

    def remaining(self) -> float:
        return self.seconds - self.elapsed()

    def expired(self) -> bool:
        return self.remaining() <= 0
