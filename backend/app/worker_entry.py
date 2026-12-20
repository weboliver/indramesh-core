import os

from app.env_reader import read_positive_int_env

# 331.4 (PERF-POOL-01, D-01) / 335 (D-08/D-09): app.db builds the one engine of
# every process that imports it, this worker included. The backend's request-side
# pool wait (DB_POOL_TIMEOUT, default 5 s) must not reach the worker: a job that
# waits for a connection during an import burst keeps waiting instead of failing
# (see get_pool_timeout's docstring). The worker parses its OWN variable with the
# shared reader, so an invalid WORKER_DB_POOL_TIMEOUT keeps the 30 s and warns
# under the worker's own name instead of failing through a foreign one. Both the
# Compose entrypoint and the Helm command start this module, so this one statement
# covers every deployment form.
os.environ["DB_POOL_TIMEOUT"] = str(read_positive_int_env("WORKER_DB_POOL_TIMEOUT", 30))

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
