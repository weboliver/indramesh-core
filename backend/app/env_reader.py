"""Tolerant integer readers for the pool-wait variables (standard library only).

Deliberately outside ``app.db`` — importing that package builds the engine, which
is precisely what the reader must precede — and outside ``app.config`` — importing
that module instantiates ``AppSettings`` and validates the GraphQL timeout pair,
which would make every maintenance verb (``purge-cache`` included) depend on the
GraphQL settings.

This module runs in every entrypoint *before* either of those is imported, so it
imports nothing but the standard library.
"""

from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)


def read_positive_int_env(name: str, default: int) -> int:
    """Return the positive integer in ``name``, or ``default`` with one warning.

    An absent variable returns ``default`` silently — that is the only quiet path.
    An empty or whitespace-only value, a non-numeric value, and a zero or negative
    value all return ``default`` after one warning that names the variable: an
    operator typo must never crash a start (a bare ``int()`` raises a ``ValueError``
    without the name) and must never silently turn every contended checkout into a
    ``503`` (``0``).
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    text = str(raw).strip()
    if not text:
        logger.warning("%s is empty; using %d", name, default)
        return default
    try:
        value = int(text)
    except (TypeError, ValueError):
        logger.warning("%s=%r is not an integer; using %d", name, raw, default)
        return default
    if value < 1:
        logger.warning("%s=%d is not a positive wait; using %d", name, value, default)
        return default
    return value
