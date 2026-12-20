"""CSV import execution orchestration.

Queries the ImportDefinition + attribute metadata, reads the uploaded CSV file,
delegates parsing to the pure CsvImportConnector, then upserts Objects and
ObjectValues based on the identity attribute matching logic.

The rows are written in blocks: one transaction and one commit per block through
:mod:`app.services.import_block_writer`. A cancel finishes and commits the running
block (D-03) and only then stops the run; the import keeps its existing terminal
state ``failed`` and the report names the last committed block. A failure while
planning the next block stores the same partial report and re-raises as
:class:`ImportRunAbortedError`, so the blocks that landed keep their counters.

Mirrors Phase 155's export_execution_service.py pattern.
"""

import asyncio
import enum
import json
import logging
import os
import time
import uuid
from collections import Counter
from typing import Any, Callable

import asyncpg
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db import async_session_maker
from app.models.attribute_type import AttributeTypeDataType
from app.models.import_definition import ImportDefinition
from app.models.object import Object
from app.models.object_ref import ObjectRef
from app.models.object_type import ObjectType
from app.models.object_type_attribute import ObjectTypeAttribute
from app.models.object_value import ObjectValue
from app.models.schema import Schema
from app.models.status import Status
from app.models.task import Task
from app.models.user import User
from app.services.connectors.csv_connector import CsvImportConnector, CsvImportResult, detect_delimiter
from app.services.hook_origin import MutationOrigin, import_origin
from app.services.import_job_budget import IMPORT_JOB_TIMEOUT_SETTING
from app.services import import_job_budget
from app.services.import_report import build_report, serialize_report
from app.services.import_service import update_import
from app.db.redis import get_arq_pool
from app.services.object_value_service import (
    _as_naive_utc,
    _validate_and_sanitize_textarea_value_for_type,
)
from app.services import value_lock_service
from app.services.cache_service import invalidate_entity_cache
from app.schemas.crud import ImportUpdate
from app.services.audit_service import audit_log, model_to_dict
from app.services.translation_service import delete_translations_for
from app.services.typed_value_mapping import typed_column_for_data_type
from app.services import task_service
from app.services.auth_service import resolve_user_permissions
from app.services.record_permission_service import resolve_record_permission

task_logger = logging.getLogger("task.import")

#: Report text when the run was interrupted without a user cancel request — a
#: worker shutdown or the outer ARQ bound. The stop entry must not claim a user
#: cancelled a run that nobody cancelled.
INTERRUPTED_IMPORT_TEXT = "Run interrupted (worker shutdown or job time limit)"


class StopReason(enum.StrEnum):
    """Why a block loop stopped between two blocks instead of running to the end."""

    TIMEOUT = "timeout"
    CANCEL = "cancel"
    ERROR = "error"


class ImportRunAbortedError(Exception):
    """A run that stopped itself after storing its own final Import report (WR-03).

    Raised when planning the next block failed, after the report and counters of
    the blocks that already committed were written through a session of the run's
    own (the job session may be the one whose statement failed). The original
    failure is kept as ``__cause__`` and on ``original``.

    The caller must not replace ``Import.error_message`` for this error: it
    carries the partial run report, and the only terminal state still owed is the
    Task's.
    """

    def __init__(self, original: BaseException) -> None:
        super().__init__(str(original))
        self.original = original


def _read_text_file(path: str, encoding: str) -> str:
    """Read the uploaded CSV temp file in one worker-thread hop."""
    with open(path, "r", encoding=encoding) as f:
        return f.read()


def _typed_column_for_datatype(dt: str) -> str:
    """Map data type string to ObjectValue typed column name.

    D-09 CSV wire-format carve-out: STATUS and JSON keep an explicit
    value_simple branch here instead of delegating to the seam (which maps
    both to value_struct) — the CSV import wire format writes status ids and
    raw JSON strings into value_simple via CsvImportConnector._coerce_value,
    and _extract_typed_value (below) plus the identity-match query in
    _execute_csv_import_body read that same wire column. Delegating STATUS/
    JSON to typed_column_for_data_type here would silently break STATUS/JSON
    identity matching on import. Every other data type delegates to the
    canonical seam (D-08).
    """
    if dt in (AttributeTypeDataType.STATUS.value, AttributeTypeDataType.JSON.value):
        return "value_simple"
    return typed_column_for_data_type(dt)


def _extract_typed_value(entry: dict, data_type: str) -> Any:
    """Extract the non-None typed value from a coerced CsvImportConnector entry.

    The entry dict returned by _coerce_value has keys value_simple, value_integer,
    value_float, value_boolean, value_datetime — only one is populated per the
    attribute's data_type. Returns the value (or None if the entry supplies no
    value for the column corresponding to data_type).
    """
    if entry is None:
        return None
    col = _typed_column_for_datatype(data_type)
    return entry.get(col)


async def _write_object_values(
    db: AsyncSession,
    object_id: uuid.UUID,
    attr_id: uuid.UUID,
    entry: dict,
    actor_id: uuid.UUID | None = None,
    data_type: str | None = None,
    structure: dict | None = None,
) -> list[ObjectValue]:
    """Insert ObjectValue rows for a single parsed entry.

    Handles single-value and multi-value entries.  Does NOT handle reference
    entries (those write ObjectRef rows instead via _write_object_refs).

    Single-value entries are plain dicts with typed value keys.
    Multi-value entries have a ``"values"`` key containing a list of such dicts.

    `data_type` and `structure` come from the preloaded plain-value caches
    (type_cache / attr_ref_cache) so the textarea write invariants can be
    enforced without touching possibly-expired ORM instances (WR-03 rollback
    hazard) — see _validate_and_sanitize_textarea_value_for_type (WR-01).

    Returns the rows it wrote, so a caller that must report what changed (the CSV
    block writer's hook payload) does not have to re-read them.
    """
    written: list[ObjectValue] = []
    if entry is None:
        return written
    if "ref_object_ids" in entry:
        return written  # handled by _write_object_refs

    raw_attr_id: str | uuid.UUID = entry.get("attr_id", str(attr_id))
    parsed_attr_id = uuid.UUID(raw_attr_id) if isinstance(raw_attr_id, str) else raw_attr_id

    values_list: list[dict] = entry.get("values") if isinstance(entry.get("values"), list) else [entry]

    for val_dict in values_list:
        # WR-01: CSV import builds ObjectValue ORM rows directly, so it must
        # apply the same write invariants as the API service — non-textarea
        # values stay capped at 5,000 chars, textarea at 64,000, and
        # format='html' textarea values pass through the Bleach allow-list
        # layer before persistence. Raises ValueError -> the per-row WR-03
        # handler records it as a row-level error and the row is rolled back.
        sanitized = _validate_and_sanitize_textarea_value_for_type(
            data_type, structure, val_dict.get("value_simple")
        )
        if sanitized is not None:
            val_dict = dict(val_dict)
            val_dict["value_simple"] = sanitized
        ov = ObjectValue(
            id=uuid.uuid4(),
            object_id=object_id,
            object_type_attribute_id=parsed_attr_id,
            value_simple=val_dict.get("value_simple"),
            value_integer=val_dict.get("value_integer"),
            value_float=val_dict.get("value_float"),
            value_boolean=val_dict.get("value_boolean"),
            value_datetime=val_dict.get("value_datetime"),
        )
        db.add(ov)
        await db.flush()
        written.append(ov)
        await audit_log(db, "object_values", ov.id, "CREATE", actor_id,
                        old_values=None, new_values=model_to_dict(ov), object_id=object_id,
                        object_type_attribute_id=parsed_attr_id)
    return written


def _normalized_scalar_entries(
    entry: dict, data_type: str | None, structure: dict | None
) -> list[tuple]:
    """Normalize a coerced entry into the typed tuples its ObjectValue rows persist.

    Mirrors _write_object_values' sanitization exactly (same textarea/HTML rules
    and length caps) so an unchanged-value comparison is against the canonical
    persisted shape, never the raw CSV wire value.
    """
    values_list: list[dict] = (
        entry.get("values") if isinstance(entry.get("values"), list) else [entry]
    )
    normalized: list[tuple] = []
    for val_dict in values_list:
        sanitized = _validate_and_sanitize_textarea_value_for_type(
            data_type, structure, val_dict.get("value_simple")
        )
        value_simple = sanitized if sanitized is not None else val_dict.get("value_simple")
        normalized.append((
            value_simple,
            val_dict.get("value_integer"),
            val_dict.get("value_float"),
            val_dict.get("value_boolean"),
            _as_naive_utc(val_dict.get("value_datetime")),
        ))
    return normalized


def _persisted_scalar_entries(object_values: list[ObjectValue]) -> list[tuple]:
    """The persisted ObjectValue rows in the same normalized tuple shape."""
    return [
        (
            ov.value_simple,
            ov.value_integer,
            ov.value_float,
            ov.value_boolean,
            _as_naive_utc(ov.value_datetime),
        )
        for ov in object_values
    ]


def _normalized_ref_ids(entry: dict) -> list[uuid.UUID]:
    """Resolved target UUIDs an entry would persist (invalid values skipped)."""
    ref_ids: list[uuid.UUID] = []
    for raw in entry.get("ref_object_ids") or []:
        try:
            ref_ids.append(uuid.UUID(str(raw)))
        except (ValueError, TypeError):
            continue
    return ref_ids


async def _resolve_import_principal(
    db: AsyncSession,
    task_id: uuid.UUID | None,
    principal_id: uuid.UUID | None,
) -> uuid.UUID:
    """The user whose write permissions the import runs under — fail closed.

    TRI317-49: mirrors the export's principal resolution (317-08). The worker
    path takes ``Task.creator_id``; a creatorless task is refused instead of
    importing with no permission check at all.
    """
    if principal_id is not None:
        return principal_id
    if task_id is not None:
        creator_id = (
            await db.execute(select(Task.creator_id).where(Task.id == task_id))
        ).scalar_one_or_none()
        if creator_id is not None:
            return creator_id
        raise ValueError(
            f"Import task {task_id} has no creator; refusing to import without "
            "a resolvable principal"
        )
    raise ValueError(
        "Import requires a resolvable principal: pass principal_id or a task_id "
        "whose creator is set"
    )


async def _resolve_import_access(
    db: AsyncSession,
    principal_id: uuid.UUID,
    object_type_id: uuid.UUID,
    attr_cache: dict[uuid.UUID, ObjectTypeAttribute],
) -> dict | None:
    """What the principal may write, or ``None`` for a superuser (RLR-05).

    The same gates as the REST write routes: ``objects:create``/``objects:update``
    at type level, a record DENY on the ObjectType (cascading to Schema and
    Source) for creates, and a record DENY on an attribute's AttributeType per
    action (``write`` covers both, D-08). Per-object DENYs are resolved per row.
    """
    user = (
        await db.execute(select(User).where(User.id == principal_id))
    ).scalar_one_or_none()
    if user is None:
        raise ValueError(f"Import principal {principal_id} does not exist")
    if user.is_superuser:
        return None

    user_id = str(user.id)
    permissions = await resolve_user_permissions(user_id)
    can_create = "objects:create" in permissions and await resolve_record_permission(
        user_id, "object_type", object_type_id, "create"
    ) is not False
    can_update = "objects:update" in permissions
    if not can_create and not can_update:
        raise ValueError("Import principal may not create or update objects of this ObjectType")

    denied: dict[str, set[uuid.UUID]] = {"create": set(), "update": set()}
    for attr_id, attr in attr_cache.items():
        if attr.attribute_type_id is None:
            continue
        for action, denied_ids in denied.items():
            decision = await resolve_record_permission(
                user_id, "attribute_type", attr.attribute_type_id, action
            )
            if decision is False:
                denied_ids.add(attr_id)
    return {
        "user_id": user_id,
        "can_create": can_create,
        "can_update": can_update,
        "denied": denied,
    }


async def _may_update_object(access: dict, object_id: uuid.UUID) -> bool:
    if not access["can_update"]:
        return False
    for action in ("read", "update"):
        if await resolve_record_permission(
            access["user_id"], "object", object_id, action
        ) is False:
            return False
    return True


#: ARQ job name of the bundled index job; ``app.worker`` registers it beside
#: ``index_object_job``. One job carries a whole bundle of staged outbox rows.
INDEX_BUNDLE_JOB_NAME = "index_objects_bundle_job"


async def _enqueue_index_bundles(
    pairs: list[tuple[uuid.UUID, uuid.UUID]], *, bundle_size: int
) -> int:
    """One ARQ job per ``bundle_size`` staged outbox rows; returns the job count.

    The producer keeps one ``IndexOutbox`` row per mutation (D-04) but pays one
    ``enqueue_job`` per bundle: the block already committed its rows with status
    ``ENQUEUED`` inside the data transaction, so an enqueue that fails or is
    deduped by arq loses nothing — ``outbox_sweeper_job`` reaps every row that is
    still ``PENDING``/``ENQUEUED`` after its cooldown.

    Best-effort like ``_enqueue_index_job``: a Valkey outage must neither abort a
    run whose blocks are committed nor send it into the row-by-row replay. An
    empty pair list enqueues nothing; a short final slice is a bundle of its own.
    """
    size = max(int(bundle_size), 1)
    jobs = 0
    try:
        arq_pool = await get_arq_pool()
        for start in range(0, len(pairs), size):
            chunk = pairs[start:start + size]
            await arq_pool.enqueue_job(
                INDEX_BUNDLE_JOB_NAME,
                [str(object_id) for object_id, _ in chunk],
                [str(outbox_id) for _, outbox_id in chunk],
                # The first outbox id is fresh per committed block, so it anchors
                # a bundle id that no other queued or executing bundle shares.
                _job_id=f"index_bundle_{chunk[0][1]}",
            )
            jobs += 1
    except Exception:
        task_logger.exception(
            "failed to enqueue %s for %s staged rows", INDEX_BUNDLE_JOB_NAME, len(pairs)
        )
    return jobs


#: The driver causes that make a planning failure a *row* error.
#:
#: The classification is a positive allow-list on the asyncpg cause, never on the
#: SQLAlchemy wrapper class: with the asyncpg dialect a client-side bind error
#: (int32 overflow, a tz-aware value for a naive column) arrives as
#: ``InterfaceError`` while a server data error, a statement timeout, a deadlock,
#: an admin shutdown and a lost connection all arrive as a plain ``DBAPIError``.
#: ``DataError`` and ``OperationalError`` are not produced at all. Only SQLSTATE
#: class 22 (``asyncpg.exceptions.DataError``) and the client-side bind error — a
#: ``ValueError`` subclass, so the ``ValueError`` base covers it without a private
#: driver path — are a row's own value being out of its column's domain.
#: ``DBAPIError``, ``InterfaceError`` and ``StatementError`` must never enter this
#: tuple: each would swallow an infrastructure or integrity failure row by row.
#: ``ValueError`` is broad — asyncpg's ``ClientConfigurationError`` (a
#: connection-setup failure, ``InterfaceError`` → ``ValueError``) is a subclass
#: too — so the two-class allow-list is enforced by an explicit exclusion in
#: ``_is_row_data_error``, not by the breadth of the ``ValueError`` base.
_DRIVER_DATA_ERRORS = (asyncpg.exceptions.DataError, ValueError)


def _is_row_data_error(exc: BaseException) -> bool:
    """Is this planning failure the row's own value, or the infrastructure's?

    Only two causes count as the row's: a driver data error (an out-of-domain
    value bound into its typed column) and a ``ValueError`` (a value the service's
    own sanitizer refused). Everything else — a statement timeout, a deadlock, a
    lost connection, an admin shutdown, an integrity violation, a bug — aborts the
    run once instead of being retried row by row. ``ClientConfigurationError`` is
    excluded before the tuple is applied: it is a ``ValueError`` subclass but a
    connection-setup failure, so it is infrastructure, never a row's own value.
    """
    if isinstance(exc, DBAPIError):
        cause = getattr(exc.orig, "__cause__", None)
        if isinstance(cause, asyncpg.exceptions.ClientConfigurationError):
            return False
        return isinstance(cause, _DRIVER_DATA_ERRORS)
    return isinstance(exc, ValueError)


async def _write_block_and_commit(
    db: AsyncSession, context, entries: list[dict], book=None, progress=None
):
    """The unit a cancel must not cut: write the block, commit it, book it, enqueue its indexes.

    The commit belongs **inside** this coroutine. If the loop committed after the
    shield returned, a cancel that arrives between ``write_block`` and ``commit()``
    would lose a fully written but uncommitted block (D-03).

    The commit is also the branch point between the two failure classes. Booking
    follows it immediately and only touches in-process counters (WR-05), so a
    committed block is always counted. The progress write and the bundle enqueue
    are post-commit side effects: they run inside one best-effort handler, and a
    failure there is a warning — never a replay of rows that are already
    committed. The outbox rows are already ``ENQUEUED`` from the data transaction,
    so the sweeper reaps whatever the missed enqueue leaves behind.

    The index work is enqueued **after** the commit, in bundles (D-04): one ARQ job
    per ``bundle_size`` staged rows instead of one per Object, with the outbox rows
    already ``ENQUEUED`` from the data transaction as the sweeper's fallback. The
    size is read once per block, so an operator's change applies to the next block.
    """
    from app.services.import_block_writer import write_block
    from app.services.index_outbox_settings import resolve_bundle_size

    outcome = await write_block(db, context, entries)
    await db.commit()
    if book is not None:
        book(outcome)
    try:
        if progress is not None:
            await progress()
        await _enqueue_index_bundles(
            outcome.outbox, bundle_size=await resolve_bundle_size(db)
        )
    except Exception:  # noqa: BLE001 — post-commit bookkeeping is best effort
        task_logger.warning(
            "post-commit bookkeeping failed for a block of %s rows; its %s outbox "
            "rows stay ENQUEUED for the sweeper",
            len(entries),
            len(outcome.outbox),
            exc_info=True,
        )
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001 — a dead session must not re-raise
            pass
    return outcome


async def _run_block_shielded(
    db: AsyncSession, context, entries: list[dict], book=None, progress=None
) -> tuple[Any, "StopReason | None"]:
    """Write one block under ``asyncio.shield``; report a cancel without cutting it.

    A cancel delivered while the block writes cancels the *shield*, not the block
    task: the block is awaited to its own commit and only then reported as
    stopped. A block that fails on its own is never raised: its exception is
    carried in ``BlockOutcome.error`` with no stop reason, so the caller rolls the
    block back and runs its per-row replay unchanged.

    The block is booked inside the shielded coroutine (WR-05), so a committed
    block is already counted even when a second cancel ends the wait.

    The one mixed case: the block raises **after** the cancel arrived. Then the
    exception is not re-raised either — a cancel is never replaced by a block
    failure, or the run would end in the block-error path and ``Import.status``
    would stay ``processing``. It is carried in ``BlockOutcome.error`` so the stop
    entry can name it.
    """
    from app.services.import_block_writer import BlockOutcome

    block_task = asyncio.ensure_future(
        _write_block_and_commit(db, context, entries, book=book, progress=progress)
    )
    try:
        outcome = await asyncio.shield(block_task)
    except asyncio.CancelledError:
        try:
            outcome = await block_task
        except asyncio.CancelledError:
            raise
        except Exception as block_error:  # noqa: BLE001 — reported, not raised
            return BlockOutcome(error=block_error), StopReason.CANCEL
        return outcome, StopReason.CANCEL
    except Exception as block_error:  # noqa: BLE001 — the caller replays the block
        return BlockOutcome(error=block_error), None
    return outcome, None


async def _replay_block_rowwise(
    db: AsyncSession,
    context,
    block: list[tuple[int, dict]],
    *,
    book,
    progress=None,
    error_report: list[dict],
    finish,
) -> None:
    """Replay one block row by row, with the planning step classified.

    Both failure paths reach this helper: a planning failure (nothing was written)
    and a write failure (the block was rolled back). Each row goes through the same
    ``plan_block`` and ``_write_block_and_commit`` the hot path uses, so a replayed
    create still carries its key and its Key/Name/Created mirrors — there is no
    second writer.

    The planning step is classified on the driver cause: only the row's own value
    (a driver data error) or a ``ValueError`` costs that row. Any other planning
    failure is infrastructure — a dead database must not be swallowed once per
    row — and ends the run through ``finish`` instead.

    The write step is deliberately **not** classified: any exception from the write
    or its commit costs only its row (IMPORT-PERF-01).
    """
    from app.services.import_block_writer import plan_block

    for row_index, row_data in block:
        try:
            entries = await plan_block(db, context, [row_data], start_index=row_index)
        except asyncio.CancelledError:
            raise
        except Exception as plan_exc:  # noqa: BLE001 — classified below
            if _is_row_data_error(plan_exc):
                await db.rollback()
                error_report.append({
                    "row_number": row_index + 1,
                    "reason": f"Unexpected error while planning row: {plan_exc}",
                })
                continue
            await finish(StopReason.ERROR, block_error=plan_exc)
            raise ImportRunAbortedError(plan_exc) from plan_exc

        try:
            await _write_block_and_commit(
                db, context, entries, book=book, progress=progress
            )
        except Exception as row_exc:  # noqa: BLE001 — the row failed on its own
            await db.rollback()
            error_report.append({
                "row_number": row_index + 1,
                "reason": f"Unexpected error while writing row: {row_exc}",
            })
            continue


async def _finish_stopped_run(
    db: AsyncSession,
    *,
    import_id: uuid.UUID,
    task_id: uuid.UUID | None,
    reason: StopReason,
    counts: dict,
    errors: list[dict],
    last_committed_rows: int,
    total_objects: int,
    import_definition_id: uuid.UUID | None = None,
    job_timeout_seconds: int | None = None,
    block_error: BaseException | None = None,
) -> dict:
    """Write the report, the counters and ``Import.status = failed`` for a stopped run.

    A timeout is an outcome, not a cancel: it writes through the job's own session
    and its result is returned to the worker. A cancel or a plan-time error writes
    through a **fresh** session, because the cancel may have hit a running
    statement and the error may *be* one, leaving the job session unusable (the
    rollback here is best effort, never fatal).

    The report is complete for the rows that landed and carries exactly one entry
    with ``row_number: None`` naming the stop. "Cancelled by user" is only written
    when the task actually carries a cancel request — the same code path also
    serves a worker shutdown and the outer ARQ bound. A block that failed after the
    cancel is named in that entry instead of becoming the end state.
    """
    report_counts = dict(counts)
    report_counts["failed"] = max(total_objects - last_committed_rows, 0)
    report_errors = list(errors)

    writer = db
    own_session: AsyncSession | None = None
    if reason is not StopReason.TIMEOUT:
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001 — a broken session must not stop the report
            task_logger.warning(
                "rollback of the interrupted import session failed",
                extra={"import_id": str(import_id)},
                exc_info=True,
            )
        own_session = async_session_maker()
        writer = own_session

    try:
        if reason is StopReason.TIMEOUT:
            stop_text = (
                f"Import stopped: the {IMPORT_JOB_TIMEOUT_SETTING} limit of "
                f"{job_timeout_seconds} s was reached"
            )
        elif reason is StopReason.ERROR:
            stop_text = "Import failed while planning the next block"
            if block_error is not None:
                stop_text = f"{stop_text}: {block_error}"
        else:
            cancel_requested = None
            if task_id is not None:
                cancel_requested = (
                    await writer.execute(
                        select(Task.cancel_requested_at).where(Task.id == task_id)
                    )
                ).scalar_one_or_none()
            stop_text = (
                task_service.USER_CANCEL_MESSAGE
                if cancel_requested is not None
                else INTERRUPTED_IMPORT_TEXT
            )
            if block_error is not None:
                stop_text = f"{stop_text} — running block failed: {block_error}"
        report_errors.append({"row_number": None, "reason": stop_text})

        await update_import(
            writer,
            import_id,
            ImportUpdate(
                status="failed",
                total_objects=total_objects,
                processed_objects=last_committed_rows,
                error_message=serialize_report(
                    build_report(report_counts, report_errors)
                ),
            ),
        )
        if task_id is not None:
            await task_service.update_task_progress(
                writer,
                task_id,
                processed_objects=last_committed_rows,
                total_objects=total_objects,
                force=True,
            )
        if last_committed_rows > 0:
            await invalidate_entity_cache("object")
            await invalidate_entity_cache("search")
        return {
            "success": True,
            "import_definition_id": (
                str(import_definition_id) if import_definition_id is not None else None
            ),
            "import_id": str(import_id),
            "row_count": total_objects,
            "processed_count": last_committed_rows,
            "error_count": len(report_errors),
            "stopped": reason.value,
            "stop_reason": stop_text,
        }
    finally:
        if own_session is not None:
            await own_session.close()


async def execute_csv_import(
    db: AsyncSession,
    import_definition_id: uuid.UUID,
    import_id: uuid.UUID,
    temp_file_path: str,
    actor_id: uuid.UUID | None = None,
    task_id: uuid.UUID | None = None,
    principal_id: uuid.UUID | None = None,
    block_size: int | None = None,
    job_timeout_seconds: int | None = None,
    *,
    _budget_clock: Callable[[], float] | None = None,
) -> dict:
    """Orchestrate a CSV import execution — thin wrapper guaranteeing temp-file cleanup.

    Delegates to `_execute_csv_import_body` for the actual steps, but wraps it in
    try/finally so the uploaded CSV temp file is always removed (WR-01) — even if
    Step 1 raises ValueError (missing definition/mappings/identity attr) or the
    per-row loop raises an unexpected exception (e.g. IntegrityError) with no
    surrounding try/finally of its own.

    `task_id` (Phase 247, D-12/D-13) is optional: when supplied, real parsed/
    successful-row counts are published onto the Task via
    `task_service.update_task_progress` — the caller's own Import counters
    are unaffected either way.

    `block_size` is the D-01 batch size: ``None`` takes
    ``import_block_writer.DEFAULT_IMPORT_BLOCK_SIZE``, ``1`` behaves like the old
    per-row path, and a row count that is not a multiple yields full blocks plus a
    shorter remainder.

    `job_timeout_seconds` (D-12/D-13) is the maximum run time: ``None`` reads the
    ``import.job_timeout_seconds`` system setting once at job start, an explicit
    value is used **unclamped** so a measurement run can outlive the operator
    range. `_budget_clock` is the keyword-only time seam for tests; production
    callers never pass it.
    """
    try:
        return await _execute_csv_import_body(
            db, import_definition_id, import_id, temp_file_path, actor_id=actor_id, task_id=task_id,
            principal_id=principal_id, block_size=block_size,
            job_timeout_seconds=job_timeout_seconds, _budget_clock=_budget_clock,
        )
    finally:
        try:
            os.unlink(temp_file_path)
        except OSError:
            pass


async def _execute_csv_import_body(
    db: AsyncSession,
    import_definition_id: uuid.UUID,
    import_id: uuid.UUID,
    temp_file_path: str,
    actor_id: uuid.UUID | None = None,
    task_id: uuid.UUID | None = None,
    principal_id: uuid.UUID | None = None,
    block_size: int | None = None,
    job_timeout_seconds: int | None = None,
    *,
    _budget_clock: Callable[[], float] | None = None,
) -> dict:
    """Orchestrate a CSV import execution.

    1. Load ImportDefinition + field_mappings
    2. Load attribute metadata and type caches
    3. Read CSV content from temp file
    4. Delegate to CsvImportConnector.parse_csv() for parsing/coercion
    5. For each block of parsed rows: plan identity/permissions/persisted state once,
       write every Object of the block in one transaction, commit once
    6. Write ObjectValues for attributes in field_mappings only
    7. Build the run report (counters + complete error list) into Import.error_message
    8. Update Import status with counts
    9. Return result dict with row counts and error info (temp file cleanup is
       handled by the `execute_csv_import` wrapper's finally block)

    The returned dict carries ``"stopped": None | "timeout"`` and
    ``"stop_reason": str | None``. Only the block-boundary budget stop is a return
    value; a cancel is never returned — its branch re-raises and the worker
    monitor reports the cancelled Task itself. A failure while planning a block is
    never returned either: the partial report is stored first and the original
    error re-raised inside :class:`ImportRunAbortedError`.
    """
    if job_timeout_seconds is None:
        job_timeout_seconds = await import_job_budget.resolve_import_job_timeout(db)
    budget = import_job_budget.ImportJobBudget(
        job_timeout_seconds,
        clock=_budget_clock if _budget_clock is not None else time.monotonic,
    )
    # ── Step 1: Load ImportDefinition ──────────────────────────────────
    result = await db.execute(
        select(ImportDefinition).where(ImportDefinition.id == import_definition_id)
    )
    definition = result.scalar_one_or_none()
    if not definition:
        raise ValueError(f"ImportDefinition {import_definition_id} not found")

    if not definition.field_mappings:
        raise ValueError(f"ImportDefinition {import_definition_id} has no field_mappings")

    if not definition.identity_attr_id:
        raise ValueError(f"ImportDefinition {import_definition_id} has no identity_attr_id")

    # ── Step 2: Preload caches ────────────────────────────────────────
    # object_type_id is captured as a plain value up front (mirrors identity_attr_id/
    # schema_id/schema_source_id below) rather than read off `definition` inside the
    # per-row loop: this session has expire_on_commit=False (db/__init__.py), but
    # AsyncSession.rollback() unconditionally expires every ORM object already loaded
    # in the session regardless of that setting — and the per-row WR-03 exception
    # handler (5c/5d below) calls `await db.rollback()` on any row-level failure. The
    # row *after* a failed one then hits a bare `definition.object_type_id` attribute
    # access on a now-expired instance, which is a synchronous lazy-load attempt
    # outside the greenlet SQLAlchemy's async engine expects IO to happen in, raising
    # `MissingGreenlet: greenlet_spawn has not been called`.
    object_type_id = definition.object_type_id

    # 2a: ObjectType + Schema (for new Object creation + ObjectRef source)
    result = await db.execute(
        select(ObjectType).where(ObjectType.id == object_type_id)
    )
    object_type = result.scalar_one_or_none()
    if not object_type:
        raise ValueError(f"ObjectType {object_type_id} not found for ImportDefinition")

    schema_id = object_type.schema_id

    result = await db.execute(
        select(Schema).where(Schema.id == schema_id)
    )
    schema_obj = result.scalar_one_or_none()
    schema_source_id: uuid.UUID | None = schema_obj.source_id if schema_obj else None

    # 2b: Attribute cache + type cache
    attr_ids: set[uuid.UUID] = set()
    for mapping in definition.field_mappings:
        raw = mapping["attr_id"]
        attr_ids.add(uuid.UUID(raw) if isinstance(raw, str) else raw)

    attr_ids.add(definition.identity_attr_id)

    attr_cache: dict[uuid.UUID, ObjectTypeAttribute] = {}
    type_cache: dict[uuid.UUID, str] = {}
    # Plain-value companion cache for the ObjectTypeAttribute columns read
    # inside the per-row loop (name, referenced_object_type_id, structure) —
    # same rollback-expiration hazard as object_type_id above: attr_cache
    # holds ORM instances that get expired by the WR-03 per-row
    # `await db.rollback()`, so their attributes can't be read via bare
    # attribute access from later iterations.
    attr_ref_cache: dict[uuid.UUID, dict] = {}
    if attr_ids:
        result = await db.execute(
            select(ObjectTypeAttribute)
            .options(selectinload(ObjectTypeAttribute.attribute_type))
            .where(ObjectTypeAttribute.id.in_(list(attr_ids)))
        )
        for attr in result.scalars().all():
            attr_cache[attr.id] = attr
            attr_ref_cache[attr.id] = {
                "name": attr.name,
                "referenced_object_type_id": attr.referenced_object_type_id,
                "structure": attr.structure,
            }
            if attr.attribute_type:
                dt = attr.attribute_type.data_type
                type_cache[attr.id] = str(dt.value) if hasattr(dt, "value") else str(dt)

    # TRI317-49: the import writes with the task creator's permissions, never
    # with the worker's synthetic system user. Resolved before the row loop so
    # no per-row rollback can expire the ORM rows read here.
    access = await _resolve_import_access(
        db,
        await _resolve_import_principal(db, task_id, principal_id),
        object_type_id,
        attr_cache,
    )
    reported_denied_attrs: set[uuid.UUID] = set()

    # 2c: obj_scope — all Objects of the target type (for name-based reference resolution)
    obj_scope: dict[uuid.UUID, str] = {}
    objs_result = await db.execute(
        select(Object).where(Object.object_type_id == object_type_id)
    )
    for obj_entry in objs_result.scalars().all():
        obj_scope[obj_entry.id] = obj_entry.name

    # 2d: status_cache — name -> id for STATUS-typed attributes (WR-11). Without
    # this, CsvImportConnector._coerce_value's STATUS branch falls through to
    # storing the raw CSV string (e.g. "Active") instead of the matching Status
    # UUID, since `if status_cache:` treats {} as falsy and always takes the
    # else branch.
    status_cache: dict[str, str] = {}
    if schema_id:
        statuses_result = await db.execute(
            select(Status).where(Status.schema_id == schema_id)
        )
        for status_entry in statuses_result.scalars().all():
            status_cache[status_entry.name] = str(status_entry.id)

    # 2e: select_cache — attr_id (str) -> {option value -> option id} for
    # SELECT-typed attributes (mirrors status_cache; D-05: import cells carry
    # display strings, stored values carry ids). Scoped per attribute because
    # the same option value can map to different ids in different attributes.
    # Options without ids (pre-migration rows) are skipped.
    select_cache: dict[str, dict[str, str]] = {}
    for attr_id, attr in attr_cache.items():
        if type_cache.get(attr_id) == AttributeTypeDataType.SELECT.value:
            # WR-02: first-wins on duplicate display values, matching
            # resolve_select_literal / the alembic migration's contract —
            # a plain dict comprehension would keep the LAST duplicate.
            option_map: dict[str, str] = {}
            for opt in (attr.structure or {}).get("options", []):
                if (
                    opt.get("id")
                    and opt.get("value") is not None
                    and opt["value"] not in option_map
                ):
                    option_map[opt["value"]] = str(opt["id"])
            if option_map:
                select_cache[str(attr_id)] = option_map

    # 2f: user_cache/group_cache — username/name -> str(uuid) for USER/GROUP-
    # typed attributes (D-16, mirrors status_cache's shape). Only built when
    # the import's own field_mappings actually reference a USER/GROUP
    # attribute — a name absent from these caches raises a row-level error
    # in CsvImportConnector rather than writing null or a fabricated UUID.
    user_cache: dict[str, str] = {}
    group_cache: dict[str, str] = {}
    if any(dt == AttributeTypeDataType.USER.value for dt in type_cache.values()):
        from app.models.user import User
        users_result = await db.execute(select(User))
        for u in users_result.scalars().all():
            user_cache[u.username] = str(u.id)
    if any(dt == AttributeTypeDataType.GROUP.value for dt in type_cache.values()):
        from app.models.group import Group
        groups_result = await db.execute(select(Group))
        for g in groups_result.scalars().all():
            group_cache[g.name] = str(g.id)

    # ── Step 3: Read CSV from temp file ────────────────────────────────
    try:
        csv_content = await asyncio.to_thread(
            _read_text_file, temp_file_path, definition.encoding or "utf-8"
        )
    except (FileNotFoundError, IOError) as e:
        raise ValueError(f"Cannot read CSV temp file {temp_file_path}: {e}")

    # ── Step 4: Delegate to CsvImportConnector ─────────────────────────
    connector = CsvImportConnector(
        delimiter=detect_delimiter(csv_content),
        value_separator=definition.value_separator,
        date_format=definition.date_format,
    )
    parse_result: CsvImportResult = connector.parse_csv(
        csv_content=csv_content,
        field_mappings=definition.field_mappings,
        attr_cache=attr_cache,
        type_cache=type_cache,
        status_cache=status_cache,
        select_cache=select_cache,
        obj_scope=obj_scope,
        user_cache=user_cache,
        group_cache=group_cache,
    )

    # Phase 247 (D-12): the real parsed row count is the honest CSV import
    # total — publish it as soon as it is known, before the per-row loop.
    if task_id is not None:
        await task_service.update_task_progress(db, task_id, total_objects=parse_result.row_count)

    # ── Step 5: Process the rows in blocks ────────────────────────────
    # D-01: a block is one transaction with one commit. `write_block` writes every
    # Object of the block (through the single `persist_object_row`), and a failing
    # block is replayed row by row through the *same* `write_block` with a one-row
    # block — there is no second writer.
    from app.services.import_block_writer import (
        DEFAULT_IMPORT_BLOCK_SIZE,
        BlockContext,
        plan_block,
    )

    identity_attr_id = definition.identity_attr_id
    identity_data_type = type_cache.get(identity_attr_id)
    if not identity_data_type:
        raise ValueError(
            f"Identity attribute {identity_attr_id} not found in type_cache — "
            "check that the attribute exists"
        )

    # The label mirror follows create_object's rule: a "Name" mirror row is only
    # written when "Name" is the ObjectType's label.
    label_is_name = True
    if object_type.label_attribute_id is not None:
        label_attribute = await db.get(ObjectTypeAttribute, object_type.label_attribute_id)
        label_is_name = label_attribute is not None and label_attribute.name == "Name"

    # CORESEAM-11 / D-10/D-10a: copy the import definition's name, the concrete
    # task id and the persisted Task creator into plain scalars BEFORE the first
    # block rollback. AsyncSession.rollback() expires every ORM object loaded in
    # this session, so neither `definition.name` nor a later `Task.creator_id` read
    # can be tolerated inside the block loop. The hook actor is the persisted
    # Task.creator_id (never the synthetic worker/system user passed as `actor_id`);
    # audit_log keeps the passed `actor_id` unchanged. No Task / a creatorless Task
    # => actor_id=None.
    hook_actor_id: uuid.UUID | None = None
    if task_id is not None:
        hook_actor_id = (await db.execute(
            select(Task.creator_id).where(Task.id == task_id)
        )).scalar_one_or_none()
    import_mutation_origin: MutationOrigin = import_origin(definition.name, task_id)

    context = BlockContext(
        object_type_id=object_type_id,
        schema_id=schema_id,
        schema_keygen=schema_obj.keygen if schema_obj is not None else None,
        schema_source_id=schema_source_id,
        identity_attr_id=identity_attr_id,
        identity_data_type=identity_data_type,
        attr_ref_cache=attr_ref_cache,
        type_cache=type_cache,
        access=access,
        actor_id=actor_id,
        hook_actor_id=hook_actor_id,
        origin=import_mutation_origin,
        task_id=task_id,
        label_is_name=label_is_name,
        reported_denied_attrs=reported_denied_attrs,
    )

    counts = {"created": 0, "updated": 0, "unchanged": 0}
    error_report: list[dict] = []
    successful_rows = 0
    block_size = block_size or DEFAULT_IMPORT_BLOCK_SIZE
    total_rows = parse_result.row_count
    finalized = False

    def _merge_errors(outcome) -> None:
        for failure in outcome.errors:
            denied_attr = failure.get("denied_attr")
            if denied_attr is not None:
                # D-11: an attribute refused by permission is reported once per RUN,
                # so a later block that hits it adds no second entry.
                if denied_attr in context.reported_denied_attrs:
                    continue
                context.reported_denied_attrs.add(denied_attr)
            error_report.append(
                {"row_number": failure["row_number"], "reason": failure["reason"]}
            )

    def _book(outcome) -> None:
        """Book a landed block: counters and errors, in-process only.

        The booking runs immediately after the block's commit and must never
        await the database: a failure here would be misread as a write failure
        and replay rows that are already committed (WR-05).
        """
        nonlocal successful_rows
        counts["created"] += outcome.created
        counts["updated"] += outcome.updated
        counts["unchanged"] += outcome.unchanged
        _merge_errors(outcome)
        successful_rows += outcome.created + outcome.updated + outcome.unchanged

    async def _progress() -> None:
        """Publish the booked row count — a post-commit side effect, not a write.

        A failure here is caught by ``_write_block_and_commit``'s best-effort
        handler and logged; it never reaches the block's replay path.
        """
        if task_id is not None:
            await task_service.update_task_progress(
                db, task_id, processed_objects=successful_rows
            )

    async def _finish(reason: StopReason, block_error: BaseException | None = None):
        """Finalize the stopped import exactly once (the outer handler may follow)."""
        nonlocal finalized
        if finalized:
            return None
        finalized = True
        return await _finish_stopped_run(
            db,
            import_id=import_id,
            import_definition_id=import_definition_id,
            task_id=task_id,
            reason=reason,
            counts=counts,
            errors=error_report,
            last_committed_rows=successful_rows,
            total_objects=total_rows,
            job_timeout_seconds=job_timeout_seconds,
            block_error=block_error,
        )

    def _budget_spent(block_index: int) -> bool:
        """Is the time budget spent at this block boundary (A2)?

        Checked after the block's commit and before the next ``plan_block``, which
        is the only point where stopping loses no written work. The boundary after
        the final block is not a stop point: the run has no work left, so the
        complete report beats a timeout report.
        """
        return block_index + 1 < len(blocks) and budget.expired()

    parsed_rows = list(enumerate(parse_result.rows))
    blocks = [
        parsed_rows[start:start + block_size]
        for start in range(0, len(parsed_rows), block_size)
    ]
    try:
        for block_index, block in enumerate(blocks):
            try:
                entries = await plan_block(
                    db, context, [row_data for _, row_data in block],
                    start_index=block[0][0],
                )
            except asyncio.CancelledError:
                raise
            except Exception as block_error:  # noqa: BLE001 — classified below
                # WR-03: the planning half gets the writing half's failure shape.
                # The blocks that already committed keep their report and counters,
                # written through a session of its own, and the Import reaches a
                # terminal status even when this session's statement is what failed.
                if not _is_row_data_error(block_error):
                    await _finish(StopReason.ERROR, block_error=block_error)
                    raise ImportRunAbortedError(block_error) from block_error
                # The block's own values were outside their column's domain (the
                # identity prefetch binds them before any row is written). Nothing
                # was written, so roll the failed statement back and replay the
                # block row by row; the helper classifies each row's planning in
                # turn and lands the rows whose values the driver accepts.
                await db.rollback()
                await _replay_block_rowwise(
                    db, context, block,
                    book=_book, progress=_progress,
                    error_report=error_report, finish=_finish,
                )
                if _budget_spent(block_index):
                    return await _finish(StopReason.TIMEOUT)
                continue
            outcome, stop_reason = await _run_block_shielded(
                db, context, entries, book=_book, progress=_progress
            )

            if stop_reason is StopReason.CANCEL:
                # D-03: the block that was running when the cancel arrived is
                # committed and already booked inside the shield (WR-05). Write the
                # report of that last committed block and re-raise — the task's
                # terminal FAILED belongs to the monitor.
                await _finish(StopReason.CANCEL, block_error=outcome.error)
                raise asyncio.CancelledError()

            if outcome.error is None:
                if _budget_spent(block_index):
                    return await _finish(StopReason.TIMEOUT)
                continue

            await db.rollback()

            # D-01: replay exactly this block, one top-level transaction per row.
            # Both paths go through `write_block`, so a replayed create carries the
            # same key and the same Key/Name/Created mirrors a block create carries.
            await _replay_block_rowwise(
                db, context, block,
                book=_book, progress=_progress,
                error_report=error_report, finish=_finish,
            )

            if _budget_spent(block_index):
                return await _finish(StopReason.TIMEOUT)

        # Invalidate the object/search Redis cache once for the whole import instead
        # of once per row — every row already gets its own IndexOutbox entry + ARQ
        # index job at its block's commit (that part must stay per-object), but the
        # cache only needs purging once the whole batch is done, not thousands of
        # times for a thousand-row CSV.
        if successful_rows > 0:
            await invalidate_entity_cache("object")
            await invalidate_entity_cache("search")

        # ── Step 6: Build error report ─────────────────────────────────
        # Collect connector-level parse errors
        for parse_error in (parse_result.errors or []):
            error_report.append({
                "row_number": parse_error.row_number,
                "reason": parse_error.reason,
            })

        # Column-mapping mismatches (e.g. wrong delimiter, renamed/typo'd headers)
        # never produce row-level errors above — fold them in explicitly so a
        # totally-failed parse (row_count == 0) still carries a diagnostic instead
        # of error_message=None.
        for column_skip in (parse_result.columns_skipped or []):
            skip_attr_id = column_skip.get("attr_id")
            prefix = f"Column mapping skipped for attribute {skip_attr_id}: " if skip_attr_id else ""
            error_report.append({
                "row_number": None,
                "reason": f"{prefix}{column_skip.get('reason')}",
            })

        # ── Step 7: Update Import status (D-13) ────────────────────────
        if successful_rows > 0:
            status = "completed"
        else:
            status = "failed"

        # counts.failed counts the rows that did NOT land — never the entries that
        # merely carry a row number: a denied attribute reports an entry with a row
        # number while its row is written (D-11).
        counts["failed"] = total_rows - successful_rows
        error_message_str = serialize_report(build_report(counts, error_report))

        # Always log the full, untruncated error_report. The stored report is
        # complete too — the old 2 000-character budget and its truncation sentinel
        # are gone — so this is the operator's live view during a long run, not the
        # only surviving copy.
        if error_report:
            chunk_size = 25
            total_chunks = (len(error_report) + chunk_size - 1) // chunk_size
            for index in range(0, len(error_report), chunk_size):
                task_logger.warning(
                    "import row errors",
                    extra={
                        "import_id": str(import_id),
                        "error_count": len(error_report),
                        "chunk": f"{index // chunk_size + 1}/{total_chunks}",
                        "errors": error_report[index:index + chunk_size],
                    },
                )

        # The report is one JSON object in Import.error_message (D-08/D-09) and is
        # stored complete: the old 2 000-character cap and its truncation sentinel
        # are gone, so every failure of the run is readable afterwards.
        import_update = ImportUpdate(
            status=status,
            total_objects=parse_result.row_count,
            processed_objects=successful_rows,
            error_message=error_message_str,
        )
        await update_import(db, import_id, import_update)

        # Phase 247 (D-12/D-13): force the exact final successful/total pair
        # onto the Task before the caller's own terminal Task status update —
        # bypasses the write-threshold so the last few rows' progress is never
        # silently dropped.
        if task_id is not None:
            await task_service.update_task_progress(
                db, task_id, processed_objects=successful_rows, total_objects=parse_result.row_count, force=True
            )

        # Temp file cleanup is handled by the execute_csv_import wrapper's finally
        # block (WR-01) — not here, so cleanup also runs on exceptions raised above.

        # ── Step 9: Return result ──────────────────────────────────────
        return {
            "success": True,
            "import_definition_id": str(import_definition_id),
            "import_id": str(import_id),
            "row_count": parse_result.row_count,
            "processed_count": successful_rows,
            "error_count": len(error_report),
            "stopped": None,
            "stop_reason": None,
        }
    except asyncio.CancelledError:
        # D-03: the whole loop is covered, so a cancel that arrives *between* two
        # blocks (in plan_block, at the lock, in the enqueue or in the progress
        # write) still writes the report of the last committed block. Without this
        # branch the Import row would stay `processing` without a report — the
        # wrapper only unlinks the temp file, and the monitor finalizes only the Task.
        # `finalized` keeps a shielded block's stop entry from being written twice.
        if not finalized:
            try:
                await _finish(StopReason.CANCEL)
            except Exception:  # noqa: BLE001 — the cancel must still propagate
                task_logger.exception(
                    "failed to write the stopped import report",
                    extra={"import_id": str(import_id)},
                )
        raise

