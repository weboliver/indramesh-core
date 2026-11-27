"""Single-scheduler leader election across N worker processes (TUNE-01, D-01/D-02).

APScheduler must run in exactly one worker process however many a deployment
starts: every process that builds its own ``AsyncIOScheduler`` on the shared
``apscheduler_jobs`` table fires every job N times. Leadership is therefore a
PostgreSQL **session** advisory lock, taken with ``pg_try_advisory_lock`` — never
the blocking variant, which would hang a worker start — and held on a
**dedicated** connection.

Why a dedicated connection: a session-level advisory lock belongs to the
connection that took it. A connection from the request pool would be handed back
between statements, and the next checkout/rollback would release or inherit the
lock. This module therefore builds its own engine with ``poolclass=NullPool``,
so no request and no job can ever re-check-out the lock connection. The lock
connection dies with the process, which is the whole point: a killed leader
leaves no stale lock behind (D-01).

The connection runs in ``AUTOCOMMIT``. SQLAlchemy autobegins a transaction on
the first ``execute``; without AUTOCOMMIT the permanent connection would sit
``idle in transaction`` forever, and an operator who sets
``idle_in_transaction_session_timeout`` would kill the leader every N seconds
and make leadership flap. Per-session TCP keepalives shorten the server's
reaping of a leader whose host vanished without a FIN: without them the kernel
default keeps the dead session — and the lock — for about two hours, so no
takeover would happen.

A non-holder retries on a fixed interval (``LEADER_RETRY_SECONDS``) and starts
APScheduler the moment it acquires the lock: no worker restart is needed to
revive the scheduler after a Postgres restart (D-02). While a worker holds the
lock it proves liveness with a bounded ``SELECT 1`` on the same connection; any
failure shuts the scheduler down **before** the retry, so no process ever runs
APScheduler without holding the lock.
"""

import asyncio
import logging
from typing import Awaitable, Callable

from sqlalchemy import text

logger = logging.getLogger(__name__)
# Scheduler lifecycle lines are category "task" (D-16); the text of the two
# acquisition lines is a contract — the takeover proof greps for it in the
# worker container's log.
task_logger = logging.getLogger("task.scheduler")

#: Fixed bigint key of the single-scheduler lock. Distinct from
#: ``PLUGIN_MIGRATION_LOCK_KEY`` (0x494E445241504C47, "INDRAPLG") and from the
#: ``hashtext`` families the Jira plugin uses for per-Source locks: the two
#: bigint/int key spaces of ``pg_advisory_lock`` do not overlap, and no
#: ``hashtext`` value can collide with this constant.
SCHEDULER_LEADER_LOCK_KEY = 0x494E44525343484C

#: How long a non-holder waits between acquisition attempts, and the bound of
#: one liveness query on the held connection. A magnitude, not a promise: the
#: takeover proof allows a whole minute for the hand-over (D-02).
LEADER_RETRY_SECONDS = 10

LOCK_ACQUIRED_MESSAGE = "scheduler leader: lock acquired"
LOCK_LOST_MESSAGE = "scheduler leader: lock lost"

_LOCK_SQL = text("SELECT pg_try_advisory_lock(:key)")
_LIVENESS_SQL = text("SELECT 1")

#: Server-side keepalive settings of the dedicated connection. An idle session
#: whose peer vanished without a FIN is dropped by the server within roughly
#: 30 + 3 * 10 seconds, releasing the lock instead of holding it for the kernel
#: default of about two hours.
_KEEPALIVE_SERVER_SETTINGS = {
    "tcp_keepalives_idle": "30",
    "tcp_keepalives_interval": "10",
    "tcp_keepalives_count": "3",
}


def _default_engine_factory():
    """Build the dedicated ``NullPool`` engine for the lock connection.

    Deliberately a fresh engine from the shared engine's URL rather than the
    shared engine itself: the lock must never be reachable from a request or
    job connection checkout (T-331.3-01).
    """
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    from app.db import engine as shared_engine

    return create_async_engine(
        shared_engine.url.render_as_string(hide_password=False),
        poolclass=NullPool,
        # D-19: bound parameters must never appear in StatementError text.
        hide_parameters=True,
        # Keep the permanent connection out of `idle in transaction`.
        isolation_level="AUTOCOMMIT",
        connect_args={"server_settings": dict(_KEEPALIVE_SERVER_SETTINGS)},
    )


class SchedulerLeader:
    """Run the scheduler only while this process holds the advisory lock.

    Injectable seams (``engine_factory``, ``scheduler``, ``sleep``,
    ``retry_seconds``, ``lock_key``) exist for tests: a test never waits ten
    seconds, never touches the real scheduler, and never competes with a running
    worker for the production key.
    """

    def __init__(
        self,
        *,
        engine_factory: Callable[[], object] | None = None,
        scheduler=None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        retry_seconds: float = LEADER_RETRY_SECONDS,
        lock_key: int = SCHEDULER_LEADER_LOCK_KEY,
    ) -> None:
        self._engine_factory = engine_factory or _default_engine_factory
        # Lazy default: the singleton is imported on first use so this module
        # stays free of the worker import cycle.
        self._scheduler = scheduler
        self._sleep = sleep or asyncio.sleep
        self._retry_seconds = retry_seconds
        self._lock_key = lock_key
        self._engine = None
        self._connection = None
        self._holds_leadership = False
        self._stopped = False

    @property
    def scheduler(self):
        if self._scheduler is None:
            from app.services.scheduler_manager import scheduler_manager

            self._scheduler = scheduler_manager
        return self._scheduler

    @property
    def holds_leadership(self) -> bool:
        """True while this process holds the lock and runs the scheduler."""
        return self._holds_leadership

    async def run(self) -> None:
        """Acquire, hold, and re-acquire the leadership lock forever.

        Runs for the process lifetime as ``ctx["scheduler_leader_task"]``; the
        worker's shutdown cancels it. ``ModuleNotFoundError`` (an installation
        without APScheduler) ends the loop with one warning instead of spinning.
        """
        while not self._stopped:
            try:
                if await self._try_acquire():
                    await self._hold_lock()
                    # _hold_lock only returns by raising; reaching this line
                    # means the lock went away, so leadership ends here.
                    await self._lose_leadership()
            except asyncio.CancelledError:
                await self._lose_leadership()
                raise
            except ModuleNotFoundError:
                task_logger.warning(
                    "worker: APScheduler not available — scheduler leader loop ends"
                )
                self._stopped = True
                await self._lose_leadership()
            except Exception:
                was_leader = self._holds_leadership
                await self._lose_leadership()
                if not was_leader and not self._stopped:
                    task_logger.warning(
                        "scheduler leader: lock attempt failed; retrying in %s s",
                        self._retry_seconds,
                    )
            if self._stopped:
                return
            await self._sleep(self._retry_seconds)

    async def stop(self) -> None:
        """Cancel-safe shutdown; idempotent and safe when the lock was never held."""
        self._stopped = True
        await self._lose_leadership()
        engine, self._engine = self._engine, None
        if engine is not None:
            dispose = getattr(engine, "dispose", None)
            if dispose is not None:
                await dispose()

    async def _try_acquire(self) -> bool:
        """One ``pg_try_advisory_lock`` attempt on the dedicated connection."""
        if self._engine is None:
            self._engine = self._engine_factory()
        connection = await self._engine.connect()
        self._connection = connection
        acquired = bool(
            (await connection.execute(_LOCK_SQL, {"key": self._lock_key})).scalar()
        )
        if not acquired:
            await self._close_connection()
            return False
        self._holds_leadership = True
        task_logger.info(LOCK_ACQUIRED_MESSAGE)
        if not self.scheduler.started:
            await self.scheduler.start()
        return True

    async def _hold_lock(self) -> None:
        """Prove liveness on the held connection until it breaks.

        ``asyncio.wait_for`` bounds one query: a hung socket counts as a broken
        connection instead of blocking the loop while the scheduler keeps
        running.
        """
        while True:
            await self._sleep(self._retry_seconds)
            await asyncio.wait_for(
                self._connection.execute(_LIVENESS_SQL),
                timeout=self._retry_seconds,
            )

    async def _lose_leadership(self) -> None:
        """End leadership: scheduler first, then the lock connection, then the line."""
        was_leader = self._holds_leadership
        self._holds_leadership = False
        if was_leader:
            try:
                await self.scheduler.shutdown()
            except Exception:
                logger.exception("scheduler leader: scheduler shutdown failed")
        await self._close_connection()
        if was_leader:
            task_logger.warning(LOCK_LOST_MESSAGE)

    async def _close_connection(self) -> None:
        connection, self._connection = self._connection, None
        if connection is None:
            return
        try:
            await connection.close()
        except Exception:
            logger.debug(
                "scheduler leader: closing the lock connection failed",
                exc_info=True,
            )
