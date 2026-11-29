"""The one sort seam: vocabulary parsing, DENY-gated resolution, ORDER BY build.

Every list surface (REST, AQL, internal GraphQL, public AQL) already funnels
through ``object_service.list_objects()``. The sort therefore lives here — one
typed key list, one translation into one ``ORDER BY`` form — so the surfaces
cannot drift apart.

Three contracts this module owns:

1. **Vocabulary.** ``name`` / ``created`` / ``updated`` plus ``attr:<uuid>`` /
   ``attr:<name>``. Nothing else: an unknown token is rejected, never silently
   replaced by ``name`` (a silent fallback answers a different question than the
   caller asked).
2. **One rejection.** Unknown attribute, read-DENY'd attribute type, ``is_hidden``
   attribute, unsortable data type (JSON), ambiguous name and a too-large key
   list all raise :class:`SortValidationError` with a message built from the raw
   requested token — never from a resolved name. A sort must not become an
   oracle for attribute names the caller may not read.
3. **One SQL shape.** One aliased derived aggregate ``LEFT JOIN`` per attribute
   key (``GROUP BY object_id`` — at most one row per Object, so the join cannot
   fan out), ``min`` for ASC and ``max`` for DESC (the direction picks the edge),
   explicit ``NULLS LAST`` in both directions and ``Object.id ASC`` as the last
   tie-breaker. ``count_query`` never receives a sort join.

Resolution happens with the caller's principal (``db``/``user_id``/
``is_superuser``) because the reference branch hangs the object-level predicate
in, and both the attribute lookup and that predicate are async.
"""

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Integer, Select, String, Text, and_, cast, func, null, select
from sqlalchemy.dialects.postgresql import ARRAY, array
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    AttributeType,
    AttributeTypeDataType,
    Group,
    Language,
    Object,
    ObjectRef,
    ObjectType,
    ObjectTypeAttribute,
    ObjectValue,
    Status,
    Translation,
    User,
    UserProfile,
)
from app.services.translation_service import get_translation_type_by_code
from app.services.typed_value_mapping import typed_value_column
from app.services.value_lock_service import resolve_attribute_by_name
from app.services.value_visibility import (
    visible_attribute_conditions,
    visible_object_ids_subquery,
)

#: The German ICU collation measured on the shipped ``postgres:18.4-alpine``
#: image: case-insensitive primary order, ``Ä`` beside ``A``. Byte order and
#: ``lower()`` are both different orders, not equivalent ones.
TEXT_SORT_COLLATION = "de-x-icu"

#: Bound on the key vector — every key adds one derived join to the page query.
MAX_SORT_KEYS = 5

#: The system sort fields; ``_SORT_COLUMNS`` in ``object_service`` stays the
#: legacy path's view of the same three columns.
SYSTEM_SORT_FIELDS = ("name", "created", "updated")

SYSTEM_SORT_COLUMNS = {
    "name": Object.name,
    "created": Object.created_at,
    "updated": Object.updated_at,
}

ATTRIBUTE_SORT_PREFIX = "attr:"

#: Text-family data types. All of them are stored in ``value_simple`` (see
#: ``TYPED_COLUMN_MAP``) and sort on the full value with the ICU collation —
#: never on ``left(value, N)``, which is an index shape, not a comparison.
TEXT_SORT_DATA_TYPES = (
    AttributeTypeDataType.TEXT.value,
    AttributeTypeDataType.TEXTAREA.value,
    AttributeTypeDataType.URL.value,
    AttributeTypeDataType.EMAIL.value,
    AttributeTypeDataType.VERSION.value,
    AttributeTypeDataType.JIRA.value,
    AttributeTypeDataType.CONFLUENCE.value,
)

PLAIN_COLUMN_SORT_DATA_TYPES = (
    AttributeTypeDataType.INTEGER.value,
    AttributeTypeDataType.DOUBLE.value,
    AttributeTypeDataType.DATETIME.value,
    AttributeTypeDataType.BOOLEAN.value,
)

#: Data types the sort can express, plus the four that need their own branch.
SORTABLE_DATA_TYPES = frozenset(
    TEXT_SORT_DATA_TYPES
    + PLAIN_COLUMN_SORT_DATA_TYPES
    + (
        AttributeTypeDataType.SELECT.value,
        AttributeTypeDataType.STATUS.value,
        AttributeTypeDataType.REFERENCE.value,
        AttributeTypeDataType.USER.value,
        AttributeTypeDataType.GROUP.value,
    )
)

#: Data types whose aggregate is textual and therefore needs the collation on
#: the outer ``ORDER BY`` too — ``min()`` returns the value, it does not make a
#: later comparison use the collation it was computed under.
COLLATED_SORT_DATA_TYPES = frozenset(
    TEXT_SORT_DATA_TYPES
    + (
        AttributeTypeDataType.REFERENCE.value,
        AttributeTypeDataType.USER.value,
        AttributeTypeDataType.GROUP.value,
    )
)


class SortValidationError(ValueError):
    """The single rejection class of the sort layer.

    Unknown attribute, read-DENY, ``is_hidden``, unsortable data type, ambiguous
    name, duplicate key and too many keys all raise this — never a second
    exception type with a distinguishing message.
    """


@dataclass(frozen=True)
class SortKey:
    """One resolved sort key.

    ``field`` is canonical: a system field name, or ``attr:<uuid>`` for an
    attribute — never the requested spelling. Two equivalent spellings
    (``attr:<name>`` and ``attr:<uuid>``) therefore produce the same
    ``cache_repr()`` and share one list-cache slot.
    """

    field: str
    kind: str
    direction: str = "asc"
    attr_id: uuid.UUID | None = None
    data_type: str | None = None
    attribute_name: str | None = None
    option_ids: tuple[str, ...] | None = None
    translation_language_id: uuid.UUID | None = None

    def cache_repr(self) -> str:
        """A stable string for the list-cache key component."""
        return "|".join(
            (
                self.field,
                self.direction,
                ",".join(self.option_ids) if self.option_ids else "",
                str(self.translation_language_id) if self.translation_language_id else "",
            )
        )


def unknown_attribute_error(token: str, *, parameter: str = "sort_by") -> SortValidationError:
    """The one attribute-rejection body, parameterised by the request parameter.

    Unknown name, read-DENY, ``is_hidden``, unsortable/ungroupable data type and
    ambiguity all produce this — never a second message that would distinguish
    them. The prefix names *which* request parameter carried the token, so the
    body is byte-equal within one parameter and the sort's own ``sort_by:`` text
    stays exactly as it was (D-13, review decision 2026-11-14).
    """
    return SortValidationError(f"{parameter}: unknown attribute '{token}'")


#: The sort's historical private name — every pre-existing call site keeps it.
_unknown_attribute_error = unknown_attribute_error


def parse_sort_key(raw: str, *, parameter: str = "sort_by") -> tuple[str, str | None]:
    """Parse one raw sort token into ``(kind, value)``.

    ``name``/``created``/``updated`` fold case-insensitively onto the system
    field names. Only the *first* ``attr:`` is a prefix (never ``split(":")``),
    and the remainder is preserved character-exactly — an attribute name may
    itself contain ``:`` and its case is significant. Everything else is
    rejected, with ``parameter`` naming the request parameter that carried the
    token (``group_by`` for the group surface).
    """
    if not isinstance(raw, str) or not raw:
        raise unknown_attribute_error(str(raw), parameter=parameter)
    lowered = raw.lower()
    if lowered in SYSTEM_SORT_FIELDS:
        return ("column", lowered)
    if raw.startswith(ATTRIBUTE_SORT_PREFIX):
        referenced = raw[len(ATTRIBUTE_SORT_PREFIX):]
        if not referenced:
            raise unknown_attribute_error(raw, parameter=parameter)
        return ("attribute", referenced)
    raise unknown_attribute_error(raw, parameter=parameter)


def _select_option_ids_in_display_order(structure: Any) -> tuple[str, ...]:
    """Option ids of a SELECT attribute in configured display order.

    The explicit ``position`` wins; a missing one falls back to the array index
    (what ``ensure_option_ids`` fills it with). Display order is the configured
    order — the alphabetical label order is explicitly not used.
    """
    if not isinstance(structure, dict):
        return ()
    options = structure.get("options")
    if not isinstance(options, list):
        return ()
    positioned: list[tuple[int, int, str]] = []
    for index, option in enumerate(options):
        if not isinstance(option, dict):
            continue
        option_id = option.get("id")
        if option_id is None:
            continue
        position = option.get("position")
        sort_position = position if isinstance(position, int) else index
        positioned.append((sort_position, index, str(option_id)))
    positioned.sort()
    return tuple(option_id for _, _, option_id in positioned)


async def resolve_attribute_for_sort(
    db: AsyncSession,
    *,
    user_id: str | None,
    is_superuser: bool,
    ref: str,
    object_type_id: uuid.UUID | None = None,
    object_type_ids: list[uuid.UUID] | None = None,
    schema_id: uuid.UUID | None = None,
    role_ids: list[uuid.UUID] | None = None,
    candidate_object_type_ids: list[uuid.UUID] | None = None,
    error_parameter: str = "sort_by",
) -> tuple[ObjectTypeAttribute, str, bool]:
    """Resolve one attribute reference to ``(ota, data_type, ot_multilingual)``.

    ``ref`` parses as a UUID -> looked up by ``ObjectTypeAttribute.id``;
    otherwise by ``ObjectTypeAttribute.name``, character-exactly.

    A name the exact type does not declare falls back to the write path's
    hierarchy resolver (``resolve_attribute_by_name``: own type first, then the
    nearest inheriting ancestor, with its ambiguity flag). The resolved
    attribute is re-checked by the same narrowed, visibility-filtered statement,
    so the fallback widens the lookup, never the visibility: an unknown, hidden,
    read-DENY'd or ambiguous name keeps answering the one message below.

    Exactly one row must match. Zero rows (unknown, read-DENY'd, hidden, or in
    another schema) and more than one row (ambiguous name in the request scope)
    raise the *same* error — ambiguity is not more informative than absence.

    ``candidate_object_type_ids`` narrows the search to the types an AQL query
    was already constrained to by its attribute conditions; without it, a name
    that is unique among the candidates but exists elsewhere would be rejected
    as ambiguous.

    ``error_parameter`` names the request parameter that carried the token, so
    the rejection says ``group_by:`` for a group request and ``sort_by:`` for a
    sort — same text, one prefix, never a second message.
    """
    if object_type_ids:
        # AQL already forbids sorting an attribute across a multi-type scope;
        # an arbitrary hit would be an oracle, so reject like an unknown name.
        raise unknown_attribute_error(
            f"{ATTRIBUTE_SORT_PREFIX}{ref}", parameter=error_parameter
        )

    visibility_conditions: tuple = ()
    if user_id is not None and not is_superuser:
        visibility_conditions = tuple(
            await visible_attribute_conditions(db, user_id, False, role_ids=role_ids)
        )

    def _scoped_statement() -> Select:
        """The request's narrowing without the exact-type predicate.

        The first attempt adds ``object_type_id``; the hierarchy fallback adds
        the resolved attribute id instead. Candidate narrowing, ``schema_id``
        and the visibility predicate belong to both — the fallback must not
        widen what the caller may see.
        """
        statement = (
            select(
                ObjectTypeAttribute, AttributeType.data_type, ObjectType.multilingual
            )
            .join(
                AttributeType,
                ObjectTypeAttribute.attribute_type_id == AttributeType.id,
            )
            .join(ObjectType, ObjectTypeAttribute.object_type_id == ObjectType.id)
        )
        if candidate_object_type_ids:
            statement = statement.where(
                ObjectTypeAttribute.object_type_id.in_(candidate_object_type_ids)
            )
        if schema_id is not None:
            statement = statement.where(ObjectType.schema_id == schema_id)
        if visibility_conditions:
            statement = statement.where(*visibility_conditions)
        return statement

    try:
        resolved_id = uuid.UUID(ref)
    except (ValueError, TypeError, AttributeError):
        resolved_id = None

    statement = _scoped_statement()
    if object_type_id is not None:
        statement = statement.where(ObjectTypeAttribute.object_type_id == object_type_id)
    if resolved_id is not None:
        statement = statement.where(ObjectTypeAttribute.id == resolved_id)
    else:
        statement = statement.where(ObjectTypeAttribute.name == ref)

    rows = (await db.execute(statement)).all()

    if not rows and object_type_id is not None and resolved_id is None:
        # The child type owns no row for an attribute its ancestor declares.
        # Reuse the write path's resolver instead of a second hierarchy walk.
        attribute, ambiguous = await resolve_attribute_by_name(db, object_type_id, ref)
        if ambiguous or attribute is None:
            raise unknown_attribute_error(
                f"{ATTRIBUTE_SORT_PREFIX}{ref}", parameter=error_parameter
            )
        statement = _scoped_statement().where(ObjectTypeAttribute.id == attribute.id)
        rows = (await db.execute(statement)).all()

    if len(rows) != 1:
        raise unknown_attribute_error(
            f"{ATTRIBUTE_SORT_PREFIX}{ref}", parameter=error_parameter
        )
    attribute, data_type, object_type_multilingual = rows[0]
    return attribute, data_type, object_type_multilingual


async def resolve_sort(
    db: AsyncSession,
    *,
    user_id: str | None,
    is_superuser: bool,
    raw: list[tuple[str, str | None]],
    object_type_id: uuid.UUID | None = None,
    object_type_ids: list[uuid.UUID] | None = None,
    schema_id: uuid.UUID | None = None,
    candidate_object_type_ids: list[uuid.UUID] | None = None,
    lang: str | None = None,
    role_ids: list[uuid.UUID] | None = None,
) -> list[SortKey]:
    """Resolve raw ``(token, direction)`` pairs into a typed key list.

    An empty ``raw`` list returns ``[]`` without a database access (every AQL
    query calls this, with or without ``ORDER BY``); ``[]`` then behaves exactly
    like no sort at all, so an un-ordered list keeps its default order.

    Every attribute key costs one resolving statement plus the DENY predicate.
    This runs at the surface boundary, before ``list_objects()`` — which keeps
    that function's "cache key built and read before any database work"
    invariant intact.
    """
    if not raw:
        return []
    if len(raw) > MAX_SORT_KEYS:
        raise SortValidationError(
            f"sort_by supports at most {MAX_SORT_KEYS} keys"
        )

    translation_language_id: uuid.UUID | None = None
    if lang:
        language_result = await db.execute(
            select(Language.id).where(Language.code == lang)
        )
        translation_language_id = language_result.scalar_one_or_none()

    keys: list[SortKey] = []
    seen_fields: set[str] = set()
    for token, raw_direction in raw:
        direction = (raw_direction or "asc").lower()
        if direction not in ("asc", "desc"):
            raise SortValidationError(
                f"sort_order must be one of: asc, desc (got '{raw_direction}')"
            )
        kind, value = parse_sort_key(token)

        if kind == "column":
            canonical = value
            if canonical in seen_fields:
                raise SortValidationError(
                    f"sort_by: duplicate sort key '{canonical}'"
                )
            seen_fields.add(canonical)
            keys.append(
                SortKey(field=canonical, kind="column", direction=direction)
            )
            continue

        attribute, data_type, object_type_multilingual = await resolve_attribute_for_sort(
            db,
            user_id=user_id,
            is_superuser=is_superuser,
            ref=value,
            object_type_id=object_type_id,
            object_type_ids=object_type_ids,
            schema_id=schema_id,
            role_ids=role_ids,
            candidate_object_type_ids=candidate_object_type_ids,
        )
        # JSON and every unlisted type stay unsortable — the same rejection as
        # an unknown name, never a silent text sort. ``token`` is the raw caller
        # spelling (never the resolved attribute name), so this string is
        # byte-identical to the unknown/denied/hidden/ambiguous rejection of the
        # very same request.
        if data_type not in SORTABLE_DATA_TYPES:
            raise _unknown_attribute_error(token)

        canonical = f"{ATTRIBUTE_SORT_PREFIX}{attribute.id}"
        if canonical in seen_fields:
            raise SortValidationError(
                f"sort_by: duplicate sort key '{canonical}'"
            )
        seen_fields.add(canonical)

        attribute_translation_language_id = None
        if (
            translation_language_id is not None
            and data_type in TEXT_SORT_DATA_TYPES
            and attribute.name != "Name"
            and object_type_multilingual
            and attribute.multilingual
        ):
            attribute_translation_language_id = translation_language_id

        keys.append(
            SortKey(
                field=canonical,
                kind="attribute",
                direction=direction,
                attr_id=attribute.id,
                data_type=data_type,
                attribute_name=attribute.name,
                option_ids=(
                    _select_option_ids_in_display_order(attribute.structure)
                    if data_type == AttributeTypeDataType.SELECT.value
                    else None
                ),
                translation_language_id=attribute_translation_language_id,
            )
        )
    return keys


def translate_expression(value_column: Any, translation_value_column: Any) -> Any:
    """The ``?lang=`` variant of a text sort expression.

    ``COALESCE(translated, stored original)`` with the ICU collation on both
    sides, so an object without a translation row falls back to its base value
    and is still ordered case-insensitively.
    """
    return func.coalesce(
        translation_value_column.collate(TEXT_SORT_COLLATION),
        value_column.collate(TEXT_SORT_COLLATION),
    )


async def build_attribute_sort_subquery(
    db: AsyncSession,
    key: SortKey,
    agg: Any,
    *,
    user_id: str | None,
    is_superuser: bool,
    role_ids: list[uuid.UUID] | None = None,
) -> Select:
    """One derived table: at most one ``(object_id, sort_value)`` row per Object.

    ``agg`` is ``func.min`` for ASC and ``func.max`` for DESC, so a multi-value
    attribute sorts on the edge the direction asks for. The ``GROUP BY`` is what
    keeps a multi-value attribute from fanning out the page or the total.

    ``async`` because the REFERENCE branch hangs the object-level visibility
    predicate (``visible_object_ids_subquery``) into the target side: a target
    the caller may not read must yield no row — i.e. ``NULL`` — instead of
    leaking its name into the order.
    """
    if key.kind != "attribute" or key.attr_id is None or key.data_type is None:
        raise _unknown_attribute_error(key.field)

    data_type = key.data_type

    if data_type in TEXT_SORT_DATA_TYPES:
        stored_value = typed_value_column(AttributeTypeDataType.TEXT.value)
        value_expression: Any = stored_value.collate(TEXT_SORT_COLLATION)
        translation_join = None
        if key.translation_language_id is not None:
            translation_type = await get_translation_type_by_code(db, "object_value")
            if translation_type is not None:
                # D-05: the join is paid only when ?lang= is set AND both the
                # ObjectType and the attribute carry multilingual. Without a
                # translation row the stored original wins (COALESCE).
                translation_join = and_(
                    Translation.entity_id == ObjectValue.id,
                    Translation.field == "value",
                    Translation.language_id == key.translation_language_id,
                    Translation.translation_type_id == translation_type.id,
                )
                value_expression = translate_expression(stored_value, Translation.value)
        statement = select(
            ObjectValue.object_id.label("object_id"),
            agg(value_expression).label("sort_value"),
        ).select_from(ObjectValue)
        if translation_join is not None:
            statement = statement.outerjoin(Translation, translation_join)
        return statement.where(
            ObjectValue.object_type_attribute_id == key.attr_id
        ).group_by(ObjectValue.object_id)

    if data_type in PLAIN_COLUMN_SORT_DATA_TYPES:
        column = typed_value_column(data_type)
        if data_type == AttributeTypeDataType.BOOLEAN.value:
            # PostgreSQL has no min()/max() aggregate for boolean; the integer
            # cast gives the same order (false < true) and a real aggregate.
            column = cast(column, Integer)
        return (
            select(
                ObjectValue.object_id.label("object_id"),
                agg(column).label("sort_value"),
            )
            .where(ObjectValue.object_type_attribute_id == key.attr_id)
            .group_by(ObjectValue.object_id)
        )

    if data_type == AttributeTypeDataType.SELECT.value:
        option_ids = list(key.option_ids or ())
        position_expression: Any = (
            func.array_position(
                cast(array(option_ids, type_=Text), ARRAY(Text)),
                typed_value_column(AttributeTypeDataType.SELECT.value),
            )
            if option_ids
            else null()
        )
        return (
            select(
                ObjectValue.object_id.label("object_id"),
                agg(position_expression).label("sort_value"),
            )
            .where(ObjectValue.object_type_attribute_id == key.attr_id)
            .group_by(ObjectValue.object_id)
        )

    if data_type == AttributeTypeDataType.STATUS.value:
        # The ::text comparison avoids a UUID cast error on a malformed struct;
        # an unknown status id yields NULL and sorts last. The configured
        # Status.order is the order, never the status name.
        return (
            select(
                ObjectValue.object_id.label("object_id"),
                agg(Status.order).label("sort_value"),
            )
            .select_from(ObjectValue)
            .outerjoin(
                Status,
                cast(Status.id, String)
                == func.json_extract_path_text(ObjectValue.value_struct, "id"),
            )
            .where(ObjectValue.object_type_attribute_id == key.attr_id)
            .group_by(ObjectValue.object_id)
        )

    if data_type == AttributeTypeDataType.REFERENCE.value:
        # A reference value lives in object_refs, not in object_values. The join
        # runs on from_attribute_name, not on object_type_id: an inherited
        # attribute stores the object's own type id while the attribute itself
        # lives on an ancestor. hidden_ref_clause/denied_ref_attribute_clause are
        # deliberately NOT re-applied here — this attribute row already passed
        # visible_attribute_conditions (the attribute-level check), so the target
        # side is the level that matters.
        statement = (
            select(
                ObjectRef.from_object_id.label("object_id"),
                agg(Object.name.collate(TEXT_SORT_COLLATION)).label("sort_value"),
            )
            .select_from(ObjectRef)
            .join(Object, Object.id == ObjectRef.to_object_id)
            .where(ObjectRef.from_attribute_name == key.attribute_name)
        )
        if user_id is not None:
            statement = statement.where(
                ObjectRef.to_object_id.in_(
                    await visible_object_ids_subquery(
                        db, user_id, is_superuser, role_ids=role_ids
                    )
                )
            )
        return statement.group_by(ObjectRef.from_object_id)

    if data_type == AttributeTypeDataType.USER.value:
        # The display-name convention the rest of the code already builds:
        # first_name + last_name, else first_name, else last_name, else username.
        # ``users.name`` does not exist — this replaces that assumption.
        display_name = func.coalesce(
            func.nullif(
                func.btrim(
                    func.concat_ws(" ", UserProfile.first_name, UserProfile.last_name)
                ),
                "",
            ),
            User.username,
        )
        return (
            select(
                ObjectValue.object_id.label("object_id"),
                agg(display_name.collate(TEXT_SORT_COLLATION)).label("sort_value"),
            )
            .select_from(ObjectValue)
            .outerjoin(User, cast(User.id, String) == ObjectValue.value_simple)
            .outerjoin(UserProfile, UserProfile.user_id == User.id)
            .where(ObjectValue.object_type_attribute_id == key.attr_id)
            .group_by(ObjectValue.object_id)
        )

    if data_type == AttributeTypeDataType.GROUP.value:
        # Legacy GROUP values are stored as plain names, so the coalesce keeps
        # them sortable instead of dropping them into the NULL tail.
        return (
            select(
                ObjectValue.object_id.label("object_id"),
                agg(
                    func.coalesce(Group.name, ObjectValue.value_simple).collate(
                        TEXT_SORT_COLLATION
                    )
                ).label("sort_value"),
            )
            .select_from(ObjectValue)
            .outerjoin(Group, cast(Group.id, String) == ObjectValue.value_simple)
            .where(ObjectValue.object_type_attribute_id == key.attr_id)
            .group_by(ObjectValue.object_id)
        )

    raise _unknown_attribute_error(key.field)


async def build_sort_expressions(
    db: AsyncSession,
    query: Any,
    keys: list[SortKey],
    *,
    user_id: str | None,
    is_superuser: bool,
    role_ids: list[uuid.UUID] | None = None,
) -> tuple[Any, list]:
    """Attach one derived join per attribute key; return ``(query, order_by list)``.

    Every key gets ``NULLS LAST`` explicitly — PostgreSQL defaults ``DESC`` to
    ``NULLS FIRST``, and empty values are last in *both* directions. ``Object.id
    ASC`` closes the list so any tie is total and stable: paging neither skips
    nor repeats an Object.
    """
    expressions: list = []
    for index, key in enumerate(keys):
        if key.kind == "column":
            column = SYSTEM_SORT_COLUMNS.get(key.field)
            if column is None:
                raise _unknown_attribute_error(key.field)
        elif key.attribute_name == "Name":
            # The editor writes Object.name directly; the ObjectValue rows under
            # a literal "Name" attribute are stale. Mirrors build_filter_clause.
            column = Object.name
        else:
            agg = func.max if key.direction == "desc" else func.min
            derived = (
                await build_attribute_sort_subquery(
                    db,
                    key,
                    agg,
                    user_id=user_id,
                    is_superuser=is_superuser,
                    role_ids=role_ids,
                )
            ).subquery(f"sort_{index}")
            query = query.outerjoin(derived, derived.c.object_id == Object.id)
            column = derived.c.sort_value
            if key.data_type in COLLATED_SORT_DATA_TYPES:
                column = column.collate(TEXT_SORT_COLLATION)

        if key.direction == "desc":
            expressions.append(column.desc().nulls_last())
        else:
            expressions.append(column.asc().nulls_last())

    expressions.append(Object.id.asc())
    return query, expressions
