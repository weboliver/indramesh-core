"""CSV import block writer: one transaction, one commit, one report per block.

The row path resolved identity, locks, persisted state and the commit **per row**.
This module does each of those **once per block**: the identity values of the block
are locked with ``pg_advisory_xact_lock`` before anything is read, resolved with one
query, the persisted state of the touched Objects is prefetched with one query per
table, and every Object of the block is written as a Core statement inside the
caller's transaction.

``persist_object_row`` is the **only** Object writer. The hot path calls
``write_block`` once per block with all of the block's rows; the replay calls the
same ``write_block`` with a one-row block. There is no second, key-less writer and
no switch that chooses one.

The mirror rows are the D-07 change: a new Object carries ``key`` in the form
``{schema.keygen}-{N}`` minted from the schema's sequence and one ``Key``/``Name``/
``Created`` mirror under its own ObjectType's system attribute (own, else the
inherited parent OTA); a changed Object gets one ``Updated`` mirror and a bumped
``objects.updated_at``. A type that was never provisioned with the native system
attributes gets neither, which is the documented no-op of
``_mirror_system_value``/``_touch_system_attribute``.

Reports are built with :mod:`app.services.import_report`; this module never
serializes them itself.
"""

import re
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import delete, func, insert, select, text, update
from sqlalchemy.exc import ProgrammingError

from app.models.index_outbox import IndexOutboxStatus
from app.models.object import Object
from app.models.object_ref import ObjectRef
from app.models.object_type import ObjectType
from app.models.object_type_attribute import ObjectTypeAttribute
from app.models.object_value import ObjectValue
from app.services import keygen_service, value_lock_service
from app.services.audit_service import audit_log, model_to_dict
from app.services.hook_origin import MutationOrigin  # noqa: F401  (type of BlockContext.origin)
from app.services.import_execution_service import (
    _extract_typed_value,
    _may_update_object,
    _normalized_ref_ids,
    _normalized_scalar_entries,
    _persisted_scalar_entries,
    _typed_column_for_datatype,
    _write_object_values,
)
from app.services.keygen_service import KeygenNotConfiguredError
from app.services.object_service import (
    _fire_object_hook,
    _new_outbox_entry,
    _resolve_system_ota,
)
from app.services.translation_service import delete_translations_for

#: Measured, not guessed: ``.planning/releases/1.0.2/load/csv-block-cost`` (``commit:
#: 83884daace6e``) compares 100/250/500/1000 rows per block over 3 000 rows and reports
#: 85.7 ms/row fresh plus 2.37 ms/row re-import at this size — within the 5 % tolerance of
#: the fastest candidate, so the smaller block wins on lock window and replay cost. The
#: ``subtransaction`` SLRU delta stays ``blks_read=0``/``blks_written=0`` here: a block does
#: not leave the 64-entry subtransaction cache (D-02).
DEFAULT_IMPORT_BLOCK_SIZE = 500

#: Separator between the three parts of an identity advisory-lock key.
LOCK_KEY_SEPARATOR = ":"

_SYSTEM_OTA_NAMES = ("Name", "Key", "Created", "Updated")

# A Postgres sequence name is an identifier; the name goes into the SQL literal
# because ``nextval`` only accepts ``regclass`` and never a text parameter. Only a
# name matching this pattern is ever interpolated.
_SEQUENCE_NAME_RE = re.compile(r"[a-z][a-z0-9_]*")

_ALLOCATE_KEYS_SQL = "SELECT nextval('public.{name}') FROM generate_series(1, :count)"

_VALUE_COLUMNS = (
    ObjectValue.id,
    ObjectValue.object_id,
    ObjectValue.object_type_attribute_id,
    ObjectValue.value_simple,
    ObjectValue.value_integer,
    ObjectValue.value_float,
    ObjectValue.value_boolean,
    ObjectValue.value_datetime,
    ObjectValue.value_struct,
    ObjectValue.created_at,
    ObjectValue.updated_at,
)

_REF_COLUMNS = (
    ObjectRef.id,
    ObjectRef.from_object_id,
    ObjectRef.to_object_id,
    ObjectRef.object_type_id,
    ObjectRef.source_id,
    ObjectRef.from_attribute_name,
    ObjectRef.created_at,
)

_OBJECT_COLUMNS = (
    Object.id,
    Object.schema_id,
    Object.object_type_id,
    Object.key,
    Object.name,
    Object.created_at,
    Object.updated_at,
)


# ─── Row / entry helpers ───────────────────────────────────────────────


def _iter_entries(row_data: dict):
    """Yield ``(attr_id, entry)`` for a row whose keys are strings or UUIDs."""
    for raw_attr_id, entry in (row_data or {}).items():
        attr_id = (
            raw_attr_id
            if isinstance(raw_attr_id, uuid.UUID)
            else uuid.UUID(str(raw_attr_id))
        )
        yield attr_id, entry


def _entry_for(row_data: dict, attr_id: uuid.UUID):
    """The row's entry for one attribute, tolerating string and UUID keys."""
    if not row_data:
        return None
    if attr_id in row_data:
        return row_data[attr_id]
    return row_data.get(str(attr_id))


def identity_value_of(context: "BlockContext", row_data: dict) -> tuple[Any, str | None]:
    """The row's typed identity value, or ``(None, reason)`` for a refused row."""
    entry = _entry_for(row_data, context.identity_attr_id)
    if not entry:
        return None, "Missing identity attribute value"
    if isinstance(entry, dict) and "values" in entry:
        return None, "Identity attribute is multi-valued — ambiguous"
    value = _extract_typed_value(entry, context.identity_data_type)
    if value is None:
        return None, "Missing identity attribute value"
    return value, None


def _label_from_row(context: "BlockContext", row_data: dict, current: str | None) -> str | None:
    """The Object label a row implies, following the ``Name``-attribute rule."""
    for attr_id, entry in _iter_entries(row_data):
        if entry is None:
            continue
        attr_ref = context.attr_ref_cache.get(attr_id) or {}
        if attr_ref.get("name") != "Name":
            continue
        if isinstance(entry, dict) and "values" in entry:
            continue
        new_name = _extract_typed_value(entry, context.type_cache.get(attr_id))
        if new_name:
            return str(new_name)
    return current


@dataclass(frozen=True)
class _ScalarValueRow:
    """The five value columns ``_persisted_scalar_entries`` reads."""

    value_simple: Any
    value_integer: Any
    value_float: Any
    value_boolean: Any
    value_datetime: Any


def _scalar_triples(rows: list[dict]) -> list[tuple]:
    """Prefetched rows in the persisted-shape tuples the no-op rule compares."""
    return _persisted_scalar_entries(
        [
            _ScalarValueRow(
                value_simple=row["value_simple"],
                value_integer=row["value_integer"],
                value_float=row["value_float"],
                value_boolean=row["value_boolean"],
                value_datetime=row["value_datetime"],
            )
            for row in rows
        ]
    )


# ─── Block context ─────────────────────────────────────────────────────


@dataclass
class BlockContext:
    """The scalars one import run needs to plan and write a block.

    Deliberately holds no ORM instance: ``AsyncSession.rollback()`` expires every
    ORM object in the session, and a block may be rolled back between two rows of
    the replay. Everything here survives that.
    """

    object_type_id: uuid.UUID
    schema_id: uuid.UUID
    schema_keygen: str | None
    schema_source_id: uuid.UUID | None
    identity_attr_id: uuid.UUID
    identity_data_type: str
    attr_ref_cache: dict
    type_cache: dict
    access: dict | None
    actor_id: uuid.UUID | None
    hook_actor_id: uuid.UUID | None
    origin: MutationOrigin
    task_id: uuid.UUID | None = None
    label_is_name: bool = True
    # D-11: denied attributes are reported once per RUN, so the set lives here and
    # is passed across block boundaries instead of being re-created per block.
    reported_denied_attrs: set[uuid.UUID] = field(default_factory=set)
    # Memoized per object type (definition type or a matched descendant type).
    system_ota_by_type: dict[uuid.UUID, dict[str, uuid.UUID | None]] = field(
        default_factory=dict
    )
    system_ota_ids: dict[str, uuid.UUID | None] = field(default_factory=dict)
    # (object_type_id, attribute name) -> (attribute id | None, ambiguous) — ids,
    # never ORM instances: a rollback between two rows expires them.
    attributes_by_name: dict[tuple[uuid.UUID, str], tuple[Any, bool]] = field(
        default_factory=dict
    )


async def resolve_system_ota_ids(
    db, context: BlockContext, object_type_id: uuid.UUID
) -> dict[str, uuid.UUID | None]:
    """The four system OTA ids of one ObjectType, memoized for the whole run.

    Uses ``object_service._resolve_system_ota`` (own type first, inherited parent
    OTA as fallback) so the resolution order is the shipped one, not a copy.
    """
    cached = context.system_ota_by_type.get(object_type_id)
    if cached is not None:
        return cached
    resolved: dict[str, uuid.UUID | None] = {}
    for name in _SYSTEM_OTA_NAMES:
        attribute = await _resolve_system_ota(db, object_type_id, name)
        resolved[name] = attribute.id if attribute is not None else None
    context.system_ota_by_type[object_type_id] = resolved
    if object_type_id == context.object_type_id:
        context.system_ota_ids = resolved
    return resolved


# ─── Keys ──────────────────────────────────────────────────────────────


async def allocate_keys(db, context: BlockContext, count: int) -> list[str]:
    """Mint ``count`` keys from the schema's sequence in one statement.

    ``nextval`` needs a ``regclass``, so the validated sequence name goes into the
    SQL literal — ``'public.' || :name`` is ``text`` and fails with
    ``function nextval(text) does not exist``. The name is checked with
    :data:`_SEQUENCE_NAME_RE` first; a name that fails raises ``ValueError``
    **before** any statement is built, so nothing unvalidated is ever interpolated.
    A missing sequence (SQLSTATE ``42P01``) maps to
    :class:`KeygenNotConfiguredError`, exactly like ``keygen_service.next_key``.
    """
    if count <= 0:
        return []
    if not context.schema_keygen:
        raise KeygenNotConfiguredError(
            f"Schema {context.schema_id} has no keygen prefix; cannot mint a native key"
        )
    name = keygen_service.sequence_name(context.schema_id)
    if _SEQUENCE_NAME_RE.fullmatch(name) is None:
        raise ValueError(
            f"refusing to build nextval() from an unsafe sequence name: {name!r}"
        )
    try:
        result = await db.execute(
            text(_ALLOCATE_KEYS_SQL.format(name=name)), {"count": count}
        )
    except ProgrammingError as exc:
        # Same mapping as keygen_service.next_key: only a genuinely absent sequence
        # is a domain "not configured" error; a missing grant stays visible.
        if getattr(getattr(exc, "orig", None), "sqlstate", None) == "42P01":
            raise KeygenNotConfiguredError(
                f"Schema {context.schema_id} has no keygen sequence; "
                "cannot mint a native key"
            ) from exc
        raise
    numbers = [row[0] for row in result.all()]
    return [f"{context.schema_keygen}-{number}" for number in numbers]


# ─── Locks ─────────────────────────────────────────────────────────────


async def acquire_block_locks(db, context: BlockContext, rows: list[dict]) -> None:
    """Take the identity advisory locks of the whole block before reading anything.

    A prefetch without these locks reopens the window the row path closed: two
    concurrent runs would both observe "no match" and create two Objects. The locks
    are transaction-scoped and released at the block's commit.

    The acquisition order is the order PostgreSQL actually locks in — the
    **integer** ``hashtext(key)``, not the key text (D-06). ``hashtext`` is not
    monotonic in its input, so sorting the strings would give two runs different
    orders and reopen the deadlock window. One statement per key is issued
    deliberately: a single ``SELECT pg_advisory_xact_lock(hashtext(k)) ... ORDER BY
    hashtext(k)`` may evaluate its target list before the sort, which would take
    the locks in input order. Equal ``hashtext`` values fall back to the key text so
    the sequence stays deterministic even on a collision.
    """
    lock_keys: set[str] = set()
    for row_data in rows:
        value, reason = identity_value_of(context, row_data)
        if reason is not None:
            continue
        lock_keys.add(
            f"{context.object_type_id}{LOCK_KEY_SEPARATOR}"
            f"{context.identity_attr_id}{LOCK_KEY_SEPARATOR}{value}"
        )
    if not lock_keys:
        return

    hashed = (
        await db.execute(
            text(
                "SELECT k, hashtext(k) AS h "
                "FROM unnest(CAST(:keys AS text[])) AS t(k)"
            ),
            {"keys": sorted(lock_keys)},
        )
    ).all()
    for lock_key, _digest in sorted(hashed, key=lambda row: (row[1], row[0])):
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
            {"lock_key": lock_key},
        )


async def resolve_block_locks(db, context: BlockContext | None, block: list[dict]) -> dict:
    """Read every lock owner of the block once, under ``FOR SHARE``.

    These are exactly the two reads ``assert_value_writable``/``assert_binding_writable``
    issue themselves per (object, attribute) pair; sharing them once per block holds
    them until the block's commit. ``_locked`` then decides per pair whether the
    service — the only authority on owner/release exemptions — has to be called.
    """
    object_type_ids = sorted(
        {
            entry["object_type_id"]
            for entry in block
            if entry.get("object_type_id") is not None
        },
        key=str,
    )
    attribute_ids = sorted(
        {
            attribute_id
            for entry in block
            for attribute_id in (entry.get("changed_scalar_attrs") or [])
        }
        | {
            attribute_id
            for entry in block
            for attribute_id in (entry.get("ref_attributes") or {}).values()
            if attribute_id is not None
        },
        key=str,
    )
    return {
        "types": {
            type_id: await value_lock_service._lock_object_type(db, type_id)
            for type_id in object_type_ids
        },
        "attributes": {
            attribute_id: await value_lock_service._lock_attribute(db, attribute_id)
            for attribute_id in attribute_ids
        },
    }


async def enforce_block_locks(
    db, context: BlockContext | None, block: list[dict], locks: dict
) -> None:
    """Raise ``ValueLockConflict`` for a locked real change, once per pair.

    Only the *first* branch of ``assert_value_writable`` / ``assert_binding_writable``
    is precomputed here (lock owner + marker); whenever a marker applies, the service
    itself decides about ownership, per-object release and fail-closed ambiguity. No
    rule of ``value_lock_service`` is re-implemented.
    """
    origin = context.origin if context is not None else None
    for entry in block:
        object_type_id = entry.get("object_type_id")
        object_id = entry.get("object_id")
        locked_type = locks["types"].get(object_type_id)
        for attribute_id in entry.get("changed_scalar_attrs") or []:
            if value_lock_service._locked(locked_type, locks["attributes"].get(attribute_id)):
                await value_lock_service.assert_value_writable(
                    db,
                    object_type_id=object_type_id,
                    attribute_id=attribute_id,
                    origin=origin,
                    object_id=object_id,
                )
        for name in entry.get("changed_ref_names") or []:
            attribute_id = (entry.get("ref_attributes") or {}).get(name)
            ambiguous = name in (entry.get("ambiguous_ref_names") or set())
            locked_attribute = (
                locks["attributes"].get(attribute_id) if attribute_id is not None else None
            )
            if ambiguous or value_lock_service._locked(locked_type, locked_attribute):
                await value_lock_service.assert_binding_writable(
                    db,
                    object_type_id=object_type_id,
                    attribute_name=name,
                    origin=origin,
                    object_id=object_id,
                )


# ─── Planning ──────────────────────────────────────────────────────────


def _error_entry(row_number: int, reason: str, denied_attr: uuid.UUID | None = None) -> dict:
    return {
        "row_number": row_number,
        "mode": "error",
        "reason": reason,
        "denied_attr": denied_attr,
    }


async def _prefetch_identity_matches(db, context: BlockContext, values: list) -> dict:
    """One query: identity value -> the ObjectValue rows' object ids.

    The typed column is the same one the row path used, so a float identity is an
    exact typed comparison and never a text rendering. The count kept per value is
    the **row** count, which keeps the ambiguity counter and its wording identical.
    """
    matches: dict[Any, list[uuid.UUID]] = {}
    if not values:
        return matches
    typed_column_name = _typed_column_for_datatype(context.identity_data_type)
    typed_column = getattr(ObjectValue, typed_column_name)
    conditions = [ObjectValue.object_type_attribute_id == context.identity_attr_id]
    if typed_column_name == "value_simple":
        # Text identities are matched on the md5 expression index ALONE. A bare
        # ``value_simple IN (…)`` would let the planner combine the trigram GIN
        # index into the same lookup (``BitmapAnd`` of ``idx_object_values_attr_text_md5``
        # and ``idx_object_values_value_simple_trgm``); the trigram posting lists of
        # a 500-value block span the whole table, which measured at 20-27 s per
        # block on 1.4 M rows. The md5 index is exact without it, and a B-tree on
        # ``value_simple`` itself would reject TEXTAREA identities above the key
        # limit. Exact equality stays as the recheck below, so an md5 collision can
        # never match the wrong Object.
        conditions.append(
            func.md5(typed_column).in_([func.md5(str(value)) for value in values])
        )
    else:
        # Typed identities (integer/float/boolean/datetime) keep their typed-column
        # comparison: that is an exact typed match on its own partial index path and
        # never a text rendering.
        conditions.append(typed_column.in_(list(values)))
    result = await db.execute(select(ObjectValue.object_id, typed_column).where(*conditions))
    requested = set(values)
    for object_id, stored_value in result.all():
        if stored_value not in requested:
            continue
        matches.setdefault(stored_value, []).append(object_id)
    return matches


async def prefetch_persisted(
    db, context: BlockContext, object_ids: list[uuid.UUID], attribute_ids: list[uuid.UUID]
) -> dict:
    """One query per table for the persisted state of the block's Objects."""
    state: dict[str, dict] = {"objects": {}, "values": {}, "refs": {}}
    ids = [object_id for object_id in dict.fromkeys(object_ids) if object_id is not None]
    if not ids:
        return state

    object_rows = (
        await db.execute(select(*_OBJECT_COLUMNS).where(Object.id.in_(ids)))
    ).all()
    for row in object_rows:
        data = dict(row._mapping)
        state["objects"][data["id"]] = data

    attribute_ids = [
        attribute_id
        for attribute_id in dict.fromkeys(attribute_ids)
        if attribute_id is not None
    ]
    if attribute_ids:
        value_rows = (
            await db.execute(
                select(*_VALUE_COLUMNS).where(
                    ObjectValue.object_id.in_(ids),
                    ObjectValue.object_type_attribute_id.in_(attribute_ids),
                )
            )
        ).all()
        for row in value_rows:
            data = dict(row._mapping)
            state["values"].setdefault(data["object_id"], {}).setdefault(
                data["object_type_attribute_id"], []
            ).append(data)

    ref_rows = (
        await db.execute(select(*_REF_COLUMNS).where(ObjectRef.from_object_id.in_(ids)))
    ).all()
    for row in ref_rows:
        data = dict(row._mapping)
        state["refs"].setdefault(data["from_object_id"], {}).setdefault(
            data["from_attribute_name"], []
        ).append(data)
    return state


def _state_from_persisted(persisted: dict, object_id: uuid.UUID) -> dict | None:
    """A planned state built from prefetched rows, in the comparison shape."""
    obj = persisted["objects"].get(object_id)
    if obj is None:
        return None
    values = persisted["values"].get(object_id) or {}
    refs = persisted["refs"].get(object_id) or {}
    return {
        "object_id": object_id,
        "object_type_id": obj["object_type_id"],
        "label": obj["name"],
        "values": {attr_id: _scalar_triples(rows) for attr_id, rows in values.items()},
        "refs": {
            name: [row["to_object_id"] for row in rows] for name, rows in refs.items()
        },
    }


def _empty_state(object_id: uuid.UUID, object_type_id: uuid.UUID, label: Any) -> dict:
    return {
        "object_id": object_id,
        "object_type_id": object_type_id,
        "label": None if label is None else str(label),
        "values": {},
        "refs": {},
    }


def _project_row_state(context: BlockContext, state: dict, row_data: dict) -> dict:
    """The state the row leaves behind: the overlay's memory of the planned write."""
    values = {attr_id: list(triples) for attr_id, triples in state["values"].items()}
    refs = {name: list(targets) for name, targets in state["refs"].items()}
    for attr_id, entry in _iter_entries(row_data):
        if entry is None:
            continue
        attr_ref = context.attr_ref_cache.get(attr_id) or {}
        name = attr_ref.get("name") or ""
        if isinstance(entry, dict) and "ref_object_ids" in entry:
            refs[name] = _normalized_ref_ids(entry)
            continue
        values[attr_id] = _normalized_scalar_entries(
            entry, context.type_cache.get(attr_id), attr_ref.get("structure")
        )
    label = _label_from_row(context, row_data, state["label"])
    return {
        "object_id": state["object_id"],
        "object_type_id": state["object_type_id"],
        "label": label,
        "values": values,
        "refs": refs,
    }


def classify_row(context: BlockContext, state: dict, row_data: dict) -> set[uuid.UUID]:
    """The pure no-op rule: the attribute ids whose content is already persisted.

    Computed on the row data **after** the denied attributes were removed (D-11) and
    against the planned state — which, for a second row of the same identity inside
    one block, is what the previous row of this block is about to write (D-05), not
    the pre-block snapshot. Identical to ``_skip_noop_attrs``'s comparison, without a
    query per attribute.
    """
    skip_attrs: set[uuid.UUID] = set()
    for attr_id, entry in _iter_entries(row_data):
        if entry is None:
            continue
        attr_ref = context.attr_ref_cache.get(attr_id) or {}
        name = attr_ref.get("name") or ""
        if isinstance(entry, dict) and "ref_object_ids" in entry:
            incoming_refs = Counter(_normalized_ref_ids(entry))
            if incoming_refs == Counter(state["refs"].get(name, [])):
                skip_attrs.add(attr_id)
            continue
        incoming_values = Counter(
            _normalized_scalar_entries(
                entry, context.type_cache.get(attr_id), attr_ref.get("structure")
            )
        )
        unchanged = incoming_values == Counter(state["values"].get(attr_id, []))
        if unchanged and name == "Name" and state["label"] is not None:
            new_name = _extract_typed_value(entry, context.type_cache.get(attr_id))
            if new_name:
                unchanged = state["label"] == str(new_name)
        if unchanged:
            skip_attrs.add(attr_id)
    return skip_attrs


async def _resolve_ref_attributes(
    db, context: BlockContext, object_type_id: uuid.UUID, names: set[str]
) -> None:
    for name in names:
        key = (object_type_id, name)
        if key in context.attributes_by_name:
            continue
        attribute, ambiguous = await value_lock_service.resolve_attribute_by_name(
            db, object_type_id, name
        )
        context.attributes_by_name[key] = (
            attribute.id if attribute is not None else None,
            ambiguous,
        )


async def plan_block(
    db, context: BlockContext, rows: list[dict], start_index: int = 0
) -> list[dict]:
    """Plan one block: identity, permissions, persisted state and each row's mode.

    Returns one entry per row, in row order. An entry with ``mode == "error"`` is a
    row that will not be written; it already carries its report entry. Callers pass
    the entries to :func:`write_block` and never write a row themselves.
    """
    numbered = [(start_index + offset, row_data) for offset, row_data in enumerate(rows)]
    if not numbered:
        return []

    # (0) Locks before the first identity read (WR-04): a prefetch without them
    # would let two concurrent runs both observe "no match".
    await acquire_block_locks(db, context, [row_data for _, row_data in numbered])

    plans: dict[int, dict] = {}
    pending: list[tuple[int, dict, Any]] = []
    for row_index, row_data in numbered:
        value, reason = identity_value_of(context, row_data)
        if reason is not None:
            plans[row_index] = _error_entry(row_index + 1, reason)
            continue
        pending.append((row_index, row_data, value))

    # (1) One identity query for the whole block.
    matches = await _prefetch_identity_matches(
        db, context, [value for _, _, value in pending]
    )

    # (2) Resolve object ids — overlay first (D-05: a row of the same identity that
    # this block already created), then the prefetch — plus permissions and the
    # denied-attribute filter, which must run before the no-op comparison.
    overlay_ids: dict[Any, uuid.UUID] = {}
    resolved: list[tuple[int, dict, Any, uuid.UUID | None, dict]] = []
    for row_index, row_data, value in pending:
        object_id = overlay_ids.get(value)
        created_here = object_id is None
        if created_here:
            object_ids = matches.get(value) or []
            if len(object_ids) > 1:
                plans[row_index] = _error_entry(
                    row_index + 1,
                    f"Ambiguous identity match: {len(object_ids)} objects share "
                    f"identity value '{value}'",
                )
                continue
            if object_ids:
                object_id = object_ids[0]

        filtered_row_data = row_data
        denied_reports: list[tuple[uuid.UUID, str]] = []
        if context.access is not None:
            action = "create" if object_id is None else "update"
            if action == "create" and not context.access["can_create"]:
                plans[row_index] = _error_entry(
                    row_index + 1, "Not permitted to create objects of this ObjectType"
                )
                continue
            if action == "update" and not await _may_update_object(context.access, object_id):
                plans[row_index] = _error_entry(
                    row_index + 1, "Not permitted to modify the matched object"
                )
                continue
            if context.identity_attr_id in context.access["denied"][action]:
                plans[row_index] = _error_entry(
                    row_index + 1, "Not permitted to write the identity attribute"
                )
                continue
            denied_attrs = context.access["denied"][action]
            if denied_attrs:
                kept: dict = {}
                for raw_attr_id, entry in row_data.items():
                    attr_uuid = (
                        raw_attr_id
                        if isinstance(raw_attr_id, uuid.UUID)
                        else uuid.UUID(str(raw_attr_id))
                    )
                    if attr_uuid not in denied_attrs:
                        kept[raw_attr_id] = entry
                        continue
                    attr_name = (context.attr_ref_cache.get(attr_uuid) or {}).get(
                        "name", attr_uuid
                    )
                    denied_reports.append(
                        (
                            attr_uuid,
                            f"Attribute '{attr_name}' not written: permission denied",
                        )
                    )
                filtered_row_data = kept

        if object_id is None:
            object_id = uuid.uuid4()
        overlay_ids[value] = object_id
        resolved.append((row_index, filtered_row_data, value, object_id, {"denied": denied_reports}))

    # (3) One query per table for the persisted state of the block's Objects.
    mapped_attr_ids = sorted(
        {
            attr_id
            for _, row_data, _, _, _ in resolved
            for attr_id, entry in _iter_entries(row_data)
            if entry is not None
        },
        key=str,
    )
    persisted = await prefetch_persisted(
        db,
        context,
        [object_id for _, _, _, object_id, _ in resolved if object_id is not None],
        mapped_attr_ids,
    )

    # (4) Ref attribute names resolve once per (type, name) for the whole run.
    ref_names: set[tuple[uuid.UUID, str]] = set()
    for _, row_data, _, object_id, _ in resolved:
        state = _state_from_persisted(persisted, object_id)
        object_type_id = (
            state["object_type_id"] if state is not None else context.object_type_id
        )
        for attr_id, entry in _iter_entries(row_data):
            if isinstance(entry, dict) and "ref_object_ids" in entry:
                ref_names.add(
                    (object_type_id, (context.attr_ref_cache.get(attr_id) or {}).get("name") or "")
                )
    for object_type_id, name in sorted(ref_names, key=lambda item: (str(item[0]), item[1])):
        await _resolve_ref_attributes(db, context, object_type_id, {name})

    # (5) No-op and mode per row, in row order, against the planned state.
    overlay_states: dict[Any, dict] = {}
    ordered: list[tuple[int, int, dict]] = [
        (row_index, 0, entry) for row_index, entry in plans.items()
    ]
    for row_index, row_data, value, object_id, extra in resolved:
        state = overlay_states.get(value)
        if state is None:
            state = _state_from_persisted(persisted, object_id)
        if state is None:
            state = _empty_state(object_id, context.object_type_id, None)

        try:
            skip_attrs = classify_row(context, state, row_data)
        except ValueError as exc:
            # WR-01: an invalid value (e.g. over the 5 000/64 000 cap) is a row
            # error, never a block abort. The comparison in classify_row runs the
            # same sanitizer as the write path; letting it propagate here would
            # end the whole import instead of failing the one row, and the row
            # must be rolled back and counted exactly as the pre-block-writer
            # path did.
            ordered.append((row_index, 0, _error_entry(row_index + 1, str(exc))))
            continue
        non_none_ids = {
            attr_id for attr_id, entry in _iter_entries(row_data) if entry is not None
        }
        if non_none_ids and non_none_ids.issubset(skip_attrs) and state["label"] is not None:
            mode = "unchanged"
        elif state["label"] is None:
            mode = "create"
        else:
            mode = "update"

        try:
            projected = _project_row_state(context, state, row_data)
        except ValueError as exc:
            ordered.append((row_index, 0, _error_entry(row_index + 1, str(exc))))
            continue
        if mode == "create" and projected["label"] is None:
            # Only a row that supplied no label falls back to the identity value.
            # A mapped "Name" column already produced the label persist_object_row
            # is about to write (it inserts the identity value and then renames the
            # Object), so overwriting it here would make the overlay disagree with
            # the database and a later identical row look like a change.
            projected["label"] = str(value)
        overlay_states[value] = projected

        changed_scalar_attrs: list[uuid.UUID] = []
        changed_ref_names: list[str] = []
        ambiguous_ref_names: set[str] = set()
        ref_attributes: dict[str, Any] = {}
        for attr_id, entry in _iter_entries(row_data):
            if entry is None or attr_id in skip_attrs:
                continue
            if isinstance(entry, dict) and "ref_object_ids" in entry:
                name = (context.attr_ref_cache.get(attr_id) or {}).get("name") or ""
                changed_ref_names.append(name)
                attribute_id, ambiguous = context.attributes_by_name.get(
                    (projected["object_type_id"], name), (None, False)
                )
                ref_attributes[name] = attribute_id
                if ambiguous:
                    ambiguous_ref_names.add(name)
                continue
            changed_scalar_attrs.append(attr_id)

        if mode == "create":
            # D-07: a create writes the Key/Name/Created mirrors even when the row
            # maps none of them, so those OTAs are protected writes too. Carrying
            # their ids in the lock set lets the same authority REST create uses
            # decide; `_write_create_mirrors` then writes nothing it must refuse.
            system_otas = await resolve_system_ota_ids(
                db, context, projected["object_type_id"]
            )
            mirror_otas = [system_otas.get("Key"), system_otas.get("Created")]
            if context.label_is_name:
                mirror_otas.append(system_otas.get("Name"))
            for mirror_ota in mirror_otas:
                if (
                    mirror_ota is not None
                    and mirror_ota not in non_none_ids
                    and mirror_ota not in changed_scalar_attrs
                ):
                    changed_scalar_attrs.append(mirror_ota)

        existing_values = (persisted["values"].get(object_id) or {})
        existing_refs = (persisted["refs"].get(object_id) or {})
        for sequence, (denied_attr, reason) in enumerate(extra["denied"]):
            ordered.append(
                (row_index, sequence, _error_entry(row_index + 1, reason, denied_attr=denied_attr))
            )
        ordered.append(
            (
                row_index,
                len(extra["denied"]),
                {
                    "row_number": row_index + 1,
                    "row_data": row_data,
                    "identity_value": value,
                    "object_id": object_id,
                    "object_type_id": projected["object_type_id"],
                    "mode": mode,
                    "allocated_key": None,
                    "skip_attrs": skip_attrs,
                    "changed_scalar_attrs": changed_scalar_attrs,
                    "changed_ref_names": changed_ref_names,
                    "ambiguous_ref_names": ambiguous_ref_names,
                    "ref_attributes": ref_attributes,
                    "existing_values": existing_values,
                    "existing_refs": existing_refs,
                    "object_snapshot": persisted["objects"].get(object_id),
                    "label_is_name": context.label_is_name,
                },
            )
        )

    ordered.sort(key=lambda item: (item[0], item[1]))
    return [entry for _, _, entry in ordered]


# ─── Writing ───────────────────────────────────────────────────────────


@dataclass
class BlockOutcome:
    """What one block (or one replayed row) did."""

    created: int = 0
    updated: int = 0
    unchanged: int = 0
    failed: int = 0
    errors: list = field(default_factory=list)
    #: ``(object_id, outbox_id)`` pairs to enqueue after the block's commit.
    outbox: list = field(default_factory=list)
    #: Set by the caller when the block as a whole failed; drives the replay.
    error: BaseException | None = None


def _value_snapshot(
    object_id: uuid.UUID,
    attr_id: uuid.UUID,
    values: dict,
    *,
    row_id: uuid.UUID | None = None,
    created_at: datetime | None = None,
) -> dict:
    """A ``model_to_dict``-shaped ObjectValue dict for audit and hook payloads."""
    return {
        "id": row_id,
        "object_id": object_id,
        "object_type_attribute_id": attr_id,
        "value_simple": values.get("value_simple"),
        "value_integer": values.get("value_integer"),
        "value_float": values.get("value_float"),
        "value_boolean": values.get("value_boolean"),
        "value_datetime": values.get("value_datetime"),
        "value_struct": values.get("value_struct"),
        "created_at": created_at,
        "updated_at": created_at,
    }


async def _write_row_in_order(
    db, context: BlockContext, entry: dict, object_id: uuid.UUID, object_type_id: uuid.UUID
) -> tuple[dict, dict]:
    """Write the row's mapped entries in CSV column order.

    Column order is observable: the row path wrote each mapped attribute in
    ``row_data`` order, so a reference column delivered its hook before a later
    column's write raised. Values go through ``_write_object_values`` (the only
    value writer); references go through the multiset delta.
    """
    written: dict = {}
    ref_state: dict = {}
    for attr_id, entry_data in _iter_entries(entry["row_data"]):
        if entry_data is None or attr_id in entry["skip_attrs"]:
            continue
        if isinstance(entry_data, dict) and "ref_object_ids" in entry_data:
            ref_state.update(
                await _apply_reference_delta(
                    db, context, entry, object_id, object_type_id, only={attr_id}
                )
            )
            continue
        attr_ref = context.attr_ref_cache.get(attr_id) or {}
        written[attr_id] = await _write_object_values(
            db,
            object_id,
            attr_id,
            entry_data,
            actor_id=context.actor_id,
            data_type=context.type_cache.get(attr_id),
            structure=attr_ref.get("structure"),
        )
    return written, ref_state


async def _write_create_mirrors(
    db,
    context: BlockContext,
    entry: dict,
    object_id: uuid.UUID,
    *,
    label: str,
    key: str | None,
    now: datetime,
    system_otas: dict,
) -> dict:
    """The D-07 ``Key``/``Name``/``Created`` mirrors under the resolved OTA ids.

    Written with the already-resolved ids (no second ``_resolve_system_ota`` per
    Object) and after the mapped values, because ``_mirror_system_value`` reads its
    row with ``scalar_one_or_none`` and a second row for the same OTA would raise.
    A mapped attribute wins over its mirror: an OTA the row itself maps is never
    written twice.
    """
    mapped = {attr_id for attr_id, data in _iter_entries(entry["row_data"]) if data is not None}
    mirrors: list[tuple[uuid.UUID, dict]] = []
    if key is not None and system_otas.get("Key") and system_otas["Key"] not in mapped:
        mirrors.append((system_otas["Key"], {"value_simple": key}))
    name_ota = system_otas.get("Name")
    if name_ota and name_ota not in mapped and context.label_is_name:
        mirrors.append((name_ota, {"value_simple": label}))
    created_ota = system_otas.get("Created")
    if created_ota and created_ota not in mapped:
        mirrors.append((created_ota, {"value_datetime": now}))

    state: dict = {}
    for attr_id, values in mirrors:
        row_id = uuid.uuid4()
        await db.execute(
            insert(ObjectValue).values(
                id=row_id,
                object_id=object_id,
                object_type_attribute_id=attr_id,
                created_at=now,
                updated_at=now,
                **values,
            )
        )
        state[attr_id] = [_value_snapshot(object_id, attr_id, values, row_id=row_id, created_at=now)]
    return state


async def _apply_reference_delta(
    db,
    context: BlockContext,
    entry: dict,
    object_id: uuid.UUID,
    object_type_id: uuid.UUID,
    only: set[uuid.UUID] | None = None,
) -> dict:
    """The reference multiset delta of one row (D-09), shared by create and update.

    Unchanged bindings keep their ObjectRef row (and their audit); only surplus rows
    are deleted and only missing targets inserted. A ref delete emits its
    ``on_object_ref_deleted`` hook but no audit row — that is the row path's contract.
    """
    ref_state: dict = {}
    existing_refs = entry.get("existing_refs") or {}
    for attr_id, entry_data in _iter_entries(entry["row_data"]):
        if entry_data is None or attr_id in entry["skip_attrs"]:
            continue
        if only is not None and attr_id not in only:
            continue
        if not (isinstance(entry_data, dict) and "ref_object_ids" in entry_data):
            continue
        attr_ref = context.attr_ref_cache.get(attr_id) or {}
        attr_name = attr_ref.get("name") or ""
        # The attribute row the reference belongs to, resolved under the matched
        # object's own type while planning — an inherited name resolves to the
        # declaring ancestor's row, which is the id the audit trail needs. The
        # loop's `attr_id` is only the fallback.
        ref_attribute_id = (entry.get("ref_attributes") or {}).get(attr_name) or attr_id
        rows = list(existing_refs.get(attr_name, []))
        existing_by_target: dict[uuid.UUID, list[dict]] = {}
        for row in rows:
            existing_by_target.setdefault(row["to_object_id"], []).append(row)
        incoming_counts = Counter(_normalized_ref_ids(entry_data))

        surplus_ids: list[uuid.UUID] = []
        for target_id, target_rows in existing_by_target.items():
            keep = incoming_counts.get(target_id, 0)
            for row in target_rows[keep:]:
                await _fire_object_hook(
                    "on_object_ref_deleted",
                    db,
                    object_id=object_id,
                    schema_id=context.schema_id,
                    object_type_id=object_type_id,
                    ref_id=row["id"],
                    old_values=row,
                    new_values=None,
                    actor_id=context.hook_actor_id,
                    origin=context.origin.as_payload(),
                )
                surplus_ids.append(row["id"])
                rows.remove(row)
        if surplus_ids:
            await db.execute(delete(ObjectRef).where(ObjectRef.id.in_(surplus_ids)))

        # The row's type is the FROM object's own type (EXT-09-D1/D-12): the same
        # representation `create_object_ref` normalizes to. Never the import
        # definition's type (`context.object_type_id`) — an identity match can
        # hit an object of a descendant type, whose row would then be stored
        # under the parent.
        ref_type_id = object_type_id
        source_id = context.schema_source_id or uuid.UUID(
            "00000000-0000-0000-0000-000000000000"
        )
        for target_id, incoming_count in incoming_counts.items():
            missing = incoming_count - len(existing_by_target.get(target_id, []))
            for _ in range(max(missing, 0)):
                ref_id = uuid.uuid4()
                await db.execute(
                    insert(ObjectRef).values(
                        id=ref_id,
                        from_object_id=object_id,
                        to_object_id=target_id,
                        object_type_id=ref_type_id,
                        source_id=source_id,
                        from_attribute_name=attr_name,
                    )
                )
                new_snapshot = {
                    "id": ref_id,
                    "from_object_id": object_id,
                    "to_object_id": target_id,
                    "object_type_id": ref_type_id,
                    "source_id": source_id,
                    "from_attribute_name": attr_name,
                    "created_at": None,
                }
                await audit_log(
                    db, "object_refs", ref_id, "CREATE", context.actor_id,
                    old_values=None, new_values=new_snapshot, object_id=object_id,
                    object_type_attribute_id=ref_attribute_id,
                )
                await _fire_object_hook(
                    "on_object_ref_created",
                    db,
                    object_id=object_id,
                    schema_id=context.schema_id,
                    object_type_id=object_type_id,
                    ref_id=ref_id,
                    old_values=None,
                    new_values=new_snapshot,
                    actor_id=context.hook_actor_id,
                    origin=context.origin.as_payload(),
                )
                rows.append(new_snapshot)
        ref_state[attr_name] = rows
    return ref_state


async def persist_object_row(db, context: BlockContext, entry: dict) -> str:
    """Write one planned row: the **only** place an Object is written.

    Both the hot path and the replay reach this function, the hot path through
    ``write_block`` with all of the block's entries and the replay through the same
    ``write_block`` with a one-row block. It takes scalars and dicts only, so a
    ``rollback()`` between two rows of the replay cannot expire anything it needs.
    """
    mode = entry["mode"]
    if mode == "unchanged":
        return "unchanged"

    object_type_id = entry["object_type_id"]
    system_otas = await resolve_system_ota_ids(db, context, object_type_id)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    object_id = entry["object_id"]

    # ── Create ────────────────────────────────────────────────────────
    if mode == "create":
        key = entry.get("allocated_key")
        if key is None and context.schema_keygen:
            key = (await allocate_keys(db, context, 1))[0]
        if key is None and system_otas.get("Key"):
            # Same refusal as object_service.create_object: a type that carries the
            # native Key attribute never lands keyless.
            raise KeygenNotConfiguredError(
                f"Schema {context.schema_id} has no keygen prefix; cannot mint a native key"
            )
        label = str(entry["identity_value"])
        await db.execute(
            insert(Object).values(
                id=object_id,
                schema_id=context.schema_id,
                object_type_id=object_type_id,
                key=key,
                name=label,
                created_at=now,
                updated_at=now,
            )
        )
        object_snapshot = {
            "id": object_id,
            "schema_id": context.schema_id,
            "object_type_id": object_type_id,
            "key": key,
            "name": label,
            "created_at": now,
            "updated_at": now,
        }
        await audit_log(
            db, "objects", object_id, "CREATE", context.actor_id,
            old_values=None, new_values=object_snapshot, object_id=object_id,
        )
        written, create_ref_state = await _write_row_in_order(
            db, context, entry, object_id, object_type_id
        )
        if create_ref_state:
            entry["ref_state"] = create_ref_state
        label = _label_from_row(context, entry["row_data"], label)
        if label != object_snapshot["name"]:
            await db.execute(
                update(Object).where(Object.id == object_id).values(name=label)
            )
            object_snapshot["name"] = label
        entry["written_label"] = label
        mirror_state = await _write_create_mirrors(
            db, context, entry, object_id,
            label=label, key=key, now=now, system_otas=system_otas,
        )
        entry["value_state"] = {
            **{
                attr_id: [model_to_dict(row) for row in rows]
                for attr_id, rows in written.items()
            },
            **mirror_state,
        }
        await _fire_object_hook(
            "on_object_created",
            db,
            object_id=object_id,
            schema_id=context.schema_id,
            object_type_id=object_type_id,
            new_values=object_snapshot,
            actor_id=context.hook_actor_id,
            origin=context.origin.as_payload(),
            changed_attribute_ids=list(written),
            attribute_changes=[
                {
                    "attribute_id": attr_id,
                    "old": [],
                    "new": [model_to_dict(row) for row in rows],
                }
                for attr_id, rows in written.items()
            ],
        )
        outbox_entry = _new_outbox_entry(
            object_id,
            object_type_id,
            "index",
            actor_id=context.hook_actor_id,
            origin=context.origin,
            status=IndexOutboxStatus.ENQUEUED.value,
        )
        db.add(outbox_entry)
        entry["outbox_id"] = outbox_entry.id
        return "created"

    # ── Update ────────────────────────────────────────────────────────
    row_data = entry["row_data"]
    skip_attrs = entry["skip_attrs"]
    existing_values = entry.get("existing_values") or {}
    existing_refs = entry.get("existing_refs") or {}
    old_object = entry.get("object_snapshot") or {}
    old_obj_snapshot = dict(old_object) if old_object else None
    value_state: dict = {}
    old_value_snapshots: dict = {}

    for attr_id, rows in existing_values.items():
        if attr_id in skip_attrs:
            continue
        entry_data = _entry_for(row_data, attr_id)
        if entry_data is None:
            continue
        if isinstance(entry_data, dict) and "ref_object_ids" in entry_data:
            continue
        old_value_snapshots[attr_id] = [dict(row) for row in rows]
        for row in rows:
            await audit_log(
                db, "object_values", row["id"], "DELETE", context.actor_id,
                old_values=row, new_values=None, object_id=object_id,
                object_type_attribute_id=attr_id,
            )
        if rows:
            await db.execute(
                delete(ObjectValue).where(ObjectValue.id.in_([row["id"] for row in rows]))
            )
        await delete_translations_for(db, "object_value", [row["id"] for row in rows])
        value_state[attr_id] = []

    written, ref_state = await _write_row_in_order(
        db, context, entry, object_id, object_type_id
    )
    for attr_id, rows in written.items():
        value_state[attr_id] = [model_to_dict(row) for row in rows]
    if ref_state:
        entry["ref_state"] = ref_state

    # The label follows the "Name" attribute, exactly like the row path / _sync_object_name.
    # The "old" label is the one this block already wrote for the Object, if any:
    # the prefetch snapshot predates every row of the block, so comparing against
    # it would leave `objects.name` on the previous row's label while the Name
    # value moves on (D-04).
    old_label = entry.get("overlay_label", old_object.get("name"))
    new_label = _label_from_row(context, row_data, old_label)
    label_changed = new_label is not None and new_label != old_label
    if label_changed:
        await db.execute(update(Object).where(Object.id == object_id).values(name=new_label))
    if new_label is not None:
        entry["written_label"] = new_label

    changed_attributes = entry.get("changed_scalar_attrs") or []
    # D-03: a ref-only row is not a general Object update. The row path emitted its
    # on_object_ref_* hooks and no on_object_updated, and left objects.updated_at and
    # the Updated mirror alone; only a label or a typed scalar change rewrites them.
    # The row's IndexOutbox entry is the one trace it still leaves, as before.
    object_changed = label_changed or bool(changed_attributes)

    # A changed Object gets its Updated mirror and a bumped objects.updated_at. The
    # mirror is delete+insert: no read to find an existing timestamp row, and never
    # two rows for the same OTA.
    updated_ota = system_otas.get("Updated")
    if object_changed:
        await db.execute(
            update(Object).where(Object.id == object_id).values(updated_at=now)
        )
        if updated_ota is not None:
            await db.execute(
                delete(ObjectValue).where(
                    ObjectValue.object_id == object_id,
                    ObjectValue.object_type_attribute_id == updated_ota,
                )
            )
            updated_id = uuid.uuid4()
            await db.execute(
                insert(ObjectValue).values(
                    id=updated_id,
                    object_id=object_id,
                    object_type_attribute_id=updated_ota,
                    value_datetime=now,
                    created_at=now,
                    updated_at=now,
                )
            )
            value_state[updated_ota] = [
                _value_snapshot(
                    object_id, updated_ota, {"value_datetime": now},
                    row_id=updated_id, created_at=now,
                )
            ]
    entry["value_state"] = value_state

    new_obj_snapshot = dict(old_object) if old_object else {}
    new_obj_snapshot["name"] = new_label
    if object_changed:
        new_obj_snapshot["updated_at"] = now
        await _fire_object_hook(
            "on_object_updated",
            db,
            object_id=object_id,
            schema_id=context.schema_id,
            object_type_id=object_type_id,
            old_values=old_obj_snapshot,
            new_values=new_obj_snapshot,
            actor_id=context.hook_actor_id,
            origin=context.origin.as_payload(),
            changed_attribute_ids=changed_attributes,
            attribute_changes=[
                {
                    "attribute_id": attr_id,
                    "old": old_value_snapshots.get(attr_id, []),
                    "new": value_state.get(attr_id, []),
                }
                for attr_id in changed_attributes
            ],
        )

    outbox_entry = _new_outbox_entry(
        object_id,
        object_type_id,
        "index",
        actor_id=context.hook_actor_id,
        origin=context.origin,
        status=IndexOutboxStatus.ENQUEUED.value,
    )
    db.add(outbox_entry)
    entry["outbox_id"] = outbox_entry.id
    return "updated"


class BlockWriter:
    """Writes one block's entries and remembers what it wrote earlier in the block.

    The remembered rows are what lets a second row of the same identity delete and
    replace the rows the first row wrote: the block's prefetch predates them, and a
    single-valued attribute must never keep two rows.
    """

    def __init__(self, db, context: BlockContext) -> None:
        self.db = db
        self.context = context
        self.value_rows: dict[uuid.UUID, dict[uuid.UUID, list[dict]]] = {}
        self.ref_rows: dict[uuid.UUID, dict[str, list[dict]]] = {}
        #: The label each Object actually carries after its last row in this block.
        #: The update branch compares a row's Name against this, not against the
        #: pre-block snapshot, so `objects.name` and the Name value cannot diverge
        #: inside one block.
        self.object_names: dict[uuid.UUID, str] = {}

    def _stage_pending(self, entry: dict) -> None:
        object_id = entry.get("object_id")
        existing_values = {
            attr_id: list(rows) for attr_id, rows in (entry.get("existing_values") or {}).items()
        }
        for attr_id, rows in self.value_rows.get(object_id, {}).items():
            existing_values[attr_id] = list(rows)
        entry["existing_values"] = existing_values
        existing_refs = {
            name: list(rows) for name, rows in (entry.get("existing_refs") or {}).items()
        }
        for name, rows in self.ref_rows.get(object_id, {}).items():
            existing_refs[name] = list(rows)
        entry["existing_refs"] = existing_refs
        if object_id in self.object_names:
            entry["overlay_label"] = self.object_names[object_id]

    def _remember(self, entry: dict) -> None:
        object_id = entry.get("object_id")
        if object_id is None:
            return
        if entry.get("value_state"):
            self.value_rows.setdefault(object_id, {}).update(entry["value_state"])
        if entry.get("ref_state"):
            self.ref_rows.setdefault(object_id, {}).update(entry["ref_state"])
        if entry.get("written_label") is not None:
            self.object_names[object_id] = entry["written_label"]

    async def run(self, block: list[dict]) -> BlockOutcome:
        outcome = BlockOutcome()
        for entry in block:
            if entry.get("mode") == "error":
                outcome.failed += 1
                outcome.errors.append(
                    {
                        "row_number": entry["row_number"],
                        "reason": entry["reason"],
                        "denied_attr": entry.get("denied_attr"),
                    }
                )

        write_entries = [
            entry for entry in block if entry.get("mode") in ("create", "update")
        ]
        create_entries = [entry for entry in write_entries if entry["mode"] == "create"]
        if create_entries and self.context.schema_keygen:
            # One charge for the whole block; the replay's one-row block draws one
            # key from the same statement.
            keys = await allocate_keys(self.db, self.context, len(create_entries))
            for entry, key in zip(create_entries, keys):
                entry["allocated_key"] = key

        locks = await resolve_block_locks(self.db, self.context, write_entries)
        await enforce_block_locks(self.db, self.context, write_entries, locks)

        for entry in block:
            mode = entry.get("mode")
            if mode not in ("create", "update"):
                continue
            self._stage_pending(entry)
            result = await persist_object_row(self.db, self.context, entry)
            if result == "created":
                outcome.created += 1
            elif result == "updated":
                outcome.updated += 1
            else:
                outcome.unchanged += 1
            self._remember(entry)
            if entry.get("outbox_id") is not None:
                outcome.outbox.append((entry["object_id"], entry["outbox_id"]))

        outcome.unchanged += sum(1 for entry in block if entry.get("mode") == "unchanged")
        return outcome


async def write_block(db, context: BlockContext, block: list[dict]) -> BlockOutcome:
    """Write one block. Commits nothing — the caller owns the transaction."""
    return await BlockWriter(db, context).run(block)
