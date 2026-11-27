"""Root resolver functions for the GraphQL Query type.

Each resolver delegates to the existing REST service layer (list_*/get_*)
and maps ORM rows through the Plan 01 mappers.  List resolvers apply
pagination clamping (D-05: default 50, cap 1000) and wire user_id/is_superuser
for record-permission filtering (D-08).  The by-id resolvers and the nested
relationship fields in field_resolvers.py share app.graphql.record_visibility,
which is batched per request and uses the same semantics as the list filter,
including the ancestor chain (quick 261011-tgu/261011-tv1, closes T-182-04).

Per D-182-P-10, every resolver with defaulted params places `info:
strawberry.types.Info` as the FIRST parameter.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

import strawberry
from strawberry.scalars import JSON
from strawberry.types import Info

from app.api.pagination import MAX_LIMIT, OBJECTS_DEFAULT_LIMIT
from app.graphql.record_visibility import record_visible
from app.graphql.resolvers.mappers import (
    object_from_orm,
    object_type_from_orm,
    schema_from_orm,
    source_from_orm,
)
from app.graphql.types.enums import SortDirection
from app.graphql.types.object_group import (
    ObjectGroupBucket,
    ObjectGroupMetric,
    ObjectGroups,
)
from app.services.object_group_service import (
    MAX_BUCKET_CAP,
    count_objects,
    group_objects,
)
from app.services.object_service import get_object, list_objects
from app.services.object_type_service import get_object_type, list_object_types
from app.services.schema_service import get_schema, list_schemas
from app.services.sort_utils import resolve_sort
from app.services.source_service import get_source, list_sources


@strawberry.input
class SortInput:
    """One sort key of the internal GraphQL ``objects(sort: [...])`` list.

    ``field`` speaks the REST vocabulary verbatim: ``name`` / ``created`` /
    ``updated`` / ``attr:<uuid>`` / ``attr:<name>``. ``direction`` defaults to
    ASC and is lower-cased for the shared resolver, so a GraphQL key and a REST
    key reach ``resolve_sort`` as the same pair — one validator, one rejection
    text, one ordering.
    """

    field: str
    direction: SortDirection = SortDirection.ASC

if TYPE_CHECKING:
    from app.graphql.types.object import Object as GQLObject
    from app.graphql.types.object_type import ObjectType as GQLObjectType
    from app.graphql.types.schema import Schema as GQLSchema


async def resolve_object(info: Info, id: uuid.UUID) -> "GQLObject | None":
    """Resolve a single Object by UUID via the by-id DataLoader.

    Honours record-level read DENY, including a DENY on an ancestor, and
    returns null (invisible, mirrors the public REST 404).  A superuser
    bypasses the check.  Closes accepted risk T-182-04 (user decision
    2026-10-11, quick 261011-tgu).
    """
    orm = await info.context.loaders.objects.load(id)
    if orm is None or isinstance(orm, dict):
        return None
    if not await record_visible(info, "object", id):
        return None
    return object_from_orm(orm)


async def resolve_objects(
    info: Info,
    object_type_id: uuid.UUID | None = None,
    schema_id: uuid.UUID | None = None,
    limit: int = OBJECTS_DEFAULT_LIMIT,
    offset: int = 0,
    attribute_filters: JSON | None = strawberry.UNSET,
    sort: list[SortInput] | None = None,
) -> list["GQLObject"]:
    """Resolve a paginated list of Objects with attribute filtering and sorting.

    D-05: limit defaults to OBJECTS_DEFAULT_LIMIT (50) and is capped at
    MAX_LIMIT (1000).  D-06/D-07/D-182-P-09: attribute_filters is a JSON
    scalar that delegates straight to attr_filters (no json.loads).
    D-08: user_id/is_superuser wired for record-permission filtering.

    QRY-02: ``sort`` is the internal-GraphQL face of the same sort seam REST and
    AQL use — ``resolve_sort`` answers the typed key list and ``list_objects``
    consumes it.  ``schema_id`` is forwarded into the resolution so an
    ``attr:<name>`` from a foreign schema is rejected exactly like an unknown
    name instead of silently sorting by all-empty values (D-09).  A
    ``SortValidationError`` is deliberately not caught: it travels with the same
    text REST puts in ``detail`` and surfaces as an ordinary GraphQL error.

    Bypasses the DataLoader batching layer and calls the shared per-request
    session directly, so it acquires info.context.lock: graphql-core
    resolves sibling Query fields concurrently via asyncio.gather, and an
    AsyncSession rejects overlapping operations from concurrent coroutines.
    The lock therefore wraps the sort resolution *and* the list call.
    """
    effective_limit = min(limit, MAX_LIMIT)
    filters = attribute_filters if attribute_filters is not strawberry.UNSET else None
    async with info.context.lock:
        resolved_sort = await resolve_sort(
            info.context.session,
            user_id=info.context.user.id,
            is_superuser=info.context.user.is_superuser,
            raw=[
                (item.field, item.direction.value.lower())
                for item in (sort or [])
            ],
            object_type_id=object_type_id,
            object_type_ids=None,
            schema_id=schema_id,
        )
        items, _ = await list_objects(
            info.context.session,
            skip=offset,
            limit=effective_limit,
            object_type_id=object_type_id,
            schema_id=schema_id,
            attr_filters=filters,
            user_id=info.context.user.id,
            is_superuser=info.context.user.is_superuser,
            sort=resolved_sort,
        )
    return [object_from_orm(o) for o in items]


def _object_group_metrics_from_payload(
    payload: list[dict] | None,
) -> list[ObjectGroupMetric]:
    """Map the service's metric dicts onto the GraphQL metric type.

    The payload is already JSON-ready (it was serialized into the cache with
    native numbers coerced before storing, D-19), so this is a copy: the JSON
    scalar keeps an INTEGER ``sum`` an int and an ``avg`` a float.
    """
    return [
        ObjectGroupMetric(
            name=metric.get("name"),
            value=metric.get("value"),
            value_count=int(metric.get("value_count") or 0),
        )
        for metric in payload or []
    ]


def object_group_buckets_from_payload(
    buckets: list[dict] | None,
) -> list[ObjectGroupBucket]:
    """Map the service's bucket dicts onto the GraphQL bucket type."""
    return [
        ObjectGroupBucket(
            value=bucket.get("value"),
            label=bucket.get("label"),
            count=int(bucket.get("count") or 0),
            metrics=_object_group_metrics_from_payload(bucket.get("metrics")),
        )
        for bucket in buckets or []
    ]


def object_groups_from_payload(payload: dict) -> ObjectGroups:
    """Map one ``group_objects`` payload onto the GraphQL wrapper (D-02).

    A copy, never a re-computation: the REST route, AQL and this field answer
    the same numbers because they all consume the same service payload.
    """
    return ObjectGroups(
        _buckets=object_group_buckets_from_payload(payload.get("buckets")),
        total=int(payload.get("total") or 0),
        truncated=bool(payload.get("truncated")),
        bucket_count_total=int(payload.get("bucket_count_total") or 0),
        group_by=payload.get("group_by"),
        date_unit=payload.get("date_unit"),
        metrics=_object_group_metrics_from_payload(payload.get("metrics")),
    )


async def resolve_object_count(
    info: Info,
    object_type_id: uuid.UUID | None = None,
    schema_id: uuid.UUID | None = None,
    q: str | None = None,
    attribute_filters: JSON | None = strawberry.UNSET,
) -> int:
    """Resolve the filtered object set's total (QRY-04, D-01/D-02).

    ``count_objects`` is ``group_objects(group_by=None)`` — the same seam and
    the same cache entry — so this integer equals the list's ``X-Total-Count``
    and the REST group route's ``total`` for the same filters by construction.
    It takes no ``group_by``/``date_unit``/``metrics`` arguments: a count has
    no bucket shape to choose.

    Acquires ``info.context.lock`` — see ``resolve_objects`` for why: sibling
    Query fields resolve concurrently on one AsyncSession, and this resolver
    issues statements on that session.
    """
    filters = attribute_filters if attribute_filters is not strawberry.UNSET else None
    async with info.context.lock:
        return await count_objects(
            info.context.session,
            object_type_id=object_type_id,
            schema_id=schema_id,
            q=q,
            attr_filters=filters,
            user_id=info.context.user.id,
            is_superuser=info.context.user.is_superuser,
        )


async def resolve_object_groups(
    info: Info,
    group_by: str | None = None,
    date_unit: str | None = None,
    metrics: list[str] | None = None,
    metric_attribute_id: uuid.UUID | None = None,
    object_type_id: uuid.UUID | None = None,
    schema_id: uuid.UUID | None = None,
    q: str | None = None,
    attribute_filters: JSON | None = strawberry.UNSET,
    limit: int = MAX_BUCKET_CAP,
) -> ObjectGroups:
    """Resolve totals, value buckets and metrics for a filtered object set.

    ``limit`` is the server-side bucket cap (D-05) and reaches the service as
    ``bucket_cap`` unchanged: the service's own ``1..MAX_BUCKET_CAP`` check
    answers, so REST, AQL and GraphQL share one rejection text instead of the
    resolver keeping a second range message. ``buckets(limit:)`` on the type
    is a separate, purely presentational slice (D-06).

    ``GroupValidationError`` / ``SortValidationError`` are deliberately not
    caught: a rejected group or metric token travels with the same text REST
    puts in ``detail`` and surfaces as an ordinary GraphQL error — the same
    policy the ``sort`` argument follows (D-13).

    Acquires ``info.context.lock`` — see ``resolve_objects`` for why.
    """
    filters = attribute_filters if attribute_filters is not strawberry.UNSET else None
    async with info.context.lock:
        payload = await group_objects(
            info.context.session,
            group_by=group_by,
            date_unit=date_unit,
            metrics=metrics,
            metric_attribute_id=metric_attribute_id,
            bucket_cap=limit,
            object_type_id=object_type_id,
            schema_id=schema_id,
            q=q,
            attr_filters=filters,
            user_id=info.context.user.id,
            is_superuser=info.context.user.is_superuser,
        )
    return object_groups_from_payload(payload)


async def resolve_object_type(
    info: Info, id: uuid.UUID
) -> "GQLObjectType | None":
    """Resolve a single ObjectType by UUID via the by-id DataLoader.

    Honours record-level read DENY, including a DENY on an ancestor, and
    returns null (invisible, mirrors the public REST 404).  A superuser
    bypasses the check.  Closes accepted risk T-182-04 (user decision
    2026-10-11, quick 261011-tgu).
    """
    orm = await info.context.loaders.object_types.load(id)
    if orm is None or isinstance(orm, dict):
        return None
    if not await record_visible(info, "object_type", id):
        return None
    return object_type_from_orm(orm)


async def resolve_object_types(
    info: Info,
    schema_id: uuid.UUID | None = None,
    limit: int = OBJECTS_DEFAULT_LIMIT,
    offset: int = 0,
) -> list["GQLObjectType"]:
    """Resolve a paginated list of ObjectTypes, optionally scoped to a Schema.

    D-05: limit capped at MAX_LIMIT. D-08: permission filter wired.

    Acquires info.context.lock — see resolve_objects docstring for why.
    """
    effective_limit = min(limit, MAX_LIMIT)
    async with info.context.lock:
        items, _ = await list_object_types(
            info.context.session,
            skip=offset,
            limit=effective_limit,
            schema_id=schema_id,
            user_id=info.context.user.id,
            is_superuser=info.context.user.is_superuser,
        )
    return [object_type_from_orm(ot) for ot in items]


async def resolve_schema(
    info: Info, id: uuid.UUID
) -> "GQLSchema | None":
    """Resolve a single Schema by UUID via the by-id DataLoader.

    Honours record-level read DENY, including a DENY on an ancestor, and
    returns null (invisible, mirrors the public REST 404).  A superuser
    bypasses the check.  Closes accepted risk T-182-04 (user decision
    2026-10-11, quick 261011-tgu).
    """
    orm = await info.context.loaders.schemas.load(id)
    if orm is None or isinstance(orm, dict):
        return None
    if not await record_visible(info, "schema", id):
        return None
    return schema_from_orm(orm)


async def resolve_schemas(
    info: Info,
    source_id: uuid.UUID | None = None,
    limit: int = OBJECTS_DEFAULT_LIMIT,
    offset: int = 0,
) -> list["GQLSchema"]:
    """Resolve a paginated list of Schemas, optionally scoped to a Source.

    D-05: limit capped at MAX_LIMIT. D-08: permission filter wired.

    Acquires info.context.lock — see resolve_objects docstring for why.
    """
    effective_limit = min(limit, MAX_LIMIT)
    async with info.context.lock:
        items, _ = await list_schemas(
            info.context.session,
            source_id=source_id,
            skip=offset,
            limit=effective_limit,
            user_id=info.context.user.id,
            is_superuser=info.context.user.is_superuser,
        )
    return [schema_from_orm(s) for s in items]


async def resolve_source(
    info: Info, id: uuid.UUID
) -> "GQLSource | None":
    """Resolve a single Source by UUID via the by-id DataLoader.

    Honours record-level read DENY, including a DENY on an ancestor, and
    returns null (invisible, mirrors the public REST 404).  A superuser
    bypasses the check.  Closes accepted risk T-182-04 (user decision
    2026-10-11, quick 261011-tgu).
    """
    orm = await info.context.loaders.sources.load(id)
    if orm is None or isinstance(orm, dict):
        return None
    if not await record_visible(info, "source", id):
        return None
    return source_from_orm(orm)


async def resolve_sources(
    info: Info,
    limit: int = OBJECTS_DEFAULT_LIMIT,
    offset: int = 0,
) -> list["GQLSource"]:
    """Resolve a paginated list of all Sources.

    D-05: limit capped at MAX_LIMIT. D-08: permission filter wired.

    Acquires info.context.lock — see resolve_objects docstring for why.
    """
    effective_limit = min(limit, MAX_LIMIT)
    async with info.context.lock:
        items, _ = await list_sources(
            info.context.session,
            skip=offset,
            limit=effective_limit,
            user_id=info.context.user.id,
            is_superuser=info.context.user.is_superuser,
        )
    return [source_from_orm(s) for s in items]
