#!/bin/bash
set -e

echo "Running database migrations..."
alembic upgrade head

echo "Bootstrapping plugin database role..."
# Phase 287.1 (PLUGDB-07, D-03/D-04): the PostgreSQL-enforced plugin/core
# boundary. Runs after the core migration — so a fresh core revision's tables
# are covered by the per-table grants — and before the plugin runner. With the
# role credentials configured a failure here is fatal under `set -e` and stops
# the script before the runner; with no credentials it logs and exits 0 (the
# documented weakened fallback, D-09/D-10).
python -m app.plugin_system.bootstrap_role

echo "Reconciling application database role..."
# Phase 322 (DEPL-02, D-09): the DML-only runtime role, the keygen definer
# functions and apscheduler_jobs, all idempotent and fail-closed. Runs after
# bootstrap_role and before the plugin runner: the plugin child's owner-issued
# runtime grant needs the application role to exist (a fresh install otherwise
# fails with "role does not exist"). With DB_APP_USER empty it logs the
# documented fallback and still installs the functions and the scheduler table.
python -m app.db.roles

echo "Removing OpenSearch demo users..."
# Phase 332.1 (SEC-HARD-06): the security index lives on the opensearch_data
# volume, so an install upgraded from an image that shipped the demo users keeps
# them — the wrapper image only fixes a FRESH volume. The verb is idempotent and
# repeats on every start. A cluster that is momentarily slow must not take the
# API down: a non-zero exit names the manual command and the start continues,
# while the verb's own report (including the reserved-kibanaserver warning with
# the one-time reset) is printed unchanged on every boot until it is done.
python -m app.maintenance remove-opensearch-demo-users \
  || echo "start.sh: OpenSearch demo-user cleanup failed; run 'python -m app.maintenance remove-opensearch-demo-users' manually" >&2

echo "Running plugin database migrations..."
# Phase 287 (PLUGDB-03/D-16): a SEPARATE command after the core migration. The
# core `alembic upgrade head` above stays fatal under `set -e`; the runner is
# designed to exit 0 on a per-plugin failure so one broken plugin never aborts
# the Compose start.
python -m app.plugin_system.migrate

echo "Starting application..."
# Phase 275 (COMPOSE-PROD-01, D-07/D-08): only the exact ENVIRONMENT=production
# value starts Uvicorn without --reload; every missing, development, or unknown
# value retains the current reload command. Migrations above stay unconditional.
# Phase 298 (D-18): --no-access-log disables Uvicorn's own plaintext access log
# in every mode; the central logging layer emits exactly one structured `access`
# record per request (RequestContextMiddleware). Keep this flag appended — the
# deploy-wiring test reads these exact command shapes.
#
# Phase 331.3 (D-10): optional Uvicorn application processes. Read once, bounded
# to 1..4; anything else is one warning on stderr and the single-process default.
# Every process opens its own DB pool, so a value above 1 is only safe with the
# pool and max_connections that optimization.sh proposes for
# backend_workers + worker_count processes.
backend_workers="${BACKEND_WORKERS:-1}"
case "$backend_workers" in
  1|2|3|4) ;;
  *)
    echo "start.sh: the configured backend process count '${backend_workers}' is not an integer in 1..4; using 1" >&2
    backend_workers=1
    ;;
esac
if [ "${ENVIRONMENT:-}" = "production" ]; then
  exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers "$backend_workers" --no-access-log
fi
# Restrict the reload watcher to the application package. Without --reload-dir,
# Uvicorn watches the whole working directory /app, including /app/tests, so
# every test-file edit restarts the server for nothing. Plugin code lives
# outside /app and stays unwatched either way.
exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload --reload-dir app --no-access-log