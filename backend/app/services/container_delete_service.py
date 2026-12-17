"""Container deletes as a worker task (331.2-13, PERF-FIX-08).

``DELETE /object-types/{id}``, ``DELETE /schemas/{id}`` and ``DELETE
/sources/{id}`` used to run the whole delete inside the request. The delete is
one transaction and Postgres does the cascading row work, so its duration is
linear in the container: 211.727 s at 100k objects and 2 067.188 s at 1M
(Plan 11). Through the gateway, ``location /api/`` keeps nginx' default 60 s
``proxy_read_timeout``, so the caller got a 504 while the transaction ran on.

This module moves only the *admission* into the request:

* the route runs the checks the request can answer (existence/visibility, value
  lock) and keeps their status codes (404, 403/record DENY, 409);
* :func:`admit_container_delete` creates one ``DELETE`` task and enqueues the
  worker job, idempotently — a second ``DELETE`` while one is active returns the
  existing task id, and the partial unique index
  ``uq_tasks_active_container_delete`` decides that under two concurrent
  requests;
* the worker job runs the existing service delete unchanged, in its one
  transaction, with the same post-commit side effects.

The task records its target in the FK-free ``target_entity_type`` /
``target_entity_id`` / ``target_name`` columns: the scope FKs on ``tasks`` all
carry ``ON DELETE CASCADE``, so a delete task must not reference its target
through one of them.

Only the three DELETE routes create a delete task — ``POST /tasks`` refuses the
type, the update path refuses a change to or from it, and retry refuses it — so
``tasks:create`` is never a way around the container's ``delete`` record
permission (T-331.2-13-01).
"""

import logging
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import ARRAY, String, bindparam, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.task import Task, TaskStatus, TaskType
from app.schemas.crud import TaskCreate
from app.services import task_service
from app.services.task_log_service import append_task_log

logger = logging.getLogger(__name__)

TARGET_OBJECT_TYPE = "object_type"
TARGET_SCHEMA = "schema"
TARGET_SOURCE = "source"

CONTAINER_DELETE_TASKTYPE = TaskType.DELETE.value

#: A delete task in one of these statuses blocks a second delete of the same
#: container. Mirrors the predicate of ``uq_tasks_active_container_delete``.
ACTIVE_DELETE_STATUSES = (
    TaskStatus.PENDING.value,
    TaskStatus.RUNNING.value,
)

#: Type-only bind for the three raw-SQL admission statements (IN-02, 332.2).
#: The tuple above is the single source and its value is supplied per call, so
#: a status added to it is honoured by all three statements. Capturing a value
#: here at import time would freeze the tuple and leave the statements ignoring
#: a later status again — the drift this bind exists to prevent. ``ARRAY(String)``
#: makes PostgreSQL see a ``text[]`` for the ``String(20)`` status column, so
#: ``current_status = ANY(:statuses)`` compares without a cast.
_ACTIVE_STATUSES_BIND = bindparam("statuses", type_=ARRAY(String))

#: 331.2-15 (PERF-FIX-09): how long a ``RUNNING`` delete task may go without a
#: heartbeat before it counts as interrupted. Eight times the worker's
#: ``HEARTBEAT_INTERVAL_SECONDS`` (15 s): a slow host may miss one or two writes
#: without losing a live delete, and the wait is short enough that a restarted
#: worker clears the block immediately instead of after the old 5-minute rule.
STALE_AFTER_SECONDS = 120

#: 331.2-16 (WR-07): how old a ``PENDING`` delete task must be before its ARQ
#: job is looked at all. This is a guard, not the rule. The worker runs up to ten
#: jobs at once (ARQ's default), so ten long imports or connector syncs put a
#: delete behind them for hours, and an age alone would fail it wrongly — the
#: user would start again and meet the same queue. The rule is whether ARQ still
#: knows the job ``container_delete_<task_id>``; this bound only keeps that
#: lookup away from a job that was dequeued a moment ago and is about to write
#: ``RUNNING``.
PENDING_DELETE_LOST_AFTER_SECONDS = 3600

#: The one wording an interrupted delete carries. It says what happened AND that
#: nothing was removed, so the operator knows a new DELETE is all that is needed.
DELETE_INTERRUPTED_MESSAGE = (
    "Delete interrupted (worker stopped) — nothing was deleted; "
    "start the delete again"
)

#: The task-log line written with the FAILED status (one transaction).
DELETE_INTERRUPTED_LOG = (
    "Delete interrupted: the worker stopped before the delete finished; "
    "nothing was deleted"
)

#: The user-visible label per target kind (the task name reads
#: ``Delete <label> <name>``).
TARGET_LABELS = {
    TARGET_OBJECT_TYPE: "Object type",
    TARGET_SCHEMA: "Schema",
    TARGET_SOURCE: "Source",
}

#: The one wording a refused admission carries. Never names another tenant's
#: container: the caller already passed the route's record-permission gate.
CONTAINER_BUSY_MESSAGE = (
    "The container is being deleted; wait for the delete task to finish"
)


class ContainerDeleteConflict(Exception):
    """Work targets a container whose delete task is active.

    Deliberately NOT a ``ValueError``: the task-creating routes map ValueError to
    their own meanings (404 "not found", 422 "bad input"), and this refusal must
    stay a 409. The one mapping lives in ``app/middleware/exception_handler.py``.
    """


async def find_active_delete_task(
    db: AsyncSession, entity_type: str, entity_id: uuid.UUID
) -> Task | None:
    """The active (PENDING/RUNNING) delete task for one container, if any."""
    result = await db.execute(
        select(Task).where(
            Task.tasktype == CONTAINER_DELETE_TASKTYPE,
            Task.target_entity_type == entity_type,
            Task.target_entity_id == entity_id,
            Task.current_status.in_(ACTIVE_DELETE_STATUSES),
        )
    )
    return result.scalars().first()


def delete_task_watchable(
    task: Task, *, actor_id: uuid.UUID | str | None, is_superuser: bool
) -> bool:
    """Whether ``actor_id`` may read this delete task (331.2-16, WR-05).

    One rule, two readers: the task API's visibility check and the delete
    admission answer (``watchable`` in the 202 body) both call this, so a
    client is never told to follow a task whose ``GET /tasks/{id}`` answers
    ``404``. A delete task names a container other task readers may be DENY'd
    from, so it is visible to its creator and to superusers only.
    """
    if is_superuser:
        return True
    if task.creator_id is None or actor_id is None:
        return False
    # ``UserResponse.id`` is the schema's bounded string while ``Task.creator_id``
    # is a UUID column, so the comparison is normalized. Comparing the two raw
    # values was always False for a non-superuser creator — the creator could not
    # read the task it had just started.
    return str(task.creator_id) == str(actor_id)


def _scope_condition(scope: list[tuple[str, uuid.UUID]]):
    """The SQL predicate that narrows a pass to the given containers."""
    return or_(
        *[
            (Task.target_entity_type == entity_type)
            & (Task.target_entity_id == entity_id)
            for entity_type, entity_id in scope
        ]
    )


async def _mark_interrupted_delete_tasks(
    db: AsyncSession, conditions: list, now: datetime
) -> int:
    """Fail the delete tasks matching ``conditions`` and log each one.

    One conditional ``UPDATE … RETURNING`` decides and records the state, so a
    job that writes ``RUNNING`` between the read and the write is not failed —
    its row no longer matches. The caller owns the commit.
    """
    result = await db.execute(
        update(Task)
        .where(*conditions)
        .values(
            current_status=TaskStatus.FAILED.value,
            error_message=DELETE_INTERRUPTED_MESSAGE,
            completed_at=now,
            updated_at=now,
        )
        .returning(Task.id)
        .execution_options(synchronize_session=False)
    )
    failed_ids = list(result.scalars().all())
    for task_id in failed_ids:
        await append_task_log(
            db, task_id, logging.WARNING, DELETE_INTERRUPTED_LOG
        )
    return len(failed_ids)


async def _pending_delete_task_is_lost(task_id: uuid.UUID) -> bool:
    """True when ARQ no longer knows the delete job of a ``PENDING`` task.

    ``arq.jobs.Job.status()`` is the pool's own answer, never a guessed key
    form: ``not_found`` means the job is neither queued, deferred, in progress
    nor holding a result, so no worker will ever run it. Every other answer —
    including ``in_progress`` for a job a worker dequeued a moment ago — leaves
    the task alone.

    With ``WorkerSettings.keep_result = 0`` a *finished* delete job answers
    ``not_found`` at once instead of ``complete``. That is still correct: the
    job moves its task out of ``PENDING`` before it ends, and only a PENDING task
    is judged here. The one behavioural change is an improvement — a delete job
    that ended without touching its task is now detected as lost after
    ``PENDING_DELETE_LOST_AFTER_SECONDS`` instead of after a 24 h result expiry.

    A queue that cannot be reached raises; the caller logs and touches nothing,
    because "cannot tell" must never be read as "lost".
    """
    from arq.jobs import Job, JobStatus

    pool = await task_service.get_arq_pool()
    job = Job(
        f"{task_service.CONTAINER_DELETE_JOB_ID_PREFIX}{task_id}", pool
    )
    return await job.status() == JobStatus.not_found


async def fail_stale_delete_tasks(
    db: AsyncSession,
    *,
    scope: list[tuple[str, uuid.UUID]] | None = None,
) -> int:
    """Fail delete tasks that no live worker will ever finish (331.2-15/-16).

    Two rules, one helper, for the two states a lost delete task can be in:

    * ``RUNNING`` — liveness is the job's heartbeat, not the task's age: a
      delete that a second worker's start finds running must survive, and a
      delete whose worker died one minute in must not stay an active delete for
      five. A task that never wrote a heartbeat (a job from before the heartbeat
      revision, or one whose writes all failed) is judged by ``started_at``.
    * ``PENDING`` — a queued delete is judged by the queue (WR-07). Ten long
      jobs may legitimately sit ahead of it, so it is failed only when ARQ no
      longer knows its job AND the row is older than
      ``PENDING_DELETE_LOST_AFTER_SECONDS``. A job ARQ still holds is never
      touched, whatever the age; a task inside the bound is not even looked up.

    The status change and its WARNING log line are one conditional
    ``UPDATE … RETURNING`` each; the caller owns the commit, so a recovery pass
    writes them with its own lines, and an admission writes them with the task
    it is about to create. ``scope`` narrows the pass to the containers a
    request is about to touch.

    Returns the number of tasks failed.
    """
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    # COALESCE keeps one predicate for both cases: a NULL heartbeat and a NULL
    # started_at compare as NULL and match nothing, so a task with no timestamp
    # at all is never guessed dead.
    last_seen = func.coalesce(Task.heartbeat_at, Task.started_at)
    running_conditions = [
        Task.tasktype == CONTAINER_DELETE_TASKTYPE,
        Task.current_status == TaskStatus.RUNNING.value,
        last_seen < now - timedelta(seconds=STALE_AFTER_SECONDS),
    ]
    if scope:
        running_conditions.append(_scope_condition(scope))

    failed = await _mark_interrupted_delete_tasks(db, running_conditions, now)

    # PENDING: ask the queue, never the clock alone (WR-07).
    pending_conditions = [
        Task.tasktype == CONTAINER_DELETE_TASKTYPE,
        Task.current_status == TaskStatus.PENDING.value,
        Task.created_at
        < now - timedelta(seconds=PENDING_DELETE_LOST_AFTER_SECONDS),
    ]
    if scope:
        pending_conditions.append(_scope_condition(scope))
    candidates = list(
        (
            await db.execute(select(Task.id).where(*pending_conditions))
        )
        .scalars()
        .all()
    )
    lost: set[uuid.UUID] = set()
    for task_id in candidates:
        try:
            if await _pending_delete_task_is_lost(task_id):
                lost.add(task_id)
        except Exception:
            logger.warning(
                "could not read the ARQ job of PENDING delete task %s; left untouched",
                task_id,
                exc_info=True,
            )
    if lost:
        failed += await _mark_interrupted_delete_tasks(
            db,
            [
                Task.id.in_(lost),
                Task.current_status == TaskStatus.PENDING.value,
            ],
            now,
        )

    if failed:
        logger.warning(
            "marked %d interrupted delete task(s) FAILED", failed
        )
    return failed


async def admit_container_delete(
    db: AsyncSession,
    *,
    entity_type: str,
    entity_id: uuid.UUID,
    display_name: str | None,
    actor_id: uuid.UUID | None,
) -> Task:
    """Create (or reuse) the delete task for one container and enqueue its job.

    The caller has already run the synchronous checks. This function is
    idempotent: an active delete task for the same target is returned as-is.
    Under two concurrent requests the partial unique index rejects the losing
    insert; the loser rolls back, re-reads and returns the winner's row.

    A task left ``RUNNING`` by a worker that is gone, or ``PENDING`` by a queue
    that no longer holds its job, is failed first (331.2-15/-16), so a dead
    delete never stands in the way of a new one.
    """
    await fail_stale_delete_tasks(db, scope=[(entity_type, entity_id)])

    existing = await find_active_delete_task(db, entity_type, entity_id)
    if existing is not None:
        return existing

    label = TARGET_LABELS.get(entity_type, "Container")
    task_data = TaskCreate(
        tasktype=CONTAINER_DELETE_TASKTYPE,
        # A Core task keeps its business step; the delete reports one step.
        current_step="SCHEMA",
        current_status=TaskStatus.PENDING.value,
        name=f"Delete {label} {display_name}" if display_name else f"Delete {label}",
        target_entity_type=entity_type,
        target_entity_id=entity_id,
        target_name=display_name,
    )

    try:
        task = await task_service.create_task(db, task_data, actor_id=actor_id)
    except IntegrityError:
        # Another request won the partial unique index. Its row is committed by
        # the time the conflicting insert fails, so the re-read sees it.
        await db.rollback()
        winner = await find_active_delete_task(db, entity_type, entity_id)
        if winner is None:  # pragma: no cover - the index made this impossible
            raise
        return winner

    try:
        arq_pool = await task_service.get_arq_pool()
        await task_service.enqueue_task_job(
            arq_pool, CONTAINER_DELETE_TASKTYPE, str(task.id), task
        )
    except Exception as exc:
        # The row exists and would keep the partial unique index blocking every
        # later delete of this container. Fail it closed, then surface the
        # enqueue failure so the caller knows nothing will run.
        from app.schemas.crud import TaskUpdate

        logger.exception("failed to enqueue container delete job for task %s", task.id)
        await task_service.update_task(
            db,
            task.id,
            TaskUpdate(
                current_status=TaskStatus.FAILED.value,
                error_message=task_service.safe_error_text(exc, "ARQ enqueue failed"),
            ),
        )
        raise
    return task


async def run_container_delete(db: AsyncSession, task: Task) -> bool | None:
    """Run the container delete the task names, through today's service path.

    Returns the service's ``True``/``False`` (``False`` = the container is
    already gone). The service owns the one transaction, its commit and every
    post-commit side effect; this function adds no transaction of its own.
    """
    from app.services.object_type_service import delete_object_type
    from app.services.schema_service import delete_schema
    from app.services.source_service import delete_source

    if task.target_entity_type is None or task.target_entity_id is None:
        raise ValueError("Delete task carries no target")

    actor_id = task.creator_id
    if task.target_entity_type == TARGET_OBJECT_TYPE:
        return await delete_object_type(db, task.target_entity_id, actor_id)
    if task.target_entity_type == TARGET_SCHEMA:
        return await delete_schema(db, task.target_entity_id, actor_id)
    if task.target_entity_type == TARGET_SOURCE:
        return await delete_source(db, task.target_entity_id, actor_id)
    raise ValueError(f"Unknown delete target kind {task.target_entity_type!r}")


# ---------------------------------------------------------------------------
# Admission refusals — work that targets a container under deletion
# ---------------------------------------------------------------------------


async def _resolve_scope_ids(
    db: AsyncSession,
    *,
    source_id: uuid.UUID | None,
    schema_id: uuid.UUID | None,
    object_type_id: uuid.UUID | None,
) -> tuple[uuid.UUID | None, uuid.UUID | None, uuid.UUID | None]:
    """Fill the missing ancestors of the given container scope."""
    from app.models.object_type import ObjectType
    from app.models.schema import Schema

    if object_type_id is not None and (schema_id is None or source_id is None):
        row = (
            await db.execute(
                select(ObjectType.schema_id).where(ObjectType.id == object_type_id)
            )
        ).first()
        if row is not None and schema_id is None:
            schema_id = row[0]
    if schema_id is not None and source_id is None:
        row = (
            await db.execute(select(Schema.source_id).where(Schema.id == schema_id))
        ).first()
        if row is not None:
            source_id = row[0]
    return source_id, schema_id, object_type_id


async def assert_scope_not_under_deletion(
    db: AsyncSession,
    *,
    source_id: uuid.UUID | None = None,
    schema_id: uuid.UUID | None = None,
    object_type_id: uuid.UUID | None = None,
    exclude_target: tuple[str, uuid.UUID] | None = None,
) -> None:
    """Refuse work that targets a container (or its ancestor) under deletion.

    Runs at task admission, never on the hot write path, against the indexed
    target columns. A delete of a *parent* object type does not delete its
    children (they are disassociated and survive), so only the container itself
    and its schema/source ancestors are checked — not a type's descendants.

    ``exclude_target`` drops one container from the check (331.2-16, WR-06).
    The container DELETE routes pass their own target: a repeated ``DELETE`` is
    idempotent (``202`` with the same task id) and must not be answered ``409``
    by the very delete it is asking about, while a delete of its *ancestors*
    still refuses.

    A delete task whose worker is gone is failed first (331.2-15), and a
    ``PENDING`` one the queue no longer holds too (331.2-16): neither must
    refuse work on a container that nobody is deleting any more.
    """
    source_id, schema_id, object_type_id = await _resolve_scope_ids(
        db, source_id=source_id, schema_id=schema_id, object_type_id=object_type_id
    )
    scope: list[tuple[str, uuid.UUID]] = []
    if source_id is not None:
        scope.append((TARGET_SOURCE, source_id))
    if schema_id is not None:
        scope.append((TARGET_SCHEMA, schema_id))
    if object_type_id is not None:
        scope.append((TARGET_OBJECT_TYPE, object_type_id))
    if not scope:
        return

    await fail_stale_delete_tasks(db, scope=scope)

    terms = [
        (Task.target_entity_type == entity_type)
        & (Task.target_entity_id == entity_id)
        for entity_type, entity_id in scope
        if exclude_target is None
        or (entity_type, entity_id) != exclude_target
    ]
    if not terms:
        return

    result = await db.execute(
        select(Task.id)
        .where(
            Task.tasktype == CONTAINER_DELETE_TASKTYPE,
            Task.current_status.in_(ACTIVE_DELETE_STATUSES),
            or_(*terms),
        )
        .limit(1)
    )
    if result.scalar_one_or_none() is not None:
        raise ContainerDeleteConflict(CONTAINER_BUSY_MESSAGE)


async def assert_source_descendants_not_under_deletion(
    db: AsyncSession, source_id: uuid.UUID
) -> None:
    """Refuse a source delete while a schema or object type of it is deleted.

    The inverse of the ancestor check (331.2-16, WR-06): deleting the source
    removes every schema and ObjectType below it, so an admitted schema or type
    delete would meet the running cascade on the same rows — the second delete's
    re-read blocks and then fails on its own ``DELETE``, which is a FAILED task
    with an internal message instead of the documented ``409``. The source's own
    active delete is deliberately not part of this check: a repeated source
    ``DELETE`` stays idempotent.

    A stale delete is failed first, as in the ancestor check, so a row nobody is
    deleting any more never refuses the source.
    """
    from sqlalchemy import text

    await fail_stale_delete_tasks(db)

    result = await db.execute(
        text(
            """
            SELECT 1
            FROM tasks t
            WHERE t.tasktype = :tasktype
              AND t.current_status = ANY(:statuses)
              AND (
                (
                    t.target_entity_type = 'schema'
                    AND t.target_entity_id IN (
                        SELECT id FROM schemas WHERE source_id = :source_id
                    )
                )
                OR (
                    t.target_entity_type = 'object_type'
                    AND t.target_entity_id IN (
                        SELECT ot.id
                        FROM object_types ot
                        INNER JOIN schemas s ON s.id = ot.schema_id
                        WHERE s.source_id = :source_id
                    )
                )
              )
            LIMIT 1
            """
        ).bindparams(_ACTIVE_STATUSES_BIND),
        {
            "source_id": str(source_id),
            "tasktype": CONTAINER_DELETE_TASKTYPE,
            "statuses": list(ACTIVE_DELETE_STATUSES),
        },
    )
    if result.scalar_one_or_none() is not None:
        raise ContainerDeleteConflict(CONTAINER_BUSY_MESSAGE)


async def assert_schema_descendants_not_under_deletion(
    db: AsyncSession, schema_id: uuid.UUID
) -> None:
    """Refuse a schema delete while an object type of it is deleted.

    The inverse of the ancestor check (331.2-16, WR-06): deleting the schema
    removes every ObjectType below it, so an admitted type delete would meet the
    running cascade on the same rows — the second delete's re-read blocks and
    then fails on its own ``DELETE``, which is a FAILED task with an internal
    message instead of the documented ``409``. The schema's own active delete is
    deliberately not part of this check: a repeated schema ``DELETE`` stays
    idempotent (``202`` with the same task id).

    A stale delete is failed first, as in the ancestor check, so a row nobody is
    deleting any more never refuses the schema.
    """
    from sqlalchemy import text

    await fail_stale_delete_tasks(db)

    result = await db.execute(
        text(
            """
            SELECT 1
            FROM tasks t
            WHERE t.tasktype = :tasktype
              AND t.current_status = ANY(:statuses)
              AND t.target_entity_type = 'object_type'
              AND t.target_entity_id IN (
                  SELECT id FROM object_types WHERE schema_id = :schema_id
              )
            LIMIT 1
            """
        ).bindparams(_ACTIVE_STATUSES_BIND),
        {
            "schema_id": str(schema_id),
            "tasktype": CONTAINER_DELETE_TASKTYPE,
            "statuses": list(ACTIVE_DELETE_STATUSES),
        },
    )
    if result.scalar_one_or_none() is not None:
        raise ContainerDeleteConflict(CONTAINER_BUSY_MESSAGE)


async def assert_no_ancestor_type_delete(
    db: AsyncSession, object_type_id: uuid.UUID
) -> None:
    """Refuse a type delete while a delete of one of its ancestor types is active.

    A parent type's delete disassociates its children rather than deleting them
    (330-05), so the child survives — but the two deletes would still meet on
    the same rows. Refusing the descendant's delete keeps one delete per
    subtree in flight, matching the "no work targets a container under
    deletion" rule.

    The stale pass runs first and unscoped (331.2-15), so this raw-SQL check
    reads exactly the same state the ORM checks see — the predicate is not
    duplicated here.
    """
    from sqlalchemy import text

    await fail_stale_delete_tasks(db)

    result = await db.execute(
        text(
            """
            WITH RECURSIVE ancestors AS (
                SELECT id, parent_id, 0 AS depth
                FROM object_types WHERE id = :type_id
                UNION ALL
                SELECT ot.id, ot.parent_id, a.depth + 1
                FROM object_types ot
                INNER JOIN ancestors a ON ot.id = a.parent_id
                WHERE a.depth < 100
            )
            SELECT 1
            FROM tasks t
            INNER JOIN ancestors a ON a.id = t.target_entity_id
            WHERE t.tasktype = :tasktype
              AND t.current_status = ANY(:statuses)
              AND t.target_entity_type = 'object_type'
              AND a.id <> :type_id
            LIMIT 1
            """
        ).bindparams(_ACTIVE_STATUSES_BIND),
        {
            "type_id": str(object_type_id),
            "tasktype": CONTAINER_DELETE_TASKTYPE,
            "statuses": list(ACTIVE_DELETE_STATUSES),
        },
    )
    if result.scalar_one_or_none() is not None:
        raise ContainerDeleteConflict(CONTAINER_BUSY_MESSAGE)


async def assert_task_scope_not_under_deletion(
    db: AsyncSession, task_data: TaskCreate
) -> None:
    """The ``create_task`` admission hook: resolve the request's scope, then check.

    A CSV import task carries only ``import_id``, so its schema is resolved from
    the Import row; an export run resolves through its Export row. The check is
    skipped for a DELETE task itself (its own admission runs the container
    checks) and for plugin task types (they name no Core container here).
    """
    from app.models.import_export import Export, Import

    if task_data.tasktype == CONTAINER_DELETE_TASKTYPE:
        return
    if task_data.tasktype not in (
        TaskType.IMPORT.value,
        TaskType.EXPORT.value,
        TaskType.REINDEX.value,
    ):
        return

    source_id = task_data.source_id
    schema_id = task_data.schema_id
    object_type_id = task_data.object_type_id

    if schema_id is None and task_data.import_id is not None:
        schema_id = (
            await db.execute(
                select(Import.schema_id).where(Import.id == task_data.import_id)
            )
        ).scalar_one_or_none()
    if schema_id is None and task_data.export_id is not None:
        schema_id = (
            await db.execute(
                select(Export.schema_id).where(Export.id == task_data.export_id)
            )
        ).scalar_one_or_none()

    await assert_scope_not_under_deletion(
        db,
        source_id=source_id,
        schema_id=schema_id,
        object_type_id=object_type_id,
    )
