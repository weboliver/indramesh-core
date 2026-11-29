# Operations

This is the operator runbook for an IndraMesh Core installation: how to **back up and restore** a
stack, how to **upgrade** it to a new release, and how to **harden** a self-hosted deployment.

It applies to the two installation models IndraMesh Core 1.0 supports — the Docker Compose stack
and a single-node k3s deployment — and states the commands for each model separately. For what
each model is, how it is installed, and how its services are laid out, see
[DEPLOYMENT.md](./DEPLOYMENT.md).

- [Backup and Restore](#backup-and-restore)
- [Upgrade](#upgrade)
- [Production Hardening](#production-hardening)
- [Host Tuning (optional)](#host-tuning-optional)

## Backup and Restore

A complete backup of an IndraMesh Core installation is **three pieces of state, taken together** (the
import/export working volumes in the table are listed for completeness and are not one of them):

| Piece | What it holds | Where it is taken from |
|---|---|---|
| A database archive | Every schema, object type, object and value — including the plugin tables (`plugin_*`), because the plugins store their tables in the same application database | `pg_dump -Fc` |
| An archive of the object-attachment volume | Object attachments — the blobs the `object_files` rows reference | the `storage_data` volume on Compose (mounted at `/data/storage` in the `storage` service), the storage claim on k3s |
| The import/export working volumes — **not** part of a backup | Import uploads, export files and the extracted import folders of in-flight work. They are mounted by the backend and the worker, never by the storage service, and they hold no state a restore depends on | Compose: `import_uploads` → `/data/imports`, `export_files` → `/tmp/exports`, `import_folders` → `/tmp/imports` (`IMPORT_ROOT=/tmp/imports`). k3s: one `apps.imports` claim holding all three, with `IMPORT_ROOT=/data/imports/folders` |
| The environment file | Every credential and key the stack needs, including the `FERNET_KEY` | `.env`, kept outside the stack |

The dump and the file archive belong together: a database restored without its files yields rows
that point at file storage which is no longer there. That is exactly what the inverse check in the
consistency sweep detects — its `missing_blobs` category lists every `object_files` row whose blob is
absent, so it names the gap after a partial restore instead of leaving it to a failed download.

The search index and the cache are deliberately **not** part of a backup. They are derived state —
every document and every cached value can be rebuilt from the database — and a restore therefore
ends by rebuilding them (see [After a restore](#after-a-restore)).

### Docker Compose

There is no backup script to install: the commands below *are* the procedure (a wrapper script
would add its own flags to the operator interface, and the flags would then be a contract). Run
them from the repository root, against the stack the `.env` file in that checkout describes.

#### Back up

```bash
TS="$(date -u +%Y%m%dT%H%M%SZ)"

# The archives belong OUTSIDE the checkout. A `backups/` directory inside one is
# not gitignored, and the environment-file copy in step 4 carries every
# credential and key the stack has — one `git add -A` away from the repository's
# history. Set the variable to where the archives belong and keep them there.
BACKUP_DIR="${BACKUP_DIR:-$HOME/indramesh-backups}"
mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"

# 1. Dump the application database in PostgreSQL's custom format, streaming the
#    archive out of the running database container onto the host.
docker compose exec -T postgres \
  sh -c 'pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
  > "$BACKUP_DIR/indramesh-${TS}.dump"

# 2. Read the archive's table of contents back before trusting it.
docker compose exec -T postgres pg_restore --list \
  < "$BACKUP_DIR/indramesh-${TS}.dump" > /dev/null

# 3. Archive the uploaded-file volume, from the running storage container.
docker compose exec -T storage tar czf - -C /data storage \
  > "$BACKUP_DIR/storage-${TS}.tar.gz"

# 4. Copy the environment file to the same secure location as the two archives.
#    It is the third piece of state and cannot be reconstructed.
install -m 600 .env "$BACKUP_DIR/env-${TS}"
```

**Step 2 is what makes step 1 a backup.** A write can fail halfway or be interrupted, and the
resulting file has the right name while restoring nothing. `pg_dump`'s own exit status and a
successful listing of the archive's table of contents are two independent signals, and only both
together justify deleting an older archive. The scheduled Kubernetes backup follows the same
order for the same reason.

**The environment file is the piece with no recovery path.** `.env` carries the database, cache
and search credentials, the JWT signing key and the `FERNET_KEY`. `FERNET_KEY` is the symmetric
key that encrypts stored ServiceAccount bearer tokens and plugin configuration secrets on their
way into the database. If `FERNET_KEY` is lost, that ciphertext is **unrecoverable** — it is
present in the restored database and nothing can decrypt it again. A database-only restore is
therefore an incomplete restore, not a degraded one. Store the file with the archives, in the
same place and under the same access rules, and never commit it.

Changing `FERNET_KEY` is a rotation, not an edit:
[Fernet Key Rotation](./DEPLOYMENT.md#fernet-key-rotation) in DEPLOYMENT.md is the only safe way to
do it, and it removes the old key only after `python -m app.maintenance rotate-fernet-key` exits `0`.

#### Restore

Run the steps in this order. The order matters because the backend migrates and seeds an empty
database when it starts (`alembic upgrade head`, the plugin bootstrap and the initial
administrator account): starting the whole stack first leaves a database that the restore then
collides with.

```bash
# 0. Stop every service. Nothing may write to the database or the file volume
#    during the restore. Stop — never `docker compose down`, which removes the
#    containers and can take the named volumes with it.
docker compose stop

# 1. Start ONLY the database service, and wait until it is healthy.
#    A bare `docker compose up -d postgres` returns as soon as the container is
#    created — on a fresh volume that is before PostgreSQL has finished
#    initializing, and the next step then fails on a missing
#    /var/run/postgresql/.s.PGSQL.5432 socket. `--wait` (placed after the
#    service name so the single-service form stays readable) blocks until the
#    postgres service's own healthcheck, `pg_isready`, passes.
docker compose up -d postgres --wait

# 2. Recreate the application database empty, so the archive goes into a database
#    the application has not touched.
docker compose exec -T postgres \
  sh -c 'dropdb -U "$POSTGRES_USER" --if-exists "$POSTGRES_DB" && createdb -U "$POSTGRES_USER" "$POSTGRES_DB"'

# 3. Restore the archive into it.
docker compose exec -T postgres \
  sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
  < "$BACKUP_DIR/indramesh-<timestamp>.dump"

# 4. Restore the uploaded files while the storage service is NOT running — the
#    one-off container below reads the same volume the service mounts.
docker compose run --rm --no-deps -T --entrypoint sh storage \
  -c 'tar xzf - -C /data' < "$BACKUP_DIR/storage-<timestamp>.tar.gz"

# 5. Start the rest of the stack. The start-up migration is a no-op against the
#    restored schema.
docker compose up -d
```

Step 2 is destructive: it deletes the current application database. It is the point of a restore,
but it is also the step to skip if what you actually need is the current data.

`pg_restore`'s exit status is not on its own the proof that a restore succeeded — and not on its own
the proof that one failed. Its default mode exits non-zero on warnings alone, and an archive taken
from a stack whose plugins had run carries statements that fail against any database the
application has not started on yet: `ALTER TABLE ... OWNER TO <plugin role>` for the `plugin_*`
tables, because the backend creates that role when it starts (which is *after* this restore) and it
does not exist while the archive is being loaded. Read its output and expect those ownership
errors to be the only ones; then verify the result — a successful login with an account that exists
only in the archive, a known object being present, and a previously uploaded file downloading
again.

#### After a restore

The search index and the cache come up empty, because they are derived state and are rebuilt
rather than restored. Run `python -m app.maintenance check-consistency` (see
[DEPLOYMENT.md § Consistency Sweep](./DEPLOYMENT.md#consistency-sweep)) as the read-only check
before the rebuild: it names every `object_files` row whose blob is missing, so an attachment
archive that was not restored surfaces there instead of as a failed download later. Then rebuild
the search index once the stack is healthy by triggering the reindex job — `reindex_all_job` in the
worker — through either of the documented entry points:

- `POST /api/v1/search/reindex/all`, with an authenticated session that holds the
  `search:trigger` permission, or
- the reindex task in the task UI.

Until it has run, search answers from an index that does not match the restored data. The cache
needs no equivalent step: it refills from normal use.

### k3s

The single-node k3s deployment keeps the same three pieces of state, and the chart already
automates the database one.

- **The `indramesh-backup` CronJob** dumps the application database with `pg_dump -Fc` daily at
  `02:00` by default (the `backup.schedule` Helm value), writing a UTC-timestamped custom-format
  archive named `indramesh-<YYYYMMDDTHHMMSSZ>.dump` to the dedicated `postgres-backups` PVC.
  Each run writes the archive to a temporary name, verifies it with `pg_restore --list`, and only
  then renames it to its final name, so an interrupted run never leaves a corrupt file where a
  restore would find it. Retention removes archives older than 30 days or beyond the newest 14,
  whichever bound is exceeded first, and never removes the newest complete archive, and it runs
  only after a successful dump in the same job. `concurrencyPolicy: Forbid` with a bounded
  `startingDeadlineSeconds` keeps runs from overlapping or piling up after downtime.
- **`scripts/k8s/verify_backup_restore.sh`** is the repeatable, non-destructive proof that an
  archive actually restores. Run it from the repository root:

  ```bash
  bash scripts/k8s/verify_backup_restore.sh
  ```

  It creates a disposable marker row, triggers a fresh dump through the same CronJob so the
  marker is captured, and then restores the newest archive into a **brand-new
  `indramesh_restore_check` database on the same running PostgreSQL instance**. The live
  application database is never the restore target, and the application pods are never restarted.
  It verifies the restore by comparing the marker row, the public-schema table count and the
  presence of the core tables (`sources`, `schemas`, `object_types`, `objects`) between the source
  and the restored database — never by a bare `pg_restore` exit code. On success it drops
  `indramesh_restore_check` and prints `RESTORE VERIFICATION: PASS`; on a mismatch it keeps that
  database for diagnosis. A rerun is refused while an `indramesh_restore_check` database from an
  earlier failed run still exists: inspect and drop it deliberately first.

The CronJob archives the database only. Archive the storage claim that holds the uploaded files
(`data-storage-0`) and store `.env` — including `FERNET_KEY` — alongside it, or a Kubernetes
recovery is incomplete for exactly the reason the Compose one would be.

A Kubernetes recovery follows the same order rule as the Compose one: the archive goes into a
fresh, empty database **before** the application tier starts, because the application migrates and
seeds an empty database at start-up. Scale the application tier to zero, keep it there for the
whole restore, and rebuild the search index afterwards as described in
[After a restore](#after-a-restore).

Once the archive is restored and the application tier is up, run the application-role step once on
the backend Deployment:

```bash
KUBECONFIG=$HOME/.kube/config kubectl -n indramesh exec deploy/indramesh-backend -- python -m app.db.roles
```

An archive taken on 1.0.0 carries neither the application role's grants nor the keygen functions,
and scaling the application tier up runs no Job, so nothing else applies them. Compose needs no
extra step: `backend/start.sh` runs the same step on every start.

## Search Outbox Retention

Every Object mutation stages a row in `index_outbox` in the same transaction, and the index worker
marks it `DONE` once the search write happened. `DONE` rows are history, so an hourly worker job
deletes the ones older than the retention window and keeps the table from growing without bound.
The window is the `index.outbox_retention_days` setting (default `7`, range `1`–`365`; see
[CONFIGURATION.md § Operator settings](./CONFIGURATION.md#operator-settings-system_settings)), read
on every purge run — a changed value applies to the next run without a restart. Each run deletes in
bounded batches, so it never holds a table-wide lock or one giant transaction, and an interrupted
run simply leaves the rest for the next one.

**What it never deletes:** `FAILED` rows, whatever their age — a failure is evidence a human must
see in the dead-letter view (`GET /api/v1/search/outbox/failed`) and in the index-lag harness.
`PENDING` and `ENQUEUED` rows are still owed an index write and stay as well, and so does a `DONE`
row whose `processed_at` is empty (without a processing time it cannot be older than the cutoff).

The same deletion is available on demand as the `purge-outbox` maintenance verb. It is a dry run by
default and writes only with `--apply`:

```bash
docker compose exec -T backend python -m app.maintenance purge-outbox
docker compose exec -T backend python -m app.maintenance purge-outbox --apply
docker compose exec -T backend python -m app.maintenance purge-outbox --apply --json
```

```bash
KUBECONFIG=$HOME/.kube/config kubectl -n indramesh exec deploy/indramesh-backend -- python -m app.maintenance purge-outbox
```

After a large import the outbox can hold tens of thousands of finished rows at once; an immediate
`purge-outbox --apply` run reclaims them without waiting for the next scheduled run. `--json`
renders the same report as a JSON document: the candidate count, the deleted count, the retention
window in days and the oldest `processed_at` still in the table (the field that explains a run which
deleted nothing).

Exit codes:

| Code | Meaning |
|---|---|
| `0` | A completed `--apply` run, whatever it deleted (including nothing), or a dry run with nothing to delete. |
| `1` | A dry run found candidates — something would be deleted. |
| `2` | The run itself failed (e.g. the database was unreachable); nothing is reported as clean. |

## Upgrade

An upgrade from one 1.x release to a later one is a **source update followed by a rebuild**: the
images are built locally from the checked-out release, so there is nothing to pull. Read the
release notes first — they name anything a particular release adds to the procedure.

The full step-by-step procedure for both installation models lives in
[DEPLOYMENT.md § Upgrading to a New Release](./DEPLOYMENT.md#upgrading-to-a-new-release). This
section is the short version; where the two differ, that section and its installer are the
authority.

### Upgrading from 1.0.0

1.0.1 hardens the session, the signing key, the connector's outbound target and the runtime
database identity, so five changes are visible to an operator after the rebuild. Each one is
deliberate; none needs a manual migration step.

- **Every user signs in once more.** 1.0.0 issued 30-day access tokens; a token whose `exp - iat`
  exceeds the new 15-minute lifetime is refused, so the first request after the upgrade lands on the
  login screen. The interface also removes the old `localStorage` token entry once, on the first
  load.
- **A script that logs in through `/auth/login` must re-login or refresh within 15 minutes.** The
  access token now lives 15 minutes; `POST /api/v1/auth/refresh` returns a fresh one without a new
  password. `imsh_` API-client bearer tokens — the service-account clients of the public API — are
  unchanged and need no adjustment.
- **An existing Jira Source or Target at an internal address stops syncing.** Core now refuses a URL
  that resolves to a non-public address, both when it is saved and at every pull/push. A superuser
  re-enables such an endpoint by setting `allow_internal_target` to the literal JSON boolean `true`
  in that Source's or Target's `config`; see
  [CONFIGURATION.md § Internal connector targets](./CONFIGURATION.md#internal-connector-targets).
  There is no global switch.
- **Avatar images are no longer shown.** The interface renders initials instead, so a viewer's
  browser never contacts the host named in a profile's `avatar_url`. Stored values are untouched.
- **The runtime database identity is split from the administrator's.** Backend and worker run their
  normal queries as a read/write application role without DDL or superuser rights. The installer
  rerun adds `DB_APP_USER` and a generated `DB_APP_PASSWORD` to `.env` (Compose) or to the
  `indramesh-database` Secret (k3s), and the deploy chain creates the application role with its
  grants and the two keygen functions. `DB_USER`/`DB_PASSWORD` are untouched: the administrator
  keeps `docker compose exec postgres psql` and `kubectl exec` access.

**Known limitation of the identity split.** On Compose the backend and worker still read
`DB_USER`/`DB_PASSWORD`, because `backend/start.sh` runs the migrations. On k3s the backend pod keeps
them because the plugin install runs `kubectl exec … app.plugin_system.migrate` there. The change
closes the SQL-injection path out of the application process, not a shell inside those containers,
and row deletion through the application role remains possible — that is what backups are for. A
plugin that needs a schema change declares it in a migration; plugin code running in the backend or
worker can no longer run DDL through `PluginContext.db()`.

**First start after the upgrade.** The deploy step removes translations whose entity no longer
exists and logs the number removed. The worker removes search indices that belong to no schema when
it starts. Neither needs any action, and a failure in either is a logged warning that does not stop
the start. Select option translations are skipped in a run where attribute definitions cannot be
read completely. These rows are removed without an audit entry.

### Docker Compose

1. **Back up first.** Take the database archive, the file archive and the environment file as
   described in [Backup and Restore](#backup-and-restore). A release can migrate the schema, and a
   schema migration has no automatic downgrade.
2. **Check out the new release** in the existing clone (`git fetch --tags && git checkout <tag>`).
   Untracked files — `.env`, and any plugin installed under `plugins/` — are left alone.
3. **Rebuild and recreate the changed services** by re-running the installer,
   `./install_indramesh_docker.sh`. It overwrites nothing in `.env` and fills only empty or
   `CHANGE_ME` values; a variable the release **renamed or added** is absent rather than empty, so
   the installer stops and names it. Set that key in `.env` by hand — never delete `.env` to force a
   fresh one, because that regenerates `JWT_SECRET_KEY` and `FERNET_KEY` and makes the values
   already encrypted in the database unreadable — and run it again. Rotating `JWT_SECRET_KEY` also
   signs everyone out: every access token and every stored refresh cookie becomes invalid, so all
   browser sessions end at once. It rebuilds every locally built
   image (including the database and search images) and recreates the changed services. For a
   narrower change, `./rebuild_indramesh_docker.sh` or `docker compose up -d --build` rebuilds and
   recreates the selected services only.
   Nginx re-resolves `backend` and `frontend` at runtime, so no manual restart or reload is needed
   after a rebuild: a recreated container is picked up within about ten seconds, and a 502 during
   that window clears by itself.
4. **The migrations run themselves.** The backend applies the whole chain when it starts —
   `alembic upgrade head` first, then the plugin migrations. Compose has no separate migration
   step and no migration Job; nothing else has to be run for the schema to be current.
5. **Verify** by logging in and checking a known object. If the release notes say the search index
   changed, rebuild it as described in [After a restore](#after-a-restore).

**A rollback across a migration is a restore, not a downgrade.** No release ships an automatic
schema downgrade, so going back to a pre-upgrade release means restoring the archive taken in
step 1 — see [Backup and Restore](#backup-and-restore) — not pointing the stack at the older image
again.

### k3s

1. **Back up first** — a fresh dump from the `indramesh-backup` CronJob, or the nightly one, plus
   the environment file, as described in [Backup and Restore](#backup-and-restore).
2. **Check out the new release** in the existing clone.
3. **Reconcile and redeploy** with `./install_indramesh_k8s.sh && ./rebuild_indramesh_k8s.sh`. The
   installer validates `.env` against the new release and stops with a named key when the release
   added one, then reconciles the Secrets and the stateful services; the rebuild performs one Helm
   upgrade carrying the new image tags.
4. **The chart runs the migrations as Jobs**, which is the opposite of the Compose path: a
   pre-upgrade Job runs the Core migrations and a post-upgrade Job runs the plugin migrations. A
   plain pod restart runs neither Job, so a restart is not an upgrade.
5. **A release that changed the durable-state wiring is a reinstall, not an upgrade.** Where a
   release replaced or retired a stateful service's storage, the installation is rebuilt rather
   than upgraded in place, and the Kubernetes path is a reinstall rather than an in-place upgrade
   — the same boundary [DEPLOYMENT.md § Environment Setup](./DEPLOYMENT.md#environment-setup)
   states for a pre-existing installation.
6. **Check the rollout** with `KUBECONFIG=$HOME/.kube/config kubectl get pods -n indramesh` and log
   in.

Installed plugins are versioned separately from Core. Update one by re-running its install command —
`install_plugin_docker.sh` or `install_plugin_k8s.sh` — with the new release when its release notes
say it needs the new Core release; [DEPLOYMENT.md § Updating a Plugin](./DEPLOYMENT.md#updating-a-plugin)
describes the version checks the installer applies.

## Production Hardening

A self-hosted installation owns its own perimeter. The items below are the ones that matter before
the stack is reachable by anyone outside the host; none of them replaces keeping the host itself
patched, and none of them is specific to one installation model unless it says so.

- **Keep the data services on the internal network.** In Compose every stateful service publishes
  its port on `127.0.0.1` only, and nginx is the single externally reachable entry point — leave
  those mappings alone and never publish a data port on `0.0.0.0`. In k3s the stateful tier is
  admitted only by its own network policies, so treat those policies as part of the deployment
  rather than as an optional hardening step.
- **Terminate TLS at the perimeter.** The bundled nginx redirects HTTP to HTTPS and serves the
  certificate from the repository-mounted `nginx/certs/` directory in Compose, or from the
  cert-manager-managed Secret named by the chart on k3s. Replace the self-signed certificate with a
  trusted one before the stack is exposed beyond the host.
- **Restrict the administrative surface.** Administration permissions are the ones that change
  configuration and credentials; grant them to the accounts that need them and no others, and keep
  the initial administrator account's password out of the repository.
- **Run the stack as its non-root service users.** The application containers run as an
  unprivileged user, and the stateful services keep their own fixed identities. Do not add
  `user: root` or a privileged flag to a service that does not already carry one.
- **Manage secrets through the environment file, never a committed file.** The credentials live in
  `.env`, which is gitignored and stays that way; a secret that reaches a tracked file has left the
  trust boundary even if it is removed in a later commit. Rotating a credential means changing it
  in `.env` and recreating the service that reads it — rerunning the installer is not a rotation.

The generated API documentation is exposed by the application itself, and whether that is
acceptable is the operator's call. `/docs`, `/redoc` and `/openapi.json` are served by the backend
at its framework defaults, and the bundled nginx does **not** route any of them: it forwards only
the login, upload, `/api/` and `/public/` paths to the backend and serves the frontend on `/`, so
none of the three is reachable through the front door. What is exposed is the backend port. The
Compose stack publishes it on loopback (`127.0.0.1:${BACKEND_PORT:-8000}`), which makes the three
paths reachable without authentication from the host, and on a single-node k3s installation they
are reachable in-cluster. The measure is therefore operational: keep `BACKEND_PORT` bound to
`127.0.0.1` and never to `0.0.0.0`, restrict who can log in on the host, and if you place your own
reverse proxy or load balancer in front of the backend and forward *all* paths to it, block these
three paths there. There is **no built-in toggle** to disable the documentation surface in this
release — the control is the network reachability of the backend port and whatever sits in front
of it, not a configuration value.

## Host Tuning (optional)

`./optimization.sh` measures the host inside one Compose project, asks what the workload will look
like, and proposes a clamped set of values for PostgreSQL, the ARQ worker count, the backend process
count, ARQ concurrency, the connection pool and the OpenSearch heap. It is optional and changes
nothing until `--apply`; the default mode is a dry run that creates no file and changes no parameter.

```bash
./optimization.sh --dry-run --project <project> --imports many --users many
```

The dry run prints the measured host facts (memory, cores, disk-rotation flag, free space) and a table
of the proposed values with the current value, the unit, and whether the value takes effect on reload
or needs a `postgres` restart. `--json` renders the same proposal as one JSON object.

### Workload answers

Two answers decide the process counts; the hardware only caps them:

| Expected imports | Expected concurrent users | ARQ workers | Backend processes |
|---|---|---|---|
| many | not asked (counts as many) | 3 | 4 |
| few | many | 1 | 4 |
| few | few | 1 | 1 |

`--imports many|few` and `--users many|few` supply the answers. Without them the tool asks — imports
first, and a `many` answer skips the users question — but only when stdin and stdout are a terminal
and `--json` is not in use. A run from a script, from CI or with `--host pi` never waits on a prompt:
it proposes the installed default 1 / 1 and names the two options that would change it.

The counts come from a 2026-11-22 measurement on one 32 GB host: 30 reading users (search, Object
open, login) on a 10 k-Object base while one 500-Object import was uploaded every 15 s, four rounds
per configuration, no request errors in any round.

| ARQ / backend | search p95 | open p95 | imports finished in the window | time to searchable | open index rows at end |
|---|---|---|---|---|---|
| 1 / 1 | 86.8 ms | 73.2 ms | 32 | 62.8 s | 4 250 |
| 3 / 1 | 901.3 ms | 846.0 ms | 39 | 3.3 s | 654 |
| 1 / 4 | 35.0 ms | 27.8 ms | 32 | 62.1 s | 4 500 |
| 3 / 4 | 57.2 ms | 46.6 ms | 38.5 | 3.1 s | 727 |

Three ARQ workers keep up with a continuous import stream — imports become searchable after about
3 s instead of about 60 s — but cost reader latency; four backend processes buy that latency back
without helping the imports. The tool therefore never proposes three workers with a single backend
process (the 3 / 1 row: readers ten times slower). The figures are measured on one 32 GB host only.
A smaller host keeps its caps (at most four workers, one worker per 5 GiB, the connection budget) and
the output names every cap it applies; an unmeasured host may land below these numbers.

The default installation stays at one ARQ worker and one backend process
(`BACKEND_WORKERS=${BACKEND_WORKERS:-1}`, one `worker` replica). Tuning is opt-in.

**Run it with the target project's environment.** Every Compose call the tool makes inherits the
caller's shell environment (or the `.env` that shell loaded), because the base file interpolates
`DB_NAME`, `BACKEND_PORT` and `OPENSEARCH_PORT` from it. Before any mutation the tool compares the
Compose-rendered `DB_NAME` with the one the running backend reports and refuses an `--apply` or
`--undo` when they differ, printing both values — a shell that belongs to another project fails
loudly instead of tuning or recreating the wrong database.

On WSL2 the tool measures the memory and cores the distribution sees, never the Windows totals; size
the distribution in `.wslconfig` before tuning, because that is the machine the containers run on.

The memory values assume that the host runs the whole stack, not PostgreSQL alone. `shared_buffers`
and the OpenSearch heap each take an eighth of memory, with an upper limit of 4 GB each (the heap
never drops below the base file's 2 GB from 8 GB of memory up). Together with three autovacuum
workers at `maintenance_work_mem` (at most 512 MB) they stay at or below half of memory. The rest
is for the backend, the workers, the page cache and OpenSearch's own off-heap memory.
`effective_cache_size`, a planner hint that reserves nothing, is set to half of memory. Other
services on the same host are not measured; leave room for them before you tune.

**What the memory values are not.** On the measured 32 GB host they brought no measurable gain for
the CSV import — the import is CPU-bound. The memory values are meant for large data sets and reads,
not measured: the 1M data set was not present and a regeneration was not worth it (user 2026-11-22).

`--apply` writes a record under `.release/optimization/<timestamp>-<project>/` and a generated
`docker-compose.optimization.yml` next to the base Compose file, sets the PostgreSQL parameters with
`ALTER SYSTEM`, reloads them, restarts `postgres` when a postmaster-level parameter changed (with
`--no-restart` it leaves them pending and stops with exit code 3 instead), and recreates the affected
services — `backend`, `worker` and `opensearch`, plus `postgres` when the overlay changes a container
property. The record holds every value read before the change, including the previous PostgreSQL
value and its source, the previous backend process count and its source, and the two workload
answers. The apply re-reads each value after the recreate and fails instead of leaving a
half-applied state.

The generated overlay carries `BACKEND_WORKERS=<n>` for the backend — the connection pool was
computed for exactly that process count — and `deploy.replicas: <n>` for the worker. `deploy.replicas`
is what keeps the ARQ worker count across a later plain `docker compose up -d`; a one-off `--scale`
is not remembered by the next `up -d` (measured on Compose v5.7.1: `--scale worker=3`, then `up -d`
without it, removes worker-2 and worker-3 at once; `deploy.replicas: 3` keeps them, even across
`down` + `up -d`).

**Keep the overlay in the chain.** At the end of `--apply` the tool prints the line to add to the
project's `.env`; it never writes that file itself:

```text
COMPOSE_FILE=docker-compose.yml:docker-compose.optimization.yml
```

Compose reads `COMPOSE_FILE` from the project `.env` (and from the caller's environment, which wins).
Without the line, the next `docker compose up -d`, rebuild or update recreates `backend`, `worker` and
`opensearch` from the base file alone while the `ALTER SYSTEM` PostgreSQL values stay — a half-tuned
stack whose worker count drops back to one. Any `--compose-file` given to the tool appears before the
overlay in that line, in the same order. If the caller's `COMPOSE_FILE` already names the overlay, the
tool says so instead of printing the line again; `--undo` prints the reminder to remove the entry.

**Day-to-day start and stop.** Use `./start` and `./stop` (`./start --compose` / `./stop --compose`
on a host that also runs k3s). They run only `docker compose start` / `docker compose stop`, never
`up` or `down`, so they keep the containers exactly as `--apply` created them — three workers and the
overlay's environment included — whether or not the `COMPOSE_FILE` line is set.

`--undo [<record>]` restores exactly what the tool set — from the newest record of the project, or
from the named one — and proves it with one `optimization: undo <key> live=… previous=…` line per key,
a `optimization: undo backend_workers live=… previous=…` line, and a closing
`optimization: undo verified <n>/<n> keys`. It then deletes the overlay it wrote and recreates the
affected services, so the base file's single worker replica applies again; a second undo is a no-op.

The overlay is generated, gitignored and never edited by hand — the tool refuses an undo when the file
on disk is not the one it wrote. It carries the environment the recreate needs, the proposed backend
process count, the worker replica count and, on hosts from 8 GB of memory up, the Postgres
`shm_size`.

Two knobs stay manual, and the dry run names them instead of changing them:

- **Valkey** is not tuned. One server carries the cache, the rate limits, the token revocation and the
  ARQ queue; a `maxmemory` with an eviction policy could drop queued jobs.
- **`jit`** is left at the server default. It is a per-query decision that depends on the workload mix,
  and it is the first candidate to try on a small host once a measured run says so.

The tuning never touches the repository's PostgreSQL image, its Compose `command:`/`args:`, or the
operator's `.env`: the server parameters go through `ALTER SYSTEM` and the rest through the generated
overlay. `synchronous_commit` is never set automatically — it trades durability for throughput and
stays an explicit operator decision.

The tuned measurements are kept separately from the default-settings values and reported in the
release notes, so a comparison can tell a code change from a tuning change.

### Connection budget

The connection budget is arithmetic, not a guess. Each application process — a worker process or a
backend Uvicorn process — may hold at most `2 × pool` connections (the pool plus an equal overflow),
the scheduler leader's job store adds `15`, every worker adds one advisory-lock connection, and
`3 + 10` slots stay reserved for superuser and tooling access. `opt_max_connections` implements

```text
required        = 30 × backend_workers + 30 × worker_count + 15 + worker_count + 13
max_connections = ceil(required × 5 / 4), clamped to 100–500
```

and `opt_pool_size` splits 60 % of that budget over `backend_workers + worker_count` processes, half
pool and half overflow, within `4`–`20`. For the proposed 3 ARQ workers and 4 backend processes that
is `max_connections` 302 with pool 12 / overflow 12 (`7 × 24 + 15 + 3 + 13 = 199 ≤ 302`).

Both counts enter the sum, so changing either by hand without re-running `--apply` can exhaust the
budget: the new process starts with the old pool against the old `max_connections`. The tool derives
both counts from the workload answers above and clamps them by the host limits. A `BACKEND_WORKERS`
in the caller's environment that differs from the proposal is named as a
`backend-workers-env-overridden` warning; the proposed value wins in the generated overlay because
the pool was computed for it. Re-run `--apply` after changing either count by hand.

A pool is never set by hand above what `opt_pool_size` derives for this budget: an operator edit to
`DB_POOL_SIZE`/`DB_MAX_OVERFLOW` (or a `--max-connections` that does not match the live value) breaks
the arithmetic the guard above relies on, and the 331.4 measurement showed the request-session
release, not a bigger pool, is what removes the pool timeouts at the shipped load.

### Valkey persistence

Valkey runs with `save 900 1 300 100` in Compose and in the Helm chart — one snapshot after 900 s if
at least one key changed, and one after 300 s if at least 100 changed. Persistence stays **on** on
purpose: the token and session blocklist (`token_blocklist:*`, `session_blocklist:*`) lives only in
Valkey, and `save ""` would make every revocation and logout a memory-only fact. The previous default
rule (`3600 1 300 100 60 10000`) also contained `60 10000`, which under import load rewrote the whole
data set roughly every minute; with ARQ job results no longer stored (below) the data set is small
enough that the remaining rules keep the write volume negligible.

**Known loss window:** after a crash, up to 15 minutes of revoked access tokens and up to a session
id's remaining absolute lifetime can come back valid, because the last snapshot may predate those
entries. That window is accepted for 1.0.2 — it is the deliberate trade for not writing the data set
every minute — and it is not a defect. A deployment that cannot accept it needs a blocklist store
with its own durability, not a different `save` rule.

## Known Performance Characteristics

Properties an operator should know about before sizing an installation. They are correctness-neutral:
the visible result set is identical in every case below.

- **The record-level filter costs roughly one pass over a principal's DENY set per statement.** A
  restricted object list, its total count, an AQL query and its count each decide every **cascade**
  permission level once, against an uncorrelated set of denied record ids. That is the corrected
  behaviour (before 1.0.1 the set was re-read once per candidate row), but it means the cost follows the
  **number of DENY rows the principal's roles add up to**, not the number of rows returned. Measured on
  1.0.1, 50 000 objects, database time only: 500 object DENYs → 19.55 ms page / 12.21 ms count / 26.34 ms
  AQL page / 14.80 ms AQL count, i.e. 1.4×–1.9× a superuser's statement. With 350 500 decided ids
  (50 000 object DENYs plus 300 000 orphan rows) the same statements take 472–585 ms, 30.8×–68.0× a
  superuser's — still about 4–5 % of what 1.0.0 took.
- **Orphan DENY rows still count.** `record_permissions.record_id` carries no foreign key, so a DENY
  row whose target object no longer exists stays in the decided set and inflates every restricted
  statement. Pruning dangling DENY rows is the cheapest improvement available to an operator; the
  object-list path additionally serves from the list cache, while AQL does not.
- **The GraphQL visibility path is the most sensitive surface to a large DENY set.** It measured 4.4× a
  superuser's statement on the 500-DENY shape (1.32 ms vs 0.30 ms) and **1499.1× (544.18 ms vs 0.36 ms)**
  at 350 500 decided ids. It is recorded, not bounded, in this release.
- **An exhausted connection pool answers `503`, never `500`.** A request waits at most
  `DB_POOL_TIMEOUT` seconds (default `5`) for a pooled database connection; if none becomes free it is
  answered `503` with `Retry-After: 5` and one fixed detail. Every occurrence is counted, and the log
  line is rate-limited to one per 30 s under the stable marker `pool_timeout_503` (route, configured
  wait, pool state) — the response body and the log line carry no connection string, credentials or
  principal. The ARQ worker keeps waiting up to `WORKER_DB_POOL_TIMEOUT` (default 30 s), because a job
  must not be failed by an import burst.
- **The request session is released before the OpenSearch call.** The 331.4 measurement (the `R`
  round shape: 30 reading users beside 52 CSV imports) found the backend pool fully checked out with
  `idle in transaction` sessions whose last statement was the request's `SET LOCAL lock_timeout` —
  parked on `GET /api/v1/search`'s OpenSearch call. That route now returns its pooled connection
  immediately before the external call and checks one out again for the post-call attribute
  filtering. In the after round at the shipped 30-user shape, all three read kinds answered with 0 %
  errors, no `503` and no pool-timeout marker (search p95 776.9 ms, an object open 243.9 ms, a login
  1158.8 ms; `GET /api/v1/tasks/{id}` 0 of 1224 requests answered 503). At 80 reading users — well
  above the shipped shape — the same tree answers `503` with `Retry-After: 5` instead of `500`; that
  is the intended overload answer, not a defect.
- **A larger pool is the second lever, never the fix.** If a measurement still shows pool timeouts
  after that release, raise the pool only through `./optimization.sh --apply` so
  `opt_max_connections` and `opt_pool_size` re-derive the pool and the budget together — for one
  worker and one backend process that is `required = 30 + 30 + 15 + 1 + 13 = 89`,
  `max_connections = ceil(89 × 5/4) = 112`, pool 16 / overflow 16, and
  `2 × 2 × 16 + 15 + 1 + 13 = 93 ≤ 112`. The 331.4 after rounds did not need it: the shipped shape
  never timed out.
- **ARQ job results are not stored; the Task row is the outcome.** `keep_result` is `0`, so a
  finished index or remove job writes no `arq:result:` key and frees its job id immediately. The
  `Task` row (and the `index_outbox` row for index jobs) carries what happened; a job id is only
  deduplicated while it is queued or executing. This is why Valkey's key count and snapshot volume
  now follow the queue rather than a growing 24 h history of finished jobs.

The technique for bounding very large DENY sets is an open product decision (BACKLOG `PERF-DENY-01`),
not a configuration option: there is no cap, no sampling and no cross-request cache of decisions.
