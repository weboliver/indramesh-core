"""container delete task — the target columns and the one-active-delete index

331.2-13 (PERF-FIX-08). ``DELETE /object-types/{id}``, ``DELETE /schemas/{id}``
and ``DELETE /sources/{id}`` admit a worker task and answer ``202``; the delete
runs in the worker so no gateway timeout applies to the request.

The task records its target in three FK-free columns. It must not use
``tasks.source_id`` / ``schema_id`` / ``object_type_id``: all three carry
``ON DELETE CASCADE``, so the delete task would be removed by the very delete it
reports on. ``target_name`` keeps the display name readable afterwards.

``uq_tasks_active_container_delete`` is a partial unique index over
``(target_entity_type, target_entity_id)`` for rows that are a DELETE task in
``PENDING``/``RUNNING``. It is what makes a second ``DELETE`` idempotent under
two concurrent requests: the losing insert raises, re-reads and returns the
winner's task id. Once the task is terminal the index no longer covers the row,
so the container can be deleted again later.

Upgrade safety (1.0.0 / 1.0.1 → 1.0.2): all three columns are nullable and are
added without a default, so ``ALTER TABLE`` rewrites nothing. The index is
created in the migration's transaction on a table whose three new columns are
all NULL — no existing row can collide, and the build is a scan of ``tasks``,
which is small on every real install. ``CONCURRENTLY`` is deliberately not used:
it cannot run inside a transaction block, and the table does not warrant the
lock-avoidance trade. Downgrade drops the index and the columns.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "331_2_container_delete_task"
down_revision: Union[str, None] = "initial"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "tasks",
        sa.Column("target_entity_type", sa.String(length=50), nullable=True),
    )
    op.add_column(
        "tasks",
        sa.Column("target_entity_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "tasks",
        sa.Column("target_name", sa.String(length=255), nullable=True),
    )
    op.create_index(
        "uq_tasks_active_container_delete",
        "tasks",
        ["target_entity_type", "target_entity_id"],
        unique=True,
        postgresql_where=sa.text(
            "tasktype = 'DELETE' AND current_status IN ('PENDING', 'RUNNING')"
        ),
    )


def downgrade() -> None:
    op.drop_index("uq_tasks_active_container_delete", table_name="tasks")
    op.drop_column("tasks", "target_name")
    op.drop_column("tasks", "target_entity_id")
    op.drop_column("tasks", "target_entity_type")
