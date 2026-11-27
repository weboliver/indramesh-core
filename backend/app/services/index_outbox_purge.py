"""Outbox retention: delete finished ``index_outbox`` rows in bounded batches.

A ``DONE`` row is pure history once its index write happened: the dead-letter
view (``GET /search/outbox/failed``) and the index-lag harness read ``FAILED``
rows, never ``DONE`` ones, so keeping them only grows the table that every
Object mutation writes to.

This module owns the one set that may be deleted, the batched loop that keeps a
single run from holding one table-wide transaction, and the report both the
scheduled job and the operator verb render:

* ``FAILED`` is deliberately outside the predicate — a failure is evidence a
  human must see, and the dead-letter view plus the ``outbox_failed`` gate of
  the index-lag harness read it — and so are ``PENDING``/``ENQUEUED``, whose
  rows are still owed an index write.
* A ``DONE`` row whose ``processed_at`` is ``NULL`` is not deletable either: a
  NULL is not older than the cutoff. ``oldest_remaining`` names the oldest
  ``processed_at`` still in the table, so an operator looking at a purge that
  deletes nothing can see which row holds the table's oldest timestamp.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.index_outbox import IndexOutbox, IndexOutboxStatus
from app.services.index_outbox_settings import PURGE_BATCH_SIZE


@dataclass
class PurgeReport:
    """What one purge run found and did.

    ``candidates`` is the eligible row count measured before any deletion (so a
    dry run and the following ``--apply`` run report the same starting point),
    ``deleted`` is what the run actually removed, ``oldest_remaining`` is the
    oldest ``processed_at`` still in the table as an ISO string (``None`` when
    no row carries one), and ``applied`` distinguishes a dry run from a write.
    """

    candidates: int
    deleted: int
    oldest_remaining: str | None
    retention_days: int
    applied: bool

    def as_dict(self) -> dict:
        """The report as the plain mapping the job result and ``--json`` carry."""
        return {
            "candidates": self.candidates,
            "deleted": self.deleted,
            "oldest_remaining": self.oldest_remaining,
            "retention_days": self.retention_days,
            "applied": self.applied,
        }


def _cutoff(retention_days: int, now: datetime | None = None) -> datetime:
    """The naive-UTC boundary older ``processed_at`` values fall below.

    ``processed_at`` is a naive ``DateTime`` column holding UTC, exactly like
    ``created_at``, so the cutoff is built the same way: an aware datetime
    fails the comparison under asyncpg.
    """
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is not None:
        current = current.astimezone(timezone.utc).replace(tzinfo=None)
    return current - timedelta(days=retention_days)


def _deletable(cutoff: datetime):
    """The complete deletable set: finished rows that carry their process time.

    ``status == DONE`` is stated positively and never as ``!= FAILED``: rows of
    the other three states stay in the table whatever their age, and a status
    added later is therefore never deletable by default.
    """
    return and_(
        IndexOutbox.status == IndexOutboxStatus.DONE.value,
        IndexOutbox.processed_at.is_not(None),
        IndexOutbox.processed_at < cutoff,
    )


async def purge_done_entries(
    db: AsyncSession,
    *,
    retention_days: int,
    apply: bool,
    batch_size: int = PURGE_BATCH_SIZE,
    now: datetime | None = None,
) -> PurgeReport:
    """Delete ``DONE`` outbox rows older than ``retention_days``.

    ``apply=False`` only counts. ``apply=True`` deletes in batches of at most
    ``batch_size`` rows, committing after each batch, and stops when a batch
    deletes fewer rows than the batch size — so one run never holds a
    table-wide lock or one giant transaction, and a run interrupted mid-way
    leaves every committed batch deleted with the rest still eligible (the
    correct resumable state).

    The ``DELETE`` takes its ids from a subquery with no ``ORDER BY``:
    ``processed_at`` has no index (only ``ix_index_outbox_status`` exists), so
    an ordered subquery would sort every ``DONE`` row again for every batch and
    turn the first purge after an upgrade into a quadratic scan. The deletion
    order is irrelevant to the predicate.

    Never raises on an empty table: an empty or all-``NULL``
    ``processed_at`` population reports ``oldest_remaining=None``.
    """
    cutoff = _cutoff(retention_days, now)
    deletable = _deletable(cutoff)

    candidates = int(
        (
            await db.execute(
                select(func.count()).select_from(IndexOutbox).where(deletable)
            )
        ).scalar_one()
    )

    deleted = 0
    if apply and candidates:
        while True:
            batch_ids = select(IndexOutbox.id).where(deletable).limit(batch_size)
            # synchronize_session=False: a bulk delete of rows no caller of this
            # function mutates. 'auto' would otherwise fetch the ids back just
            # to expire objects that do not exist in this session.
            result = await db.execute(
                delete(IndexOutbox)
                .where(IndexOutbox.id.in_(batch_ids))
                .execution_options(synchronize_session=False)
            )
            deleted_in_batch = int(result.rowcount or 0)
            await db.commit()
            deleted += deleted_in_batch
            if deleted_in_batch < batch_size:
                break

    oldest_remaining = (
        await db.execute(
            select(func.min(IndexOutbox.processed_at)).where(
                IndexOutbox.processed_at.is_not(None)
            )
        )
    ).scalar_one_or_none()

    return PurgeReport(
        candidates=candidates,
        deleted=deleted,
        oldest_remaining=(
            oldest_remaining.isoformat() if oldest_remaining is not None else None
        ),
        retention_days=retention_days,
        applied=apply,
    )
