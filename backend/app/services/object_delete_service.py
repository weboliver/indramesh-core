"""Set-based Object removal for the container deletes (NEW-A, 331.2-11).

Deleting an ObjectType, a Schema or a Source removes every Object it contains as
one synchronous request. Without this module that went through the ORM
relationship cascade: SQLAlchemy loaded each Object, each of its values and each
of its references into the request process, then emitted one ``DELETE`` per row
(100 000 objects: 1 400 000 ``DELETE FROM object_values`` statements and a
5.8 GB peak at 100k; the 1M delete died at the 10 GiB watchdog).

Every FK into ``objects.id`` already carries ``ON DELETE CASCADE`` —
``object_values``, ``object_refs`` (both directions), ``object_files``,
``object_comments``, ``object_classification_labels``,
``object_write_protection_releases`` and the plugin links — so one set-based
``DELETE FROM objects`` removes the whole dependent family inside Postgres. The
callers keep their own side effects (lock check, blob capture, translation and
record-permission purge, audit row, caches, search-index removal); only the row
removal moves here.

The delete stays inside the caller's transaction: no commit, no flush of its
own. It is deliberately **not** an ORM-mapped cascade, so it also does not load
the Objects it removes — that is the point.
"""

import logging

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Object

logger = logging.getLogger(__name__)

#: Rows per ``DELETE`` statement. A batch keeps one statement's row set small
#: enough that the per-row cascade and index maintenance stay bounded, while the
#: statement count for a 1M container stays in the hundreds.
OBJECT_DELETE_BATCH_SIZE = 5_000


async def delete_objects_where(
    db: AsyncSession,
    *conditions,
    batch_size: int = OBJECT_DELETE_BATCH_SIZE,
) -> int:
    """Delete every Object matching ``conditions`` in bounded batches.

    Returns the number of removed Objects. Runs inside the caller's transaction
    (no commit). ``synchronize_session=False``: the callers delete containers
    whose Objects were never loaded into the session, and re-synchronising a
    session that does hold them is not a contract this helper offers.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")

    removed = 0
    while True:
        ids = select(Object.id).where(*conditions).limit(batch_size)
        result = await db.execute(
            delete(Object)
            .where(Object.id.in_(ids))
            .execution_options(synchronize_session=False)
        )
        deleted = result.rowcount or 0
        removed += deleted
        if deleted < batch_size:
            return removed
