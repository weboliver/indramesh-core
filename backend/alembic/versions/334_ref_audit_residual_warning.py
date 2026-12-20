"""one-time residual warning for reference audit rows that stay hidden

D-09 / D-10 (phase 334, finding IN-05): after the fix in this release a
non-superuser sees the audit history of a nameless reference again — a
reference created without an ``from_attribute_name`` has no owning attribute
whose right would have to be proven. Three populations stay hidden on purpose,
because nobody can prove the caller may see their attribute: the reference row
is gone, its ``from_attribute_name`` no longer resolves to an attribute, or its
stored ``object_type_attribute_id`` names no live ``object_type_attributes``
row.

Operators learn about that residual once per database, on the upgrade that
introduces the behaviour. The 1.0.2 repair revision
``332_2_repair_object_ref_types`` already ran on those installations, so a
warning added there can never reach a 1.0.2 → 1.0.3 upgrade. A new revision is
the only seam that runs exactly once per database: Alembic's ``alembic_version``
row is the only state, so a second boot of the same database emits nothing and
a fresh install counts zero.

The revision is log-only (T-334-16): one ``SELECT count(*)`` and, when the count
is above zero, one WARNING. No DDL, no write statement, no marker table — the
version row alone is the state. ``downgrade()`` is a documented no-op.

The count mirrors the page query's outer join to ``object_type_attributes``
(``ota.id IS NULL``, the *resolved* side, so a stored id whose attribute row was
deleted is included) and removes only the nameless population the fix makes
visible again, through a correlated ``EXISTS`` over ``object_refs`` — never a
second join, exactly like the filter's correlated EXISTS.
"""

import logging
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "334_ref_audit_residual_warning"
down_revision: Union[str, None] = "332_2_repair_object_ref_types"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

logger = logging.getLogger("alembic.runtime.migration")

# The page query's resolved join (`ObjectTypeAttribute.id` is NULL when the
# stored id names no live row) plus the correlated EXISTS that removes only the
# nameless references. A stored id whose attribute row is gone is hidden by the
# API filter too, so it belongs in the residual count.
COUNT_RESIDUAL_HIDDEN_REF_AUDIT_SQL = """
SELECT count(*)
FROM audit_logs a
LEFT JOIN object_type_attributes ota ON ota.id = a.object_type_attribute_id
WHERE a.entity_type = 'object_refs'
  AND ota.id IS NULL
  AND NOT EXISTS (
      SELECT 1
      FROM object_refs r
      WHERE r.id = a.entity_id
        AND r.from_attribute_name IS NULL
  )
"""


def upgrade() -> None:
    bind = op.get_bind()
    residual = bind.execute(
        sa.text(COUNT_RESIDUAL_HIDDEN_REF_AUDIT_SQL)
    ).scalar_one()
    if residual:
        logger.warning(
            "334_ref_audit_residual_warning: %s reference audit row(s) stay "
            "hidden from non-superusers; the reference row is gone, or its "
            "attribute name or stored attribute id does not resolve",
            residual,
        )


def downgrade() -> None:
    """No-op: log-only revision, no schema state to revert."""
