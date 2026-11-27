"""task heartbeat — the liveness proof of a running worker job

331.2-15 (PERF-FIX-09). Plan 13 moved the container delete into the worker, and
with it the question of what a worker stop or crash during the delete leaves
behind: ARQ re-queues a job whose worker died, but the delete job carries
``max_tries=1``, so nothing runs it again — and Plan 13's revision has no way to
tell a *dead* ``RUNNING`` delete task from a live one. ``recover_stuck_tasks``
guessed from the task's age (5 minutes), which misses a restart in the first
five minutes and, with more than one worker (TUNE-01), would fail a delete that
another worker is running.

``tasks.heartbeat_at`` is the missing fact: the job's own cancel monitor writes
it every 15 s from its own short session, so "this delete is alive" is something
the running job says, not something inferred from its age. A delete whose
heartbeat (or, when none was ever written, ``started_at``) is older than 120 s is
declared interrupted by ``container_delete_service.fail_stale_delete_tasks``.

Upgrade safety (1.0.0 / 1.0.1 → 1.0.2): the column is nullable and added without
a default, so ``ALTER TABLE`` rewrites nothing and every existing row reads
NULL. No index: the stale query looks at the handful of ``RUNNING`` delete tasks
at worker start and at a DELETE/admission, never on a hot path. Downgrade drops
the column.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "331_2_delete_task_heartbeat"
down_revision: Union[str, None] = "331_2_container_delete_task"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "tasks",
        sa.Column("heartbeat_at", sa.DateTime(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("tasks", "heartbeat_at")
