"""The CSV import run report: one JSON object in ``Import.error_message``.

Shape of a stored report::

    {"counts": {"created": 0, "updated": 0, "unchanged": 0, "failed": 0},
     "errors": [{"row_number": 1, "reason": "..."}]}

This module is the single place that knows that shape. Writers build it through
``build_report``/``serialize_report``; readers go through ``parse_report``, which
also understands the legacy shape (a bare JSON array of error entries, written
before the report object existed) and never raises on a plain-text message.

``report_summary`` produces the bounded projection the list endpoint returns:
four counters plus an error *count*, so a run with a hundred thousand failures
does not ship its whole error list to every list request. The detail endpoint
returns the stored value unchanged.
"""

import json

#: The four counters every report carries, in the order they are serialized.
REPORT_COUNTERS = ("created", "updated", "unchanged", "failed")

#: How much of a plain-text message the list projection keeps.
SUMMARY_MESSAGE_MAX_LEN = 200


class ReportShapeError(ValueError):
    """A report could not be built: a counter is negative or not an integer."""


def build_report(counts: dict, errors: list) -> dict:
    """Assemble a report object with all four counters.

    Missing counters default to ``0`` so a caller only has to pass what it
    counted. A negative or non-integer counter is a programming error, not a
    report: it raises ``ReportShapeError`` instead of being coerced.
    """
    normalized: dict[str, int] = {}
    for name in REPORT_COUNTERS:
        value = counts.get(name, 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ReportShapeError(
                f"report counter '{name}' must be a non-negative integer, got {value!r}"
            )
        normalized[name] = value
    return {"counts": normalized, "errors": list(errors)}


def serialize_report(report: dict) -> str:
    """Serialize a report for the ``Import.error_message`` Text column.

    ``build_report`` fixes the key order, so plain ``json.dumps`` is
    deterministic; ``ensure_ascii=False`` keeps non-ASCII reasons readable.
    """
    return json.dumps(report, ensure_ascii=False)


def parse_report(value) -> dict:
    """Read any stored ``error_message`` value into the report shape.

    Returns ``{"counts", "errors", "legacy", "raw"}``:

    * a report object → its ``counts`` (or ``None`` when absent) and its
      ``errors`` list, ``legacy=False``, ``raw=None``;
    * a bare JSON array (the pre-report format) → ``counts=None``, the array as
      ``errors``, ``legacy=True``, ``raw=None``;
    * a plain-text message, broken JSON, ``None`` or an empty value →
      ``counts=None``, ``errors=[]``, ``legacy=True``, ``raw=value``.

    Never raises: this runs on request paths where a historical or hand-edited
    value must not turn a read into a 500.
    """
    empty = {"counts": None, "errors": [], "legacy": True, "raw": value}
    if value is None:
        return empty

    if isinstance(value, dict):
        parsed = value
    else:
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return empty

    if isinstance(parsed, dict):
        errors = parsed.get("errors")
        return {
            "counts": parsed.get("counts"),
            "errors": errors if isinstance(errors, list) else [],
            "legacy": False,
            "raw": None,
        }
    if isinstance(parsed, list):
        return {"counts": None, "errors": parsed, "legacy": True, "raw": None}
    return empty


def _as_report(value) -> dict:
    """Return an already-parsed report unchanged, otherwise parse the value.

    ``report_summary`` is documented to accept either the stored value or a
    ``parse_report`` result, so the parse result must be recognisable by its own
    key set — parsing it a second time would read its ``counts``/``errors``
    instead of the message it was built from.
    """
    if isinstance(value, dict) and {"counts", "errors", "legacy", "raw"} <= set(value):
        return value
    return parse_report(value)


def report_summary(report_or_value) -> dict:
    """Project a stored report to what the list endpoint may ship.

    ``{"counts": <dict|None>, "error_count": <int>}`` — the size of this object
    does not depend on how many rows the run touched. When the stored value is
    not a report at all (a plain-text message, broken JSON), the projection also
    carries ``"message"`` with the beginning of that text, so the list keeps the
    fact that the run ended with a message instead of silently dropping it.

    Accepts either the stored value (``str | None``) or a ``parse_report``
    result.
    """
    report = _as_report(report_or_value)
    summary = {"counts": report["counts"], "error_count": len(report["errors"])}
    if report["counts"] is None and not report["errors"]:
        raw = report["raw"]
        summary["message"] = (
            raw[:SUMMARY_MESSAGE_MAX_LEN] if isinstance(raw, str) else None
        )
    return summary
