"""Core-owned translation scope authorization and neutral projections (D-13..D-16).

The neutral SDK translation boundary treats *actor attribution* (who the
persisted creator is) as a fact, never as an authorization. This module is the
single Core-owned place that answers two questions for a translation scope:

* **Which real Core records does this scope belong to?** (the owning ObjectType,
  AttributeType, Object, Schema — never a plugin-supplied claim)
* **Is the resolved actor allowed to read / update it?** (``translations:read`` /
  ``translations:update`` plus the mapped entity read/update right plus the
  existing deny-wins record cascade)

The plugin only ever receives a bounded, neutral projection
(:class:`TranslationScopeResult`); no Core ORM type, no internal auth resolver
and no record-permission implementation is published. D-15: a read right never
confers an update right, and an AI right alone replaces neither.

Actor resolution reuses Core's own write resolver (``core_data._resolve_write``):
a route call must supply an authenticated user, a task call must NOT supply a
user override and is authorized against the persisted ``Task.creator_id``, and a
hook context is refused. The resolved actor is then re-read from the database so
a missing/deleted/inactive user fails closed with the stable
``actor_unavailable`` code (T-307-01/T-307-03).
"""

import asyncio
import base64
import dataclasses
import json
import uuid
from typing import Iterable, Literal, NamedTuple, Optional

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text

from app.db import async_session_maker
from app.models import (
    AttributeType,
    AttributeTypeDataType,
    Language,
    ObjectType,
    ObjectTypeAttribute,
    ObjectValue,
    ReferenceType,
    Schema,
    Status,
    Translation,
    TranslationType,
)
from app.models.user import User
from app.plugin_system.core_data import (
    CODE_ACTOR_UNAVAILABLE,
    CODE_NOT_AUTHORIZED,
    CoreDataInvalid,
    CoreDataNotFound,
    _resolve_write,
)
from app.plugin_system.core_data_schemas import (
    TranslationEntityPage,
    TranslationEntityPageRequest,
    TranslationEntityProjection,
)
from app.services.auth_service import resolve_user_permissions
from app.services.record_permission_service import (
    VALID_RECORD_ENTITY_TYPES,
    resolve_record_permission,
    resolve_record_permissions_cascaded,
)
from app.services.select_option_service import build_option_map, resolve_display_value
from app.services.value_visibility import resolve_principal_roles

_STRICT = ConfigDict(extra="forbid")

# T-307-02: the six schema inventory nouns the page adapter supports.
INVENTORY_TRANSLATION_TYPES: tuple[str, ...] = (
    "object_type",
    "object_type_attribute",
    "select_option",
    "object_value",
    "status",
    "reference_type",
)

# The mapped entity resource per data translation type (D-15). ``None`` is the
# schema-less UI scope (``systemui``), which carries only the translation rights.
_DATA_SCOPE_RESOURCES: dict[str, str] = {
    "object_type": "object-types",
    "object_type_attribute": "object-type-attributes",
    "select_option": "object-type-attributes",
    "object_value": "object-values",
    "status": "statuses",
    "reference_type": "reference-types",
}

_DATA_TRANSLATION_TYPES = frozenset(_DATA_SCOPE_RESOURCES)
_ALL_TRANSLATION_TYPES = _DATA_TRANSLATION_TYPES | {"systemui"}


class TranslationScopeRequest(BaseModel):
    """A neutral single-scope authorization/read request (strict, D-14/D-15)."""

    model_config = _STRICT

    translation_type: str = Field(min_length=1, max_length=50)
    entity_id: uuid.UUID
    action: Literal["read", "update"] = "read"


class TranslationRecordOwner(BaseModel):
    """One Core record a scope belongs to (the deny-wins record cascade input)."""

    model_config = _STRICT

    entity_type: str
    record_id: uuid.UUID


class TranslationScopeResult(BaseModel):
    """The bounded outcome of one scope authorization (D-15).

    ``can_update`` is the honest answer to "may this actor save into this
    scope?": it is False for a read-only actor even though the read succeeded,
    so no read ever implies an update right. The neutral field/language/target
    projection (``fields``/``datatype``/multilingual flags and, on a projecting
    read, the schema languages plus raw stored targets) lets a plugin read a
    field scope without importing any Core ORM model.
    """

    model_config = _STRICT

    translation_type: str
    entity_id: uuid.UUID
    action: str
    schema_id: Optional[uuid.UUID] = None
    source_id: Optional[uuid.UUID] = None
    record_owners: list[TranslationRecordOwner] = Field(default_factory=list)
    can_update: bool = False
    fields: dict[str, Optional[str]] = Field(default_factory=dict)
    default_language_code: Optional[str] = None
    enabled_target_languages: list[str] = Field(default_factory=list)
    stored_targets: dict[str, dict[str, str]] = Field(default_factory=dict)
    datatype: Optional[str] = None
    own_multilingual: bool = False
    parent_multilingual: bool = False


@dataclasses.dataclass(frozen=True)
class TranslationActor:
    """The Core-resolved acting user of one translation call (never a claim)."""

    id: uuid.UUID
    is_superuser: bool
    email: Optional[str] = None


@dataclasses.dataclass(frozen=True)
class _Scope:
    translation_type: str
    entity_id: uuid.UUID
    schema_id: uuid.UUID | None
    source_id: uuid.UUID | None
    owners: tuple[tuple[str, uuid.UUID], ...]
    datatype: str | None
    own_multilingual: bool
    parent_multilingual: bool
    fields: dict[str, Optional[str]] = dataclasses.field(default_factory=dict)


async def resolve_translation_actor(ctx, user=None) -> TranslationActor:
    """Resolve the real, active actor for this call or fail closed.

    Reuses Core's write resolver so a hook context, a task-context user override
    and a missing route user are refused with their existing stable codes, then
    re-reads the persisted user row so a deleted/inactive actor never acts.
    """
    actor_id = _resolve_write(ctx, user)
    async with async_session_maker() as session:
        row = (
            await session.execute(
                select(User.is_superuser, User.is_active, User.email).where(
                    User.id == actor_id
                )
            )
        ).one_or_none()
    if row is None or not row.is_active:
        raise CoreDataInvalid(
            "The acting user is missing or inactive",
            code=CODE_ACTOR_UNAVAILABLE,
        )
    return TranslationActor(
        id=actor_id,
        is_superuser=bool(row.is_superuser),
        email=row.email,
    )


async def _effective_permissions(actor: TranslationActor) -> frozenset[str]:
    if actor.is_superuser:
        return frozenset()
    return frozenset(await resolve_user_permissions(str(actor.id)))


def _granted(actor: TranslationActor, permissions: frozenset[str], name: str) -> bool:
    return actor.is_superuser or name in permissions


async def _record_denied(
    actor: TranslationActor,
    owners: Iterable[tuple[str, uuid.UUID]],
    action: str,
    *,
    db,
) -> bool:
    """True when an explicit inherited record DENY applies to any owner (deny wins).

    ``db`` is the caller's own session: a cache miss resolves the decision on it
    instead of opening one short-lived session per record, so a page authorizes
    on one connection instead of one connection per owner.
    """
    if actor.is_superuser:
        return False
    for entity_type, record_id in owners:
        if entity_type not in VALID_RECORD_ENTITY_TYPES:
            continue
        resolved = await resolve_record_permission(
            user_id=str(actor.id),
            entity_type=entity_type,
            record_id=record_id,
            action=action,
            db=db,
        )
        if resolved is False:
            return True
    return False


async def _schema_source_id(db, schema_id: uuid.UUID | None) -> uuid.UUID | None:
    if schema_id is None:
        return None
    return (
        await db.execute(select(Schema.source_id).where(Schema.id == schema_id))
    ).scalar_one_or_none()


async def _schema_source_map(
    db, schema_ids: Iterable[uuid.UUID | None]
) -> dict[uuid.UUID, uuid.UUID | None]:
    """Resolve the source of every given schema in one statement."""
    ids = {schema_id for schema_id in schema_ids if schema_id is not None}
    if not ids:
        return {}
    rows = (
        await db.execute(select(Schema.id, Schema.source_id).where(Schema.id.in_(ids)))
    ).all()
    return {row.id: row.source_id for row in rows}


class _SelectOptionClaim(NamedTuple):
    """One SELECT attribute's claim on one option id, without its ORM row.

    Light fields only: resolving a page or a single scope needs the owner ids,
    the two multilingual flags, the schema and the authored option value, never
    the full attribute object with its raw ``structure`` JSON.
    """

    object_type_id: uuid.UUID
    attribute_type_id: uuid.UUID
    multilingual: bool
    parent_multilingual: bool
    schema_id: uuid.UUID | None
    value: Optional[str]


# One statement expands the requested SELECT attributes' option arrays in
# Postgres and returns the claims as flat rows. The same
# `json_typeof(...) = 'array'` guard as the inventory SQL keeps a malformed
# structure or scalar ``options`` from failing the statement; a non-object
# array entry is skipped the same way the Python isinstance guard skips it. The
# filter is by option id only (bind parameter, no schema filter): a duplicate
# option UUID across attributes or schemas stays ambiguous and fails closed
# instead of picking an arbitrary owner.
#
# Stored option ids arrive verbatim (upper case, braced form), so the claim
# compares UUID values like the inventory branch reads them. The cast is
# guarded with CASE rather than an extra `AND pg_input_is_valid(...)`: Postgres
# guarantees no evaluation order within AND, and one invalid id text must never
# abort the whole statement for every page and batch.
_SELECT_OPTION_CLAIMS_SQL = """
    SELECT ota.object_type_id AS object_type_id,
           ota.attribute_type_id AS attribute_type_id,
           ota.multilingual AS multilingual,
           ot.multilingual AS parent_multilingual,
           ot.schema_id AS schema_id,
           CASE WHEN pg_input_is_valid(opt.element ->> 'id', 'uuid')
                THEN CAST(opt.element ->> 'id' AS UUID) END AS option_id,
           opt.element ->> 'value' AS option_value
    FROM object_type_attributes ota
    JOIN attribute_types atype ON atype.id = ota.attribute_type_id
    JOIN object_types ot ON ot.id = ota.object_type_id
    CROSS JOIN LATERAL json_array_elements(
        CASE WHEN json_typeof(ota.structure -> 'options') = 'array'
             THEN ota.structure -> 'options'
             ELSE '[]'::json END
    ) AS opt(element)
    WHERE atype.data_type = :select_data_type
      AND json_typeof(opt.element) = 'object'
      AND CASE WHEN pg_input_is_valid(opt.element ->> 'id', 'uuid')
               THEN CAST(opt.element ->> 'id' AS UUID) END
          = ANY(CAST(:option_ids AS UUID[]))
"""


async def _select_option_claims(
    db, option_ids: Iterable[uuid.UUID]
) -> dict[str, list[_SelectOptionClaim]]:
    """Map the requested SELECT option ids to ALL attributes that claim each.

    Only the requested ids are filtered in one SQL statement (bind parameter,
    no schema filter): the complete claim list per requested id is kept so an
    option UUID two attributes name is still detected as ambiguous and fails
    closed instead of picking an arbitrary owner.

    Stored option ids arrive verbatim (upper case, braced form), so the
    lookup compares UUID values the same way the inventory branch reads them.
    Callers pass UUIDs (or values that already are a valid UUID); normalizing
    with ``uuid.UUID(str(x))`` raises ``ValueError`` on an invalid string, and
    every caller hands over parsed UUIDs from the request or the inventory.
    """
    ids = [uuid.UUID(str(option_id)) for option_id in option_ids]
    if not ids:
        return {}
    rows = (
        await db.execute(
            text(_SELECT_OPTION_CLAIMS_SQL),
            {
                "select_data_type": AttributeTypeDataType.SELECT.value,
                "option_ids": ids,
            },
        )
    ).all()
    owners: dict[str, list[_SelectOptionClaim]] = {}
    for row in rows:
        opt_id = row.option_id
        if not opt_id:
            continue
        owners.setdefault(str(opt_id), []).append(
            _SelectOptionClaim(
                object_type_id=row.object_type_id,
                attribute_type_id=row.attribute_type_id,
                multilingual=bool(row.multilingual),
                parent_multilingual=bool(row.parent_multilingual),
                schema_id=row.schema_id,
                value=row.option_value,
            )
        )
    return owners


async def _resolve_select_option_owner(db, option_id: uuid.UUID, *, owners=None):
    """Resolve the ONE owning attribute of a SELECT option id, or fail closed.

    A malformed/unknown id (no owner) or an ambiguous id (two attributes claim
    the same option UUID) is a typed failure, never an arbitrary pick — the
    record authority derived from the wrong owner would be a silent bypass.
    Returns ``(claim, authored option value)``.

    ``owners`` is the preloaded :func:`_select_option_claims` map of a page;
    without it only this one option id is loaded for the single-scope path.
    """
    if owners is None:
        owners = await _select_option_claims(db, [option_id])
    key = str(option_id)
    matches = owners.get(key, [])
    if not matches:
        raise CoreDataNotFound("Select option not found")
    if len(matches) > 1:
        raise CoreDataInvalid("Select option owner is ambiguous")
    claim = matches[0]
    return claim, claim.value


def _select_option_value(attribute, option_key: str) -> Optional[str]:
    """The authored value of one option id inside an attribute's structure.

    Mirrors the SQL guard: a non-object structure, a non-array ``options`` value
    or a non-object entry is skipped instead of raising, so one malformed SELECT
    attribute cannot fail the whole page with a 500.
    """
    structure = attribute.structure if isinstance(attribute.structure, dict) else {}
    options = structure.get("options")
    if not isinstance(options, list):
        return None
    for opt in options:
        if not isinstance(opt, dict):
            continue
        if str(opt.get("id")) == option_key:
            return opt.get("value")
    return None


def _object_value_base_from_values(
    datatype,
    structure,
    value_simple,
    value_struct,
    *,
    option_map: Optional[dict[str, str]] = None,
) -> Optional[str]:
    """Authored display text from raw columns (the base a plugin translates).

    Mirrors the existing read-path semantics: TEXT -> ``value_simple``, SELECT ->
    resolved option display string, STATUS -> ``value_struct["name"]``.
    """
    if datatype == AttributeTypeDataType.SELECT.value:
        if option_map is None:
            option_map = build_option_map(structure)
        return resolve_display_value(value_simple, option_map) or ""
    if datatype == AttributeTypeDataType.STATUS.value:
        struct = value_struct or {}
        return str(struct.get("name") or "")
    return value_simple


def _object_value_base(datatype, attribute, object_value) -> Optional[str]:
    """Authored display text of an object value (the base a plugin translates)."""
    return _object_value_base_from_values(
        datatype,
        getattr(attribute, "structure", None),
        object_value.value_simple,
        object_value.value_struct,
    )


async def _resolve_scope(db, translation_type: str, entity_id: uuid.UUID) -> _Scope:
    """Resolve the real Core owner/schema/source of one translation scope."""
    if translation_type == "object_type":
        row = (
            await db.execute(
                select(
                    ObjectType.schema_id,
                    ObjectType.multilingual,
                    ObjectType.name,
                    ObjectType.description,
                ).where(ObjectType.id == entity_id)
            )
        ).one_or_none()
        if row is None:
            raise CoreDataNotFound("Object type not found")
        return _Scope(
            translation_type=translation_type,
            entity_id=entity_id,
            schema_id=row.schema_id,
            source_id=await _schema_source_id(db, row.schema_id),
            owners=(("object_type", entity_id),),
            datatype=None,
            own_multilingual=bool(row.multilingual),
            parent_multilingual=bool(row.multilingual),
            fields={"name": row.name, "description": row.description},
        )

    if translation_type == "object_type_attribute":
        attr = (
            await db.execute(
                select(ObjectTypeAttribute).where(ObjectTypeAttribute.id == entity_id)
            )
        ).scalar_one_or_none()
        if attr is None:
            raise CoreDataNotFound("Object type attribute not found")
        parent = (
            await db.execute(
                select(ObjectType.schema_id, ObjectType.multilingual).where(
                    ObjectType.id == attr.object_type_id
                )
            )
        ).one_or_none()
        if parent is None:
            raise CoreDataNotFound("Object type not found")
        return _Scope(
            translation_type=translation_type,
            entity_id=entity_id,
            schema_id=parent.schema_id,
            source_id=await _schema_source_id(db, parent.schema_id),
            owners=(
                ("object_type", attr.object_type_id),
                ("attribute_type", attr.attribute_type_id),
            ),
            datatype=None,
            own_multilingual=bool(attr.multilingual),
            parent_multilingual=bool(parent.multilingual),
            fields={"name": attr.name, "description": attr.description},
        )

    if translation_type == "select_option":
        claim, option_value = await _resolve_select_option_owner(db, entity_id)
        return _Scope(
            translation_type=translation_type,
            entity_id=entity_id,
            schema_id=claim.schema_id,
            source_id=await _schema_source_id(db, claim.schema_id),
            owners=(
                ("object_type", claim.object_type_id),
                ("attribute_type", claim.attribute_type_id),
            ),
            datatype=None,
            own_multilingual=claim.multilingual,
            parent_multilingual=claim.parent_multilingual,
            fields={"value": option_value},
        )

    if translation_type == "object_value":
        value = (
            await db.execute(
                select(ObjectValue).where(ObjectValue.id == entity_id)
            )
        ).scalar_one_or_none()
        if value is None:
            raise CoreDataNotFound("Object value not found")
        attr = (
            await db.execute(
                select(ObjectTypeAttribute).where(
                    ObjectTypeAttribute.id == value.object_type_attribute_id
                )
            )
        ).scalar_one_or_none()
        if attr is None:
            raise CoreDataNotFound("Object type attribute not found")
        parent = (
            await db.execute(
                select(ObjectType.schema_id, ObjectType.multilingual).where(
                    ObjectType.id == attr.object_type_id
                )
            )
        ).one_or_none()
        if parent is None:
            raise CoreDataNotFound("Object type not found")
        datatype = (
            await db.execute(
                select(AttributeType.data_type).where(
                    AttributeType.id == attr.attribute_type_id
                )
            )
        ).scalar_one_or_none()
        return _Scope(
            translation_type=translation_type,
            entity_id=entity_id,
            schema_id=parent.schema_id,
            source_id=await _schema_source_id(db, parent.schema_id),
            owners=(
                ("object", value.object_id),
                ("attribute_type", attr.attribute_type_id),
            ),
            datatype=datatype,
            own_multilingual=bool(attr.multilingual),
            parent_multilingual=bool(parent.multilingual),
            fields={"value": _object_value_base(datatype, attr, value)},
        )

    if translation_type == "status":
        status_row = (
            await db.execute(
                select(Status.schema_id, Status.name).where(Status.id == entity_id)
            )
        ).one_or_none()
        if status_row is None:
            raise CoreDataNotFound("Status not found")
        return _Scope(
            translation_type=translation_type,
            entity_id=entity_id,
            schema_id=status_row.schema_id,
            source_id=await _schema_source_id(db, status_row.schema_id),
            owners=(("schema", status_row.schema_id),),
            datatype=None,
            own_multilingual=False,
            parent_multilingual=False,
            fields={"name": status_row.name},
        )

    if translation_type == "reference_type":
        ref_row = (
            await db.execute(
                select(
                    ReferenceType.schema_id,
                    ReferenceType.reference,
                    ReferenceType.description,
                ).where(ReferenceType.id == entity_id)
            )
        ).one_or_none()
        if ref_row is None:
            raise CoreDataNotFound("Reference type not found")
        schema_id = ref_row.schema_id
        # A schema-less reference type (schema_id NULL) has no record owner and
        # stays readable/updatable by the type-level rights only (D-03).
        owners: tuple[tuple[str, uuid.UUID], ...] = (
            (("schema", schema_id),) if schema_id is not None else ()
        )
        return _Scope(
            translation_type=translation_type,
            entity_id=entity_id,
            schema_id=schema_id,
            source_id=await _schema_source_id(db, schema_id),
            owners=owners,
            datatype=None,
            own_multilingual=False,
            parent_multilingual=False,
            fields={
                "reference": ref_row.reference,
                "description": ref_row.description,
            },
        )

    if translation_type == "systemui":
        return _Scope(
            translation_type=translation_type,
            entity_id=entity_id,
            schema_id=None,
            source_id=None,
            owners=(),
            datatype=None,
            own_multilingual=False,
            parent_multilingual=False,
        )

    raise CoreDataInvalid(f"Unsupported translation type {translation_type!r}")


async def _resolve_scopes_batch(
    db, requests: list[TranslationScopeRequest]
) -> dict[tuple[str, uuid.UUID], _Scope]:
    """Resolve a batch's scopes set-based, one statement per noun present.

    Mirrors ``_resolve_scope`` field for field. A vanishing, ambiguous or
    unsupported request simply has no entry here (the single call raises; the
    batch reports ``None`` at that position).
    """
    ids_by_noun: dict[str, set[uuid.UUID]] = {}
    for request in requests:
        if request.translation_type in _DATA_TRANSLATION_TYPES:
            ids_by_noun.setdefault(request.translation_type, set()).add(
                request.entity_id
            )

    scopes: dict[tuple[str, uuid.UUID], _Scope] = {}
    for request in requests:
        if request.translation_type == "systemui":
            scopes[("systemui", request.entity_id)] = _Scope(
                translation_type="systemui",
                entity_id=request.entity_id,
                schema_id=None,
                source_id=None,
                owners=(),
                datatype=None,
                own_multilingual=False,
                parent_multilingual=False,
            )

    object_type_ids = ids_by_noun.get("object_type", set())
    if object_type_ids:
        rows = (
            await db.execute(
                select(
                    ObjectType.id,
                    ObjectType.schema_id,
                    ObjectType.multilingual,
                    ObjectType.name,
                    ObjectType.description,
                ).where(ObjectType.id.in_(object_type_ids))
            )
        ).all()
        for row in rows:
            scopes[("object_type", row.id)] = _Scope(
                translation_type="object_type",
                entity_id=row.id,
                schema_id=row.schema_id,
                source_id=None,
                owners=(("object_type", row.id),),
                datatype=None,
                own_multilingual=bool(row.multilingual),
                parent_multilingual=bool(row.multilingual),
                fields={"name": row.name, "description": row.description},
            )

    attribute_ids = ids_by_noun.get("object_type_attribute", set())
    if attribute_ids:
        rows = (
            await db.execute(
                select(
                    ObjectTypeAttribute.id,
                    ObjectTypeAttribute.object_type_id,
                    ObjectTypeAttribute.attribute_type_id,
                    ObjectTypeAttribute.multilingual,
                    ObjectTypeAttribute.name,
                    ObjectTypeAttribute.description,
                    ObjectType.schema_id,
                    ObjectType.multilingual.label("parent_multilingual"),
                )
                .join(ObjectType, ObjectType.id == ObjectTypeAttribute.object_type_id)
                .where(ObjectTypeAttribute.id.in_(attribute_ids))
            )
        ).all()
        for row in rows:
            scopes[("object_type_attribute", row.id)] = _Scope(
                translation_type="object_type_attribute",
                entity_id=row.id,
                schema_id=row.schema_id,
                source_id=None,
                owners=(
                    ("object_type", row.object_type_id),
                    ("attribute_type", row.attribute_type_id),
                ),
                datatype=None,
                own_multilingual=bool(row.multilingual),
                parent_multilingual=bool(row.parent_multilingual),
                fields={"name": row.name, "description": row.description},
            )

    option_ids = ids_by_noun.get("select_option", set())
    if option_ids:
        owners = await _select_option_claims(db, option_ids)
        for option_id in option_ids:
            matches = owners.get(str(option_id), [])
            if len(matches) != 1:
                continue
            claim = matches[0]
            scopes[("select_option", option_id)] = _Scope(
                translation_type="select_option",
                entity_id=option_id,
                schema_id=claim.schema_id,
                source_id=None,
                owners=(
                    ("object_type", claim.object_type_id),
                    ("attribute_type", claim.attribute_type_id),
                ),
                datatype=None,
                own_multilingual=claim.multilingual,
                parent_multilingual=claim.parent_multilingual,
                fields={"value": claim.value},
            )

    object_value_ids = ids_by_noun.get("object_value", set())
    if object_value_ids:
        rows = (
            await db.execute(
                select(
                    ObjectValue.id.label("value_id"),
                    ObjectValue.object_id,
                    ObjectValue.value_simple,
                    ObjectValue.value_struct,
                    ObjectTypeAttribute.attribute_type_id,
                    ObjectTypeAttribute.multilingual.label("own_multilingual"),
                    ObjectTypeAttribute.structure,
                    ObjectType.schema_id,
                    ObjectType.multilingual.label("parent_multilingual"),
                    AttributeType.data_type,
                )
                .join(
                    ObjectTypeAttribute,
                    ObjectTypeAttribute.id == ObjectValue.object_type_attribute_id,
                )
                .join(ObjectType, ObjectType.id == ObjectTypeAttribute.object_type_id)
                .join(
                    AttributeType,
                    AttributeType.id == ObjectTypeAttribute.attribute_type_id,
                )
                .where(ObjectValue.id.in_(object_value_ids))
            )
        ).all()
        for row in rows:
            scopes[("object_value", row.value_id)] = _Scope(
                translation_type="object_value",
                entity_id=row.value_id,
                schema_id=row.schema_id,
                source_id=None,
                owners=(
                    ("object", row.object_id),
                    ("attribute_type", row.attribute_type_id),
                ),
                datatype=row.data_type,
                own_multilingual=bool(row.own_multilingual),
                parent_multilingual=bool(row.parent_multilingual),
                fields={
                    "value": _object_value_base_from_values(
                        row.data_type,
                        row.structure,
                        row.value_simple,
                        row.value_struct,
                    )
                },
            )

    status_ids = ids_by_noun.get("status", set())
    if status_ids:
        rows = (
            await db.execute(
                select(Status.id, Status.schema_id, Status.name).where(
                    Status.id.in_(status_ids)
                )
            )
        ).all()
        for row in rows:
            scopes[("status", row.id)] = _Scope(
                translation_type="status",
                entity_id=row.id,
                schema_id=row.schema_id,
                source_id=None,
                owners=(("schema", row.schema_id),),
                datatype=None,
                own_multilingual=False,
                parent_multilingual=False,
                fields={"name": row.name},
            )

    reference_type_ids = ids_by_noun.get("reference_type", set())
    if reference_type_ids:
        rows = (
            await db.execute(
                select(
                    ReferenceType.id,
                    ReferenceType.schema_id,
                    ReferenceType.reference,
                    ReferenceType.description,
                ).where(ReferenceType.id.in_(reference_type_ids))
            )
        ).all()
        for row in rows:
            schema_id = row.schema_id
            owners: tuple[tuple[str, uuid.UUID], ...] = (
                (("schema", schema_id),) if schema_id is not None else ()
            )
            scopes[("reference_type", row.id)] = _Scope(
                translation_type="reference_type",
                entity_id=row.id,
                schema_id=schema_id,
                source_id=None,
                owners=owners,
                datatype=None,
                own_multilingual=False,
                parent_multilingual=False,
                fields={
                    "reference": row.reference,
                    "description": row.description,
                },
            )

    source_map = await _schema_source_map(
        db, [scope.schema_id for scope in scopes.values()]
    )
    for key, scope in list(scopes.items()):
        if scope.schema_id is not None:
            scopes[key] = dataclasses.replace(
                scope, source_id=source_map.get(scope.schema_id)
            )
    return scopes


def _required_permissions(
    translation_type: str, action: str
) -> list[str]:
    """The permission names one scope action requires (single page and single-scope).

    ``translations:<action>`` plus the mapped entity resource's ``<action>``;
    the schema-less UI scope carries only the translation right.
    """
    resource = _DATA_SCOPE_RESOURCES.get(translation_type)
    if action == "update":
        required = ["translations:update"]
        if resource is not None:
            required.append(f"{resource}:update")
    else:
        required = ["translations:read"]
        if resource is not None:
            required.append(f"{resource}:read")
    return required


def _scope_result(
    scope: _Scope,
    action: str,
    *,
    can_update: bool,
    default_language_code: Optional[str] = None,
    enabled_target_languages: Optional[list[str]] = None,
    stored_targets: Optional[dict[str, dict[str, str]]] = None,
) -> TranslationScopeResult:
    """One neutral projection of a resolved scope (owners, fields, flags)."""
    return TranslationScopeResult(
        translation_type=scope.translation_type,
        entity_id=scope.entity_id,
        action=action,
        schema_id=scope.schema_id,
        source_id=scope.source_id,
        record_owners=[
            TranslationRecordOwner(entity_type=entity_type, record_id=record_id)
            for entity_type, record_id in scope.owners
        ],
        can_update=can_update,
        fields=scope.fields,
        default_language_code=default_language_code,
        enabled_target_languages=enabled_target_languages or [],
        stored_targets=stored_targets or {},
        datatype=scope.datatype,
        own_multilingual=scope.own_multilingual,
        parent_multilingual=scope.parent_multilingual,
    )


async def _authorize_scope(
    db,
    actor: TranslationActor,
    translation_type: str,
    entity_id: uuid.UUID,
    action: str,
    *,
    permissions: frozenset[str] | None = None,
    with_projection: bool = False,
) -> TranslationScopeResult:
    """Authorize one resolved scope for ``action`` (never returns on a denial).

    ``with_projection`` additionally loads the schema's default/enabled target
    languages and this entity's raw stored targets, so a single-scope read is a
    complete neutral projection. A page read authorizes with it off and batches
    the language/target loads itself.
    """
    permissions = (
        permissions if permissions is not None else await _effective_permissions(actor)
    )
    scope = await _resolve_scope(db, translation_type, entity_id)

    required = _required_permissions(translation_type, action)

    missing = [name for name in required if not _granted(actor, permissions, name)]
    if missing:
        raise CoreDataInvalid(
            f"Not authorized to {action} translations for this scope "
            f"(missing {missing[0]})",
            code=CODE_NOT_AUTHORIZED,
        )
    if await _record_denied(actor, scope.owners, action, db=db):
        raise CoreDataInvalid(
            f"Not authorized to {action} translations for this scope "
            "(record-level permission denied)",
            code=CODE_NOT_AUTHORIZED,
        )

    # can_update is an honest capability report, computed for both actions.
    can_update = all(
        _granted(actor, permissions, name)
        for name in _required_permissions(translation_type, "update")
    )
    if can_update and await _record_denied(actor, scope.owners, "update", db=db):
        can_update = False

    default_language_code: Optional[str] = None
    enabled_target_languages: list[str] = []
    stored_targets: dict[str, dict[str, str]] = {}
    if with_projection:
        default_language_code, enabled_codes = await enabled_languages_for_schema(
            db, scope.schema_id
        )
        enabled_target_languages = [
            code for code in enabled_codes if code != default_language_code
        ]
        stored = await stored_targets_for_entities(db, translation_type, [entity_id])
        stored_targets = stored.get(entity_id, {})

    return _scope_result(
        scope,
        action,
        can_update=can_update,
        default_language_code=default_language_code,
        enabled_target_languages=enabled_target_languages,
        stored_targets=stored_targets,
    )


async def authorize_translation_scope(
    ctx, request: TranslationScopeRequest, *, user=None
) -> TranslationScopeResult:
    """Public neutral scope authorization (D-14/D-15, T-307-01).

    The plugin never passes an actor id: Core resolves the route user or the
    persisted task creator, re-reads the active user row, and returns which real
    records the scope belongs to plus whether the actor may update it.
    """
    if not isinstance(request, TranslationScopeRequest):
        raise CoreDataInvalid("request must be a TranslationScopeRequest instance")
    actor = await resolve_translation_actor(ctx, user)
    async with async_session_maker() as session:
        return await _authorize_scope(
            session,
            actor,
            request.translation_type,
            request.entity_id,
            request.action,
            with_projection=True,
        )


def batch_authorizer(actor: TranslationActor):
    """Build the per-plan authorizer the translation batch write calls before DML.

    A single resolved actor is reused across the batch; the owner reads run on
    the batch's own write session so authorization and the write see one state.
    """
    memo: dict[str, frozenset[str]] = {}

    async def _permissions() -> frozenset[str]:
        if "value" not in memo:
            memo["value"] = await _effective_permissions(actor)
        return memo["value"]

    async def _authorize(db, plan) -> None:
        await _authorize_scope(
            db,
            actor,
            plan.translation_type.code,
            plan.entity_id,
            "update",
            permissions=await _permissions(),
        )

    return _authorize


async def authorize_translation_scopes(
    ctx, requests, *, user=None
) -> list[TranslationScopeResult | None]:
    """Public neutral batch scope authorization.

    Authorizes an ordered sequence of ``TranslationScopeRequest`` with ONE actor
    resolution, ONE session and set-based scope reads per noun. Returns one
    result per request in the same order; an entry is ``None`` wherever the
    single call would refuse it (missing/ambiguous/unknown entity, missing
    right, record DENY). Duplicate requests each get their own result.
    """
    try:
        request_list = list(requests)
    except TypeError:
        raise CoreDataInvalid(
            "requests must be an ordered sequence of TranslationScopeRequest instances"
        ) from None
    for request in request_list:
        if not isinstance(request, TranslationScopeRequest):
            raise CoreDataInvalid("request must be a TranslationScopeRequest instance")
    actor = await resolve_translation_actor(ctx, user)
    if not request_list:
        return []
    permissions = await _effective_permissions(actor)

    async with async_session_maker() as session:
        scopes = await _resolve_scopes_batch(session, request_list)

        candidates: list[tuple[int, TranslationScopeRequest, _Scope, bool]] = []
        for index, request in enumerate(request_list):
            scope = scopes.get((request.translation_type, request.entity_id))
            if scope is None:
                continue
            if any(
                not _granted(actor, permissions, name)
                for name in _required_permissions(
                    request.translation_type, request.action
                )
            ):
                continue
            can_update = all(
                _granted(actor, permissions, name)
                for name in _required_permissions(
                    request.translation_type, "update"
                )
            )
            candidates.append((index, request, scope, can_update))

        decisions: dict[tuple[str, str], dict[uuid.UUID, bool | None]] = {}
        if not actor.is_superuser and candidates:
            role_ids = await resolve_principal_roles(
                session, str(actor.id), actor.is_superuser
            )
            owners_by_decision: dict[tuple[str, str], set[uuid.UUID]] = {}
            for _index, request, scope, can_update in candidates:
                for entity_type, record_id in scope.owners:
                    if entity_type not in VALID_RECORD_ENTITY_TYPES:
                        continue
                    owners_by_decision.setdefault(
                        (entity_type, request.action), set()
                    ).add(record_id)
                    if can_update:
                        owners_by_decision.setdefault(
                            (entity_type, "update"), set()
                        ).add(record_id)
            for (entity_type, action), record_ids in owners_by_decision.items():
                decisions[(entity_type, action)] = (
                    await resolve_record_permissions_cascaded(
                        str(actor.id),
                        entity_type,
                        sorted(record_ids),
                        action,
                        db=session,
                        role_ids=role_ids,
                    )
                )

        surviving: list[tuple[int, TranslationScopeRequest, _Scope, bool]] = []
        for index, request, scope, can_update in candidates:
            if not actor.is_superuser:
                if any(
                    decisions.get((entity_type, request.action), {}).get(record_id)
                    is False
                    for entity_type, record_id in scope.owners
                    if entity_type in VALID_RECORD_ENTITY_TYPES
                ):
                    continue
                if can_update and any(
                    decisions.get((entity_type, "update"), {}).get(record_id)
                    is False
                    for entity_type, record_id in scope.owners
                    if entity_type in VALID_RECORD_ENTITY_TYPES
                ):
                    can_update = False
            surviving.append((index, request, scope, can_update))

        language_cache: dict[
            uuid.UUID | None, tuple[Optional[str], list[str]]
        ] = {}
        for _index, _request, scope, _can_update in surviving:
            if scope.schema_id not in language_cache:
                default_code, enabled_codes = await enabled_languages_for_schema(
                    session, scope.schema_id
                )
                language_cache[scope.schema_id] = (
                    default_code,
                    [
                        code
                        for code in enabled_codes
                        if code != default_code
                    ],
                )

        stored_cache: dict[str, dict[uuid.UUID, dict[str, dict[str, str]]]] = {}
        translation_types = {request.translation_type for _, request, _, _ in surviving}
        for translation_type in translation_types:
            entity_ids = list(
                {
                    scope.entity_id
                    for _index, request, scope, _can_update in surviving
                    if request.translation_type == translation_type
                }
            )
            stored_cache[translation_type] = await stored_targets_for_entities(
                session, translation_type, entity_ids
            )

        results: list[TranslationScopeResult | None] = [None] * len(request_list)
        for index, request, scope, can_update in surviving:
            default_code, target_languages = language_cache[scope.schema_id]
            stored_targets = stored_cache.get(request.translation_type, {}).get(
                scope.entity_id, {}
            )
            results[index] = _scope_result(
                scope,
                request.action,
                can_update=can_update,
                default_language_code=default_code,
                enabled_target_languages=target_languages,
                stored_targets=stored_targets,
            )
        return results


async def authorize_ui_translation_scope(
    ctx, *, action: str = "read", user=None
) -> TranslationActor:
    """Authorize the schema-less UI (systemui) translation scope (D-15).

    ``systemui`` has no owning Core record, so only the translation right is
    required: ``translations:read`` for a read, ``translations:update`` for a
    write. Returns the resolved actor for reuse as the audit actor.
    """
    actor = await resolve_translation_actor(ctx, user)
    permissions = await _effective_permissions(actor)
    name = "translations:update" if action == "update" else "translations:read"
    if not _granted(actor, permissions, name):
        raise CoreDataInvalid(
            f"Not authorized to {action} UI translations (missing {name})",
            code=CODE_NOT_AUTHORIZED,
        )
    return actor


async def enabled_languages_for_schema(
    db, schema_id: uuid.UUID | None
) -> tuple[Optional[str], list[str]]:
    """The schema's default language code plus its enabled language codes.

    One statement returns both the default code and the enabled codes, so a
    page/schema projection does not issue three language lookups per schema.
    """
    if schema_id is None:
        return None, []
    row = (
        await db.execute(
            text(
                """
                SELECT
                    (SELECT l.code
                     FROM schemas s
                     JOIN languages l ON l.id = s.default_language_id
                     WHERE s.id = CAST(:schema_id AS UUID)) AS default_code,
                    (SELECT array_agg(l.code ORDER BY l.code)
                     FROM schema_languages sl
                     JOIN languages l ON l.id = sl.language_id
                     WHERE sl.schema_id = CAST(:schema_id AS UUID)) AS enabled_codes
                """
            ),
            {"schema_id": schema_id},
        )
    ).one()
    return row.default_code, sorted(row.enabled_codes or [])


async def stored_targets_for_entities(
    db, translation_type: str, entity_ids: list[uuid.UUID]
) -> dict[uuid.UUID, dict[str, dict[str, str]]]:
    """Raw stored target values: ``{entity_id: {field: {language_code: value}}}``.

    The translation type is joined on its code inside the same statement, so an
    unknown type yields ``{}`` without a second lookup.
    """
    if not entity_ids:
        return {}
    rows = (
        await db.execute(
            select(
                Translation.entity_id,
                Translation.field,
                Translation.value,
                Language.code,
            )
            .join(
                TranslationType,
                TranslationType.id == Translation.translation_type_id,
            )
            .join(Language, Language.id == Translation.language_id)
            .where(
                TranslationType.code == translation_type,
                Translation.entity_id.in_(entity_ids),
            )
        )
    ).all()
    out: dict[uuid.UUID, dict[str, dict[str, str]]] = {}
    for entity_id, field, value, code in rows:
        out.setdefault(entity_id, {}).setdefault(field, {})[code] = value
    return out


# --- Neutral schema entity inventory page (D-05/D-15) -------------------------

# The fixed noun order of the one schema-scoped page (D-05). Every candidate is
# ordered by (noun position, entity UUID), so a single opaque cursor traverses
# all six nouns deterministically.
_PAGE_NOUNS: tuple[str, ...] = INVENTORY_TRANSLATION_TYPES
_NOUN_ORDER: dict[str, int] = {noun: index for index, noun in enumerate(_PAGE_NOUNS)}

# The page's scan/statement bound: one inventory batch and one record-decision
# chunk cover at most this many ids, and the page yields between them, so a
# single bounded statement or materialization never blocks the event loop for
# longer than its own runtime.
_PAGE_BATCH_SIZE = 500


def _encode_cursor(translation_type: str, entity_id: uuid.UUID) -> str:
    payload = json.dumps([translation_type, str(entity_id)]).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii")


def _decode_cursor(cursor: str) -> tuple[int, uuid.UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
        translation_type, entity_id = json.loads(raw)
    except (ValueError, TypeError, KeyError):
        raise CoreDataInvalid("Invalid translation entity page cursor") from None
    if not isinstance(translation_type, str) or translation_type not in _NOUN_ORDER:
        raise CoreDataInvalid("Invalid translation entity page cursor")
    try:
        return _NOUN_ORDER[translation_type], uuid.UUID(str(entity_id))
    except (ValueError, TypeError, AttributeError):
        raise CoreDataInvalid("Invalid translation entity page cursor") from None


# The six fixed noun branches of the one schema inventory statement. Each index
# holds (plain, keyset) — the caller selects a branch index from the whitelist
# and never supplies SQL text; every value stays a bind parameter. The keyset
# predicate lives inside the addressed branch, so branches before the cursor
# are not even part of the statement and the cursor branch filters on its own
# entity id (the select_option branch on its expanded option id). The
# select_option branch expands the option ids with `json_array_elements` (the
# column is `JSON`, not `JSONB`, so only `->`/`->>`/`json_array_elements` are
# available — never `.astext` or containment); it validates the id with
# `pg_input_is_valid` and casts only after the filter, so one malformed id is
# skipped instead of failing the whole statement. A non-array `options` value
# is replaced by `[]` for the same reason. The object_value branch builds the
# schema's attribute id array in one init plan and filters `object_values` with
# `= ANY (ARRAY(...))`, so the planner uses the existing index on
# `object_values.object_type_attribute_id` instead of a sequential scan of the
# whole table; a lateral join over the same columns is flattened back into that
# sequential scan and would not keep the index path.
_INVENTORY_BRANCH_SQL: dict[int, tuple[str, str]] = {
    0: (
        """SELECT 0 AS noun_index, ot.id AS entity_id
        FROM object_types ot
        WHERE ot.schema_id = CAST(:schema_id AS UUID)""",
        """SELECT 0 AS noun_index, ot.id AS entity_id
        FROM object_types ot
        WHERE ot.schema_id = CAST(:schema_id AS UUID)
          AND ot.id > CAST(:after_id AS UUID)""",
    ),
    1: (
        """SELECT 1 AS noun_index, ota.id AS entity_id
        FROM object_type_attributes ota
        JOIN object_types ot ON ot.id = ota.object_type_id
        WHERE ot.schema_id = CAST(:schema_id AS UUID)""",
        """SELECT 1 AS noun_index, ota.id AS entity_id
        FROM object_type_attributes ota
        JOIN object_types ot ON ot.id = ota.object_type_id
        WHERE ot.schema_id = CAST(:schema_id AS UUID)
          AND ota.id > CAST(:after_id AS UUID)""",
    ),
    2: (
        """SELECT DISTINCT 2 AS noun_index, sel.option_id AS entity_id
        FROM object_type_attributes ota
        JOIN object_types ot ON ot.id = ota.object_type_id
        CROSS JOIN LATERAL (
            SELECT CAST(opt ->> 'id' AS UUID) AS option_id
            FROM json_array_elements(
                CASE WHEN json_typeof(ota.structure -> 'options') = 'array'
                     THEN ota.structure -> 'options'
                     ELSE '[]'::json END
            ) AS opt
            WHERE pg_input_is_valid(opt ->> 'id', 'uuid')
        ) sel
        WHERE ot.schema_id = CAST(:schema_id AS UUID)""",
        """SELECT DISTINCT 2 AS noun_index, sel.option_id AS entity_id
        FROM object_type_attributes ota
        JOIN object_types ot ON ot.id = ota.object_type_id
        CROSS JOIN LATERAL (
            SELECT CAST(opt ->> 'id' AS UUID) AS option_id
            FROM json_array_elements(
                CASE WHEN json_typeof(ota.structure -> 'options') = 'array'
                     THEN ota.structure -> 'options'
                     ELSE '[]'::json END
            ) AS opt
            WHERE pg_input_is_valid(opt ->> 'id', 'uuid')
        ) sel
        WHERE ot.schema_id = CAST(:schema_id AS UUID)
          AND sel.option_id > CAST(:after_id AS UUID)""",
    ),
    3: (
        """SELECT 3 AS noun_index, ov.id AS entity_id
        FROM object_values ov
        WHERE ov.object_type_attribute_id = ANY (ARRAY(
            SELECT ota.id
            FROM object_type_attributes ota
            JOIN object_types ot ON ot.id = ota.object_type_id
            WHERE ot.schema_id = CAST(:schema_id AS UUID)
        ))""",
        """SELECT 3 AS noun_index, ov.id AS entity_id
        FROM object_values ov
        WHERE ov.object_type_attribute_id = ANY (ARRAY(
            SELECT ota.id
            FROM object_type_attributes ota
            JOIN object_types ot ON ot.id = ota.object_type_id
            WHERE ot.schema_id = CAST(:schema_id AS UUID)
        ))
          AND ov.id > CAST(:after_id AS UUID)""",
    ),
    4: (
        """SELECT 4 AS noun_index, st.id AS entity_id
        FROM statuses st
        WHERE st.schema_id = CAST(:schema_id AS UUID)""",
        """SELECT 4 AS noun_index, st.id AS entity_id
        FROM statuses st
        WHERE st.schema_id = CAST(:schema_id AS UUID)
          AND st.id > CAST(:after_id AS UUID)""",
    ),
    5: (
        """SELECT 5 AS noun_index, rt.id AS entity_id
        FROM reference_types rt
        WHERE rt.schema_id = CAST(:schema_id AS UUID)""",
        """SELECT 5 AS noun_index, rt.id AS entity_id
        FROM reference_types rt
        WHERE rt.schema_id = CAST(:schema_id AS UUID)
          AND rt.id > CAST(:after_id AS UUID)""",
    ),
}


async def _inventory_candidate_ids(
    db,
    schema_id: uuid.UUID,
    *,
    translation_types: Iterable[str] | None = None,
    after_key: tuple[int, uuid.UUID] | None = None,
    limit: int | None = None,
) -> list[tuple[str, uuid.UUID]]:
    """One inventory batch of one schema, ordered by (noun, UUID).

    A raw inventory: Core decides neither multilingual eligibility nor any AI
    candidate selection — the plugin applies its own multilingual/eligibility
    policy from the projected flags.
    ``translation_types`` narrows the batch to the requested nouns; ``None``
    means every noun. Only the requested fixed branch templates are combined;
    ``after_key`` is the last **scanned** ``(noun_index, entity_id)`` and drops
    earlier branches while pushing the keyset into the branch it names, so a
    page never loads the whole inventory and never pays for its position.
    ``limit`` caps the rows; ``limit=None`` reads the rest.
    """
    requested = (
        set(_PAGE_NOUNS)
        if translation_types is None
        else {noun for noun in translation_types if noun in _NOUN_ORDER}
    )
    kind_indexes = sorted({_NOUN_ORDER[noun] for noun in requested})
    if not kind_indexes:
        return []

    params: dict[str, object] = {"schema_id": schema_id}
    branch_sqls: list[str] = []
    keyset_used = False
    for index in kind_indexes:
        if after_key is not None and index < after_key[0]:
            continue
        use_keyset = after_key is not None and index == after_key[0]
        if use_keyset:
            keyset_used = True
        branch_sqls.append(_INVENTORY_BRANCH_SQL[index][1 if use_keyset else 0])
    if not branch_sqls:
        return []

    if keyset_used:
        params["after_id"] = after_key[1]

    limit_clause = ""
    if limit is not None:
        limit_clause = " LIMIT :batch"
        params["batch"] = limit

    statement = (
        "SELECT inventory.noun_index, inventory.entity_id "
        f"FROM ({' UNION ALL '.join(branch_sqls)}) AS inventory "
        "ORDER BY inventory.noun_index, inventory.entity_id"
        f"{limit_clause}"
    )
    rows = (await db.execute(text(statement), params)).all()
    return [(_PAGE_NOUNS[noun_index], entity_id) for noun_index, entity_id in rows]


async def _resolve_page_scopes(
    db,
    ids_by_noun: dict[str, list[uuid.UUID]],
    *,
    schema_id: uuid.UUID,
    option_owners,
    schema_source: uuid.UUID | None,
) -> dict[tuple[str, uuid.UUID], _Scope]:
    """Resolve one candidate batch's scopes, one statement per noun present.

    The same scope shape ``_resolve_scope`` produces, read set-based for the
    whole batch. A row that vanished (or whose parent/schema no longer matches)
    simply has no entry and the candidate is skipped — the same fail-closed
    outcome the per-entity path reaches by raising. ``schema_source`` is the
    page's once-resolved source; every candidate belongs to the page schema.
    """
    scopes: dict[tuple[str, uuid.UUID], _Scope] = {}

    object_type_ids = ids_by_noun.get("object_type", [])
    if object_type_ids:
        rows = (
            await db.execute(
                select(
                    ObjectType.id,
                    ObjectType.schema_id,
                    ObjectType.multilingual,
                    ObjectType.name,
                    ObjectType.description,
                ).where(
                    ObjectType.id.in_(object_type_ids),
                    ObjectType.schema_id == schema_id,
                )
            )
        ).all()
        for row in rows:
            scopes[("object_type", row.id)] = _Scope(
                translation_type="object_type",
                entity_id=row.id,
                schema_id=row.schema_id,
                source_id=schema_source,
                owners=(("object_type", row.id),),
                datatype=None,
                own_multilingual=bool(row.multilingual),
                parent_multilingual=bool(row.multilingual),
                fields={"name": row.name, "description": row.description},
            )

    attribute_ids = ids_by_noun.get("object_type_attribute", [])
    if attribute_ids:
        rows = (
            await db.execute(
                select(
                    ObjectTypeAttribute.id,
                    ObjectTypeAttribute.object_type_id,
                    ObjectTypeAttribute.attribute_type_id,
                    ObjectTypeAttribute.multilingual,
                    ObjectTypeAttribute.name,
                    ObjectTypeAttribute.description,
                    ObjectType.schema_id,
                    ObjectType.multilingual.label("parent_multilingual"),
                )
                .join(ObjectType, ObjectType.id == ObjectTypeAttribute.object_type_id)
                .where(
                    ObjectTypeAttribute.id.in_(attribute_ids),
                    ObjectType.schema_id == schema_id,
                )
            )
        ).all()
        for row in rows:
            scopes[("object_type_attribute", row.id)] = _Scope(
                translation_type="object_type_attribute",
                entity_id=row.id,
                schema_id=row.schema_id,
                source_id=schema_source,
                owners=(
                    ("object_type", row.object_type_id),
                    ("attribute_type", row.attribute_type_id),
                ),
                datatype=None,
                own_multilingual=bool(row.multilingual),
                parent_multilingual=bool(row.parent_multilingual),
                fields={"name": row.name, "description": row.description},
            )

    option_ids = ids_by_noun.get("select_option", [])
    if option_ids and option_owners:
        for option_id in option_ids:
            claims = option_owners.get(str(option_id), [])
            if len(claims) != 1:
                # Unknown or ambiguous owner: fail closed, never pick one.
                continue
            claim = claims[0]
            if claim.schema_id != schema_id:
                continue
            scopes[("select_option", option_id)] = _Scope(
                translation_type="select_option",
                entity_id=option_id,
                schema_id=claim.schema_id,
                source_id=schema_source,
                owners=(
                    ("object_type", claim.object_type_id),
                    ("attribute_type", claim.attribute_type_id),
                ),
                datatype=None,
                own_multilingual=claim.multilingual,
                parent_multilingual=claim.parent_multilingual,
                fields={"value": claim.value},
            )

    object_value_ids = ids_by_noun.get("object_value", [])
    if object_value_ids:
        rows = (
            await db.execute(
                select(
                    ObjectValue.id.label("value_id"),
                    ObjectValue.object_id,
                    ObjectValue.value_simple,
                    ObjectValue.value_struct,
                    ObjectTypeAttribute.id.label("attribute_id"),
                    ObjectTypeAttribute.attribute_type_id,
                    ObjectTypeAttribute.multilingual.label("own_multilingual"),
                    ObjectTypeAttribute.structure,
                    ObjectType.schema_id,
                    ObjectType.multilingual.label("parent_multilingual"),
                    AttributeType.data_type,
                )
                .join(
                    ObjectTypeAttribute,
                    ObjectTypeAttribute.id == ObjectValue.object_type_attribute_id,
                )
                .join(
                    ObjectType,
                    ObjectType.id == ObjectTypeAttribute.object_type_id,
                )
                .join(
                    AttributeType,
                    AttributeType.id == ObjectTypeAttribute.attribute_type_id,
                )
                .where(
                    ObjectValue.id.in_(object_value_ids),
                    ObjectType.schema_id == schema_id,
                )
            )
        ).all()
        option_maps: dict[uuid.UUID, dict[str, str]] = {}
        for row in rows:
            option_map = None
            if row.data_type == AttributeTypeDataType.SELECT.value:
                if row.attribute_id not in option_maps:
                    option_maps[row.attribute_id] = build_option_map(row.structure)
                option_map = option_maps[row.attribute_id]
            scopes[("object_value", row.value_id)] = _Scope(
                translation_type="object_value",
                entity_id=row.value_id,
                schema_id=row.schema_id,
                source_id=schema_source,
                owners=(
                    ("object", row.object_id),
                    ("attribute_type", row.attribute_type_id),
                ),
                datatype=row.data_type,
                own_multilingual=bool(row.own_multilingual),
                parent_multilingual=bool(row.parent_multilingual),
                fields={
                    "value": _object_value_base_from_values(
                        row.data_type,
                        row.structure,
                        row.value_simple,
                        row.value_struct,
                        option_map=option_map,
                    )
                },
            )

    status_ids = ids_by_noun.get("status", [])
    if status_ids:
        rows = (
            await db.execute(
                select(Status.id, Status.schema_id, Status.name).where(
                    Status.id.in_(status_ids),
                    Status.schema_id == schema_id,
                )
            )
        ).all()
        for status_row in rows:
            scopes[("status", status_row.id)] = _Scope(
                translation_type="status",
                entity_id=status_row.id,
                schema_id=status_row.schema_id,
                source_id=schema_source,
                owners=(("schema", status_row.schema_id),),
                datatype=None,
                own_multilingual=False,
                parent_multilingual=False,
                fields={"name": status_row.name},
            )

    reference_type_ids = ids_by_noun.get("reference_type", [])
    if reference_type_ids:
        rows = (
            await db.execute(
                select(
                    ReferenceType.id,
                    ReferenceType.schema_id,
                    ReferenceType.reference,
                    ReferenceType.description,
                ).where(
                    ReferenceType.id.in_(reference_type_ids),
                    ReferenceType.schema_id == schema_id,
                )
            )
        ).all()
        for ref_row in rows:
            scopes[("reference_type", ref_row.id)] = _Scope(
                translation_type="reference_type",
                entity_id=ref_row.id,
                schema_id=ref_row.schema_id,
                source_id=schema_source,
                owners=(("schema", ref_row.schema_id),),
                datatype=None,
                own_multilingual=False,
                parent_multilingual=False,
                fields={
                    "reference": ref_row.reference,
                    "description": ref_row.description,
                },
            )

    return scopes


async def _authorize_page(
    db,
    actor: TranslationActor,
    permissions: frozenset[str],
    *,
    schema_id: uuid.UUID,
    translation_types: Iterable[str] | None,
    after_key: tuple[int, uuid.UUID] | None,
    limit: int,
    schema_source: uuid.UUID | None,
) -> tuple[list[tuple[str, uuid.UUID, _Scope]], Optional[str]]:
    """Authorize a page set-basis from the cursor, in bounded candidate batches.

    The first batch asks for ``min(_PAGE_BATCH_SIZE, limit + 1)`` rows: the
    extra row is the cursor lookahead, and sizing it to the page keeps a page
    from authorizing hundreds of rows its successor would authorize again.
    Only when denied/skipped candidates leave a page short does the same page
    read another full ``_PAGE_BATCH_SIZE`` batch. Per batch: one inventory
    statement, one scope statement per noun present, option claims only for the
    ``select_option`` ids of this batch, then **one** record-decision call per
    entity type and action over all read owners of the batch. The entity loop
    contains no query and no yield; the cooperation point is one
    ``await asyncio.sleep(0)`` after every batch (and the resolver yields
    between its own chunks). Deny wins, an ambiguous/vanished owner is skipped,
    and a denied candidate advances the scan without appearing in the page or
    the cursor. The cursor is returned only when a candidate exists after the
    last authorized row. Only light scope rows are returned; the projection
    builds ``TranslationEntityProjection`` directly.
    """
    authorized: list[tuple[str, uuid.UUID, _Scope]] = []
    next_cursor: Optional[str] = None
    role_ids = await resolve_principal_roles(db, str(actor.id), actor.is_superuser)
    scan_key = after_key
    first_batch = True

    while True:
        batch_requested = (
            min(_PAGE_BATCH_SIZE, limit + 1) if first_batch else _PAGE_BATCH_SIZE
        )
        batch = await _inventory_candidate_ids(
            db,
            schema_id,
            translation_types=translation_types,
            after_key=scan_key,
            limit=batch_requested,
        )
        if not batch:
            break
        first_batch = False
        scan_key = (_NOUN_ORDER[batch[-1][0]], batch[-1][1])
        inventory_ended = len(batch) < batch_requested

        ids_by_noun: dict[str, list[uuid.UUID]] = {}
        for translation_type, entity_id in batch:
            ids_by_noun.setdefault(translation_type, []).append(entity_id)
        option_ids = ids_by_noun.get("select_option", [])
        option_claims = (
            await _select_option_claims(db, option_ids) if option_ids else {}
        )
        scopes = await _resolve_page_scopes(
            db,
            ids_by_noun,
            schema_id=schema_id,
            option_owners=option_claims,
            schema_source=schema_source,
        )

        readable: dict[tuple[str, uuid.UUID], _Scope] = {}
        read_owners: dict[str, set[uuid.UUID]] = {}
        for translation_type, entity_id in batch:
            scope = scopes.get((translation_type, entity_id))
            if scope is None:
                continue
            if any(
                not _granted(actor, permissions, name)
                for name in _required_permissions(translation_type, "read")
            ):
                continue
            readable[(translation_type, entity_id)] = scope
            if actor.is_superuser:
                continue
            for entity_type, record_id in scope.owners:
                if entity_type not in VALID_RECORD_ENTITY_TYPES:
                    continue
                read_owners.setdefault(entity_type, set()).add(record_id)

        read_decisions: dict[str, dict[uuid.UUID, bool | None]] = {}
        for entity_type, record_ids in read_owners.items():
            read_decisions[entity_type] = (
                await resolve_record_permissions_cascaded(
                    str(actor.id),
                    entity_type,
                    sorted(record_ids),
                    "read",
                    db=db,
                    role_ids=role_ids,
                )
            )

        stop = False
        for translation_type, entity_id in batch:
            if len(authorized) >= limit:
                # A candidate exists after the authorized set: the page is not
                # exhausted and the cursor names the last authorized row.
                stop = True
                break
            scope = readable.get((translation_type, entity_id))
            if scope is None:
                continue
            if any(
                read_decisions.get(entity_type, {}).get(record_id) is False
                for entity_type, record_id in scope.owners
                if entity_type in VALID_RECORD_ENTITY_TYPES
            ):
                continue
            authorized.append((translation_type, entity_id, scope))

        await asyncio.sleep(0)
        if stop:
            next_cursor = _encode_cursor(authorized[-1][0], authorized[-1][1])
            break
        if inventory_ended:
            # A short batch is the end of the inventory: no extra statement is
            # needed to learn that the page is exhausted.
            break

    return authorized, next_cursor


async def read_translation_entities(
    ctx, request: TranslationEntityPageRequest, *, user=None
) -> TranslationEntityPage:
    """One authorized, keyset-paginated schema entity inventory page (D-05/D-15).

    Each owner is authorized (translations:read + mapped entity read right +
    deny-wins record cascade) BEFORE any authored or stored text is serialized,
    so a denied record never appears in the page. There is deliberately no
    aggregate count — nothing foreign may leak through a number. The neutral
    projection carries authored source values and raw stored targets, never a
    fallback misidentified as a translation.
    """
    if not isinstance(request, TranslationEntityPageRequest):
        raise CoreDataInvalid(
            "request must be a TranslationEntityPageRequest instance"
        )
    actor = await resolve_translation_actor(ctx, user)
    permissions = await _effective_permissions(actor)
    after_key = _decode_cursor(request.after) if request.after else None

    async with async_session_maker() as session:
        schema_source = await _schema_source_id(session, request.schema_id)
        authorized, next_cursor = await _authorize_page(
            session,
            actor,
            permissions,
            schema_id=request.schema_id,
            translation_types=request.translation_types,
            after_key=after_key,
            limit=request.limit,
            schema_source=schema_source,
        )

        default_language_code, enabled_codes = await enabled_languages_for_schema(
            session, request.schema_id
        )
        enabled_target_languages = [
            code for code in enabled_codes if code != default_language_code
        ]

        ids_by_noun: dict[str, list[uuid.UUID]] = {}
        for translation_type, entity_id, _scope in authorized:
            ids_by_noun.setdefault(translation_type, []).append(entity_id)
        stored_by_noun: dict[str, dict] = {}
        for translation_type, ids in ids_by_noun.items():
            stored_by_noun[translation_type] = await stored_targets_for_entities(
                session, translation_type, ids
            )

        items = [
            TranslationEntityProjection(
                translation_type=translation_type,
                entity_id=entity_id,
                schema_id=request.schema_id,
                source_id=scope.source_id,
                fields=scope.fields,
                default_language_code=default_language_code,
                enabled_target_languages=enabled_target_languages,
                stored_targets=stored_by_noun.get(translation_type, {}).get(
                    entity_id, {}
                ),
                datatype=scope.datatype,
                own_multilingual=scope.own_multilingual,
                parent_multilingual=scope.parent_multilingual,
            )
            for translation_type, entity_id, scope in authorized
        ]

    return TranslationEntityPage(items=items, next_cursor=next_cursor)

