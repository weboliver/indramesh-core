"""The one aggregation seam: totals, value buckets, date histograms and metrics.

Every aggregation surface (REST ``GET /objects/groups`` today, GraphQL and AQL
in the following plans) calls :func:`group_objects`; the list and the group ask
the *same* question of the same rows because ``object_service``'s
``_build_object_scope_clauses`` is the one definition of the list's ``WHERE``.
A second copy of that chain would silently drift (SELECT literals, USER/GROUP
resolution, STATUS/JSON skips, the record-permission predicate) and every
number this module returns would stop matching ``X-Total-Count``.

Five contracts this module owns:

1. **One resolution.** ``resolve_group_key`` delegates to ``parse_sort_key`` and
   ``resolve_attribute_for_sort`` — never a second vocabulary. Unknown name,
   read-DENY'd attribute type, ``is_hidden`` attribute, ungroupable data type
   (JSON) and an ambiguous name all raise the *same* body built from the raw
   caller token with the parameter that carried it as prefix
   (``group_by: unknown attribute '<token>'``), so a group request cannot
   answer "this attribute exists" for a name the caller may not read.
2. **SQL-side counting.** Buckets are one grouped statement
   (``count(DISTINCT objects.id) … GROUP BY <bucket>``), never rows loaded and
   counted in Python; ``bucket_count_total`` is ``count(*) OVER ()``, which
   PostgreSQL evaluates after grouping and before the ``LIMIT`` — so a capped
   answer still reports the full number of groups.
3. **A principal-scoped cache.** The whole payload is stored under
   ``cache:object_group:list:<hash>`` with tag ``tag:object`` and the list's own
   ``CACHE_TTL_LIST``. The key carries the canonical group field, every
   aggregation argument, the AQL PK-set identity and
   ``principal_signature(user_id, role_ids, is_superuser=...)``, so two callers
   never share a DENY-scoped answer and a write invalidates the answer through
   the existing object tag.

4. **One histogram expression.** A date key buckets on
   ``date_trunc(unit, ts AT TIME ZONE 'UTC' AT TIME ZONE :tz)::date`` — the
   stored column is naive UTC, the configured ``system_settings.default_timezone``
   is stated as a bind parameter, and ISO Monday weeks come from PostgreSQL's
   own ``week`` truncation (D-15). The zone is read once per request and joins
   the cache key, because two zones produce different bucket keys for one
   request. The histogram is sparse (D-16): only periods with a row exist.
5. **One metric shape.** ``sum``/``min``/``max``/``avg`` run in the grouped
   statement over one INTEGER/DOUBLE attribute, per bucket and — without
   ``group_by`` — as one total row (D-17). NULL values are ignored while the
   Object still counts (``value_count`` is the non-NULL count), and every
   aggregate is coerced to a native ``int``/``float`` **before** the payload is
   cached: ``set_cached`` serialises with ``json.dumps(default=str)``, so an
   un-coerced ``Decimal`` (``avg`` over INTEGER) would return as a JSON string
   on a cache hit while the miss returned a number (D-19).

**Recorded deviation:** D-07's wording says "the 30 s list TTL". The list's
actual TTL is ``CACHE_TTL_LIST`` (60 s) — the ``"list": 30`` tier is unreachable
on that path — and this module passes the same constant verbatim so groups and
the list they describe expire together instead of drifting apart.
"""

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import Date, String, Text, and_, cast, func, null, select
from sqlalchemy.dialects.postgresql import ARRAY, array
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models import (
    AttributeTypeDataType,
    Group,
    Language,
    Object,
    ObjectRef,
    ObjectValue,
    Status,
    Translation,
    User,
    UserProfile,
)
from app.services.cache_service import (
    CACHE_TTL_LIST,
    build_list_cache_key,
    build_tag_key,
    get_cached,
    set_cached_with_tags,
)
from app.services.object_service import _build_object_scope_clauses
from app.services.select_option_service import build_option_map, resolve_display_value
from app.services.settings_service import get_setting
from app.services.sort_utils import (
    ATTRIBUTE_SORT_PREFIX,
    COLLATED_SORT_DATA_TYPES,
    SORTABLE_DATA_TYPES,
    TEXT_SORT_COLLATION,
    TEXT_SORT_DATA_TYPES,
    SortValidationError,
    parse_sort_key,
    resolve_attribute_for_sort,
    unknown_attribute_error,
)
from app.services.typed_value_mapping import typed_column_for_data_type
from app.services.value_visibility import (
    principal_signature,
    resolve_principal_roles,
    visible_object_ids_subquery,
)

#: The hard bucket cap: 100 buckets by default and at most 100 (D-05). A larger
#: ``bucket_cap`` is a 422 on every surface, and the SQL ``LIMIT`` uses the same
#: bound, so the cap is a real statement bound — not a post-filter.
MAX_BUCKET_CAP = 100

#: The histogram units this phase publishes (D-15). ``year``/``quarter`` answer
#: the same validation error as any other non-member.
HISTOGRAM_UNITS = ("day", "week", "month")

#: The metric functions the following plan exposes on one metric attribute (D-17).
METRIC_FUNCTIONS = ("sum", "min", "max", "avg")

#: The system field names a group key may name besides ``attr:<…>`` (D-08).
COLUMN_GROUP_FIELDS = ("name", "created", "updated")

#: The date-backed column keys: they require a ``date_unit`` (D-08/D-15).
DATE_GROUP_FIELDS = ("created", "updated")

#: The data types a metric may aggregate (D-17): one numeric attribute only.
NUMERIC_METRIC_DATA_TYPES = (
    AttributeTypeDataType.INTEGER.value,
    AttributeTypeDataType.DOUBLE.value,
)


class GroupValidationError(ValueError):
    """The group layer's rejection for one invalid aggregation parameter.

    A ``ValueError`` subclass so the REST route converts it with the same
    ``except ValueError -> 422`` it already applies to filter coercion, and the
    GraphQL/AQL surfaces can translate it into their own error shape.
    """


@dataclass(frozen=True)
class GroupKey:
    """One resolved group key.

    ``field`` is canonical — ``name``/``created``/``updated`` or
    ``attr:<uuid>`` for an attribute — never the requested spelling, so
    ``attr:<name>`` and ``attr:<uuid>`` for the same attribute share one cache
    slot (D-07).
    """

    field: str
    kind: str
    attr_id: uuid.UUID | None = None
    data_type: str | None = None
    attribute_name: str | None = None
    date_unit: str | None = None
    option_ids: tuple[str, ...] | None = None
    option_labels: dict[str, str] | None = None
    attribute_multilingual: bool = False
    object_type_multilingual: bool = False
    translation_language_id: uuid.UUID | None = None


@dataclass
class BucketPlan:
    """The SQL shape of one bucket: identity, label, ORDER BY inputs, joins.

    ``value`` is built **once** and the same object is handed to ``select`` and
    ``group_by``: under the asyncpg dialect one ``BindParameter`` object renders
    one ``$n``, while two separately constructed expressions get two parameters
    (``date_trunc($1, …)`` in SELECT, ``date_trunc($2, …)`` in GROUP BY) and
    PostgreSQL then rejects the statement with "must appear in the GROUP BY
    clause". This matters for every expression that carries a literal
    (``json_extract_path_text(value_struct, 'id')``, ``concat_ws(' ', …)``, a
    collation).

    ``label_kind`` says where the label comes from: ``"value"`` (the label is
    the bucket text itself), ``"sql"`` (``label`` holds the SQL expression) or
    ``"python"`` (resolved after the statement from one batched map).
    """

    value: Any
    label: Any | None
    label_order: Any
    label_kind: str = "value"
    joins: tuple[tuple[Any, Any], ...] = field(default_factory=tuple)


def _normalise_date_unit(date_unit: str | None) -> str | None:
    """``None`` stays ``None``; a member is accepted (case-insensitively)."""
    if date_unit is None:
        return None
    unit = str(date_unit).strip().lower()
    if unit not in HISTOGRAM_UNITS:
        raise GroupValidationError(
            f"date_unit: must be one of: {', '.join(HISTOGRAM_UNITS)} "
            f"(got '{date_unit}')"
        )
    return unit


def _apply_date_unit_rules(
    *, raw: str, is_date_key: bool, date_unit: str | None
) -> str | None:
    """D-08's rules: required for a date key, forbidden for every other key."""
    if is_date_key:
        if date_unit is None:
            raise GroupValidationError(
                f"date_unit: required for group_by '{raw}' "
                f"(one of: {', '.join(HISTOGRAM_UNITS)})"
            )
        return _normalise_date_unit(date_unit)
    if date_unit is not None:
        raise GroupValidationError(
            f"date_unit: not allowed for group_by '{raw}' — only date keys take one"
        )
    return None


async def _default_timezone(db: AsyncSession) -> str:
    """The configured boundary zone, validated, read once per request (D-15).

    ``system_settings.default_timezone`` is the one source Phase 328's relative
    dates already read. An unknown value falls back to ``"UTC"`` instead of
    raising: a stale setting must not turn every histogram request into a 500,
    and ``UTC`` is the storage convention itself, i.e. the defined default.
    """
    tz_name = await get_setting(db, "default_timezone") or "UTC"
    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return "UTC"
    return tz_name


def _validate_metric_functions(metrics: list[str] | None) -> tuple[str, ...]:
    """Validate and normalise the requested metric functions (D-17).

    A non-empty subset of :data:`METRIC_FUNCTIONS`, no duplicates. Every
    rejection happens before any SQL runs.
    """
    if not metrics:
        return ()
    resolved: list[str] = []
    for metric in metrics:
        name = str(metric).strip().lower()
        if name not in METRIC_FUNCTIONS:
            raise GroupValidationError(
                f"metrics: must be one of: {', '.join(METRIC_FUNCTIONS)} "
                f"(got '{metric}')"
            )
        if name in resolved:
            raise GroupValidationError(f"metrics: duplicate metric '{name}'")
        resolved.append(name)
    return tuple(resolved)


async def _resolve_metric_attribute(
    db: AsyncSession,
    *,
    raw: str,
    object_type_id: uuid.UUID | None = None,
    object_type_ids: list[uuid.UUID] | None = None,
    schema_id: uuid.UUID | None = None,
    candidate_object_type_ids: list[uuid.UUID] | None = None,
    user_id: str | None = None,
    is_superuser: bool = False,
    role_ids: list[uuid.UUID] | None = None,
) -> tuple[Any, str]:
    """One visible, numeric metric attribute — or the documented 422 (D-13/D-17).

    Resolution rides the sort's own path with the same principal and scope, so
    the visibility predicate cannot drift. Every rejection is rebuilt from
    ``raw`` (the caller's UUID string as sent), never the resolved spelling:

    - unknown, read-DENY'd, ``is_hidden`` or ambiguous -> the one
      ``metric_attribute_id: unknown attribute '<raw>'`` body;
    - JSON -> the *same* body (D-13 names JSON explicitly — a type the caller
      may not aggregate cannot answer "this attribute exists");
    - a visible, non-JSON, non-numeric attribute -> the distinct not-numeric
      message, which reveals only a read-permitted attribute's type.
    """
    try:
        attribute, data_type, _object_type_multilingual = (
            await resolve_attribute_for_sort(
                db,
                user_id=user_id,
                is_superuser=is_superuser,
                ref=raw,
                object_type_id=object_type_id,
                object_type_ids=object_type_ids,
                schema_id=schema_id,
                candidate_object_type_ids=candidate_object_type_ids,
                role_ids=role_ids,
                error_parameter="metric_attribute_id",
            )
        )
    except SortValidationError:
        raise unknown_attribute_error(raw, parameter="metric_attribute_id") from None

    if data_type == AttributeTypeDataType.JSON.value:
        raise unknown_attribute_error(raw, parameter="metric_attribute_id")
    if data_type not in NUMERIC_METRIC_DATA_TYPES:
        raise GroupValidationError(
            f"metric_attribute_id: attribute '{raw}' is not numeric — metrics "
            "accept only integer and double attributes"
        )
    return attribute, data_type


def _coerce_metric_value(
    data_type: str, metric: str, value: Any
) -> int | float | None:
    """Native JSON type before the payload is built and cached (D-19).

    ``sum``/``min``/``max`` keep the attribute's type (``bigint`` -> ``int``,
    ``double precision`` -> ``float``), ``avg`` is always a float, and NULL
    stays ``None``. Without this, ``avg`` over INTEGER arrives as a
    ``Decimal`` and ``set_cached``'s ``json.dumps(default=str)`` would turn it
    into a JSON string on every cache hit.
    """
    if value is None:
        return None
    if metric == "avg" or data_type == AttributeTypeDataType.DOUBLE.value:
        return float(value)
    return int(value)


def _label_order_is_collated(key: GroupKey) -> bool:
    """Whether the sort-order expression compares text with the ICU collation."""
    if key.kind == "column":
        return key.field == "name"
    return key.data_type in COLLATED_SORT_DATA_TYPES


def _date_bucket_expression(column: Any, unit: str, tz_name: str) -> Any:
    """``date_trunc(unit, col AT TIME ZONE 'UTC' AT TIME ZONE :tz)::date`` (D-15).

    Both zone names and the unit are bind parameters (the unit comes from
    :data:`HISTOGRAM_UNITS` as a Python constant after validation, never caller
    text), and the single returned expression object is reused in SELECT,
    GROUP BY and ORDER BY: a rebuilt copy would render new placeholders and
    PostgreSQL would refuse the GROUP BY.
    """
    local_wall_clock = column.op("AT TIME ZONE")("UTC").op("AT TIME ZONE")(tz_name)
    return cast(func.date_trunc(unit, local_wall_clock), Date)


async def _select_option_labels(
    db: AsyncSession,
    attribute: Any,
    *,
    lang: str | None,
    multilingual: bool,
) -> dict[str, str]:
    """``{option id: the label the response will carry}``, translated when asked.

    One map per request: the bucket labels and the ORDER BY array are built from
    the *same* dict, so a SELECT tie is cut in the order of the label the client
    actually receives (D-05, D-10). With ``?lang=`` the map is overlaid from one
    batched ``resolve_translations`` call — never one lookup per bucket.
    """
    labels = dict(build_option_map(attribute))
    if not lang or not multilingual or not labels:
        return labels

    from app.services.translation_service import resolve_translations

    entity_ids: list[uuid.UUID] = []
    for option_id in labels:
        try:
            entity_ids.append(uuid.UUID(option_id))
        except (ValueError, TypeError):
            continue
    if not entity_ids:
        return labels
    resolved = await resolve_translations(
        db, "select_option", entity_ids, ["value"], lang, schema_id=None
    )
    for entity_id, fields in resolved.items():
        value = fields.get("value")
        if value is not None:
            labels[str(entity_id)] = value[0]
    return labels


async def resolve_group_key(
    db: AsyncSession,
    *,
    raw: str,
    date_unit: str | None = None,
    object_type_id: uuid.UUID | None = None,
    object_type_ids: list[uuid.UUID] | None = None,
    schema_id: uuid.UUID | None = None,
    candidate_object_type_ids: list[uuid.UUID] | None = None,
    user_id: str | None = None,
    is_superuser: bool = False,
    role_ids: list[uuid.UUID] | None = None,
    lang: str | None = None,
) -> GroupKey:
    """Resolve one raw ``group_by`` token into a canonical :class:`GroupKey`.

    ``parse_sort_key`` + ``resolve_attribute_for_sort`` are the sort's own
    resolution path, so the vocabulary and the visibility predicate cannot
    drift. Every rejection is built from ``raw`` — the caller's spelling, never
    the resolved ``attr:<uuid>`` — so a group request is not a name-to-id
    oracle.

    ``lang`` resolves the one translation language id this request would use
    (D-14). The id is kept only when the attribute and its ObjectType both carry
    multilingual, mirroring the sort's gate, so a group never serves a
    translation the sort would not.
    """
    kind, value = parse_sort_key(raw, parameter="group_by")

    if kind == "column":
        if value not in COLUMN_GROUP_FIELDS:
            # parse_sort_key only answers the three system names; this guard is
            # the closed set's second half, kept so a future SYSTEM_SORT_FIELDS
            # addition cannot silently become groupable.
            raise unknown_attribute_error(raw, parameter="group_by")
        resolved_unit = _apply_date_unit_rules(
            raw=raw,
            is_date_key=value in DATE_GROUP_FIELDS,
            date_unit=date_unit,
        )
        # ``created``/``updated`` group on the always-set Object columns, never
        # on the ``Created``/``Updated`` system attributes old CSV imports lack
        # (D-08). The unit is validated already; the histogram is built later.
        return GroupKey(
            field=value,
            kind="column",
            data_type="datetime" if value in DATE_GROUP_FIELDS else "text",
            date_unit=resolved_unit,
        )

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
        error_parameter="group_by",
    )
    # JSON and every unlisted type stay ungroupable — the same rejection as an
    # unknown name, never a silent text group.
    if data_type not in SORTABLE_DATA_TYPES:
        raise unknown_attribute_error(raw, parameter="group_by")

    is_datetime = data_type == "datetime"
    resolved_unit = _apply_date_unit_rules(
        raw=raw, is_date_key=is_datetime, date_unit=date_unit
    )

    translation_language_id: uuid.UUID | None = None
    if (
        lang
        and data_type in TEXT_SORT_DATA_TYPES
        and attribute.name != "Name"
        and object_type_multilingual
        and attribute.multilingual
    ):
        language_result = await db.execute(
            select(Language.id).where(Language.code == lang)
        )
        translation_language_id = language_result.scalar_one_or_none()

    option_ids: tuple[str, ...] | None = None
    option_labels: dict[str, str] | None = None
    if data_type == AttributeTypeDataType.SELECT.value:
        option_labels = await _select_option_labels(
            db,
            attribute,
            lang=lang,
            multilingual=bool(attribute.multilingual and object_type_multilingual),
        )
        # Ties are cut in label order, then by the option id — the comparable
        # identity D-05's "label asc, then value asc" asks for, built from the
        # very labels the response returns.
        option_ids = tuple(
            sorted(option_labels, key=lambda oid: (option_labels[oid], oid))
        )

    return GroupKey(
        field=f"{ATTRIBUTE_SORT_PREFIX}{attribute.id}",
        kind="attribute",
        attr_id=attribute.id,
        data_type=data_type,
        attribute_name=attribute.name,
        date_unit=resolved_unit,
        option_ids=option_ids,
        option_labels=option_labels,
        attribute_multilingual=bool(attribute.multilingual),
        object_type_multilingual=bool(object_type_multilingual),
        translation_language_id=translation_language_id,
    )


def _group_value_column(alias: Any, data_type: str) -> Any:
    """The typed value column of the *aliased* ``ObjectValue`` row set.

    ``typed_column_for_data_type`` is the one mapping (D-08/D-09); binding it to
    the alias is what keeps the bucket expression and the join on the same
    relation. Resolving it on the base class would cross-join every value row of
    the ObjectType.
    """
    return getattr(alias, typed_column_for_data_type(data_type))


async def build_bucket_expressions(
    db: AsyncSession,
    key: GroupKey,
    *,
    tz_name: str | None = None,
    user_id: str | None = None,
    is_superuser: bool = False,
    role_ids: list[uuid.UUID] | None = None,
) -> BucketPlan:
    """The per-data-type bucket table — visibly the sort's table, without agg.

    The sort aggregates (``min``/``max``) the same source columns; grouping
    selects them raw and groups by them. A ``name`` column key groups on
    ``Object.name`` directly (no value join at all); an attribute key joins one
    aliased ``ObjectValue`` row per Object. A date key buckets its timestamp
    through :func:`_date_bucket_expression` (D-15); ``tz_name`` is the resolved
    ``default_timezone`` read once by the caller and is re-read here only when a
    direct caller omitted it.
    """
    if key.date_unit is not None:
        if tz_name is None:
            tz_name = await _default_timezone(db)
        if key.kind == "column":
            if key.field == "created":
                date_column = Object.created_at
            elif key.field == "updated":
                date_column = Object.updated_at
            else:  # pragma: no cover - resolve_group_key never builds this
                raise unknown_attribute_error(key.field, parameter="group_by")
            bucket = _date_bucket_expression(date_column, key.date_unit, tz_name)
            # Both value and label are the period start as an ISO date; the
            # null bucket stays null. Sparse by construction: only rows the
            # scope selected enter the statement (D-16).
            return BucketPlan(
                value=bucket,
                label=None,
                label_order=bucket,
                label_kind="value",
            )
        if key.attr_id is None or key.data_type is None:  # pragma: no cover
            raise unknown_attribute_error(key.field, parameter="group_by")
        group_values = aliased(ObjectValue)
        date_join = and_(
            group_values.object_id == Object.id,
            group_values.object_type_attribute_id == key.attr_id,
        )
        bucket = _date_bucket_expression(
            _group_value_column(group_values, key.data_type),
            key.date_unit,
            tz_name,
        )
        return BucketPlan(
            value=bucket,
            label=None,
            label_order=bucket,
            label_kind="value",
            joins=((group_values, date_join),),
        )

    if key.kind == "column":
        if key.field == "name":
            return BucketPlan(
                value=Object.name,
                label=None,
                label_order=Object.name.collate(TEXT_SORT_COLLATION),
                label_kind="value",
            )
        raise unknown_attribute_error(key.field, parameter="group_by")

    if key.attr_id is None or key.data_type is None:
        raise unknown_attribute_error(key.field, parameter="group_by")

    # The editor writes Object.name directly; the ObjectValue rows under a
    # literal "Name" attribute are stale (mirrors build_filter_clause and the
    # sort's same branch).
    if key.attribute_name == "Name":
        return BucketPlan(
            value=Object.name,
            label=None,
            label_order=Object.name.collate(TEXT_SORT_COLLATION),
            label_kind="value",
        )

    group_values = aliased(ObjectValue)
    join = and_(
        group_values.object_id == Object.id,
        group_values.object_type_attribute_id == key.attr_id,
    )

    if key.data_type in TEXT_SORT_DATA_TYPES:
        value_expression: Any = _group_value_column(group_values, key.data_type)
        translation_join = None
        if key.translation_language_id is not None:
            from app.services.translation_service import get_translation_type_by_code

            translation_type = await get_translation_type_by_code(db, "object_value")
            if translation_type is not None:
                # D-14: two Objects with different originals but the same
                # translation share one bucket; value and label are the
                # translated text. The join is paid only when ?lang= was
                # resolved and both owner flags carry multilingual.
                value_expression = func.coalesce(
                    Translation.value, group_values.value_simple
                )
                translation_join = (
                    Translation,
                    and_(
                        Translation.entity_id == group_values.id,
                        Translation.field == "value",
                        Translation.language_id == key.translation_language_id,
                        Translation.translation_type_id == translation_type.id,
                    ),
                )
        joins: list[tuple[Any, Any]] = [(group_values, join)]
        if translation_join is not None:
            joins.append(translation_join)
        return BucketPlan(
            value=value_expression,
            label=None,
            label_order=value_expression.collate(TEXT_SORT_COLLATION),
            label_kind="value",
            joins=tuple(joins),
        )

    if key.data_type in (
        AttributeTypeDataType.INTEGER.value,
        AttributeTypeDataType.DOUBLE.value,
        AttributeTypeDataType.BOOLEAN.value,
    ):
        # The typed column is the identity; the label equals the value, so the
        # client renders it. BOOLEAN needs no integer cast here (the cast is a
        # sort-only need: GROUP BY on a boolean is valid).
        typed_value: Any = _group_value_column(group_values, key.data_type)
        return BucketPlan(
            value=typed_value,
            label=None,
            label_order=typed_value,
            label_kind="none",
            joins=((group_values, join),),
        )

    if key.data_type == AttributeTypeDataType.SELECT.value:
        # The stored option id is the identity; the label comes from the
        # per-request option map (translated when ?lang= was asked). The ORDER
        # BY expression is the array position of that id in the *label-sorted*
        # option list, i.e. exactly the order of the label the response carries.
        option_ids = list(key.option_ids or ())
        position_expression: Any = (
            func.array_position(
                cast(array(option_ids, type_=Text), ARRAY(Text)),
                group_values.value_simple,
            )
            if option_ids
            else null()
        )
        return BucketPlan(
            value=group_values.value_simple,
            label=None,
            label_order=position_expression,
            label_kind="python",
            joins=((group_values, join),),
        )

    if key.data_type == AttributeTypeDataType.STATUS.value:
        # ``value_struct -> 'id'`` is the identity; the status name is the label.
        # One expression object for the join, the select and the GROUP BY: a
        # second construction would render a second bind parameter for the 'id'
        # literal and PostgreSQL would refuse the GROUP BY.
        status_value: Any = func.json_extract_path_text(
            group_values.value_struct, "id"
        )
        return BucketPlan(
            value=status_value,
            label=Status.name,
            label_order=Status.name.collate(TEXT_SORT_COLLATION),
            label_kind="sql",
            joins=(
                (group_values, join),
                (Status, cast(Status.id, String) == status_value),
            ),
        )

    if key.data_type == AttributeTypeDataType.REFERENCE.value:
        # A reference lives in object_refs. The join runs on from_attribute_name
        # (an inherited attribute stores the object's own type id), and the
        # object-level visibility predicate rides the ON clause: a target the
        # caller may not read yields no ObjectRef row, so the Object lands in
        # the null bucket and the denied id/name never enters the payload
        # (D-12). The target's name needs its own alias — the base Object.name
        # is the grouped Object's own name and would label every bucket with a
        # source name.
        target = aliased(Object)
        reference_join = and_(
            ObjectRef.from_object_id == Object.id,
            ObjectRef.from_attribute_name == key.attribute_name,
        )
        if user_id is not None:
            reference_join = and_(
                reference_join,
                ObjectRef.to_object_id.in_(
                    await visible_object_ids_subquery(
                        db, user_id, is_superuser, role_ids=role_ids
                    )
                ),
            )
        return BucketPlan(
            value=ObjectRef.to_object_id,
            label=target.name,
            label_order=target.name.collate(TEXT_SORT_COLLATION),
            label_kind="sql",
            joins=(
                (ObjectRef, reference_join),
                (target, target.id == ObjectRef.to_object_id),
            ),
        )

    if key.data_type == AttributeTypeDataType.USER.value:
        # The display-name convention the rest of the code already builds:
        # first_name + last_name, else first_name, else last_name, else username
        # (``users.name`` does not exist).
        display_name: Any = func.coalesce(
            func.nullif(
                func.btrim(
                    func.concat_ws(" ", UserProfile.first_name, UserProfile.last_name)
                ),
                "",
            ),
            User.username,
        )
        return BucketPlan(
            value=group_values.value_simple,
            label=display_name,
            label_order=display_name.collate(TEXT_SORT_COLLATION),
            label_kind="sql",
            joins=(
                (group_values, join),
                (User, cast(User.id, String) == group_values.value_simple),
                (UserProfile, UserProfile.user_id == User.id),
            ),
        )

    if key.data_type == AttributeTypeDataType.GROUP.value:
        # Legacy GROUP values are stored as plain names, so the coalesce keeps
        # them labelled instead of dropping them into a null label.
        group_label: Any = func.coalesce(Group.name, group_values.value_simple)
        return BucketPlan(
            value=group_values.value_simple,
            label=group_label,
            label_order=group_label.collate(TEXT_SORT_COLLATION),
            label_kind="sql",
            joins=(
                (group_values, join),
                (Group, cast(Group.id, String) == group_values.value_simple),
            ),
        )

    raise unknown_attribute_error(key.field, parameter="group_by")


def _bucket_payload_value(value: Any) -> Any:
    """JSON-ready bucket identity: UUIDs and date buckets become strings (D-10/D-15).

    A histogram bucket is a ``datetime.date`` (the ``::date`` cast); its
    identity *is* the ISO period start, so value and label are the same
    ``YYYY-MM-DD`` string.
    """
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return value


def _metric_payload(
    data_type: str, functions: tuple[str, ...], row: Any
) -> list[dict]:
    """One metric list for a bucket row or the total row, in request order (D-17).

    ``value_count`` is the non-NULL count behind all requested aggregates (they
    share one column), so ``avg == value / value_count``.
    """
    value_count = int(row.value_count)
    return [
        {
            "name": name,
            "value": _coerce_metric_value(
                data_type, name, getattr(row, f"metric_{name}")
            ),
            "value_count": value_count,
        }
        for name in functions
    ]


def _metric_aggregate_columns(
    metric_column: Any, functions: tuple[str, ...]
) -> list:
    """The requested aggregates plus ``count(<col>)`` as ``value_count``.

    Aggregates ignore NULL (so a missing metric value never changes a sum) while
    ``count(<col>)`` is exactly the number of non-NULL values behind them;
    ``avg`` is PostgreSQL's ``sum/count``, never recomputed in Python (D-17).
    """
    columns = [
        getattr(func, name)(metric_column).label(f"metric_{name}")
        for name in functions
    ]
    columns.append(func.count(metric_column).label("value_count"))
    return columns


def _bucket_row_payload(
    row: Any,
    plan: "BucketPlan",
    option_labels: dict[str, str],
    *,
    metric_functions: tuple[str, ...] = (),
    metric_data_type: str | None = None,
) -> dict:
    """One bucket dict: identity, label, count and (optionally) its metrics."""
    value = _bucket_payload_value(row.bucket_value)
    if plan.label_kind == "sql":
        label = row.bucket_label
    elif plan.label_kind == "value":
        label = value
    elif plan.label_kind == "python":
        # One dict lookup per bucket against the one map built before the
        # statement — never a query per bucket (D-10).
        label = resolve_display_value(value, option_labels)
    else:
        label = None
    return {
        "value": value,
        "label": label,
        "count": int(row.bucket_count),
        "metrics": (
            _metric_payload(metric_data_type, metric_functions, row)
            if metric_functions and metric_data_type is not None
            else []
        ),
    }


async def _group_with_metrics(
    db: AsyncSession,
    key: GroupKey,
    plan: BucketPlan,
    scope_clauses: list,
    *,
    metric_attribute_id: uuid.UUID,
    metric_data_type: str,
    metric_functions: tuple[str, ...],
    bucket_cap: int,
) -> tuple[list[dict], int]:
    """The two-level grouped statement (D-18): dedupe (Object, bucket), then join metrics.

    The inner level is plan 01's scoped select of one row per
    ``(object_id, bucket value)`` — its ``DISTINCT`` is what keeps several
    group rows of the *same* Object in the *same* bucket (two datetimes in one
    ISO week, two originals with one ``?lang=`` translation, a duplicated
    multi-value entry) from multiplying the metric value. The outer level joins
    the metric alias on ``object_id`` and groups by the subquery's columns, so
    the bucket count stays ``count(DISTINCT object_id)`` — never ``count(*)``,
    which the metric join would multiply (Pitfall 2) — and the reused bucket
    expression never renders a second bind parameter.
    """
    pairs_inner = select(
        Object.id.label("object_id"),
        plan.value.label("bucket_value"),
        plan.label_order.label("sort_label"),
    )
    if plan.label is not None:
        pairs_inner = pairs_inner.add_columns(plan.label.label("bucket_label"))
    pairs_inner = pairs_inner.select_from(Object)
    for target, onclause in plan.joins:
        pairs_inner = pairs_inner.outerjoin(target, onclause)
    for clause in scope_clauses:
        pairs_inner = pairs_inner.where(clause)
    pairs = pairs_inner.distinct().subquery("group_pairs")

    # A second alias of ObjectValue: one join cannot serve the group and the
    # metric attribute at the same time (different attribute ids).
    metric_values = aliased(ObjectValue)
    metric_column = _group_value_column(metric_values, metric_data_type)
    metric_columns = _metric_aggregate_columns(metric_column, metric_functions)

    bucket_count = func.count(func.distinct(pairs.c.object_id)).label("bucket_count")
    bucket_count_total = func.count().over().label("bucket_count_total")

    columns = [
        pairs.c.bucket_value.label("bucket_value"),
        bucket_count,
        bucket_count_total,
    ]
    if plan.label is not None:
        columns.append(pairs.c.bucket_label.label("bucket_label"))
    columns.extend(metric_columns)

    statement = (
        select(*columns)
        .select_from(pairs)
        .outerjoin(
            metric_values,
            and_(
                metric_values.object_id == pairs.c.object_id,
                metric_values.object_type_attribute_id == metric_attribute_id,
            ),
        )
    )
    # ``sort_label`` is functionally dependent on the bucket value within one
    # group; grouping by it makes the collated ordering key addressable at the
    # outer level (a subquery column loses the collation of its expression).
    group_by_columns = [pairs.c.bucket_value, pairs.c.sort_label]
    if plan.label is not None:
        group_by_columns.append(pairs.c.bucket_label)
    statement = statement.group_by(*group_by_columns)
    order_label = pairs.c.sort_label
    if _label_order_is_collated(key):
        order_label = order_label.collate(TEXT_SORT_COLLATION)
    statement = statement.order_by(
        bucket_count.desc(),
        order_label.asc().nulls_last(),
        pairs.c.bucket_value.asc().nulls_last(),
    ).limit(bucket_cap)

    rows = (await db.execute(statement)).all()
    option_labels = key.option_labels or {}
    buckets = [
        _bucket_row_payload(
            row,
            plan,
            option_labels,
            metric_functions=metric_functions,
            metric_data_type=metric_data_type,
        )
        for row in rows
    ]
    bucket_count_total_value = int(rows[0].bucket_count_total) if rows else 0
    return buckets, bucket_count_total_value


async def _total_metric_row(
    db: AsyncSession,
    scope_clauses: list,
    *,
    metric_attribute_id: uuid.UUID,
    metric_data_type: str,
    metric_functions: tuple[str, ...],
) -> list[dict]:
    """One aggregate row over the whole scope — D-17's total row without ``group_by``.

    Same metric alias and the same NULL rules as a bucket; the non-overlapping
    answer because no group join multiplies an Object by its group values
    (D-18). ``total`` still comes from the separate count query.
    """
    metric_values = aliased(ObjectValue)
    metric_column = _group_value_column(metric_values, metric_data_type)
    statement = (
        select(*_metric_aggregate_columns(metric_column, metric_functions))
        .select_from(Object)
        .outerjoin(
            metric_values,
            and_(
                metric_values.object_id == Object.id,
                metric_values.object_type_attribute_id == metric_attribute_id,
            ),
        )
    )
    for clause in scope_clauses:
        statement = statement.where(clause)
    row = (await db.execute(statement)).one()
    return _metric_payload(metric_data_type, metric_functions, row)


async def group_objects(
    db: AsyncSession,
    *,
    group_by: str | None = None,
    date_unit: str | None = None,
    metrics: list[str] | None = None,
    metric_attribute_id: uuid.UUID | str | None = None,
    bucket_cap: int = MAX_BUCKET_CAP,
    object_type_id: uuid.UUID | None = None,
    object_type_ids: list[uuid.UUID] | None = None,
    schema_id: uuid.UUID | None = None,
    q: str | None = None,
    attr_filters: dict[str, str] | None = None,
    filter_tree: dict | None = None,
    pk_filter: list[uuid.UUID] | None = None,
    candidate_object_type_ids: list[uuid.UUID] | None = None,
    user_id: str | None = None,
    is_superuser: bool = False,
    role_ids: list[uuid.UUID] | None = None,
    lang: str | None = None,
) -> dict:
    """The aggregation seam: ``total``, capped buckets and numeric metrics.

    Without ``group_by`` the answer carries ``total`` (D-01's "one REST way", no
    separate count route) and — when metrics are requested — one total row.
    Order inside: validate every aggregation argument and resolve the group and
    metric attributes **before** the cache read, so a rejected token can never
    reveal whether a cached answer exists (T-329-0107); resolve the principal's
    roles once and reuse the same list for the cache key, the resolutions and
    the scope clauses; then read the cache, count, group.

    The cache key carries ``date_unit``, the ordered ``metrics`` list (the
    payload's metric order follows the request), the resolved metric attribute
    id and the resolved ``default_timezone`` — two zones produce different
    bucket keys for the same request, so sharing a slot would serve another
    zone's histogram (D-07 plus the resolved zone).

    ``candidate_object_type_ids`` is the AQL scope narrowing: the ObjectTypes an
    attribute condition already matched. It reaches the group and metric
    attribute resolutions (the same rule the sort follows) and never acts as a
    hard type filter — the filter tree already carries the per-type predicates.
    """
    if not isinstance(bucket_cap, int) or not (1 <= bucket_cap <= MAX_BUCKET_CAP):
        raise GroupValidationError(
            f"bucket_cap: must be between 1 and {MAX_BUCKET_CAP} (got {bucket_cap!r})"
        )

    if group_by is None and date_unit is not None:
        raise GroupValidationError(
            "date_unit: not allowed without group_by — only date keys take one"
        )

    metric_functions = _validate_metric_functions(metrics)
    if metric_functions and metric_attribute_id is None:
        raise GroupValidationError(
            "metric_attribute_id: required when metrics are requested"
        )
    if not metric_functions and metric_attribute_id is not None:
        raise GroupValidationError(
            "metric_attribute_id: not allowed without metrics"
        )

    resolved_role_ids = role_ids
    if resolved_role_ids is None and user_id is not None:
        resolved_role_ids = await resolve_principal_roles(db, user_id, is_superuser)

    key: GroupKey | None = None
    if group_by is not None:
        key = await resolve_group_key(
            db,
            raw=group_by,
            date_unit=date_unit,
            object_type_id=object_type_id,
            object_type_ids=object_type_ids,
            schema_id=schema_id,
            candidate_object_type_ids=candidate_object_type_ids,
            user_id=user_id,
            is_superuser=is_superuser,
            role_ids=resolved_role_ids,
            lang=lang,
        )

    metric_attribute = None
    metric_data_type: str | None = None
    if metric_functions:
        # The value is a UUID from the REST /objects/groups and GraphQL callers
        # and a raw attribute name from the AGGREGATE statement route; both
        # spellings resolve through the same service-level check.
        raw_metric_token = str(metric_attribute_id)
        metric_attribute, metric_data_type = await _resolve_metric_attribute(
            db,
            raw=raw_metric_token,
            object_type_id=object_type_id,
            object_type_ids=object_type_ids,
            schema_id=schema_id,
            candidate_object_type_ids=candidate_object_type_ids,
            user_id=user_id,
            is_superuser=is_superuser,
            role_ids=resolved_role_ids,
        )

    tz_name: str | None = None
    if key is not None and key.date_unit is not None:
        # Read once per request, before the cache key: the bucket keys depend
        # on it, so it is part of the identity of this answer (D-15).
        tz_name = await _default_timezone(db)

    filter_tree_json = json.dumps(filter_tree, sort_keys=True) if filter_tree else None
    pk_filter_hash = None
    if pk_filter is not None:
        pk_filter_hash = hashlib.md5(
            str(sorted([str(pid) for pid in pk_filter])).encode()
        ).hexdigest()
    object_type_ids_key = (
        ",".join(sorted(str(t) for t in object_type_ids)) if object_type_ids else None
    )
    cache_key = build_list_cache_key(
        "object_group",
        group_by=key.field if key is not None else None,
        date_unit=key.date_unit if key is not None else None,
        timezone=tz_name,
        metrics=",".join(metric_functions) if metric_functions else None,
        metric_attribute_id=(
            str(metric_attribute.id) if metric_attribute is not None else None
        ),
        bucket_cap=bucket_cap,
        object_type_id=object_type_id,
        object_type_ids=object_type_ids_key,
        schema_id=schema_id,
        q=q,
        attr_filters=(
            json.dumps(attr_filters, sort_keys=True)
            if attr_filters and not filter_tree
            else None
        ),
        filter_tree=filter_tree_json,
        pk_filter=pk_filter_hash,
        lang=lang,
        principal=(
            principal_signature(
                user_id, resolved_role_ids, is_superuser=is_superuser
            )
            if user_id is not None
            else None
        ),
    )
    cached = await get_cached(cache_key)
    if cached is not None and isinstance(cached, dict):
        return cached

    scope_clauses = await _build_object_scope_clauses(
        db,
        object_type_id=object_type_id,
        object_type_ids=object_type_ids,
        schema_id=schema_id,
        q=q,
        filter_tree=filter_tree,
        attr_filters=attr_filters,
        pk_filter=pk_filter,
        user_id=user_id,
        is_superuser=is_superuser,
        role_ids=resolved_role_ids,
    )

    count_statement = select(func.count()).select_from(Object)
    for clause in scope_clauses:
        count_statement = count_statement.where(clause)
    total = (await db.execute(count_statement)).scalar() or 0

    buckets: list[dict] = []
    bucket_count_total_value = 0
    total_metrics: list[dict] = []
    if key is not None:
        plan = await build_bucket_expressions(
            db,
            key,
            tz_name=tz_name,
            user_id=user_id,
            is_superuser=is_superuser,
            role_ids=resolved_role_ids,
        )
        option_labels = key.option_labels or {}
        if metric_functions and metric_attribute is not None:
            buckets, bucket_count_total_value = await _group_with_metrics(
                db,
                key,
                plan,
                scope_clauses,
                metric_attribute_id=metric_attribute.id,
                metric_data_type=metric_data_type,
                metric_functions=metric_functions,
                bucket_cap=bucket_cap,
            )
        else:
            bucket_value = plan.value.label("bucket_value")
            # A join-free bucket (a date histogram on ``created``/``updated``,
            # the ``name`` column) has exactly one row per Object, so counting
            # rows is counting Objects — and it keeps the planner on the type
            # index instead of sorting every scoped row for a DISTINCT (on the
            # 1 110 000-object load state: 611 ms with a 2 944 kB external
            # merge sort, 99 ms without). Every joined key — an attribute, a
            # metric's two-level statement, a translation — keeps the distinct
            # count: its join can put several rows of one Object into one
            # bucket, and the payload has always counted the Object once.
            if plan.joins:
                bucket_count = func.count(func.distinct(Object.id)).label(
                    "bucket_count"
                )
            else:
                bucket_count = func.count().label("bucket_count")
            bucket_count_total = func.count().over().label("bucket_count_total")

            bucket_statement = select(bucket_value, bucket_count, bucket_count_total)
            if plan.label is not None:
                bucket_statement = bucket_statement.add_columns(
                    plan.label.label("bucket_label")
                )
            bucket_statement = bucket_statement.select_from(Object)
            for target, onclause in plan.joins:
                bucket_statement = bucket_statement.outerjoin(target, onclause)
            for clause in scope_clauses:
                bucket_statement = bucket_statement.where(clause)
            # The very same expression object, never a rebuilt one: two separately
            # constructed expressions render two bind parameters and PostgreSQL
            # rejects the GROUP BY.
            bucket_statement = bucket_statement.group_by(bucket_value)
            if plan.label is not None and plan.label is not plan.value:
                bucket_statement = bucket_statement.group_by(plan.label)
            bucket_statement = bucket_statement.order_by(
                bucket_count.desc(),
                plan.label_order.asc().nulls_last(),
                plan.value.asc().nulls_last(),
            ).limit(bucket_cap)

            rows = (await db.execute(bucket_statement)).all()
            for row in rows:
                buckets.append(_bucket_row_payload(row, plan, option_labels))
                bucket_count_total_value = int(row.bucket_count_total)
    elif metric_functions and metric_attribute is not None and total:
        # D-17's total row: one aggregate row over the whole filtered scope.
        # An empty scope answers no metric row at all (total 0), never 0s.
        total_metrics = await _total_metric_row(
            db,
            scope_clauses,
            metric_attribute_id=metric_attribute.id,
            metric_data_type=metric_data_type,
            metric_functions=metric_functions,
        )

    payload = {
        "total": int(total),
        "group_by": key.field if key is not None else None,
        "date_unit": key.date_unit if key is not None else None,
        "buckets": buckets,
        "truncated": bucket_count_total_value > len(buckets),
        "bucket_count_total": int(bucket_count_total_value),
        "metrics": total_metrics,
    }
    await set_cached_with_tags(
        cache_key,
        payload,
        tags=[build_tag_key("object")],
        ttl=CACHE_TTL_LIST,
    )
    return payload


async def count_objects(db: AsyncSession, **kwargs: Any) -> int:
    """The total-only entry point — the same seam, one field (D-01)."""
    payload = await group_objects(db, group_by=None, **kwargs)
    return payload["total"]
