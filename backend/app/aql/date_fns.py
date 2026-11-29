"""Relative date functions for AQL — the single resolution point (D-11..D-14).

The AQL surface accepts ``now()``, ``startOfDay()``/``endOfDay()``,
``startOfWeek()``/``endOfWeek()``, ``startOfMonth()``/``endOfMonth()`` and
``startOfYear()``/``endOfYear()`` with an optional list of offsets in minutes,
hours, days and weeks. Every expression is resolved **once per request** into an
absolute, naive-UTC instant here, before the filter tree is built — the filter
tree and ``filter_utils._date_filter`` only ever see absolute ISO strings.

Two rules make the boundary semantics safe at the period edge (P-6):

* ``startOf*()`` is inclusive: it is the first instant of the period.
* ``endOf*()`` is modelled as the **exclusive start of the following period**.
  AQL's inclusive ``<=`` against an end bound is therefore rewritten to ``<``
  against that start (see :func:`bound_operator`), so a row stored exactly on
  the following period's first instant stays outside the period while no row
  inside it is lost.

Boundaries are computed in ``system_settings.default_timezone`` (D-11, default
``UTC``) and then converted to naive UTC, because the database stores
``timestamp without time zone`` values that are UTC by convention. Weeks start
on the ISO Monday. All bounds are truncated to the minute (D-13), so a cached
list query can never serve an older "now" than the current minute.
"""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.aql.errors import AQLValidationError


#: The Jira-Assets-compatible function set (D-12). Order is the help order.
DATE_FUNCTIONS = (
    "now",
    "startOfDay",
    "endOfDay",
    "startOfWeek",
    "endOfWeek",
    "startOfMonth",
    "endOfMonth",
    "startOfYear",
    "endOfYear",
)

#: Functions whose bound is the exclusive start of the following period.
END_FUNCTIONS = frozenset(
    {"endOfDay", "endOfWeek", "endOfMonth", "endOfYear"}
)

#: Allowed offset units (D-12: no months, no years).
OFFSET_UNITS = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}

_OFFSET_RE = re.compile(r"^([+-]?)([0-9]+)([mhdw])$")

#: Largest accepted magnitude for one offset term. 100 000 weeks is ~1 900
#: years, comfortably inside ``datetime``'s year range from any realistic
#: clock, so this bound rejects absurd input with a precise validation error
#: while leaving every legitimate offset available. The arithmetic guard in
#: :func:`resolve_date_fn` remains as the authoritative backstop for callers
#: that bypass :func:`parse_offsets`.
MAX_OFFSET_MAGNITUDE = 100_000


@dataclass(frozen=True)
class ResolvedBound:
    """One resolved date boundary.

    ``instant`` is a naive-UTC datetime (``tzinfo is None``); ``exclusive_end``
    is true exactly for the four ``endOf*`` functions, whose instant is the
    exclusive start of the next period.
    """

    instant: datetime
    exclusive_end: bool


def parse_offsets(raw_terms: list[str]) -> list[tuple[int, str]]:
    """Split offset terms such as ``"-7d"``/``"2h"``/``"15m"`` into pairs.

    Sign convention (user decision, 2026-11-14): **every term carries its own
    sign**, an unsigned term is positive and nothing is inherited from the
    previous term. So ``now(-2h -15m)`` is 2 h 15 min in the past, while
    ``now(-2h 15m)`` is 1 h 45 min in the past (-2 h + 15 min).

    Raises:
        AQLValidationError: On an offset whose unit is not one of ``m h d w``,
            or whose magnitude exceeds :data:`MAX_OFFSET_MAGNITUDE`.
    """
    parsed: list[tuple[int, str]] = []
    for raw in raw_terms:
        match = _OFFSET_RE.match(str(raw).strip())
        if match is None:
            raise AQLValidationError(
                f"Invalid date offset '{raw}'. Use an optional sign, an integer "
                f"and one of the units m (minutes), h (hours), d (days), "
                f"w (weeks) — e.g. -7d, 2h, 15m."
            )
        sign, digits, unit = match.groups()
        value = int(digits)
        if sign == "-":
            value = -value
        if abs(value) > MAX_OFFSET_MAGNITUDE:
            raise AQLValidationError(
                f"Date offset '{str(raw).strip()}' is too large. The largest "
                f"allowed magnitude is {MAX_OFFSET_MAGNITUDE} per term."
            )
        parsed.append((value, unit))
    return parsed


def _as_local(now: datetime | None, tz: ZoneInfo) -> datetime:
    """The one clock reading, truncated to the minute, in the target zone."""
    if now is None:
        current = datetime.now(tz)
    elif now.tzinfo is None:
        # A naive test/clock input is UTC by convention (stored values are).
        current = now.replace(tzinfo=timezone.utc).astimezone(tz)
    else:
        current = now.astimezone(tz)
    return current.replace(second=0, microsecond=0)


def _start_of_day(moment: datetime) -> datetime:
    return moment.replace(hour=0, minute=0, second=0, microsecond=0)


def _add_months(moment: datetime, months: int) -> datetime:
    """First instant of the month ``months`` away from ``moment``'s month."""
    index = moment.month - 1 + months
    year = moment.year + index // 12
    month = index % 12 + 1
    return moment.replace(
        year=year, month=month, day=1, hour=0, minute=0, second=0, microsecond=0
    )


def _period_start(name: str, now_local: datetime) -> datetime:
    """The period start (or next-period start for ``endOf*``) in local time."""
    day_start = _start_of_day(now_local)
    if name == "now":
        return now_local
    if name == "startOfDay":
        return day_start
    if name == "endOfDay":
        return day_start + timedelta(days=1)
    if name in ("startOfWeek", "endOfWeek"):
        week_start = day_start - timedelta(days=day_start.weekday())
        return week_start if name == "startOfWeek" else week_start + timedelta(weeks=1)
    if name == "startOfMonth":
        return day_start.replace(day=1)
    if name == "endOfMonth":
        return _add_months(day_start, 1)
    if name == "startOfYear":
        return day_start.replace(month=1, day=1)
    if name == "endOfYear":
        return day_start.replace(year=day_start.year + 1, month=1, day=1)
    # Unreachable for a caller that validated against DATE_FUNCTIONS.
    raise AQLValidationError(
        f"Unknown date function '{name}'. Valid functions: "
        f"{', '.join(DATE_FUNCTIONS)}."
    )


def resolve_date_fn(
    name: str,
    offsets: list[tuple[int, str]] | None = None,
    tz_name: str = "UTC",
    *,
    now: datetime | None = None,
) -> ResolvedBound:
    """Resolve one date function to an absolute naive-UTC instant.

    Offsets are applied per term, in the caller's order:

    * ``m`` (minutes) and ``h`` (hours) are **absolute duration**: the term is
      added on the UTC instant, so a one-hour offset is exactly 3 600 s even
      across a DST transition.
    * ``d`` (days) and ``w`` (weeks) are **local calendar steps**: the term is
      added on the wall clock in the request's zone, so ``startOfDay()+1d`` is
      the next local day start (23 h or 25 h on a transition day).

    The period boundary (:func:`_period_start`) is always computed on the local
    wall clock and stays the exclusive start of the following period for
    ``endOf*``; the offsets apply to that instant.

    Args:
        name: One of :data:`DATE_FUNCTIONS` (canonical spelling).
        offsets: ``(value, unit)`` pairs from :func:`parse_offsets`.
        tz_name: IANA zone in which the boundary is computed (D-11).
        now: The single clock reading for the request. Naive values are read as
            UTC; ``None`` means "read the wall clock once".

    Raises:
        AQLValidationError: Unknown function name, invalid unit or unknown zone.
    """
    if name not in DATE_FUNCTIONS:
        raise AQLValidationError(
            f"Unknown date function '{name}'. Valid functions: "
            f"{', '.join(DATE_FUNCTIONS)}."
        )
    try:
        tz = ZoneInfo(tz_name or "UTC")
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        raise AQLValidationError(
            f"Unknown timezone '{tz_name}' configured for relative dates."
        )

    now_local = _as_local(now, tz)
    instant = _period_start(name, now_local)

    for value, unit in offsets or ():
        if unit not in OFFSET_UNITS:
            raise AQLValidationError(
                f"Invalid date offset unit '{unit}'. Allowed units: m, h, d, w."
            )
        try:
            delta = timedelta(**{OFFSET_UNITS[unit]: value})
            if unit in ("m", "h"):
                # Duration: add on the UTC instant — DST cannot shorten it.
                instant = (instant.astimezone(timezone.utc) + delta).astimezone(tz)
            else:
                # Calendar: wall-clock arithmetic keeps 23/25-hour days (D-10).
                instant = instant + delta
        except (OverflowError, ValueError):
            # ``OverflowError`` is an ``ArithmeticError``, not a ``ValueError``;
            # unguarded it would escape both AQL exits as an HTTP 500. A
            # caller-controlled number must stay on the validation path.
            raise AQLValidationError(
                f"Date offset '{value}{unit}' is out of range for '{name}'."
            ) from None

    naive_utc = instant.astimezone(timezone.utc).replace(tzinfo=None)
    return ResolvedBound(
        instant=naive_utc.replace(second=0, microsecond=0),
        exclusive_end=name in END_FUNCTIONS,
    )


def bound_operator(op: str, bound: ResolvedBound) -> str:
    """Rewrite an operator for an exclusive end bound.

    ``endOf*()`` is the exclusive start of the following period, so the
    period-edge semantics are applied symmetrically:

    * ``<=`` (``lte``) and the legacy inclusive alias ``before`` become the
      strict ``lt`` — a row exactly on the next period's first instant stays
      outside the period.
    * ``>`` (``gt``) and the legacy alias ``after`` become the inclusive
      ``gte`` — a row exactly on that instant is unambiguously after the
      period, so it must not be dropped.

    Every other operator is returned unchanged. This is the P-6 resolution:
    no data loss at the period edge, and the bound stays minute-ticked.

    The natural spellings are ``< endOfX()`` and ``>= endOfX()``; the
    inclusive upper-bound and strict lower-bound spellings are deliberately
    mapped onto the identical comparison, so both forms select the same set.
    """
    if bound.exclusive_end:
        if op in ("lte", "before"):
            return "lt"
        if op in ("gt", "after"):
            return "gte"
    return op
