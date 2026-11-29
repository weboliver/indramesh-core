"""Strawberry types for the internal GraphQL aggregation surface.

D-02 makes the two root fields additive: ``objectCount`` answers one integer and
``objectGroups`` a wrapper carrying the REST payload's totals, buckets and
metrics, while the existing ``objects`` field keeps its return type. The wrapper
is a plain object rather than a connection because the answer is four numbers
plus a capped list — not a paginated edge set.

D-06's cost entry is a pure consequence of the existing type-derived estimator,
which reads ``limit`` off a **list** field (``limits.CostAccumulator.
_field_multiplier``). A wrapper-typed field's own ``limit`` prices nothing, so
the bucket list carries its own ``limit`` argument: ``ObjectGroups.buckets``
slices the already-capped buckets (the server-side cap is
``objectGroups(limit:)``, D-05) and is priced at ``limit × (1 + children)``.
Without that argument a 100-bucket metrics selection would cost
``NESTED_LIST_WEIGHT`` (5) instead of hundreds of units — a cost-model bypass.

``buckets(limit:)`` rejects a value outside ``1..MAX_BUCKET_CAP`` instead of
slicing: a negative value would slice from the end (``self._buckets[:-1]``
silently drops the last bucket) and ``0`` would answer an empty list the cost
model still charges for. The message names the argument that carried the value,
the same prefix convention the group/metric token rejections use.
"""

from __future__ import annotations

import strawberry
from strawberry.scalars import JSON

from app.services.object_group_service import MAX_BUCKET_CAP, GroupValidationError


@strawberry.type
class ObjectGroupMetric:
    """One aggregate of a bucket or of the total row.

    ``value`` is the JSON scalar on purpose: an INTEGER ``sum`` stays a JSON
    integer and a DOUBLE ``sum``/``avg`` stays a float, exactly as the cached
    service payload carries them (D-19).
    """

    name: str
    value: JSON | None
    value_count: int


@strawberry.type
class ObjectGroupBucket:
    """One value bucket: the stable identity, the resolved label and its count.

    Multi-value attributes count an Object in each of its buckets, so the
    bucket counts may sum to more than ``ObjectGroups.total`` (D-11); an Object
    without a value lands in the ``value: null`` bucket (D-10).
    """

    value: JSON | None
    label: str | None
    count: int
    metrics: list[ObjectGroupMetric]


@strawberry.type
class ObjectGroups:
    """The aggregation wrapper: totals, truncation and the capped buckets."""

    # Private storage for the service's bucket list — never exposed; the
    # ``buckets`` field resolver below is the schema-visible list and the one
    # the cost algorithm prices (D-06).
    _buckets: strawberry.Private[list[ObjectGroupBucket]]

    total: int
    # True exactly when the bucket cap cut groups away — never
    # ``len(buckets) < cap`` (D-05).
    truncated: bool
    # Distinct groups before the cut, so a client can render "100 of 341".
    bucket_count_total: int
    group_by: str | None
    date_unit: str | None
    # The total row's metrics (requested without ``group_by``); empty when the
    # caller asked for buckets.
    metrics: list[ObjectGroupMetric]

    @strawberry.field
    def buckets(self, limit: int = MAX_BUCKET_CAP) -> list[ObjectGroupBucket]:
        """The capped buckets, sliced to ``limit`` (default and maximum 100).

        ``limit`` exists so this list is priced by its own size instead of the
        flat ``NESTED_LIST_WEIGHT``; it can only narrow an answer the service
        already capped at ``objectGroups(limit:)`` (D-06).
        """
        if limit < 1 or limit > MAX_BUCKET_CAP:
            raise GroupValidationError(
                f"limit: must be between 1 and {MAX_BUCKET_CAP} (got {limit!r})"
            )
        return self._buckets[:limit]
