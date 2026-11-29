import os

# 331.4 (PERF-POOL-01, D-01): app.db builds the one engine of every process that
# imports it, this worker included. The backend's request-side pool wait
# (DB_POOL_TIMEOUT, default 5 s) must not reach the worker: a job that waits for
# a connection during an import burst keeps waiting instead of failing (see
# get_db's docstring). Both the Compose entrypoint and the Helm command start
# this module, so this one statement covers every deployment form.
os.environ["DB_POOL_TIMEOUT"] = os.environ.get("WORKER_DB_POOL_TIMEOUT", "30")

from app.logging import configure_logging

# arq's CLI imports this settings module before it applies its own
# --custom-log-dict, so configuring here is the earliest hook for the worker
# process (research section 1). startup_recovery re-applies it idempotently.
configure_logging("worker")

from app.worker import WorkerSettings

__all__ = ["WorkerSettings"]

if __name__ == "__main__":
    import asyncio
    from arq.worker import Worker
    worker = Worker(settings=WorkerSettings())
    asyncio.run(worker.async_run())
