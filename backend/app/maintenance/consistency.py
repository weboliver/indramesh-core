"""Data-consistency sweep (CONS-01): **dry run by default**.

``python -m app.maintenance check-consistency`` inventories every registered
consistency category, reports what it found and what it would delete, and only
``--apply`` removes rows. One category is applicable per registry entry: an
*applicable* category can be repaired; a *report-only* category is inventoried
and rendered but never modified.

Every category runs the same three phases (:class:`Category`):

1. ``inventory`` reads the candidates from their real store into an
   :class:`InventoryResult` (candidates, population, evidence).
2. :func:`decide` is a **pure** function — no clock, no I/O — that applies the
   grace window and the two safety brakes (absolute count, share of the
   population) and returns the surviving candidates or a fixed refusal reason.
   Tests can therefore pin every brake without a database.
3. ``repair`` is called only with ``--apply``, only for an applicable category
   and only when no brake fired. It returns three lists of ids — deleted,
   failed, skipped — one element per candidate it actually visited.

A category that cannot be read is reported ``unreadable`` and makes the run exit
``1``: a read that never happened is not evidence of a clean store. A category
whose repair raises reports every candidate as failed and logs the attempted
ids — a repair may have committed a prefix of them before it raised — so an
applied run can never answer ``0`` after its repair raised; a repair that raises
although it had no candidate leaves the category ``unreadable``, never ``clean``.
The report carries a fixed ``REASON_*``/``STATE_*`` vocabulary and the exception
*class* only — never an exception message, SQL or a credential.

Exit codes: ``0`` clean, ``1`` at least one applicable finding in a dry run or a
refused/unreadable applicable category, ``2`` the run itself failed. A
report-only category never moves the exit code.

The sample of ids in the report is capped at :data:`SAMPLE_ID_LIMIT` and the
complete deleted-id list is emitted as batched structured log records
(:data:`DELETED_IDS_LOG_BATCH` ids each), so no log value reaches the pipeline's
per-value char cap.

Cost of the blob categories: :func:`_load_bucket_listing` materialises one
``key -> mtime`` mapping and :func:`_load_blob_reference_keys` one set of every
``object_files.storage_key``. At 1M attachments that is two full collections in
the worker; both are bounded in effect by ``max_orphans`` on the candidate side,
and the paged/streaming redesign is a recorded deferral to Phase 331.1
(PERF-INV-01). Do not build it here.
"""

from __future__ import annotations

import json
import logging
import math
import os
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.config import storage_settings
from app.db import get_maintenance_database_url
from app.db.opensearch import get_opensearch
from app.db.roles import (
    ORPHANED_SEQUENCE_LOCK_TIMEOUT,
    count_orphaned_translations,
    drop_keygen_sequences,
    list_orphaned_keygen_sequences,
)
from app.models.index_outbox import IndexOutbox, IndexOutboxStatus
from app.models.object import Object
from app.models.object_file import ObjectFile
from app.models.record_permission import RecordPermission
from app.models.schema import Schema
from app.services.record_permission_service import (
    delete_orphaned_record_permission,
    list_orphaned_record_permissions,
)
from app.services.search_service import delete_index, list_orphaned_schema_indices
from app.services.storage_client import get_storage_client

logger = logging.getLogger(__name__)

EXIT_CLEAN = 0
"""Nothing to report and nothing refused."""

EXIT_FINDINGS = 1
"""A dry run found candidates, or an applicable category was refused/unreadable,
or a repair left a candidate behind."""

EXIT_FAILED = 2
"""The run itself failed; nothing is reported as clean."""

REASON_MAX_ORPHANS = "max_orphans"
"""The category's candidate count exceeded the absolute ceiling."""

REASON_MAX_SHARE = "max_share"
"""The category's candidate count exceeded its share of the population."""

REASON_UNREADABLE = "unreadable"
"""The category could not be inventoried; it is never reported as clean."""

REASON_BUCKET_ROOT_MISSING = "bucket_root_missing"
"""The storage bucket root is absent — never an empty, consistent bucket."""

REASON_OWNER_IDENTITY_UNAVAILABLE = "owner_identity_unavailable"
"""A repair needed the owner identity and could not build it (D-10)."""

REASON_SEARCH_UNAVAILABLE = "search_unavailable"
"""The search cluster could not be listed — the index category is unreadable."""

REASON_SEARCH_CLUSTER_SHARED = "search_cluster_shared"
"""The database accounts for no schema but the cluster lists indices (T-330-07)."""


STATE_CLEAN = "clean"
STATE_FINDINGS = "findings"
STATE_REFUSED = "refused"
STATE_UNREADABLE = "unreadable"

DEFAULT_GRACE_HOURS = 24
DEFAULT_MAX_ORPHANS = 1000
DEFAULT_MAX_SHARE_PERCENT = 20
DEFAULT_SWEEP_INTERVAL_HOURS = 24
"""Hourly distance between two scheduled sweeps (CONSISTENCY_SWEEP_INTERVAL_HOURS)."""

SWEEP_INTERVAL_MIN_HOURS = 1
SWEEP_INTERVAL_MAX_HOURS = 168
"""Accepted range for the interval: one hour up to one week."""

SAMPLE_ID_LIMIT = 10
"""Ids rendered per category in the report.

D-09's "e.g. the first 100" would put up to six categories x 100 ids x ~40
characters into one ``report_text`` value; ``app/logging/processors.py`` caps
every log value at ``MAX_MESSAGE_CHARS`` (8192), so such a report would be
truncated and ``--json`` would stop being parseable exactly when there are
findings. Ten ids keep the worst case far below the cap.
"""

DELETED_IDS_LOG_BATCH = 100
"""Ids per ``deleted_ids`` log record.

One record holding 1000 UUIDs (~40 KB) would lose most of them to the same
per-value cap; batches of 100 (~4 KB) stay below it.
"""

CATEGORY_RECORD_PERMISSIONS = "record_permissions"
"""Record-permission rows whose record row no longer exists (D-05/D-06)."""

CATEGORY_KEYLESS_OBJECTS = "keyless_objects"
"""Objects without a key — reported only; never minted, never deleted (D-07)."""

CATEGORY_STORED_FILES = "stored_files"
"""Blobs in the bucket that no ``object_files`` row references (D-18)."""

CATEGORY_MISSING_BLOBS = "missing_blobs"
"""``object_files`` rows whose blob is absent — reported only (D-08)."""

CATEGORY_SEARCH_INDICES = "search_indices"
"""``objects_<uuid>`` search indices whose schema no longer exists (D-13)."""

CATEGORY_KEYGEN_SEQUENCES = "keygen_sequences"
"""``keygen_seq_<uuid>`` sequences whose schema no longer exists (D-13)."""

CATEGORY_ORPHANED_TRANSLATIONS = "orphaned_translations"
"""Orphaned translation rows, counted per code — reported only (D-14/D-15)."""

CATEGORY_OUTBOX_BACKLOG = "index_outbox_backlog"
"""Index-outbox rows stuck, dead-lettered or past retention — reported only."""


class CategoryUnreadable(Exception):
    """A category could not be inventoried, with one fixed ``REASON_*`` value.

    Distinct from the generic failure path (which reports
    :data:`REASON_UNREADABLE`): a category that knows *why* it could not read —
    an absent bucket root, an unreachable search cluster — says so, so the
    operator can act on the reason instead of a bare class name.

    ``detail`` carries the evidence the operator needs beyond the reason (a
    partially read category names the codes it could not read); the run merges
    it into the category's ``detail`` unchanged.
    """

    def __init__(self, reason: str, detail: dict | None = None):
        super().__init__(reason)
        self.reason = reason
        self.detail = dict(detail or {})



@dataclass(frozen=True)
class ConsistencyConfig:
    """The brake values, read per run so a changed ENV takes effect immediately.

    ``sweep_interval_hours`` names the fourth variable of the surface so one
    dataclass carries every ``CONSISTENCY_*`` name, but it is *not* what the
    scheduler reads: the interval is read once at job registration and needs a
    worker restart, while the three brakes are read per run. ``from_env``
    therefore parses it tolerantly — a typo must never turn an operator's
    ``check-consistency`` run into exit 2 for a value that run does not use.
    """

    grace_hours: int = DEFAULT_GRACE_HOURS
    max_orphans: int = DEFAULT_MAX_ORPHANS
    max_share_percent: int = DEFAULT_MAX_SHARE_PERCENT
    sweep_interval_hours: int = DEFAULT_SWEEP_INTERVAL_HOURS

    @classmethod
    def from_env(cls, env: dict | None = None) -> "ConsistencyConfig":
        source = os.environ if env is None else env
        return cls(
            # 0 is legal on purpose: it disables the age brake so a disposable
            # target can prove the apply path without touching file mtimes.
            grace_hours=_env_int(
                source, "CONSISTENCY_GRACE_HOURS", DEFAULT_GRACE_HOURS, 0, 8760
            ),
            max_orphans=_env_int(
                source, "CONSISTENCY_MAX_ORPHANS", DEFAULT_MAX_ORPHANS, 1, 1_000_000
            ),
            max_share_percent=_env_int(
                source,
                "CONSISTENCY_MAX_SHARE_PERCENT",
                DEFAULT_MAX_SHARE_PERCENT,
                1,
                100,
            ),
            # Tolerant by design: the interval only decides when the worker
            # registers the next run, never whether a run may delete.
            sweep_interval_hours=_env_int_or_default(
                source,
                "CONSISTENCY_SWEEP_INTERVAL_HOURS",
                DEFAULT_SWEEP_INTERVAL_HOURS,
                SWEEP_INTERVAL_MIN_HOURS,
                SWEEP_INTERVAL_MAX_HOURS,
            ),
        )


def _env_int(env, name: str, default: int, minimum: int, maximum: int) -> int:
    """Read one bounded integer from the environment, failing closed.

    Copied from ``app/logging/task_log.py`` (the original helper is private
    there; importing a private name across modules would couple two unrelated
    components). The messages are reproduced verbatim.
    """
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ValueError(
            f"{name} must be an integer between {minimum} and {maximum}"
        ) from None
    if value < minimum or value > maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def _env_int_or_default(env, name: str, default: int, minimum: int, maximum: int) -> int:
    """Read one bounded integer, falling back to ``default`` on a bad value.

    Used for the sweep interval only: the interval decides *when* the worker
    next runs the sweep, so a typo must not disable the scheduler at start or
    fail an unrelated CLI run. A bad brake value still fails closed through
    :func:`_env_int`.
    """
    try:
        return _env_int(env, name, default, minimum, maximum)
    except ValueError:
        return default


def sweep_interval_hours(env=None) -> int:
    """Hourly distance between two scheduled sweeps, read at registration.

    Returns ``CONSISTENCY_SWEEP_INTERVAL_HOURS`` bounded to
    :data:`SWEEP_INTERVAL_MIN_HOURS`–:data:`SWEEP_INTERVAL_MAX_HOURS`, defaulting
    to :data:`DEFAULT_SWEEP_INTERVAL_HOURS`. Strict on purpose: the caller
    (``consistency_sweep_job_spec``) catches :class:`ValueError` and logs one
    warning with the default, so a bad value is visible instead of silent.

    Read once when the worker registers the job — unlike the three brake
    values, which every run reads from the process environment — so a changed
    interval takes effect only after a worker restart.
    """
    source = os.environ if env is None else env
    return _env_int(
        source,
        "CONSISTENCY_SWEEP_INTERVAL_HOURS",
        DEFAULT_SWEEP_INTERVAL_HOURS,
        SWEEP_INTERVAL_MIN_HOURS,
        SWEEP_INTERVAL_MAX_HOURS,
    )


@dataclass(frozen=True)
class Entry:
    """One candidate.

    ``kind`` carries the sub-type a repair needs (for the record-permission
    category the ``record_entity_type``); a category that needs none leaves it
    ``None``. ``age_hours`` is set by a category that measures age.
    """

    id: str
    age_hours: float | None = None
    kind: str | None = None


@dataclass(frozen=True)
class InventoryResult:
    """What one category's inventory found, plus the evidence the report shows.

    ``count`` is the reported candidate count for a category whose candidates
    are not an entry list (the two count-only kinds). ``None`` means "count the
    entries"; a non-``None`` value is what the report renders and what the state
    decision follows, so a count-only category can never render ``clean`` beside
    a non-zero count.
    """

    entries: list[Entry]
    population: int
    detail: dict
    count: int | None = None


@dataclass(frozen=True)
class Decision:
    """The pure outcome of applying the brakes to an inventory."""

    candidates: tuple[Entry, ...]
    refused_reason: str | None
    detail: dict


@dataclass(frozen=True)
class RunContext:
    """Everything a category needs, built once per run.

    ``cache`` lets several categories share one expensive read (the bucket
    listing) without mutating this frozen dataclass. A repair may also record
    evidence that is not an id list under ``repair_detail:<category>``;
    :func:`_run_category` merges it into the category's ``detail`` after a repair
    that returned normally.
    """

    session_maker: Callable
    config: ConsistencyConfig
    now: datetime
    cache: dict[str, object] = field(default_factory=dict)


Inventory = Callable[[RunContext], Awaitable[InventoryResult]]
Repair = Callable[
    [RunContext, list[Entry]], Awaitable[tuple[list[str], list[str], list[str]]]
]


@dataclass(frozen=True)
class Category:
    """One consistency category: inventory, decide (shared), repair.

    ``repair`` returns exactly ``(deleted_ids, failed_ids, skipped_ids)`` —
    three lists of ids, one element per candidate the repair actually visited.
    """

    name: str
    applicable: bool
    uses_age: bool
    inventory: Inventory
    repair: Repair


def decide(
    entries, *, config: ConsistencyConfig, population: int, uses_age: bool
) -> Decision:
    """Apply the grace window and both brakes — pure, no clock, no I/O.

    An entry is eligible when it carries an age strictly greater than the grace
    value (or when the category does not measure age). The absolute ceiling
    refuses above ``max_orphans``; the share ceiling refuses when the eligible
    count exceeds ``max_share_percent`` of the population. A refusal empties the
    candidate tuple: nothing may be deleted after a brake fired.
    """
    if uses_age:
        eligible = [
            entry
            for entry in entries
            if entry.age_hours is not None and entry.age_hours > config.grace_hours
        ]
    else:
        eligible = list(entries)
    detail = {
        "limit": config.max_orphans,
        "candidates": len(eligible),
        "population": population,
    }
    if len(eligible) > config.max_orphans:
        return Decision((), REASON_MAX_ORPHANS, detail)
    if population > 0 and len(eligible) * 100 > population * config.max_share_percent:
        detail = dict(detail, limit=config.max_share_percent)
        return Decision((), REASON_MAX_SHARE, detail)
    return Decision(tuple(sorted(eligible, key=lambda entry: entry.id)), None, detail)


def _reported_candidates(inventory_result: InventoryResult, decision: Decision) -> int:
    """The ONE candidate count the report and the state decision both use.

    A refusal empties ``decision.candidates`` (that is its contract), so the
    length alone would render ``refused — 0 candidate(s)`` and hide the number
    that tripped the brake. The refusal branch therefore reads the count the
    decision recorded — and it stays first, so a refused category always renders
    the count that caused the refusal even when the inventory also carried a
    ``count`` (a report-only category is never decided against brakes anyway).
    Every other category reports ``inventory_result.count`` when the inventory
    set one (the count-only kinds) and the candidate length otherwise; the
    rendered count and the state come from this one value and can never
    disagree.
    """
    if decision.refused_reason is not None:
        return decision.detail["candidates"]
    if inventory_result.count is not None:
        return inventory_result.count
    return len(decision.candidates)


def _error_class(exc: BaseException) -> str:
    """The class that actually failed.

    A category wraps the store's exception with ``raise CategoryUnreadable(...)
    from exc`` so the operator learns the cause (an HTTP error from the search
    cluster, a driver error from the bucket) instead of the wrapper's name.
    """
    cause = exc.__cause__
    return type(cause if cause is not None else exc).__name__


def _log_ids(
    category: str, field_name: str, message: str, ids: list[str]
) -> None:
    """Log one id list in bounded batches, sorted.

    ``field_name`` is the record key the consumer reads (``deleted_ids`` for a
    confirmed deletion, ``attempted_ids`` for a repair that raised before it
    confirmed anything): keeping the batching identical guarantees the same
    per-value char cap applies to both.
    """
    ordered = sorted(ids)
    batches = math.ceil(len(ordered) / DELETED_IDS_LOG_BATCH) if ordered else 0
    for index in range(batches):
        batch = ordered[index * DELETED_IDS_LOG_BATCH : (index + 1) * DELETED_IDS_LOG_BATCH]
        logger.info(
            message,
            extra={
                "command": "check-consistency",
                # `category` is a pre-bound logging field (it carries the
                # pipeline's own "app"/"db" value and wins over `extra`), so the
                # sweep category rides a distinct key that survives into the
                # JSON record.
                "sweep_category": category,
                field_name: batch,
                "batch": index,
                "batches": batches,
            },
        )


def _log_deleted_ids(category: str, deleted_ids: list[str]) -> None:
    """Log the complete deleted-id list in bounded batches, sorted."""
    _log_ids(
        category,
        "deleted_ids",
        "consistency sweep deleted ids",
        deleted_ids,
    )


def _log_attempted_ids(category: str, attempted_ids: list[str]) -> None:
    """Log what a raising repair was asked to delete.

    A repair that raised cannot name what it had already committed, so the
    complete candidate list is logged instead: it is a superset of anything the
    repair deleted, and CONS-02's "every deleted id is logged" holds for this
    path without inventing a number the run cannot know.
    """
    _log_ids(
        category,
        "attempted_ids",
        "consistency sweep repair raised; it was asked to delete these ids",
        attempted_ids,
    )


async def _inventory_record_permissions(ctx: RunContext) -> InventoryResult:
    """Inventory record-permission rows whose record row no longer exists."""
    async with ctx.session_maker() as db:
        pairs, unknown = await list_orphaned_record_permissions(db)
        population = (
            await db.execute(select(func.count()).select_from(RecordPermission))
        ).scalar_one()
    entries = [
        Entry(id=str(permission_id), kind=entity_type)
        for entity_type, permission_id in pairs
    ]
    return InventoryResult(
        entries=entries,
        population=int(population),
        # Sorted at construction: a GROUP BY/ORDER BY-less read hands the rows
        # over in whatever order the planner produced, and the report must not
        # depend on that (deterministic JSON).
        detail={"unknown_entity_types": dict(sorted(unknown.items()))},
    )


async def _repair_record_permissions(
    ctx: RunContext, entries: list[Entry]
) -> tuple[list[str], list[str], list[str]]:
    """Delete the orphaned record-permission rows of this run's candidates.

    ``delete_orphaned_record_permission()`` commits per candidate, so a row this
    loop already deleted stays deleted. The loop must therefore return its three
    lists instead of letting a later failure escape: a raise would lose the
    confirmed deletions from the report and from the task log (CONS-02). A
    candidate whose statement failed is rolled back so the next one still runs;
    when even the rollback fails the session is unusable, and this candidate plus
    every remaining one is reported failed — they were not deleted.
    """
    deleted: list[str] = []
    failed: list[str] = []
    skipped: list[str] = []
    async with ctx.session_maker() as db:
        for index, entry in enumerate(entries):
            try:
                removed = await delete_orphaned_record_permission(
                    db, entry.kind, uuid.UUID(entry.id)
                )
            except Exception:
                # The repair shares one session across candidates: a failed
                # statement leaves the transaction aborted, so without this
                # rollback every following candidate would fail too and the
                # per-row success/failure count would be wrong (D-10).
                try:
                    await db.rollback()
                except Exception:
                    # A lost connection also breaks the rollback. Returning
                    # normally is what keeps the rows already committed above in
                    # `deleted` (and in the deleted-id log): nothing after this
                    # point can be deleted, so the rest is reported failed.
                    failed.extend(item.id for item in entries[index:])
                    break
                failed.append(entry.id)
                continue
            if removed:
                deleted.append(entry.id)
            else:
                # Neither a success nor a failure: the row was already gone or
                # its record reappeared. The repair records it, not the caller.
                skipped.append(entry.id)
    return deleted, failed, skipped


async def _inventory_keyless_objects(ctx: RunContext) -> InventoryResult:
    """Inventory Objects without a key — read-only evidence for D-07."""
    async with ctx.session_maker() as db:
        object_ids = (
            await db.execute(select(Object.id).where(Object.key.is_(None)))
        ).scalars().all()
        population = (
            await db.execute(select(func.count()).select_from(Object))
        ).scalar_one()
    return InventoryResult(
        entries=[Entry(id=str(object_id)) for object_id in object_ids],
        population=int(population),
        detail={},
    )


async def _repair_keyless_objects(
    ctx: RunContext, entries: list[Entry]
) -> tuple[list[str], list[str], list[str]]:
    """D-07: a documented no-op — report-only, never repaired.

    Minting a key would invent an identity that never existed, and deleting the
    Object would be data loss for a cosmetic defect. Neither ever happens here.
    """
    return [], [], []


BLOB_REFERENCE_SOURCES: tuple[str, ...] = ("object_files.storage_key",)
"""The complete inventory of things that reference a blob (D-18).

Exactly one source exists in 1.0.2: ``object_files.storage_key``. A second
reference type (a plugin table, a cached derivative, …) must be added here
deliberately — together with its loading code — before it can protect its blobs
from the sweep. The sweep never guesses a reference: anything not named here is
an orphan by definition, and a missed reference deletes a live file
irrecoverably.
"""

STORAGE_LIST_PAGE_SIZE = 1000
"""Keys per storage LIST page and per ``object_files`` scan batch."""


async def _load_blob_reference_keys(db) -> set[str]:
    """Every referenced storage key, one pass, one set (D-18).

    The single query is what keeps the reference side of the blob check honest:
    the set comes from the registry's one source and from nothing else.
    """
    result = await db.execute(select(ObjectFile.storage_key))
    return set(result.scalars().all())


async def _load_bucket_listing(ctx: RunContext) -> tuple[bool, dict[str, float]]:
    """The bucket's ``key -> mtime`` mapping, paged and memoised for the run.

    The returned mapping is the only materialisation of the bucket in the run and
    its size is the number of attachments; combined with
    :func:`_load_blob_reference_keys`'s set that is **two** full collections in
    the worker at 1M attachments (Research Pitfall 12). Both are bounded in
    effect by ``max_orphans`` on the candidate side, and the paged/streaming
    redesign is a recorded deferral to Phase 331.1 (PERF-INV-01) — do not build
    it here.

    ``bucket_exists`` is returned unchanged: an absent root is a refusal, never
    an empty bucket.
    """
    cached = ctx.cache.get("bucket")
    if cached is not None:
        return cached  # type: ignore[return-value]

    client = get_storage_client()
    bucket = storage_settings.storage_bucket
    keys: dict[str, float] = {}
    bucket_exists = True
    after: str | None = None
    while True:
        page = await client.list_page(
            bucket, after=after, limit=STORAGE_LIST_PAGE_SIZE
        )
        bucket_exists = bool(page.get("bucket_exists", True))
        entries = page.get("keys") or []
        if not bucket_exists:
            break
        for item in entries:
            keys[item["key"]] = float(item["mtime"])
        if not page.get("truncated") or not entries:
            break
        after = entries[-1]["key"]
    listing = (bucket_exists, keys)
    ctx.cache["bucket"] = listing
    return listing


async def _inventory_stored_files(ctx: RunContext) -> InventoryResult:
    """Blobs present in the bucket that no ``object_files`` row references."""
    bucket_exists, listing = await _load_bucket_listing(ctx)
    if not bucket_exists:
        raise CategoryUnreadable(REASON_BUCKET_ROOT_MISSING)
    async with ctx.session_maker() as db:
        references = await _load_blob_reference_keys(db)
    now = ctx.now.timestamp()
    entries = [
        Entry(id=key, age_hours=(now - mtime) / 3600.0)
        for key, mtime in listing.items()
        if key not in references
    ]
    return InventoryResult(
        entries=entries,
        population=len(listing),
        detail={},
    )


async def _repair_stored_files(
    ctx: RunContext, entries: list[Entry]
) -> tuple[list[str], list[str], list[str]]:
    """Delete the referenced-free blobs, re-checking each row right before.

    Safety probe cost: ``object_files.storage_key`` is NOT indexed today (only
    ``object_id`` is), so each re-check is a sequential scan. The probe count is
    bounded by the per-category ceiling (``max_orphans``, default 1000) and the
    candidate count, which is what keeps this acceptable in 1.0.2; a batched
    probe keyed on ``object_id`` or an index on ``storage_key`` is a recorded
    deferral to Phase 331.2 (PERF-FIX-01), not part of this phase.

    A candidate whose row reappeared between inventory and delete is neither a
    success nor a failure: it is recorded in the third (skipped) list and the
    blob is kept — the row owns it again.
    """
    deleted: list[str] = []
    failed: list[str] = []
    skipped: list[str] = []
    client = get_storage_client()
    bucket = storage_settings.storage_bucket
    async with ctx.session_maker() as db:
        for entry in entries:
            referenced = (
                await db.execute(
                    select(ObjectFile.id).where(
                        ObjectFile.storage_key == entry.id
                    )
                )
            ).first()
            if referenced is not None:
                skipped.append(entry.id)
                continue
            try:
                await client.delete(bucket, entry.id)
            except Exception:
                failed.append(entry.id)
            else:
                deleted.append(entry.id)
    return deleted, failed, skipped


async def _inventory_missing_blobs(ctx: RunContext) -> InventoryResult:
    """``object_files`` rows whose blob is absent from the bucket (D-08)."""
    bucket_exists, listing = await _load_bucket_listing(ctx)
    if not bucket_exists:
        raise CategoryUnreadable(REASON_BUCKET_ROOT_MISSING)
    entries: list[Entry] = []
    async with ctx.session_maker() as db:
        population = (
            await db.execute(select(func.count()).select_from(ObjectFile))
        ).scalar_one()
        result = await db.stream(
            select(ObjectFile.id, ObjectFile.storage_key).execution_options(
                yield_per=STORAGE_LIST_PAGE_SIZE
            )
        )
        async for object_file_id, storage_key in result:
            if storage_key not in listing:
                entries.append(Entry(id=str(object_file_id), age_hours=None))
    return InventoryResult(
        entries=entries,
        population=int(population),
        detail={},
    )


async def _repair_missing_blobs(
    ctx: RunContext, entries: list[Entry]
) -> tuple[list[str], list[str], list[str]]:
    """D-08: a documented no-op — nothing can restore a missing blob here.

    A blob that is gone cannot be recreated from its metadata row; the repair
    would have to invent content. The inverse check stays report-only forever.
    """
    return [], [], []


async def _runtime_engine(db):
    """The engine behind the application session (the runtime identity, D-08).

    The inventory paths read ``pg_class``, ``public.schemas`` and the outbox with
    the DML-only runtime identity: a read needs no owner rights, so the worker's
    daily run never builds a DDL engine (Phase 322 D-08).
    """
    return (await db.connection()).engine


async def _count_schemas(db) -> int:
    """Live schema rows — the denominator the index and sequence checks share."""
    return int(
        (await db.execute(select(func.count()).select_from(Schema))).scalar_one()
    )


async def _inventory_search_indices(ctx: RunContext) -> InventoryResult:
    """``objects_<uuid>`` indices whose schema row no longer exists (D-13).

    The schema count is read first: a database that accounts for no schema while
    the cluster lists indices is looking at someone else's cluster, and deleting
    there would be one-way damage (T-330-07, ``search_cluster_shared``).

    An index whose ``creation_date`` is missing or unparsable is never a
    candidate — its age is unknown, so the grace window cannot admit it — and is
    counted in ``detail["age_unknown"]`` so the operator sees the blind spot.
    """
    async with ctx.session_maker() as db:
        schema_count = await _count_schemas(db)
        try:
            orphaned = await list_orphaned_schema_indices(db)
        except Exception as exc:
            raise CategoryUnreadable(REASON_SEARCH_UNAVAILABLE) from exc
        if not orphaned:
            # Nothing to age-check: never turn an empty candidate list into a
            # cluster read that can fail and make a clean category unreadable.
            return InventoryResult(
                entries=[],
                population=schema_count,
                detail={"age_unknown": 0},
            )
        if schema_count == 0:
            raise CategoryUnreadable(REASON_SEARCH_CLUSTER_SHARED)
        try:
            client = await get_opensearch()
            settings = await client.indices.get_settings(
                index="objects_*", name="index.creation_date"
            )
        except Exception as exc:
            raise CategoryUnreadable(REASON_SEARCH_UNAVAILABLE) from exc

    now_milliseconds = ctx.now.timestamp() * 1000.0
    entries: list[Entry] = []
    age_unknown = 0
    for schema_id in orphaned:
        block = (settings or {}).get(f"objects_{schema_id}") or {}
        raw_created = (
            (block.get("settings") or {}).get("index", {}).get("creation_date")
        )
        try:
            created_milliseconds = float(raw_created)
        except (TypeError, ValueError):
            age_unknown += 1
            continue
        entries.append(
            Entry(
                id=str(schema_id),
                age_hours=(now_milliseconds - created_milliseconds) / 3_600_000.0,
            )
        )
    return InventoryResult(
        entries=entries,
        population=len(orphaned) + schema_count,
        detail={"age_unknown": age_unknown},
    )


async def _repair_search_indices(
    ctx: RunContext, entries: list[Entry]
) -> tuple[list[str], list[str], list[str]]:
    """Delete the orphaned indices, re-checking each schema row right before.

    The re-check is the same rule the blob and permission repairs apply: a schema
    that reappeared between inventory and delete owns its index again, so the id
    lands in the third (skipped) list and no index is deleted. A failed delete is
    counted, never raised, so one unreachable index cannot hide the others.
    """
    deleted: list[str] = []
    failed: list[str] = []
    skipped: list[str] = []
    async with ctx.session_maker() as db:
        for entry in entries:
            schema_id = uuid.UUID(entry.id)
            live = (
                await db.execute(select(Schema.id).where(Schema.id == schema_id))
            ).first()
            if live is not None:
                skipped.append(entry.id)
                continue
            try:
                await delete_index(schema_id)
            except Exception:
                failed.append(entry.id)
            else:
                deleted.append(entry.id)
    return deleted, failed, skipped


async def _inventory_keygen_sequences(ctx: RunContext) -> InventoryResult:
    """``keygen_seq_<uuid>`` sequences whose schema row no longer exists (D-13).

    The read runs on the runtime engine: ``pg_class`` and ``public.schemas`` are
    readable by the DML-only identity, so the daily worker run never calls
    :func:`get_maintenance_database_url()` (Phase 322 D-08). ``max_orphans + 1``
    is requested so the absolute ceiling can see one candidate beyond it.
    """
    async with ctx.session_maker() as db:
        engine = await _runtime_engine(db)
        names = await list_orphaned_keygen_sequences(
            engine, limit=ctx.config.max_orphans + 1
        )
        schema_count = await _count_schemas(db)
    return InventoryResult(
        entries=[Entry(id=name, age_hours=None) for name in names],
        population=len(names) + schema_count,
        detail={},
    )


async def _repair_keygen_sequences(
    ctx: RunContext, entries: list[Entry]
) -> tuple[list[str], list[str], list[str]]:
    """Drop the still-orphaned sequences through the owner identity (D-10).

    This is the only place in the module that builds a DDL engine, and it is
    reached only from ``--apply`` on the CLI: the daily sweep job passes
    ``apply_only`` naming the blob and index categories, so the worker never
    reaches this repair (Phase 322 D-08). The engine is built from
    :func:`get_maintenance_database_url()` and disposed in a ``finally``.

    A failure anywhere on this path leaves the transaction uncommitted, so no
    ``DROP`` survives; every requested name is then reported failed and the
    category records :data:`REASON_OWNER_IDENTITY_UNAVAILABLE`, which is the
    fixed vocabulary's word for "the owner-identity DDL path could not run". No
    other category is touched and nothing is raised (D-10). A name the re-check
    did not confirm as an orphan is skipped, not deleted: its schema reappeared.
    """
    requested = [entry.id for entry in entries]
    if not requested:
        return [], [], []
    deleted: list[str] = []
    failed: list[str] = []
    skipped: list[str] = []
    engine = None
    try:
        engine = create_async_engine(
            get_maintenance_database_url(), poolclass=NullPool, hide_parameters=True
        )
        async with engine.begin() as conn:
            await conn.execute(
                text("SELECT set_config('lock_timeout', :timeout, true)"),
                {"timeout": ORPHANED_SEQUENCE_LOCK_TIMEOUT},
            )
            confirmed = await drop_keygen_sequences(conn, requested)
    except Exception:
        failed.extend(requested)
        ctx.cache[f"repair_detail:{CATEGORY_KEYGEN_SEQUENCES}"] = {
            "reason": REASON_OWNER_IDENTITY_UNAVAILABLE
        }
    else:
        confirmed_set = set(confirmed)
        deleted.extend(confirmed)
        skipped.extend(name for name in requested if name not in confirmed_set)
    finally:
        if engine is not None:
            try:
                await engine.dispose()
            except Exception:  # disposal never decides the category's outcome
                logger.warning(
                    "consistency sweep could not dispose the maintenance engine",
                    extra={
                        "command": "check-consistency",
                        "category": CATEGORY_KEYGEN_SEQUENCES,
                    },
                )
    return deleted, failed, skipped


async def _inventory_orphaned_translations(ctx: RunContext) -> InventoryResult:
    """Count the orphaned translation rows per code; delete nothing (D-14/D-15).

    The count runs on the runtime engine against the very predicates the deploy
    step deletes with, so the report can never describe a different set than that
    step removes. ``population`` stays ``0`` by design: D-02 names no denominator
    for a count-only category, and a report-only category is never ceiling-checked
    — the value is inert here rather than invented.

    A code whose count could not be read is carried as ``None`` in
    ``detail["per_code"]`` and named in ``detail["unreadable_codes"]``; the
    category is then ``unreadable``, never ``clean``. The deploy step may skip
    that read (it deletes less); the report may not turn it into a clean state.
    """
    async with ctx.session_maker() as db:
        engine = await _runtime_engine(db)
        counts = await count_orphaned_translations(engine)
    per_code = dict(sorted(counts.items()))
    unreadable_codes = sorted(
        code for code, count in per_code.items() if count is None
    )
    detail = {"per_code": per_code, "unreadable_codes": unreadable_codes}
    if unreadable_codes:
        raise CategoryUnreadable(REASON_UNREADABLE, detail)
    return InventoryResult(
        entries=[],
        population=0,
        count=sum(count for count in per_code.values() if count is not None),
        detail=detail,
    )


async def _repair_orphaned_translations(
    ctx: RunContext, entries: list[Entry]
) -> tuple[list[str], list[str], list[str]]:
    """D-14/D-15: a documented no-op — the deploy step stays the only deleter.

    The deploy-time cleanup owns the deletion (with its own budget and timeouts);
    duplicating it here would give one dataset two destructive paths with two
    different sets of brakes. The sweep counts and reports, and deletes nothing.
    """
    return [], [], []


OUTBOX_BACKLOG_COOLDOWN_MINUTES = 2
"""Stuck threshold, mirroring ``app.worker.outbox_sweeper_job``'s cooldown."""

OUTBOX_BACKLOG_MAX_ATTEMPTS = 10
"""Dead-letter boundary, mirroring ``app.worker.outbox_sweeper_job``."""

OUTBOX_DONE_RETENTION_HOURS = 24
"""D-14: DONE rows older than this are reported, never purged here.

The horizon is the sweep's own reporting constant: nothing consumes it
destructively. Phase 331.2 (PERF-FIX-01) owns the purge of old DONE rows.
"""


async def _count_outbox_backlog(db, now: datetime) -> dict[str, int]:
    """Four **disjoint** outbox buckets, counted against one clock.

    Disjoint by construction, so the category's candidate count is their sum and
    never counts a row twice: ``stuck`` and ``dead_letter`` split the
    PENDING/ENQUEUED rows at the attempt boundary, ``failed`` is its own status,
    and ``done_past_retention`` is DONE only.
    """
    utc_now = now.astimezone(timezone.utc).replace(tzinfo=None)
    cooldown_cutoff = utc_now - timedelta(minutes=OUTBOX_BACKLOG_COOLDOWN_MINUTES)
    retention_cutoff = utc_now - timedelta(hours=OUTBOX_DONE_RETENTION_HOURS)
    active = (IndexOutboxStatus.PENDING.value, IndexOutboxStatus.ENQUEUED.value)

    async def _count(*conditions) -> int:
        return int(
            (
                await db.execute(
                    select(func.count()).select_from(IndexOutbox).where(*conditions)
                )
            ).scalar_one()
        )

    return {
        "stuck": await _count(
            IndexOutbox.status.in_(active),
            IndexOutbox.created_at < cooldown_cutoff,
            IndexOutbox.attempts < OUTBOX_BACKLOG_MAX_ATTEMPTS,
        ),
        "dead_letter": await _count(
            IndexOutbox.status.in_(active),
            IndexOutbox.created_at < cooldown_cutoff,
            IndexOutbox.attempts >= OUTBOX_BACKLOG_MAX_ATTEMPTS,
        ),
        "failed": await _count(IndexOutbox.status == IndexOutboxStatus.FAILED.value),
        "done_past_retention": await _count(
            IndexOutbox.status == IndexOutboxStatus.DONE.value,
            func.coalesce(IndexOutbox.processed_at, IndexOutbox.created_at)
            < retention_cutoff,
        ),
    }


async def _inventory_outbox_backlog(ctx: RunContext) -> InventoryResult:
    """The outbox backlog, counted per status bucket; delete nothing.

    ``population`` stays ``0`` for the same reason as the translation count: a
    report-only count-only category has no denominator and is never share-checked.
    """
    async with ctx.session_maker() as db:
        counts = await _count_outbox_backlog(db, ctx.now)
    return InventoryResult(
        entries=[],
        population=0,
        count=sum(counts.values()),
        detail=dict(counts),
    )


async def _repair_outbox_backlog(
    ctx: RunContext, entries: list[Entry]
) -> tuple[list[str], list[str], list[str]]:
    """D-14: a documented no-op — the sweeper drives the outbox, not this verb.

    Purging a stuck row would discard the only record of a mutation that never
    reached the index; re-enqueuing it belongs to ``outbox_sweeper_job``. The
    sweep reports the backlog and Phase 331.2 (PERF-FIX-01) owns the DONE purge.
    """
    return [], [], []



REGISTRY: tuple[Category, ...] = (
    Category(
        name=CATEGORY_RECORD_PERMISSIONS,
        applicable=True,
        uses_age=False,
        inventory=_inventory_record_permissions,
        repair=_repair_record_permissions,
    ),
    Category(
        name=CATEGORY_KEYLESS_OBJECTS,
        applicable=False,
        uses_age=False,
        inventory=_inventory_keyless_objects,
        repair=_repair_keyless_objects,
    ),
    Category(
        name=CATEGORY_STORED_FILES,
        applicable=True,
        uses_age=True,
        inventory=_inventory_stored_files,
        repair=_repair_stored_files,
    ),
    Category(
        name=CATEGORY_MISSING_BLOBS,
        applicable=False,
        uses_age=False,
        inventory=_inventory_missing_blobs,
        repair=_repair_missing_blobs,
    ),
    Category(
        name=CATEGORY_SEARCH_INDICES,
        applicable=True,
        uses_age=True,
        inventory=_inventory_search_indices,
        repair=_repair_search_indices,
    ),
    Category(
        name=CATEGORY_KEYGEN_SEQUENCES,
        applicable=True,
        uses_age=False,
        inventory=_inventory_keygen_sequences,
        repair=_repair_keygen_sequences,
    ),
    Category(
        name=CATEGORY_ORPHANED_TRANSLATIONS,
        applicable=False,
        uses_age=False,
        inventory=_inventory_orphaned_translations,
        repair=_repair_orphaned_translations,
    ),
    Category(
        name=CATEGORY_OUTBOX_BACKLOG,
        applicable=False,
        uses_age=False,
        inventory=_inventory_outbox_backlog,
        repair=_repair_outbox_backlog,
    ),
)
"""Every category, in the fixed order the report renders them."""


async def _run_category(
    category: Category,
    ctx: RunContext,
    *,
    apply: bool,
    apply_only: set[str] | None = None,
) -> dict:
    """Inventory, decide and (with ``apply``) repair one category.

    ``apply_only`` narrows **which categories may repair** without narrowing
    what is inventoried or reported: a category outside the set reports its
    candidates with ``deleted``/``failed`` at 0. The scheduled worker job uses
    it so the log carries the counts of every category while only blobs and
    indices are actually deleted.
    """
    entry: dict = {
        "name": category.name,
        "applicable": category.applicable,
        "state": STATE_CLEAN,
        "population": 0,
        "candidates": 0,
        "sample_ids": [],
        "deleted": 0,
        "failed": 0,
        "reason": None,
        "detail": {},
    }
    try:
        inventory_result = await category.inventory(ctx)
    except CategoryUnreadable as exc:
        # The category knows why it could not read. It is still never clean: an
        # applicable unreadable category makes the run exit 1. Any evidence the
        # category collected before failing (a code whose count could not be
        # read) travels with the exception into the report.
        entry["state"] = STATE_UNREADABLE
        entry["reason"] = exc.reason
        entry["detail"] = dict(exc.detail or {})
        entry["detail"]["error_class"] = _error_class(exc)
        return entry
    except Exception as exc:
        entry["state"] = STATE_UNREADABLE
        entry["reason"] = REASON_UNREADABLE
        entry["detail"] = {"error_class": _error_class(exc)}
        return entry

    if category.applicable:
        decision = decide(
            inventory_result.entries,
            config=ctx.config,
            population=inventory_result.population,
            uses_age=category.uses_age,
        )
    else:
        # Report-only: nothing to refuse, nothing to repair.
        decision = Decision(
            tuple(sorted(inventory_result.entries, key=lambda item: item.id)),
            None,
            {},
        )

    candidates = _reported_candidates(inventory_result, decision)
    entry["population"] = inventory_result.population
    entry["candidates"] = candidates
    entry["sample_ids"] = sorted(item.id for item in decision.candidates)[
        :SAMPLE_ID_LIMIT
    ]
    detail = dict(inventory_result.detail or {})
    detail.update(decision.detail)
    entry["detail"] = detail

    if decision.refused_reason is not None:
        entry["state"] = STATE_REFUSED
        entry["reason"] = decision.refused_reason
    elif candidates:
        entry["state"] = STATE_FINDINGS
    else:
        entry["state"] = STATE_CLEAN

    if (
        apply
        and category.applicable
        and decision.refused_reason is None
        and (apply_only is None or category.name in apply_only)
    ):
        try:
            deleted_ids, failed_ids, skipped_ids = await category.repair(
                ctx, list(decision.candidates)
            )
        except Exception as exc:
            # D-16: a repair that raised before returning is a failed category.
            # Every candidate it was asked to delete is reported failed, so the
            # run exits 1 instead of 0. The attempted ids are logged: a repair
            # may have committed a prefix of them (the permission repair commits
            # per row), so CONS-02's "every deleted id is logged" only holds if
            # the complete candidate list reaches the log on this path too.
            entry["deleted"] = 0
            entry["failed"] = len(decision.candidates)
            entry["detail"]["error_class"] = _error_class(exc)
            _log_attempted_ids(
                category.name, [item.id for item in decision.candidates]
            )
            if not decision.candidates:
                # Nothing to delete and the repair still raised: the category
                # could not complete, which is not evidence of a clean store.
                entry["state"] = STATE_UNREADABLE
                entry["reason"] = REASON_UNREADABLE
        else:
            entry["deleted"] = len(deleted_ids)
            entry["failed"] = len(failed_ids)
            # Attempted-only: written solely when the repair returned normally,
            # so a refused category, a dry run and a raising repair carry no
            # value (never their candidate count). No repair writes this field.
            entry["detail"]["skipped"] = len(skipped_ids)
            # A repair that must report evidence beyond its three id lists (a
            # fixed reason such as `owner_identity_unavailable`) leaves it in
            # the run's cache under this key; only a normally-returning repair's
            # evidence is merged, never a raising one's.
            repair_detail = ctx.cache.get(f"repair_detail:{category.name}")
            if isinstance(repair_detail, dict):
                entry["detail"].update(repair_detail)
            _log_deleted_ids(category.name, deleted_ids)
            for failed_id in failed_ids:
                logger.error(
                    "consistency sweep could not delete an id",
                    extra={
                        "command": "check-consistency",
                        "category": category.name,
                        "failed_id": failed_id,
                    },
                )
    return entry


def _summary(categories: list[dict]) -> dict:
    return {
        "applicable_findings": sum(
            entry["candidates"] for entry in categories if entry["applicable"]
        ),
        "report_only_findings": sum(
            entry["candidates"] for entry in categories if not entry["applicable"]
        ),
        "deleted": sum(entry["deleted"] for entry in categories),
        "failed": sum(entry["failed"] for entry in categories),
    }


def _exit_code(report: dict) -> int:
    """``0`` clean, ``1`` findings/refused/unreadable, ``2`` the run failed."""
    if not report.get("ok"):
        return EXIT_FAILED
    categories = report.get("categories", [])
    for entry in categories:
        if entry["applicable"] and entry["state"] in (STATE_REFUSED, STATE_UNREADABLE):
            return EXIT_FINDINGS
    if any(entry["failed"] for entry in categories):
        return EXIT_FINDINGS
    if not report.get("applied"):
        for entry in categories:
            if entry["applicable"] and entry["state"] == STATE_FINDINGS:
                return EXIT_FINDINGS
    return EXIT_CLEAN


async def run_consistency(
    session_maker,
    *,
    apply: bool,
    only: set[str] | None = None,
    apply_only: set[str] | None = None,
) -> dict:
    """Run every registered category; repair only with ``apply``.

    ``only`` narrows the run to the named categories (a human option and the test
    seam). ``apply_only`` narrows **what may be repaired** while every category is
    still inventoried and reported — the scheduled job's form, so its log stays
    the complete health picture (D-12) while it deletes only blobs and indices.
    Everything after ``session_maker`` is keyword-only so a later plan can
    add one more parameter without touching a caller.
    """
    report: dict = {
        "ok": True,
        "applied": apply,
        "grace_hours": None,
        "max_orphans": None,
        "max_share_percent": None,
        "categories": [],
        "warnings": [],
        "summary": {
            "applicable_findings": 0,
            "report_only_findings": 0,
            "deleted": 0,
            "failed": 0,
        },
        "exit_code": EXIT_FAILED,
    }
    try:
        # Read per run and inside the try: a bad brake value must answer
        # ok=False / exit 2, never a traceback.
        config = ConsistencyConfig.from_env()
        report["grace_hours"] = config.grace_hours
        report["max_orphans"] = config.max_orphans
        report["max_share_percent"] = config.max_share_percent
        ctx = RunContext(
            session_maker=session_maker,
            config=config,
            now=datetime.now(timezone.utc),
        )
        for category in REGISTRY:
            if only is not None and category.name not in only:
                continue
            report["categories"].append(
                await _run_category(
                    category, ctx, apply=apply, apply_only=apply_only
                )
            )
    except Exception as exc:  # the operator tool reports, it never raises
        report["ok"] = False
        report["warnings"].append(f"the run failed: {type(exc).__name__}")
    report["summary"] = _summary(report["categories"])
    report["exit_code"] = _exit_code(report)
    return report


def format_report(report: dict) -> str:
    """Render the operator report: one line per category, then the summary."""
    if report.get("applied"):
        lines = [
            "Consistency sweep (--apply): a candidate is deleted only when no "
            "brake fired."
        ]
    else:
        lines = ["Consistency sweep (dry run): no row was deleted."]
    for entry in report.get("categories", []):
        lines.append(
            f"{entry['name']}: {entry['state']} — "
            f"{entry['candidates']} candidate(s) of {entry['population']}, "
            f"{entry['deleted']} deleted, {entry['failed']} failed"
        )
        if entry["state"] in (STATE_REFUSED, STATE_UNREADABLE):
            detail = entry["detail"] or {}
            if entry["state"] == STATE_REFUSED:
                extra = f" (limit {detail.get('limit')})"
            else:
                # The reason vocabulary is only actionable beside the class that
                # produced it; a bare `unreadable` sends the operator nowhere.
                error_class = detail.get("error_class")
                extra = f" ({error_class})" if error_class else ""
            lines.append(f"  {entry['state']}: {entry['reason']}{extra}")
    for warning in report.get("warnings", []):
        lines.append(f"warning: {warning}")
    summary = report.get("summary", {})
    lines.append(
        f"summary: {summary.get('applicable_findings', 0)} applicable finding(s), "
        f"{summary.get('report_only_findings', 0)} report-only finding(s), "
        f"{summary.get('deleted', 0)} deleted, {summary.get('failed', 0)} failed"
    )
    lines.append(f"exit code: {report.get('exit_code', EXIT_CLEAN)}")
    return "\n".join(lines)


def format_report_json(report: dict) -> str:
    """Render the same report as a deterministic JSON document.

    ``sort_keys=True`` makes every mapping — top-level and per category —
    order-stable regardless of insertion order, so two runs over unchanged state
    serialise byte-identically.
    """
    return json.dumps(report, sort_keys=True)
