import json
import re
import uuid
from typing import List
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, status, Query, Response, UploadFile, File
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import select as sa_select, text as sa_text, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.models import Object, ObjectTypeAttribute, ObjectValue
from app.schemas.crud import (
    ObjectCreate, ObjectUpdate, ObjectResponse, ObjectGraphResponse,
    ObjectGroupResponse, ObjectValueCreate, ObjectValueResponse, ObjectValueUpdate,
    ObjectWithValuesResponse,
)
from app.schemas.auth import UserResponse
from app.schemas.classification import CLASSIFICATION_INPUT_FIELDS
from app.schemas.object_file import ObjectFileResponse
from app.schemas.object_comment import ObjectCommentCreate, ObjectCommentResponse
from app.services.auth_service import (
    assert_permission, get_current_user, require_permission, require_record_permission,
)
from app.services.record_permission_service import resolve_record_permission
from app.services.value_visibility import assert_container_access, assert_record_action_allowed
from app.services.filter_utils import build_filter_clause
from app.services.translation_service import validate_read_language
from app.api.fields import objects_fields, filter_fields
from app.api.pagination import OBJECTS_DEFAULT_LIMIT, MAX_LIMIT
from app.services.object_service import (
    create_object, list_objects, get_object, update_object, delete_object
)
from app.services.object_value_service import (
    create_object_value,
    finalize_value_write,
    load_written_values,
    update_object_value,
    VALUE_WRITE_NOOP_ATTRIBUTE,
    _as_naive_utc,
)
from app.services.object_group_service import MAX_BUCKET_CAP, group_objects
from app.services.sort_utils import SortValidationError, resolve_sort
from app.services.classification_service import (
    attach_classifications, classification_fields_differ, classification_kwargs,
)
from app.services.value_lock_service import ValueLockConflict, released_attribute_ids
from app.services.graph_service import get_object_graph
from app.services.object_file_service import (
    create_object_file as create_object_file_svc,
    list_object_files as list_object_files_svc,
    get_object_file as get_object_file_svc,
    stream_object_file as stream_object_file_svc,
    delete_object_file as delete_object_file_svc,
)
from app.services.object_comment_service import (
    create_object_comment as create_object_comment_svc,
    list_object_comments as list_object_comments_svc,
    delete_object_comment as delete_object_comment_svc,
)

router = APIRouter(prefix="/objects", tags=["objects"])

#: Empty stand-in for a request without a ``values`` array (never mutated).
EMPTY_VALUES: list = []

#: The scalar record fields of a PATCH/POST body. The classification fields
#: (``CLASSIFICATION_INPUT_FIELDS``) are the other object-side half; a `values`
#: entry is never one of them, so a values-only body needs only the value right.
OBJECT_FIELD_NAMES = frozenset({"name", "schema_id", "object_type_id"})

#: Characters that must never appear inside the quoted ASCII fallback of a
#: Content-Disposition filename (T-279-07): controls, quote, backslash.
_UNSAFE_FILENAME_CHARS = re.compile(r'[\x00-\x1f\x7f"\\]')


def _attachment_disposition(filename: str) -> str:
    """RFC-safe `attachment` disposition preserving the stored original name
    (D-13/D-15, T-279-07): the untrusted filename is percent-encoded into the
    RFC 5987 `filename*` parameter, never interpolated as raw header text;
    the quoted fallback is transliterated to ASCII-clean characters (non-ASCII
    bytes become '?', unsafe ASCII characters become '_').
    """
    ascii_fallback = filename.encode("ascii", "replace").decode("ascii")
    fallback = _UNSAFE_FILENAME_CHARS.sub("_", ascii_fallback)
    encoded = quote(filename, safe="")
    if fallback:
        return f'attachment; filename="{fallback}"; filename*=UTF-8\'\'{encoded}'
    return f"attachment; filename*=UTF-8''{encoded}"

_ALLOWED_OPERATORS = {"eq", "gt", "lt", "gte", "lte", "between", "contains", "starts_with", "before", "after"}


def _pair_sort_params(
    fields_raw: list[str] | None, directions_raw: list[str] | None
) -> list[tuple[str, str | None]]:
    """Pair repeated ``sort_by``/``sort_order`` values into one ordered vector.

    D-08: several keys are expressed as repeated parameters, never as a
    comma-string or a JSON array. The position in the request is the priority.
    A missing direction stays ``None`` here and defaults to ``asc`` in the
    resolver; a direction without a key is a client error — except the one
    pre-existing spelling ``?sort_order=desc`` alone, which has always meant
    ``name`` DESC and must keep doing so unchanged.
    """
    fields = list(fields_raw or [])
    directions = list(directions_raw or [])
    if not fields:
        if not directions:
            return []
        if len(directions) == 1:
            return [("name", directions[0])]
        raise SortValidationError("sort_order: more directions than sort_by keys")
    if len(directions) > len(fields):
        raise SortValidationError("sort_order: more directions than sort_by keys")
    return [
        (field, directions[index] if index < len(directions) else None)
        for index, field in enumerate(fields)
    ]


def _reject_duplicate_sort_fields(
    pairs: list[tuple[str, str | None]],
) -> list[tuple[str, str | None]]:
    """Fail closed on the same key twice in one request (P-13).

    Last-wins would silently discard a key the caller believes is active. The
    canonical (resolved) duplicate check stays in ``resolve_sort``; this one
    catches the identical raw token before the first attribute lookup.
    """
    seen: set[str] = set()
    for token, _direction in pairs:
        if token in seen:
            raise SortValidationError(f"sort_by: duplicate sort key '{token}'")
        seen.add(token)
    return pairs


def _validate_tree_ops(tree: dict) -> None:
    """Recursively validate that all operators in the filter tree are valid.

    Raises HTTPException with 422 if any invalid operator is found.
    """
    op = tree.get("op")
    if op and op not in ("AND", "OR"):
        raise HTTPException(
            status_code=422,
            detail=f"filter_tree: invalid operator '{op}'. Must be 'AND' or 'OR'"
        )

    # Validate conditions
    for cond in tree.get("conditions", []):
        if cond.get("type") == "system_date":
            # Internal AQL leaf (created/updated on the object's own timestamp
            # columns). AQL builds it internally and never serializes it back,
            # so accepting it here would open a second, undocumented contract.
            raise HTTPException(
                status_code=422,
                detail="filter_tree: system_date conditions are internal"
            )
        cond_op = cond.get("op")
        if cond_op not in _ALLOWED_OPERATORS:
            raise HTTPException(
                status_code=422,
                detail=f"filter_tree: unknown operator '{cond_op}'. Valid operators: {', '.join(sorted(_ALLOWED_OPERATORS))}"
            )

    # Recursively validate child groups
    for group in tree.get("groups", []):
        _validate_tree_ops(group)


def _parse_filter_payloads(
    filter_tree_raw: str | None, attr_filters_raw: str | None
) -> tuple[dict | None, dict | None]:
    """Parse the two JSON filter parameters the object query routes share.

    One definition for the list and the group route: the 422 detail strings and
    the operator whitelist are published API text, and a second copy would drift
    the day one of them changes. ``attr_filters`` is only evaluated when no tree
    is given — a tree supersedes it, as it always has.
    """
    parsed_tree = None
    if filter_tree_raw:
        try:
            parsed_tree = json.loads(filter_tree_raw)
        except (json.JSONDecodeError, TypeError):
            raise HTTPException(status_code=422, detail="filter_tree: invalid JSON")
        # Basic structural validation
        if not isinstance(parsed_tree, dict):
            raise HTTPException(status_code=422, detail="filter_tree: must be a JSON object")
        if "op" not in parsed_tree:
            raise HTTPException(status_code=422, detail="filter_tree: missing required 'op' field")
        # Validate operators in tree recursively to catch bad op names early
        _validate_tree_ops(parsed_tree)

    parsed_filters = None
    if attr_filters_raw and not parsed_tree:
        try:
            parsed_filters = json.loads(attr_filters_raw)
        except (json.JSONDecodeError, TypeError):
            pass
    # Validate structured filter operators early — rejects unknown operator names with 422.
    # This does NOT know the attribute's dtype yet (that requires a DB lookup that only
    # happens inside list_objects()/build_filter_clause) — so it can only catch op names
    # that don't exist at all (e.g. "regex"), not type/operator mismatches (e.g. "gt" on a
    # TEXT attribute). That case is caught by build_filter_clause's ValueError, below.
    if parsed_filters:
        for attr_id_str, filter_val in list(parsed_filters.items()):
            if isinstance(filter_val, dict):
                op = filter_val.get("op")
                if op is None:
                    raise HTTPException(
                        status_code=422,
                        detail=f"attr_filters: missing required 'op' field in filter for attribute {attr_id_str}"
                    )
                if op not in ("eq", "gt", "lt", "gte", "lte", "between", "contains", "starts_with", "before", "after"):
                    raise HTTPException(
                        status_code=422,
                        detail=f"attr_filters: unknown operator '{op}' in filter for attribute {attr_id_str}. Valid operators: eq, gt, lt, gte, lte, between, contains, starts_with, before, after"
                    )
    return parsed_tree, parsed_filters


async def _value_attributes_for_entries(db: AsyncSession, entries) -> dict:
    """Load the attribute definition behind every ``values`` entry in ONE statement.

    Resolved before the first write, so a missing or foreign attribute id is
    refused (400, the service's own message) before anything is staged — and the
    cardinality rule below never has to guess.
    """
    wanted = {entry.object_type_attribute_id for entry in entries}
    result = await db.execute(
        sa_select(ObjectTypeAttribute).where(ObjectTypeAttribute.id.in_(wanted))
    )
    attributes = {attribute.id: attribute for attribute in result.scalars().all()}
    if len(attributes) != len(wanted):
        raise ValueError("Object type attribute not found")
    return attributes


async def _value_rows_for(db: AsyncSession, object_id: uuid.UUID, attribute_id: uuid.UUID):
    """Every stored value of one (object, attribute), oldest first."""
    return (
        await db.execute(
            sa_select(ObjectValue)
            .where(
                ObjectValue.object_id == object_id,
                ObjectValue.object_type_attribute_id == attribute_id,
            )
            .order_by(ObjectValue.created_at)
        )
    ).scalars().all()


async def _identical_value_exists(db: AsyncSession, object_id, attribute_id, payload) -> bool:
    """Does a row already carry exactly this value? Then the entry is a no-op."""
    supplied = {field: value for field, value in payload.items() if value is not None}
    if not supplied:
        return False
    for row in await _value_rows_for(db, object_id, attribute_id):
        if all(
            _as_naive_utc(getattr(row, field)) == _as_naive_utc(value)
            for field, value in supplied.items()
        ):
            return True
    return False


async def _apply_value_entry(
    db: AsyncSession, *, object_id: uuid.UUID, entry, attribute: ObjectTypeAttribute,
    actor_id: uuid.UUID,
) -> ObjectValue | None:
    """Apply ONE ``values`` entry: create or update, never delete (D-11).

    The upsert rule depends on cardinality: an entry that names a row
    (``value_id``) updates that row — after proving it belongs to this object and
    this attribute, so a client cannot reach another object's value — and one
    that does not name a row follows the cardinality: a cardinality-1 attribute
    updates its existing row (the first one if duplicates exist — the duplicates
    are left alone, no implicit delete) or creates one; every other cardinality
    creates the entry unless a row already carries the identical value, in which
    case the retried entry writes nothing (no second row, no audit row, no hook).
    Removing a value or clearing an attribute stays ``DELETE /object-values/{id}``.
    """
    payload = entry.model_dump(exclude={"object_type_attribute_id", "value_id"})
    if entry.value_id is not None:
        named = await db.get(ObjectValue, entry.value_id)
        if (
            named is None
            or named.object_id != object_id
            or named.object_type_attribute_id != attribute.id
        ):
            raise ValueError("Object value not found")
        written = await update_object_value(
            db, named.id, ObjectValueUpdate(**payload), actor_id,
            commit=False, emit_index_outbox=False, invalidate_cache=False,
        )
        if written is not None:
            return written
    if attribute.maximum_cardinality == 1:
        rows = await _value_rows_for(db, object_id, attribute.id)
        if rows:
            written = await update_object_value(
                db, rows[0].id, ObjectValueUpdate(**payload), actor_id,
                commit=False, emit_index_outbox=False, invalidate_cache=False,
            )
            if written is not None:
                return written
    elif await _identical_value_exists(db, object_id, attribute.id, payload):
        return None
    return await create_object_value(
        db,
        ObjectValueCreate(
            object_id=object_id,
            object_type_attribute_id=attribute.id,
            **payload,
        ),
        actor_id,
        commit=False, emit_index_outbox=False, invalidate_cache=False,
    )


def _written_value_id(written: ObjectValue | None) -> uuid.UUID | None:
    """The id of a row the request actually wrote (a no-op contributes none)."""
    if written is None or getattr(written, VALUE_WRITE_NOOP_ATTRIBUTE, False):
        return None
    return written.id


async def _object_with_values_response(
    db: AsyncSession, db_object: Object, value_ids: list[uuid.UUID],
) -> ObjectWithValuesResponse:
    """The write answer: the Object plus exactly the values THIS request wrote.

    Built from ``ObjectResponse`` plus the re-read rows, never from
    ``db_object.values`` — that relationship is lazy and reading it in an async
    session raises ``MissingGreenlet`` instead of querying. The rows are loaded
    with their attribute in one statement, so the serialiser never lazy-loads
    either.
    """
    written = await load_written_values(db, value_ids)
    return ObjectWithValuesResponse(
        **ObjectResponse.model_validate(db_object).model_dump(),
        values=[ObjectValueResponse.model_validate(row) for row in written],
    )


async def _object_side_changes(
    db: AsyncSession, object_update: ObjectUpdate, db_object: Object
) -> bool:
    """Does the PATCH actually change the record or its classification labels?

    Both PATCH branches use this helper: the composite one under its row lock,
    and the no-entries one before it decides whether ``update_object`` runs at
    all. ``records_fields_present`` / ``classification_present`` say which
    object-side half the body carries; ``fields_differ`` compares only those
    halves against the loaded row. A body that resends identical scalars **and**
    identical labels is no change at all, so the route writes nothing (D-02:
    "Felder identisch, alle Werte No-ops"). The label half goes through the
    classification service's own comparison, never a raw-input comparison.

    A set field outside the known body fields counts as a change: a body field
    this comparison does not model must reach ``update_object`` instead of being
    answered "no change".
    """
    fields_set = set(object_update.model_fields_set)
    known_fields = OBJECT_FIELD_NAMES | set(CLASSIFICATION_INPUT_FIELDS) | {"values"}
    if fields_set - known_fields:
        return True
    records_fields_present = bool(fields_set & OBJECT_FIELD_NAMES)
    classification_present = bool(fields_set & set(CLASSIFICATION_INPUT_FIELDS))
    if not (records_fields_present or classification_present):
        return False
    fields_differ = (
        (object_update.name is not None and object_update.name != db_object.name)
        or (
            object_update.schema_id is not None
            and object_update.schema_id != db_object.schema_id
        )
        or (
            object_update.object_type_id is not None
            and object_update.object_type_id != db_object.object_type_id
        )
    )
    if classification_present and not fields_differ:
        fields_differ = await classification_fields_differ(
            db, "object", db_object.id, object_update
        )
    return fields_differ


async def _attach_requested_classifications(
    db: AsyncSession, object_update: ObjectUpdate, db_object: Object
) -> None:
    """Load the answer's labels when the body carried classification fields.

    Both no-write answers use this, so they cannot drift: a body that resent a
    label family still answers the current labels (or the rows ``update_object``
    just persisted), exactly like a label PATCH.
    """
    if object_update.model_fields_set & set(CLASSIFICATION_INPUT_FIELDS):
        await attach_classifications(db, "object", [db_object])


@router.post("/", response_model=ObjectWithValuesResponse, status_code=status.HTTP_201_CREATED)
async def create_object_route(
    obj: ObjectCreate,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_permission("objects", "create"))
):
    # AUTHZ-07 (D-01/D-03): the container id arrives in the body, so only the
    # route can decide. Readability first — an invisible container answers the
    # route's existing missing-container 404, so it is indistinguishable from a
    # nonexistent one — then the create action (403). The check precedes the
    # service call, so no partial Object can survive a refusal.
    if not current_user.is_superuser:
        await assert_container_access(
            str(current_user.id),
            current_user.is_superuser,
            entity_type="object_type",
            container_id=obj.object_type_id,
            action="create",
            not_found_detail="Schema or object type not found",
        )
    entries = list(obj.values or EMPTY_VALUES)
    # One body, two authorities: an ObjectCreate always carries the object
    # fields (`schema_id`, `object_type_id`, `name` are required), so the route
    # dependency keeps `objects:create` and a `values` array adds the value
    # right. The gate precedes the first write in both branches below.
    if entries:
        await assert_permission(current_user, "object-values", "create")
    if not entries:
        # No values: today's path, byte for byte — one service call, one commit.
        try:
            db_object = await create_object(db, obj, current_user.id)
        except ValueLockConflict as e:
            raise HTTPException(status_code=409, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        if not db_object:
            raise HTTPException(status_code=404, detail="Schema or object type not found")
        return await _object_with_values_response(db, db_object, [])

    # D-08: the Object, its values, the `Updated` touch and ONE outbox row are
    # one transaction. A value that fails its guard therefore leaves no Object
    # behind — never a half-written row — because the only commit is
    # finalize_value_write's, after the last value.
    try:
        attributes = await _value_attributes_for_entries(db, entries)
        if not current_user.is_superuser:
            for entry in entries:
                # The per-value record gate the value route applies; a DENY'd
                # attribute type must not become writable through this body.
                await assert_record_action_allowed(
                    str(current_user.id),
                    False,
                    attribute_type_id=attributes[
                        entry.object_type_attribute_id
                    ].attribute_type_id,
                    action="create",
                )
        db_object = await create_object(
            db, obj, current_user.id,
            commit=False, emit_index_outbox=False, invalidate_cache=False,
        )
        if not db_object:
            raise HTTPException(status_code=404, detail="Schema or object type not found")
        written_ids = []
        for entry in entries:
            written = await _apply_value_entry(
                db,
                object_id=db_object.id,
                entry=entry,
                attribute=attributes[entry.object_type_attribute_id],
                actor_id=current_user.id,
            )
            value_id = _written_value_id(written)
            if value_id is not None:
                written_ids.append(value_id)
        await finalize_value_write(
            db,
            object_id=db_object.id,
            object_type_id=db_object.object_type_id,
            actor_id=current_user.id,
            operation="object.create",
            touch_updated=True,
        )
    except HTTPException:
        await db.rollback()
        raise
    except ValueLockConflict as e:
        await db.rollback()
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    return await _object_with_values_response(db, db_object, written_ids)


@router.get("/", response_model=List[ObjectResponse])
async def list_objects_route(
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_permission("objects", "read")),
    skip: int = Query(0, ge=0, description="Number of records to skip"),
    limit: int = Query(OBJECTS_DEFAULT_LIMIT, ge=1, le=MAX_LIMIT, description="Maximum records to return"),
    sort_by: list[str] | None = Query(
        None,
        description="Sort key: 'name', 'created', 'updated', or 'attr:<attribute id|name>'; repeat for multi-key",
    ),
    sort_order: list[str] | None = Query(
        None,
        description="Sort direction per key: 'asc' or 'desc' (default asc); repeat with sort_by",
    ),
    object_type_id: uuid.UUID = Query(None, description="Filter by object type ID"),
    q: str = Query(None, description="Filter by object name (case-insensitive substring match)"),
    filter_tree: str = Query(None, description="JSON filter tree with AND/OR groups (ADV-01)"),
    attr_filters: str = Query(None, description="JSON object mapping attribute IDs to filter values"),
    fields: list[str] | None = Depends(objects_fields),
    lang: str | None = Query(None, description="Resolve translated object names for this language code (BCP-47, e.g. 'de')"),
    response: Response = None,
):
    parsed_tree, parsed_filters = _parse_filter_payloads(filter_tree, attr_filters)
    user_role = "admin" if current_user.is_superuser else "user"
    if lang:
        # 222 D-05 / V-15: this route has no single-schema filter scope — the
        # list validates the code exists (unknown/inactive -> 400) and resolves
        # per item; never a list-wide 400 for individual objects.
        await validate_read_language(db, lang, None)
    resolved_sort: list = []
    try:
        # One path for every key vector — system fields and attributes alike.
        # Resolved BEFORE list_objects: the 422 for an unknown/denied/hidden/
        # unsortable key, a duplicate and an oversized vector all precede any
        # cache interaction, and list_objects keeps its "cache key built and
        # read before any database work" shape.
        sort_pairs = _reject_duplicate_sort_fields(
            _pair_sort_params(sort_by, sort_order)
        )
        resolved_sort = await resolve_sort(
            db,
            user_id=current_user.id,
            is_superuser=current_user.is_superuser,
            raw=sort_pairs,
            object_type_id=object_type_id,
            # No schema parameter on this route: the list is not
            # single-schema scoped, so the attribute lookup is not either.
            schema_id=None,
            lang=lang,
        )
    except SortValidationError as e:
        raise HTTPException(status_code=422, detail=str(e))
    try:
        items, total = await list_objects(
            db, skip=skip, limit=limit,
            object_type_id=object_type_id, q=q,
            filter_tree=parsed_tree,
            attr_filters=parsed_filters,
            sort=resolved_sort,
            user_role=user_role,  # NEW per D-11
            user_id=current_user.id,
            is_superuser=current_user.is_superuser,
            lang=lang,
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    response.headers["X-Total-Count"] = str(total)
    if fields:
        filtered = [
            filter_fields(ObjectResponse.model_validate(item).model_dump(mode="json"), fields)
            for item in items
        ]
        return JSONResponse(content=filtered, headers=dict(response.headers))
    return items


@router.get("/counts")
async def get_object_counts_route(
    object_type_ids: List[uuid.UUID] = Query(..., description="Object type IDs to count objects for (batch — avoids one /objects/?limit=1 request per type)"),
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_permission("objects", "read")),
):
    result = await db.execute(
        sa_select(Object.object_type_id, func.count())
        .where(Object.object_type_id.in_(object_type_ids))
        .group_by(Object.object_type_id)
    )
    return {str(object_type_id): count for object_type_id, count in result.all()}


@router.get("/by-key/{key}", response_model=ObjectResponse)
async def get_object_by_key_route(
    key: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_permission("objects", "read")),
    schema_id: uuid.UUID | None = Query(None, description="Restrict lookup to a specific schema"),
    object_type_id: uuid.UUID | None = Query(None, description="Restrict lookup to a specific object type"),
):
    # 246 D-07: dedicated by-key lookup — the key is a second stable address
    # alongside UUID. Declared BEFORE /{object_id} so FastAPI never tries to
    # parse "by-key" as a UUID (Pitfall 5).
    query = sa_select(Object).where(Object.key == key)
    if schema_id is not None:
        query = query.where(Object.schema_id == schema_id)
    if object_type_id is not None:
        query = query.where(Object.object_type_id == object_type_id)
    result = await db.execute(query)
    obj = result.scalar_one_or_none()
    if not obj:
        raise HTTPException(status_code=404, detail="Object not found")
    # Record-level gate consistent with /{object_id}: type-level already
    # enforced above; a record DENY overrides the permissive default.
    perm = await resolve_record_permission(
        str(current_user.id), "object", obj.id, "read"
    )
    if perm is False:
        raise HTTPException(status_code=403, detail="Not authorized.")
    # D-07: the by-key producer reports the same classification shape as
    # /{object_id}; the lookup is not served from the entity cache.
    await attach_classifications(db, "object", [obj])
    return obj


@router.get("/groups", response_model=ObjectGroupResponse)
async def get_object_groups_route(
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_permission("objects", "read")),
    group_by: str | None = Query(
        None,
        description="Group key: 'name', 'created', 'updated' or 'attr:<attribute id|name>'; omit for total only",
    ),
    date_unit: str | None = Query(
        None,
        description="Histogram unit for a date key: 'day', 'week' or 'month' (required for date keys, forbidden otherwise)",
    ),
    metrics: list[str] | None = Query(
        None,
        description="Numeric aggregate(s) over metric_attribute_id: 'sum', 'min', 'max', 'avg'; repeat for several",
    ),
    metric_attribute_id: uuid.UUID | None = Query(
        None,
        description="The INTEGER or DOUBLE attribute the metrics aggregate (required with metrics, forbidden without)",
    ),
    bucket_cap: int = Query(
        MAX_BUCKET_CAP,
        ge=1,
        le=MAX_BUCKET_CAP,
        description="Maximum number of buckets returned (1..100, default and hard maximum 100)",
    ),
    object_type_id: uuid.UUID | None = Query(None, description="Filter by object type ID"),
    schema_id: uuid.UUID | None = Query(None, description="Restrict the answer to one schema"),
    q: str | None = Query(None, description="Filter by object name (case-insensitive substring match)"),
    filter_tree: str | None = Query(None, description="JSON filter tree with AND/OR groups (same shape as the list)"),
    attr_filters: str | None = Query(None, description="JSON object mapping attribute IDs to filter values"),
    lang: str | None = Query(None, description="Resolve translated group values and labels for this language code"),
):
    # Declared BEFORE /{object_id} — otherwise FastAPI parses "groups" as a UUID
    # and answers its own 422 (Pitfall 7, the /by-key/{key} trap documented above).
    parsed_tree, parsed_filters = _parse_filter_payloads(filter_tree, attr_filters)
    if lang:
        # Same list-wide rule as the list route: the code must exist and be
        # active, but there is no single-schema envelope to check it against.
        await validate_read_language(db, lang, None)
    try:
        return await group_objects(
            db,
            group_by=group_by,
            date_unit=date_unit,
            metrics=metrics,
            metric_attribute_id=metric_attribute_id,
            bucket_cap=bucket_cap,
            object_type_id=object_type_id,
            schema_id=schema_id,
            q=q,
            filter_tree=parsed_tree,
            attr_filters=parsed_filters,
            # str() here is the list route's spelling, so principal_signature
            # produces the same component on every surface.
            user_id=str(current_user.id),
            is_superuser=current_user.is_superuser,
            lang=lang,
        )
    except (SortValidationError, ValueError) as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.get("/{object_id}", response_model=ObjectResponse)
async def get_object_route(
    object_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_record_permission("objects", "read", "object", "object_id")),
    lang: str | None = Query(None, description="Resolve translated object name for this language code (BCP-47, e.g. 'de')"),
):
    if lang:
        # V-15 / 222 D-05: the single-object scope is strict — the object's
        # schema envelope must contain the requested language. Runs on cache
        # hits too, so a payload cached under a since-disabled language can
        # never be served (224-03 pattern).
        obj_schema_id = (
            await db.execute(sa_select(Object.schema_id).where(Object.id == object_id))
        ).scalar_one_or_none()
        if obj_schema_id is not None:
            await validate_read_language(db, lang, obj_schema_id)
    obj = await get_object(db, object_id, lang=lang)
    if not obj:
        raise HTTPException(status_code=404, detail="Object not found")
    return obj


@router.get("/{object_id}/graph", response_model=ObjectGraphResponse)
async def get_object_graph_route(
    object_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_record_permission("objects", "read", "object", "object_id"))
):
    graph = await get_object_graph(
        db, object_id, str(current_user.id), current_user.is_superuser
    )
    if graph is None:
        raise HTTPException(status_code=404, detail="Object not found")
    return graph


@router.get("/{object_id}/released-attributes", response_model=List[uuid.UUID])
async def list_released_attributes_route(
    object_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_record_permission("objects", "read", "object", "object_id"))
):
    if not await _object_exists(db, object_id):
        raise HTTPException(status_code=404, detail="Object not found")
    return await released_attribute_ids(db, object_id)


async def _object_exists(db: AsyncSession, object_id: uuid.UUID) -> bool:
    result = await db.execute(sa_select(Object.id).where(Object.id == object_id))
    return result.scalar_one_or_none() is not None


@router.post("/{object_id}/files/upload", response_model=ObjectFileResponse, status_code=status.HTTP_201_CREATED)
async def upload_object_file_route(
    object_id: uuid.UUID,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_record_permission("objects", "update", "object", "object_id")),
):
    # 279 tracer: record-update gate runs before the stream is touched (T-279-02);
    # the body only reaches this route through the scoped Nginx/middleware
    # exemption — the bounded chunk counter in object_file_service is the
    # authoritative per-file limit (T-279-01, D-09).
    if not await _object_exists(db, object_id):
        raise HTTPException(status_code=404, detail="Object not found")
    return await create_object_file_svc(
        db, object_id=object_id, upload=file, uploader_id=current_user.id
    )


@router.get("/{object_id}/files", response_model=List[ObjectFileResponse])
async def list_object_files_route(
    object_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_record_permission("objects", "read", "object", "object_id")),
):
    if not await _object_exists(db, object_id):
        raise HTTPException(status_code=404, detail="Object not found")
    return await list_object_files_svc(db, object_id)


@router.get("/{object_id}/files/{file_id}/download")
async def download_object_file_route(
    object_id: uuid.UUID,
    file_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_record_permission("objects", "read", "object", "object_id")),
):
    # 279-02: record-read gate (T-279-05) before any storage access; the file
    # lookup is constrained by BOTH object and file IDs, so a cross-object
    # probe 404s identically to a missing file (no existence leak).
    if not await _object_exists(db, object_id):
        raise HTTPException(status_code=404, detail="Object not found")
    file = await get_object_file_svc(db, object_id, file_id)
    if not file:
        raise HTTPException(status_code=404, detail="Object file not found")
    return StreamingResponse(
        stream_object_file_svc(file),
        media_type=file.content_type or "application/octet-stream",
        headers={
            "Content-Disposition": _attachment_disposition(file.filename),
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
        },
    )


@router.delete("/{object_id}/files/{file_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_object_file_route(
    object_id: uuid.UUID,
    file_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_record_permission("objects", "update", "object", "object_id")),
):
    # 279-02: record-update gate (T-279-06) + object-scoped service delete —
    # metadata commit happens before the best-effort blob cleanup.
    deleted = await delete_object_file_svc(db, object_id, file_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Object file not found")
    return None


@router.post("/{object_id}/comments", response_model=ObjectCommentResponse, status_code=status.HTTP_201_CREATED)
async def create_object_comment_route(
    object_id: uuid.UUID,
    payload: ObjectCommentCreate,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_record_permission("objects", "update", "object", "object_id")),
):
    # 280-02: comment create gates on the existing objects:update record
    # permission (D-15, no new permission action); author_id is taken
    # exclusively from the authenticated current_user (T-280-06) — the
    # create DTO declares no author_id field at all.
    if not await _object_exists(db, object_id):
        raise HTTPException(status_code=404, detail="Object not found")
    return await create_object_comment_svc(
        db, object_id=object_id, body=payload.body, author_id=current_user.id
    )


@router.get("/{object_id}/comments", response_model=List[ObjectCommentResponse])
async def list_object_comments_route(
    object_id: uuid.UUID,
    order: str = Query("asc", pattern="^(asc|desc)$"),
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_record_permission("objects", "read", "object", "object_id")),
):
    if not await _object_exists(db, object_id):
        raise HTTPException(status_code=404, detail="Object not found")
    return await list_object_comments_svc(db, object_id, order=order)


@router.delete("/{object_id}/comments/{comment_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_object_comment_route(
    object_id: uuid.UUID,
    comment_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_record_permission("objects", "update", "object", "object_id")),
):
    # 280-02: record-update gate (T-280-07) + object-scoped service delete
    # (T-280-04 dual filter — a comment UUID belonging to a different Object
    # 404s identically to a missing comment, never an existence leak). The
    # hard delete is a single atomic DELETE statement (COMMENT-04); the 404
    # on rowcount 0 keeps repeated/concurrent deletes idempotent.
    deleted = await delete_object_comment_svc(db, object_id, comment_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Object comment not found")
    return None


@router.patch("/{object_id}", response_model=ObjectWithValuesResponse)
async def update_object_route(
    object_id: uuid.UUID,
    object_update: ObjectUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_record_permission("objects", "update", "object", "object_id", require_type_level=False))
):
    # One body carries two authorities: the object fields and the `values`
    # entries. The dependency keeps only the record-level DENY
    # (`require_type_level=False`); the type-level right is asserted per payload
    # part here, before the first write. The negative gate is deliberately
    # "not values-only": an empty body and `values: []` carry no field but still
    # need `objects:update` exactly like a fields-only PATCH.
    entries = list(object_update.values or EMPTY_VALUES)
    # IN-01 (332.2): the permission demand reads the construction that also
    # decides the write. `classification_kwargs(..., partial=True)` is the one
    # place that knows `personal_data: None` means "unchanged", so it is the
    # dict — not bare presence in `model_fields_set` — that separates a
    # values-only body from one carrying an object-side change. A null
    # `confidentiality` (clears the family) and a real `personal_data` value
    # stay in the dict and keep demanding `objects:update`.
    effective_classification = classification_kwargs(object_update, partial=True)
    values_only = bool(entries) and not (
        (object_update.model_fields_set & OBJECT_FIELD_NAMES)
        or effective_classification
    )
    if not values_only:
        await assert_permission(current_user, "objects", "update")
    if entries:
        await assert_permission(current_user, "object-values", "update")
    # IN-01 / D-17 (319 D-03): a move into another container gates the TARGET
    # container, not only the subject object the route dependency already
    # checked. Readability first — an invisible target answers the route's
    # existing missing-container 404, so it is indistinguishable from one that
    # does not exist — then the update action (403). The gate precedes
    # `update_object(` because the service commits its own transaction: a later
    # check would refuse after the row was already re-parented. Both
    # `object_type_id` and `schema_id` are container changes (the latter is the
    # same re-parenting operation, one line away in the same payload).
    if not current_user.is_superuser:
        for entity_type, container_id in (
            ("object_type", object_update.object_type_id),
            ("schema", object_update.schema_id),
        ):
            if container_id is None:
                continue
            await assert_container_access(
                str(current_user.id),
                current_user.is_superuser,
                entity_type=entity_type,
                container_id=container_id,
                action="update",
                not_found_detail="Object not found",
            )
    if not entries:
        # The branch compares first: only a real change reaches `update_object`.
        # `{}`, `{"values": []}` and identical scalars answer without an audit
        # row, a hook, an outbox row or an `Updated` touch. The comparison sits
        # in the same try as the service call because its label half can raise
        # the classification service's ValueError (400).
        db_object = await db.get(Object, object_id)
        if db_object is None:
            raise HTTPException(status_code=404, detail="Object not found")
        try:
            if not await _object_side_changes(db, object_update, db_object):
                await _attach_requested_classifications(db, object_update, db_object)
                return await _object_with_values_response(db, db_object, [])
            obj = await update_object(db, object_id, object_update, current_user.id)
        except ValueLockConflict as e:
            raise HTTPException(status_code=409, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        if not obj:
            raise HTTPException(status_code=404, detail="Object not found")
        return await _object_with_values_response(db, obj, [])

    # D-08/D-11: the object fields and every `values` entry ride ONE transaction
    # and ONE commit. The entries are upserts only — a PATCH never deletes, so an
    # unnamed attribute and a multi-valued attribute's other options survive.
    try:
        attributes = await _value_attributes_for_entries(db, entries)
        if not current_user.is_superuser:
            for entry in entries:
                await assert_record_action_allowed(
                    str(current_user.id),
                    False,
                    object_id=object_id,
                    attribute_type_id=attributes[
                        entry.object_type_attribute_id
                    ].attribute_type_id,
                    action="update",
                )
        # The Public API's replace loop takes the same lock: two concurrent
        # PATCHes queue here instead of interleaving, so a cardinality-1
        # attribute can never end up with two rows through this route. The lock
        # is released by the commit and by every rollback below.
        locked = await db.execute(
            sa_text("SELECT id FROM objects WHERE id = :object_id FOR UPDATE"),
            {"object_id": object_id},
        )
        if locked.first() is None:
            raise HTTPException(status_code=404, detail="Object not found")
        db_object = await db.get(Object, object_id)
        if db_object is None:
            raise HTTPException(status_code=404, detail="Object not found")
        object_changed = await _object_side_changes(db, object_update, db_object)
        if object_changed:
            obj = await update_object(
                db, object_id, object_update, current_user.id,
                commit=False, emit_index_outbox=False, invalidate_cache=False,
            )
            if not obj:
                raise HTTPException(status_code=404, detail="Object not found")
        else:
            # A values-only body (or one whose object fields are all identical)
            # never reaches `update_object`: its empty `objects UPDATE` audit
            # row, its hook with empty attribute lists and its `Updated` touch
            # are exactly what this split removes. The labels still have to be
            # readable on the answer when the body carried them.
            obj = db_object
            await _attach_requested_classifications(db, object_update, obj)
        written_ids = []
        for entry in entries:
            written = await _apply_value_entry(
                db,
                object_id=object_id,
                entry=entry,
                attribute=attributes[entry.object_type_attribute_id],
                actor_id=current_user.id,
            )
            value_id = _written_value_id(written)
            if value_id is not None:
                written_ids.append(value_id)
        # The one close: `update_object` already touched `Updated` when the
        # object changed, and a values-only real change gets its single touch
        # here. Nothing changed at all -> no commit, no outbox row, no purge.
        if object_changed or written_ids:
            await finalize_value_write(
                db,
                object_id=object_id,
                object_type_id=obj.object_type_id,
                actor_id=current_user.id,
                operation="object.update",
                touch_updated=not object_changed,
            )
    except HTTPException:
        await db.rollback()
        raise
    except ValueLockConflict as e:
        await db.rollback()
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    return await _object_with_values_response(db, obj, written_ids)


@router.delete("/{object_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_object_route(
    object_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: UserResponse = Depends(require_record_permission("objects", "delete", "object", "object_id"))
):
    try:
        deleted = await delete_object(db, object_id, current_user.id)
    except ValueLockConflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    if not deleted:
        raise HTTPException(status_code=404, detail="Object not found")
    return None
