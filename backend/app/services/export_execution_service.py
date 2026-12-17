"""CSV export execution orchestration.

Resolves the ExportDefinition, Target and the principal's visible scope, then
streams the ObjectType to the CSV file one keyset page at a time: per page it
queries the page's Objects, ObjectValues and ObjectRefs, and hands the page to
the pure CsvExportConnector. Keeps the ARQ worker thin, the connector pure, and
worker memory bounded by a page instead of by the ObjectType's size.
"""

import asyncio
import logging
import os
import re
import uuid
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.export_definition import ExportDefinition
from app.models.target import Target
from app.models.object import Object
from app.models.object_value import ObjectValue
from app.models.object_ref import ObjectRef
from app.models.object_type_attribute import ObjectTypeAttribute
from app.models.status import Status
from app.models.task import Task
from app.models.user import User
from app.services.connectors.csv_connector import (
    CsvExportConnector,
    CsvExportResult,
    CsvPage,
    status_value_id,
)
from app.services.export_service import update_export
from app.services.object_ref_service import (
    denied_ref_attribute_clause,
    hidden_ref_clause,
)
from app.services.select_option_service import build_option_map
from app.services.value_visibility import (
    apply_value_visibility,
    attribute_visibility_joins,
    resolve_principal_roles,
    visible_attribute_conditions,
    visible_object_ids_subquery,
)
from app.schemas.crud import ExportUpdate
from app.services import task_service

logger = logging.getLogger(__name__)

# WR-04: Target.config["file_path"] is a client-settable string (gated only by
# require_permission("targets", "create")) with no path-sanitizing validator. Mirrors
# the EXPORT_ROOT containment check applied to the read side in app/api/exports.py (CR-01)
# so a Target can't be pointed at an arbitrary writable location on the backend host.
EXPORT_ROOT = os.path.realpath(os.getenv("EXPORT_ROOT", "/tmp/exports"))


def _sanitize_filename(name: str) -> str:
    """Replace non-alphanumeric chars with _, strip leading/trailing _.

    Consecutive non-alphanumeric characters collapse to a single underscore so
    "My Export!@# Definition" becomes "My_Export_Definition" (not
    "My_Export____Definition").
    """
    sanitized = re.sub(r"[^a-zA-Z0-9]+", "_", name)
    return sanitized.strip("_") or "export"


# EXT-03-H5 (D-19): asyncpg accepts at most 32 767 bind parameters in one
# statement — measured once by a probe against the live driver (32 767
# succeed, 32 768 raise ``InterfaceError``). The value and reference
# selections below are subqueries now and bind none of the object ids; this
# bound covers the one remaining materialised id list in the export path, the
# reference *targets*, whose ids come from already-loaded rows and therefore
# cannot become a subquery.
MAX_BIND_IDS = 5_000


# PERF-FIX-03: the export streams one page at a time, so the worker's peak is
# this many Object rows plus their values/refs — never the ObjectType's size.
# 1 000 keeps a page's bind list far below MAX_BIND_IDS and one page's rows well
# inside the worker's memory budget. Read at call time so a test can narrow it.
EXPORT_PAGE_SIZE = 1_000


async def _load_by_id_chunks(
    db: AsyncSession,
    model,
    column,
    ids,
    *,
    chunk_size: int = MAX_BIND_IDS,
    extra_conditions: tuple = (),
) -> list:
    """Load ``model`` rows whose ``column`` is in ``ids``, ``chunk_size`` binds at a time.

    One statement per chunk keeps every bind list under the driver ceiling; a
    caller that already holds the ids in memory (reference targets) has no
    query-shaped alternative. ``extra_conditions`` are additional WHERE
    clauses — the export passes the principal's visible-object predicate so a
    lookup can never load a row outside the caller's scope.
    """
    unique_ids = list(dict.fromkeys(ids))
    rows: list = []
    for start in range(0, len(unique_ids), chunk_size):
        statement = select(model).where(
            column.in_(unique_ids[start:start + chunk_size])
        )
        for condition in extra_conditions:
            statement = statement.where(condition)
        result = await db.execute(statement)
        rows.extend(result.scalars().all())
    return rows


def _object_scope_subquery(object_type_id: uuid.UUID):
    """``select(objects.id)`` for one ObjectType — the export's row universe.

    A subquery, never a materialised id list: ``IN (SELECT ...)`` binds no
    parameter per object, so an ObjectType of any size stays under the driver's
    parameter ceiling (EXT-03-H5).
    """
    return select(Object.id).where(Object.object_type_id == object_type_id)


def _value_selection_statement(object_type_id: uuid.UUID, *, object_scope=None):
    """ObjectValue selection scoped by the object subquery (no id list)."""
    scope = object_scope if object_scope is not None else _object_scope_subquery(object_type_id)
    return select(ObjectValue).where(ObjectValue.object_id.in_(scope))


def _ref_selection_statement(
    object_type_id: uuid.UUID, *, object_scope=None, target_scope=None
):
    """ObjectRef selection scoped by the object subquery on **both** ends.

    Mirrors the REST reference path's ``visible_ref_conditions``: a reference
    whose other end is record-DENIED is hidden completely, so its target's
    name never reaches the CSV. ``target_scope`` is the principal's
    visible-object subquery *without* the exported ObjectType restriction — a
    reference may legitimately target another type, and only the visibility
    predicate (not the export's row universe) applies to that end.
    """
    scope = object_scope if object_scope is not None else _object_scope_subquery(object_type_id)
    target_scope = target_scope if target_scope is not None else scope
    return select(ObjectRef).where(
        ObjectRef.from_object_id.in_(scope),
        ObjectRef.to_object_id.in_(target_scope),
    )


async def _value_selection_for_principal(
    db: AsyncSession,
    object_type_id: uuid.UUID,
    object_scope,
    principal_id: uuid.UUID,
    is_superuser: bool,
    role_ids: list[uuid.UUID] | None,
):
    """ObjectValue selection for the export: object scope + attribute predicate.

    The attribute-type record DENY and ``is_hidden`` are applied here, at
    selection time — never to the produced file, so no intermediate CSV carries
    a denied value. A superuser receives no clause (RLR-05 bypass).

    The joins come from :func:`attribute_visibility_joins` — the object-level
    half is not needed here because the row universe is already scoped through
    ``object_scope`` (an ``IN (subquery)``), and
    :func:`visible_attribute_conditions` never emits the object clause. The
    GraphQL value loader, which composes ``visible_value_conditions``, takes
    all three pairs instead.
    """
    statement = apply_value_visibility(
        _value_selection_statement(object_type_id, object_scope=object_scope),
        [],
        joins=attribute_visibility_joins(),
    )
    for clause in await visible_attribute_conditions(
        db, str(principal_id), is_superuser, role_ids=role_ids
    ):
        statement = statement.where(clause)
    return statement


async def _resolve_export_principal(
    db: AsyncSession,
    task_id: uuid.UUID | None,
    principal_id: uuid.UUID | None,
) -> uuid.UUID:
    """The user whose visibility the export rows are keyed on — fail closed.

    ``Export.creator_id`` records who *owns* the row, but it is not the
    authority for content selection here: the principal comes either from the
    explicit ``principal_id`` (direct callers) or from ``Task.creator_id`` (the
    worker path; a scheduled clone inherits the permanent template's creator, a
    retry inherits the original row's).

    A task row whose ``creator_id`` is NULL is a legacy or system task; it must
    fail closed instead of inventing a principal, because exporting unfiltered
    rows for it would reopen exactly the leak the selection below closes.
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
            f"Export task {task_id} has no creator; refusing to export without "
            "a resolvable principal"
        )
    raise ValueError(
        "Export requires a resolvable principal: pass principal_id or a task_id "
        "whose creator is set"
    )


async def _resolve_export_visibility(
    db: AsyncSession, principal_id: uuid.UUID
) -> tuple[bool, list[uuid.UUID] | None]:
    """``(is_superuser, role_ids)`` for the acting principal.

    A principal with no matching user row fails closed — the same refusal as an
    unresolvable principal, never an unfiltered export.
    """
    user = (
        await db.execute(select(User).where(User.id == principal_id))
    ).scalar_one_or_none()
    if user is None:
        raise ValueError(f"Export principal {principal_id} does not exist")
    role_ids = await resolve_principal_roles(db, str(user.id), user.is_superuser)
    return user.is_superuser, role_ids


# ─── keyset paging: one page of objects, values and refs at a time ────


def _object_page_statement(object_scope, last_id: uuid.UUID | None):
    """One keyset page of the exported ObjectType, ordered by ``objects.id``.

    Keyset, not ``OFFSET``: the predicate is ``objects.id > :last_id`` from the
    second page on, so page *k* costs the same as page 1 and a row inserted
    mid-run can neither shift nor duplicate a row. The scope stays the
    principal's subquery (EXT-03-H5) — no object-id list is ever bound.
    """
    statement = select(Object).where(Object.id.in_(object_scope))
    if last_id is not None:
        statement = statement.where(Object.id > last_id)
    return statement.order_by(Object.id).limit(EXPORT_PAGE_SIZE)


async def _object_page(db: AsyncSession, object_scope, last_id: uuid.UUID | None = None) -> list[Object]:
    """Load the next page of Objects (empty list = no more pages)."""
    result = await db.execute(_object_page_statement(object_scope, last_id))
    return list(result.scalars().all())


async def _count_objects(db: AsyncSession, object_scope) -> int:
    """The export's honest total: the selected Object count, without loading rows."""
    result = await db.execute(select(func.count()).select_from(object_scope.subquery()))
    return int(result.scalar_one())


async def _page_values(
    db: AsyncSession,
    object_type_id: uuid.UUID,
    object_scope,
    principal_id: uuid.UUID,
    is_superuser: bool,
    role_ids: list[uuid.UUID] | None,
    page_ids: list[uuid.UUID],
):
    """One page's ObjectValues: the principal-filtered selection, page-bounded.

    The attribute-type DENY / ``is_hidden`` predicate comes from
    :func:`_value_selection_for_principal` exactly as before — the page's id
    list only narrows an already-scoped selection, it never widens it.
    """
    statement = await _value_selection_for_principal(
        db, object_type_id, object_scope, principal_id, is_superuser, role_ids,
    )
    result = await db.execute(statement.where(ObjectValue.object_id.in_(page_ids)))
    return list(result.scalars().all())


async def _page_refs(
    db: AsyncSession,
    object_type_id: uuid.UUID,
    *,
    object_scope,
    target_scope,
    page_ids: list[uuid.UUID],
    extra_conditions: tuple = (),
):
    """One page's ObjectRefs, with the hidden/denied attribute clauses applied."""
    statement = _ref_selection_statement(
        object_type_id, object_scope=object_scope, target_scope=target_scope
    )
    for condition in extra_conditions:
        statement = statement.where(condition)
    result = await db.execute(statement.where(ObjectRef.from_object_id.in_(page_ids)))
    return list(result.scalars().all())


async def _fill_status_cache(
    db: AsyncSession,
    values: list[ObjectValue],
    type_cache: dict[uuid.UUID, str],
    status_cache: dict[uuid.UUID, str],
) -> None:
    """Add this page's previously unseen Status names to the run-wide cache.

    The cache itself is bounded by the number of Statuses; only the lookup is
    per page, so no whole-type value load is needed to prefill it.
    """
    for value in values:
        if type_cache.get(value.object_type_attribute_id) != "status":
            continue
        status_uuid = status_value_id(value)
        if status_uuid is None or status_uuid in status_cache:
            continue
        result = await db.execute(select(Status).where(Status.id == status_uuid))
        status_obj = result.scalar_one_or_none()
        if status_obj:
            status_cache[status_uuid] = status_obj.name


async def _page_target_names(
    db: AsyncSession,
    refs: list[ObjectRef],
    visible_objects,
) -> dict[uuid.UUID, str]:
    """Names of this page's reference targets — never the type's whole target set.

    The visible-object predicate applies here as well: the ref selection already
    dropped hidden targets, and this keeps the name cache itself from ever
    carrying a denied name.
    """
    target_ids = {ref.to_object_id for ref in refs}
    if not target_ids:
        return {}
    # EXT-03-H5: these ids come from already-loaded ref rows, so they cannot
    # become a subquery — chunk them under the driver's bind ceiling instead.
    names: dict[uuid.UUID, str] = {}
    for obj in await _load_by_id_chunks(
        db, Object, Object.id, target_ids,
        extra_conditions=(Object.id.in_(visible_objects),),
    ):
        names[obj.id] = obj.name
    return names


async def _csv_pages(
    db: AsyncSession,
    *,
    object_scope,
    visible_objects,
    object_type_id: uuid.UUID,
    principal_id: uuid.UUID,
    is_superuser: bool,
    role_ids: list[uuid.UUID] | None,
    type_cache: dict[uuid.UUID, str],
    status_cache: dict[uuid.UUID, str],
    ref_conditions: tuple,
    task_id: uuid.UUID | None,
):
    """Yield one :class:`CsvPage` per keyset page until the type is exhausted.

    Every page boundary is an ``await``, so a cancellation requested mid-export
    stops at the next page instead of after the whole type; the caller's open
    sink then closes with the partially written file removed.
    """
    last_id: uuid.UUID | None = None
    processed = 0
    while True:
        objects = await _object_page(db, object_scope, last_id)
        if not objects:
            return
        if processed and task_id is not None:
            await task_service.update_task_progress(
                db, task_id, processed_objects=processed
            )

        page_ids = [obj.id for obj in objects]
        page_values = await _page_values(
            db, object_type_id, object_scope, principal_id, is_superuser,
            role_ids, page_ids,
        )
        await _fill_status_cache(db, page_values, type_cache, status_cache)
        page_refs = await _page_refs(
            db, object_type_id,
            object_scope=object_scope,
            target_scope=visible_objects,
            page_ids=page_ids,
            extra_conditions=ref_conditions,
        )

        values_by_object: dict[uuid.UUID, list[ObjectValue]] = {}
        for value in page_values:
            values_by_object.setdefault(value.object_id, []).append(value)
        refs_by_object: dict[uuid.UUID, list[ObjectRef]] = {}
        for ref in page_refs:
            refs_by_object.setdefault(ref.from_object_id, []).append(ref)

        yield CsvPage(
            objects=objects,
            values_by_object=values_by_object,
            refs_by_object=refs_by_object,
            obj_name_cache=await _page_target_names(db, page_refs, visible_objects),
        )

        processed += len(objects)
        last_id = objects[-1].id
        if len(objects) < EXPORT_PAGE_SIZE:
            return


async def execute_csv_export(
    db: AsyncSession,
    export_definition_id: uuid.UUID,
    export_id: uuid.UUID,
    task_id: uuid.UUID | None = None,
    principal_id: uuid.UUID | None = None,
) -> CsvExportResult:
    """Orchestrate a CSV export execution.

    1. Resolve the acting principal (fail closed when none resolves)
    2. Load ExportDefinition + Target config
    3. Count the Objects visible to that principal for the definition's object_type_id
    4. Page through them by key (``ORDER BY objects.id``), and for each page query
       that page's ObjectValues and ObjectRefs (attribute-filtered)
    5. Preload attribute metadata and lookup caches
    6. Stream the pages through CsvExportConnector into ``<file>.partial``, then
       rename it to the Target's configured file_path directory
    7. Update Export.object_key with the resolved file path

    `task_id` (Phase 247, D-12/D-13) is optional: when supplied, the real
    selected-Object total is published onto the Task before the walk and the
    completed row count is booked as the reconciled terminal pair by the task
    service — the caller's own Export counters are unaffected either way.

    `principal_id` (317-08, SEC313-17) is the user the row selection is keyed
    on. Without it the principal is `Task.creator_id` for the supplied
    `task_id`; when neither resolves, the call raises before any selection
    query or file write. See `_resolve_export_principal`.
    """
    # D-05/SEC313-17: resolve the acting principal before anything else so an
    # unattributable export writes no file and queries no row.
    principal_id = await _resolve_export_principal(db, task_id, principal_id)
    is_superuser, role_ids = await _resolve_export_visibility(db, principal_id)

    # Load ExportDefinition
    result = await db.execute(
        select(ExportDefinition).where(ExportDefinition.id == export_definition_id)
    )
    definition = result.scalar_one_or_none()
    if not definition:
        raise ValueError(f"ExportDefinition {export_definition_id} not found")

    # Load Target for CSV config (file_path, delimiter, encoding)
    result = await db.execute(
        select(Target).where(Target.id == definition.target_id)
    )
    target = result.scalar_one_or_none()
    if not target:
        raise ValueError(f"Target {definition.target_id} not found for ExportDefinition")

    target_config = target.config or {}
    if not target.export_folder:
        raise ValueError(f"Target {target.id} has no export_folder configured")
    file_dir = os.path.join(EXPORT_ROOT, target.export_folder)
    delimiter = target_config.get("delimiter", ",")
    encoding = target_config.get("encoding", "utf-8")

    # WR-04: reject any export_folder that resolves outside EXPORT_ROOT before ever
    # touching the filesystem (directory traversal, absolute paths, symlink escapes).
    resolved_dir = await asyncio.to_thread(os.path.realpath, file_dir)
    if resolved_dir != EXPORT_ROOT and not resolved_dir.startswith(EXPORT_ROOT + os.sep):
        raise ValueError(
            f"Target export_folder '{target.export_folder}' resolves outside the "
            f"permitted export root ({EXPORT_ROOT})"
        )
    file_dir = resolved_dir

    # Ensure output directory exists
    os.makedirs(file_dir, exist_ok=True)

    # Resolve filename. The export id makes the path unique per run: the name
    # and a second-resolution timestamp alone let two runs of the same
    # definition (two users, or a schedule and a manual start, in one second)
    # share one ``.partial`` and one published file, so both Export rows pointed
    # at whichever run finished last — the download checks the row's owner, not
    # the file's writer, and handed one principal the other's rows.
    timestamp = datetime.now(timezone.utc).replace(tzinfo=None).strftime("%Y%m%d_%H%M%S")
    safe_name = _sanitize_filename(definition.name)
    filename = f"{safe_name}_{timestamp}_{export_id}.csv"
    file_path = os.path.join(file_dir, filename)

    # D-05/SEC313-17: the export's row set is the acting principal's, not the
    # worker's. The object-level predicate is applied at selection time, so a
    # denied object's row is never loaded and no intermediate state carries it.
    # `visible_objects` stays unrestricted by ObjectType: it is the both-ends
    # reference predicate's source, and reference targets may live in another
    # type.
    visible_objects = await visible_object_ids_subquery(
        db, str(principal_id), is_superuser, role_ids=role_ids
    )
    object_scope = visible_objects.where(
        Object.object_type_id == definition.object_type_id
    )

    # Phase 247 (D-12): the real selected-Object count is the honest CSV
    # export total — published before a single row is read, and read without
    # loading one row.
    total_objects = await _count_objects(db, object_scope)
    if task_id is not None:
        await task_service.update_task_progress(db, task_id, total_objects=total_objects)

    # The two reference-attribute clauses are metadata decisions (SEC313-97 /
    # AUTHZ-08), not per-page facts — resolve them once and hand them to every
    # page's reference statement.
    ref_conditions: list = []
    hidden_reference_clause = await hidden_ref_clause(db)
    if hidden_reference_clause is not None:
        ref_conditions.append(hidden_reference_clause)
    # AUTHZ-08 / D-08: unlike the hidden clause above, this one *is*
    # principal-scoped, so it is handed the principal's is_superuser — without
    # it the clause's own superuser branch never runs and an administrator's
    # export would lose the references. ``role_ids`` is the pair the selection
    # already resolved (None for a superuser), so the request keeps one role
    # resolution.
    denied_reference_clause = await denied_ref_attribute_clause(
        db,
        user_id=str(principal_id),
        role_ids=role_ids,
        is_superuser=is_superuser,
    )
    if denied_reference_clause is not None:
        ref_conditions.append(denied_reference_clause)

    # Preload attribute cache + type_cache. Only the mapped attributes matter —
    # the connector formats nothing else — and taking them from the mappings
    # rather than from every value of the type is what lets the values be paged
    # instead of loaded whole. type_cache is pre-extracted in async context to
    # avoid MissingGreenletError when the synchronous connector reads data_type.
    attr_ids = set()
    for mapping in definition.field_mappings:
        if isinstance(mapping["attr_id"], str):
            attr_ids.add(uuid.UUID(mapping["attr_id"]))
        else:
            attr_ids.add(mapping["attr_id"])

    attr_cache: dict[uuid.UUID, ObjectTypeAttribute] = {}
    type_cache: dict[uuid.UUID, str] = {}  # attr_id -> data_type string
    if attr_ids:
        result = await db.execute(
            select(ObjectTypeAttribute)
            .options(selectinload(ObjectTypeAttribute.attribute_type))
            .where(ObjectTypeAttribute.id.in_(list(attr_ids)))
        )
        for attr in result.scalars().all():
            attr_cache[attr.id] = attr
            if attr.attribute_type:
                # data_type is a plain String(50) column (see AttributeType model), not a native
                # SQLAlchemy Enum — SQLAlchemy returns a plain str here, never an enum instance,
                # so .value raised AttributeError on every row.
                type_cache[attr.id] = attr.attribute_type.data_type

    # The status name cache is run-wide (bounded by the number of Statuses) but
    # filled per page in ``_csv_pages`` — never from a whole-type value load.
    status_cache: dict[uuid.UUID, str] = {}

    # Preload user/group name caches (D-15: str(uuid) -> username/name), only
    # when the exported ObjectType's attributes actually include USER/GROUP
    # types — mirrors status_cache's shape (id -> display value).
    user_cache: dict[str, str] = {}
    group_cache: dict[str, str] = {}
    if any(dt == "user" for dt in type_cache.values()):
        from app.models.user import User
        users_result = await db.execute(select(User))
        for u in users_result.scalars().all():
            user_cache[str(u.id)] = u.username
    if any(dt == "group" for dt in type_cache.values()):
        from app.models.group import Group
        groups_result = await db.execute(select(Group))
        for g in groups_result.scalars().all():
            group_cache[str(g.id)] = g.name

    # Preload SELECT option cache (D-12: id -> base display value, built from
    # the already-loaded attr_cache structures; base-language only — no lang
    # dimension, translations never consulted).
    select_cache: dict[uuid.UUID, dict[str, str]] = {}
    for attr_id, attr in attr_cache.items():
        if type_cache.get(attr_id) == "select":
            option_map = build_option_map(attr)
            if option_map:
                select_cache[attr_id] = option_map

    connector = CsvExportConnector(delimiter=delimiter, encoding=encoding)

    # CR-03: whenever every field mapping failed to resolve (empty
    # field_mappings, or every attr_id stale/deleted) there is no header to
    # write. Raise before the file is opened — a file with no header, and in
    # particular a stray ``.partial``, must never appear — so the caller in
    # worker.py marks the task FAILED with a useful error_message instead of
    # pointing at a path that was never created.
    headers, valid_mappings, skipped = connector._prepare_columns(
        definition.field_mappings, attr_cache, type_cache
    )
    if not valid_mappings:
        raise ValueError(
            f"No valid field mappings resolved for export definition "
            f"{export_definition_id} — {len(skipped)} skipped"
        )

    # PERF-FIX-03: one page at a time into the open sink — no whole-type load,
    # no whole-file string. A page that fails (or a cancellation, which lands at
    # the next page's await) must not leave a truncated CSV that looks like a
    # finished export, so the bytes go to ``<file>.partial`` and the published
    # name appears only after the last page. The connector is synchronous by
    # contract (no async/ORM concerns), so this loop drives its shared
    # ``write_rows`` with the page ``_csv_pages`` produced.
    partial_path = f"{file_path}.partial"
    row_count = 0
    try:
        sink = await asyncio.to_thread(
            open, partial_path, "w", newline="", encoding=encoding
        )
        with sink:
            writer = connector._make_writer(sink)
            connector.write_header(writer, headers)
            async for page in _csv_pages(
                db,
                object_scope=object_scope,
                visible_objects=visible_objects,
                object_type_id=definition.object_type_id,
                principal_id=principal_id,
                is_superuser=is_superuser,
                role_ids=role_ids,
                type_cache=type_cache,
                status_cache=status_cache,
                ref_conditions=tuple(ref_conditions),
                task_id=task_id,
            ):
                row_count += connector.write_rows(
                    writer,
                    page.objects,
                    page.values_by_object,
                    page.refs_by_object,
                    valid_mappings,
                    attr_cache,
                    type_cache,
                    status_cache,
                    page.obj_name_cache,
                    select_cache,
                    user_cache,
                    group_cache,
                )
        os.replace(partial_path, file_path)
    except BaseException:
        try:
            if os.path.exists(partial_path):  # noqa: ASYNC240 - error-path cleanup of one partial file
                os.remove(partial_path)
        except OSError:  # a leftover is logged, never allowed to mask the cause
            logger.warning("could not remove partial export file %s", partial_path, exc_info=True)
        raise

    csv_result = CsvExportResult(
        csv_content="",
        row_count=row_count,
        columns=headers,
        columns_skipped=skipped,
        file_path=file_path,
    )

    # Update Export.object_key with resolved path. System-authored: this is the
    # CSV executor's own write, never a caller-supplied value (no request schema
    # carries object_key). Only set after the rename, so the row never names a
    # file that is still being written.
    await update_export(db, export_id, ExportUpdate(), object_key=file_path)

    # D-05: the start total is a live count and the walk pages a live set, so a
    # delete between two pages can leave fewer written rows than the count
    # published before the walk. The file is the truth — it is already renamed
    # into place above — so the terminal booking reconciles both counters to
    # the rows actually written (the one legitimate shrink) and logs the
    # difference instead of raising. update_task_progress's monotonic guard is
    # deliberately untouched for every other caller.
    if task_id is not None:
        if total_objects != csv_result.row_count:
            logger.warning(
                "Export task %s: start count %d, written rows %d "
                "(difference %+d); completing because the file is written",
                task_id,
                total_objects,
                csv_result.row_count,
                csv_result.row_count - total_objects,
            )
        await task_service.reconcile_task_progress(
            db,
            task_id,
            processed_objects=csv_result.row_count,
            total_objects=csv_result.row_count,
        )

    return csv_result
