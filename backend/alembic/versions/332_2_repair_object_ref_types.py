"""object_refs type repair and reference audit attribute backfill

332.2-01, code-review findings 2 and 3 (D-06/D-07 of the phase). Two data-only
corrections, no DDL: the columns they write already exist in the baseline
(``object_refs.object_type_id``, ``audit_logs.object_type_attribute_id``).

**Finding 2 — one canonical representation.** ``object_refs.object_type_id``
must name the FROM object's type. ``create_object_ref`` has always written that
(EXT-09-D1/D-12), but the CSV block importer derived the row's type from the
*referenced* attribute's target type, so every imported reference carried the
wrong type. Three things break for such a row: an attribute rename or delete
skips it (the maintenance predicates filter on the from-type subtree), the
hidden/DENY read map keys it under the wrong root, and deleting the referenced
object type silently deletes the binding through
``object_refs.object_type_id``'s ``ON DELETE CASCADE``. The importer is fixed
in the same plan; this revision repairs the rows already written.

**Finding 3 — a resolvable audit attribute.** Reference audit rows carried no
``object_type_attribute_id``, so the audit page resolved their attribute from
the payload with a flat equality join that answers nothing for an inherited
attribute and for UPDATE diffs. The backfill fills the attribute row id the
reference belongs to, resolved over the from object's effective ancestor chain.

Upgrade safety (1.0.0 / 1.0.1 → 1.0.2): both statements are narrow by
construction. The repair rewrites a row only when its stored type disagrees with
its from object's type **and** its ``from_attribute_name`` resolves uniquely at
the nearest depth under that type (own type first, then inheriting ancestors,
gated by the joined parent's ``inherits_attributes``). A row whose name does not
resolve — a legitimately type-shifted row, or a nameless reference — is left
alone and counted. The backfill fills only rows that are still NULL, belong to
an ``object_refs`` entity, and whose reference row is already provably stored
under its from type; everything else stays NULL. Both statements are idempotent:
a repaired row no longer satisfies the inequality, and a filled row no longer
satisfies ``IS NULL``. No batch loop and no ``LIMIT``: a batched statement would
recompute the recursive map per batch, and an upgrade runs before the API
starts, so one pass holds the lock where nothing else is reading. The downgrade
is a documented no-op — the previous per-row type assignment is not
reconstructable, and leaving the repaired values is the honest direction.
"""

import logging
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "332_2_repair_object_ref_types"
down_revision: Union[str, None] = "331_2_delete_task_heartbeat"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

logger = logging.getLogger("alembic.runtime.migration")

# The one resolution map both writes share: for every object type that actually
# carries references, the (type id, attribute name) pairs whose nearest
# resolution is exactly one attribute row. `ref_types` is rooted on the **from
# objects'** types, deliberately not on the stored `object_refs.object_type_id`:
# on the read side that column already is the from type, but the rows this
# revision repairs still carry the referenced type, and keying the map on the
# stored column would resolve every name on the wrong chain and repair nothing.
#
# `ot_ancestors` walks the parent chain while the joined parent inherits
# attributes (the same parent-side gate as `_HIDDEN_REF_ATTRIBUTES_SQL`).
# `candidates` counts the same-named rows per depth so `unique_map` can fail
# closed: two same-named attributes on the single type at the winning depth are
# dropped rather than guessed between. The map carries the attribute row id at
# the declaring depth — the ancestor's row for an inherited name, which is what
# lets the backfill resolve an inherited attribute.
REFERENCE_TYPE_MAP_CTE = """WITH RECURSIVE ref_types AS (
        SELECT DISTINCT o.object_type_id
        FROM object_refs r
        INNER JOIN objects o ON o.id = r.from_object_id
    ),
    ot_ancestors AS (
        SELECT rt.object_type_id AS root_id, ot.id, ot.parent_id,
               ot.inherits_attributes, 0 AS depth
        FROM ref_types rt
        INNER JOIN object_types ot ON ot.id = rt.object_type_id

        UNION ALL

        SELECT a.root_id, ot.id, ot.parent_id, ot.inherits_attributes,
               a.depth + 1
        FROM ot_ancestors a
        INNER JOIN object_types ot ON ot.id = a.parent_id
        WHERE ot.inherits_attributes = true AND a.depth < 100
    ),
    candidates AS (
        SELECT a.root_id AS root_id,
               ota.name AS name,
               ota.id AS ota_id,
               a.depth AS depth,
               MIN(a.depth) OVER w AS min_depth,
               COUNT(*) OVER (
                   PARTITION BY a.root_id, ota.name, a.depth
               ) AS at_depth
        FROM ot_ancestors a
        INNER JOIN object_type_attributes ota ON ota.object_type_id = a.id
        WINDOW w AS (PARTITION BY a.root_id, ota.name)
    ),
    unique_map AS (
        SELECT root_id, name, ota_id
        FROM candidates
        WHERE depth = min_depth AND at_depth = 1
    )
"""

# PostgreSQL rejects a reference to the UPDATE target inside a FROM-clause join
# qualifier ("invalid reference to FROM-clause entry"), so `unique_map` is a
# FROM-list entry and every correlation to the target alias sits in `WHERE`.
REPAIR_OBJECT_REF_TYPES_SQL = (
    REFERENCE_TYPE_MAP_CTE
    + """
UPDATE object_refs r
SET object_type_id = o.object_type_id
FROM objects o, unique_map m
WHERE o.id = r.from_object_id
  AND m.root_id = o.object_type_id
  AND m.name = r.from_attribute_name
  AND r.object_type_id <> o.object_type_id
"""
)

# The three guards make the backfill provably resolvable: only object_refs audit
# rows, only still-NULL attribute ids, and only rows whose reference is already
# stored under its from type (`r.object_type_id = o.object_type_id`) — an
# unrepaired row must stay NULL instead of being resolved on a wrong chain. The
# map's `ota_id` is the declaring row, so an inherited name fills the ancestor's
# attribute. Never resolve from the audit payload's `object_type_id`: for a
# pre-repair row it names the target type.
BACKFILL_REF_AUDIT_ATTRIBUTE_SQL = (
    REFERENCE_TYPE_MAP_CTE
    + """
UPDATE audit_logs a
SET object_type_attribute_id = m.ota_id
FROM object_refs r, objects o, unique_map m
WHERE a.entity_type = 'object_refs'
  AND a.entity_id = r.id
  AND a.object_type_attribute_id IS NULL
  AND o.id = r.from_object_id
  AND r.object_type_id = o.object_type_id
  AND m.root_id = r.object_type_id
  AND m.name = r.from_attribute_name
"""
)

# The residual the repair could not resolve: still mismatched, and its name has
# no unique resolution under the from type.
COUNT_UNRESOLVED_OBJECT_REF_TYPES_SQL = (
    REFERENCE_TYPE_MAP_CTE
    + """
SELECT COUNT(*) AS unresolved
FROM object_refs r
INNER JOIN objects o ON o.id = r.from_object_id
WHERE r.object_type_id <> o.object_type_id
  AND NOT EXISTS (
      SELECT 1
      FROM unique_map m
      WHERE m.root_id = o.object_type_id
        AND m.name = r.from_attribute_name
  )
"""
)

# Every reference audit row that still has no attribute id after the backfill —
# the shape plan 332.2-02 turns into "hidden for non-superusers".
COUNT_UNBACKFILLED_REF_AUDIT_SQL = """
SELECT COUNT(*) AS unbackfilled
FROM audit_logs
WHERE entity_type = 'object_refs'
  AND object_type_attribute_id IS NULL
"""


def upgrade() -> None:
    bind = op.get_bind()
    repaired = bind.execute(sa.text(REPAIR_OBJECT_REF_TYPES_SQL)).rowcount
    backfilled = bind.execute(sa.text(BACKFILL_REF_AUDIT_ATTRIBUTE_SQL)).rowcount
    unresolved = bind.execute(
        sa.text(COUNT_UNRESOLVED_OBJECT_REF_TYPES_SQL)
    ).scalar_one()
    unbackfilled = bind.execute(
        sa.text(COUNT_UNBACKFILLED_REF_AUDIT_SQL)
    ).scalar_one()
    logger.info(
        "332_2_repair_object_ref_types: repaired %s object_refs rows and "
        "backfilled %s reference audit rows; residual unresolved object_refs: "
        "%s, unbackfilled reference audit rows: %s",
        repaired,
        backfilled,
        unresolved,
        unbackfilled,
    )


def downgrade() -> None:
    """No-op: the previous per-row type assignment is not reconstructable.

    The repair replaced a target-type value that was wrong for the canonical
    representation; the original value per row is not recorded anywhere, so
    restoring it would mean inventing one. Leaving the repaired values is the
    honest downgrade (332.2 D-06 rates reconstructing them as costly).
    """
