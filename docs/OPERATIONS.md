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

A backup of an IndraMesh Core installation is a **backup set**: one directory that holds every piece
of state a restore needs, taken together. One command builds it on each installation model —
`./backup_indramesh_docker.sh` on Compose and `./backup_indramesh_k8s.sh` on k3s — and a run either
leaves a complete, verified set under its final name or leaves the evidence of what failed.

| Piece in the set | What it holds | Where it is taken from |
|---|---|---|
| `database.dump` | Every schema, object type, object and value — including the plugin tables (`plugin_*`), because the plugins store their tables in the same application database | `pg_dump -Fc`, streamed out of the running PostgreSQL instance |
| `storage.tar.gz` | Object attachments — the blobs the `object_files` rows reference | the `storage_data` volume on Compose (mounted at `/data/storage` in the `storage` service), the storage claim on k3s |
| `plugins.tar.gz` | The installed plugin code, without its build caches (`node_modules`, `__pycache__`, `*.pyc`), so a restore on a new host needs neither the network nor the exact version again | the checkout's `plugins/` directory on Compose, the plugins claim on k3s |
| `env` | A copy of the environment file with the two encryption-key lines replaced by a custody marker. The database, cache and search credentials, the JWT signing key and the initial-administrator password stay in it, because a restore needs them | the checkout's environment file, or `BACKUP_ENV_FILE` |
| `MANIFEST` | `key=value` lines that describe the set: the Core version and its source, the Alembic head, every plugin's version, head and `plugin.toml` hash, the SHA-256 of every file, the per-stage durations and the encryption-key fingerprints | written by the run |
| `tls/` | TLS material when the installation has any: the nginx certificate and key on Compose; on k3s the local CA root and, when nginx mounts an operator-supplied Secret, its certificate and key | the checkout's `nginx/certs`, the cluster's Secrets |

The import/export working volumes are **not** part of a backup: import uploads, export files and the
extracted import folders of in-flight work are mounted by the backend and the worker, never by the
storage service, and they hold no state a restore depends on (Compose: `import_uploads` →
`/data/imports`, `export_files` → `/tmp/exports`, `import_folders` → `/tmp/imports`
(`IMPORT_ROOT=/tmp/imports`); k3s: one `apps.imports` claim holding all three, with
`IMPORT_ROOT=/data/imports/folders`).

The dump and the file archive belong together: a database restored without its files yields rows
that point at file storage which is no longer there. That is exactly what the inverse check in the
consistency sweep detects — its `missing_blobs` category lists every `object_files` row whose blob is
absent, so it names the gap after a partial restore instead of leaving it to a failed download.

The search index and the cache are deliberately **not** part of a backup. They are derived state —
every document and every cached value can be rebuilt from the database — and a restore therefore
ends by rebuilding them (see [After a restore](#after-a-restore)).

A set is renamed to its final `indramesh-<UTC-TS>` name only after the database archive has been
read back in full (a complete data read, not just a table-of-contents listing), both archives have
listed, and every hash in the manifest recomputes. A run that fails at any of those steps leaves a
`.tmp-indramesh-<UTC-TS>` directory behind: it is never renamed, never deleted and never counted as
a set — it is the evidence of what went wrong, and removing it is your decision.

Retention runs as the last step of a successful run. It removes complete sets older than
`BACKUP_MAX_AGE_DAYS` or beyond the newest `BACKUP_MAX_COUNT`, whichever bound is exceeded first, and
it always keeps at least two complete sets. A failed run — including a failed off-node copy —
removes nothing.

### Setting up regular backups

Two kinds of backup exist, and they protect against different things:

- **The complete set** (`./backup_indramesh_docker.sh` on Compose, `./backup_indramesh_k8s.sh` on
  k3s) holds the database, the files, the plugin code, the environment copy and the TLS material:
  everything a restore needs after the host is lost. Nothing runs it on its own; you schedule it.
- **The database dump** of the `indramesh-backup` CronJob (k3s only) runs daily without any setup. It
  holds the database only and lies on the same node, so it protects against mistakes in the data, not
  against losing the node. The Docker stack has no such dump; there the complete set is the regular
  backup.

#### Scheduling on Docker Compose

1. Take the first set by hand and check it:

   ```bash
   ./backup_indramesh_docker.sh
   ./backup_indramesh_docker.sh --status
   ```

2. Print the schedule. `--schedule` prints a systemd user service and timer (daily at 02:30 UTC) and a
   crontab line, all with this checkout's absolute paths; it installs nothing:

   ```bash
   ./backup_indramesh_docker.sh --schedule
   ```

3. Install one of the two forms. With systemd, save the printed units as
   `~/.config/systemd/user/indramesh-backup.service` and `~/.config/systemd/user/indramesh-backup.timer`,
   then enable the timer and let it run without an active login:

   ```bash
   systemctl --user daemon-reload
   systemctl --user enable --now indramesh-backup.timer
   loginctl enable-linger "$USER"
   systemctl --user list-timers indramesh-backup.timer
   ```

   On a host without systemd (WSL2 often runs without it), add the printed line with `crontab -e`.

4. If you changed a default (`BACKUP_DIR`, `BACKUP_ENV_FILE`, `BACKUP_REMOTE`, `BACKUP_MAX_AGE_DAYS`,
   `BACKUP_MAX_COUNT`), put it into the service as an `Environment=` line or in front of the command in
   the cron line. A timer does not see the variables of your shell.

5. The day after, `--status` shows the new set. Then set up the [off-node copy](#off-node-copy) and the
   [custody of the encryption key](#custody-of-the-encryption-key): a set on the same disk as the data
   does not survive the loss of that disk.

#### Scheduling on k3s

- **The database dump runs already.** The CronJob runs daily at 02:00 UTC; the Helm value
  `backup.schedule` changes the time.
- **Where the dumps are:** in the `postgres-backups` claim, as `indramesh-<YYYYMMDDTHHMMSSZ>.dump`. With
  the default `local-path` storage class the claim is a directory on the node under
  `/var/lib/rancher/k3s/storage/`, readable by root only. Find the volume name, then list or copy the
  dumps:

  ```bash
  kubectl get pvc -n indramesh postgres-backups -o jsonpath='{.spec.volumeName}'
  sudo ls -l /var/lib/rancher/k3s/storage/<volume-name>_indramesh_postgres-backups/
  ```

- **Check that a dump restores:** `bash scripts/k8s/verify_backup_restore.sh` (see
  [The CronJob stays the database-only safety net](#the-cronjob-stays-the-database-only-safety-net)).
- **`helm uninstall` deletes the claim and every dump in it.** An upgrade keeps it. Copy the dumps off
  the node before you uninstall.
- **The complete set** is scheduled the same way as on Compose: `./backup_indramesh_k8s.sh --schedule`
  prints the timer and the cron line for it.

### Restoring a set

A set is restored with the shipped wrapper for its installation model. The set and the expected
target are the only inputs; `RESTORE_TARGET` is mandatory and names the instance the set goes into.

```bash
# Compose: the Compose project the set is restored into
RESTORE_TARGET=<compose-project> ./restore_indramesh_docker.sh <set>
RESTORE_TARGET=<compose-project> ./restore_indramesh_docker.sh <set> --check

# k3s: the kube-context and the namespace — the shipped chart deploys into `indramesh`
RESTORE_TARGET=<context>/indramesh ./restore_indramesh_k8s.sh <set>
RESTORE_TARGET=<context>/indramesh ./restore_indramesh_k8s.sh <set> --check
```

A backup set is restored with one command. The set and the expected target are the whole input; the command stops the application tier, empties the database and the file volume, loads the set, rebuilds the roles, grants and plugin-table ownership through the project's own maintenance chain, restores the plugin code — on Compose only when it differs from the checkout, on Kubernetes always, because the plugins claim is the installation's copy — writes back the web-server certificate the set carries, clears the queue and cache state in Valkey, and starts the application tier. `--check` runs every pre-write check — set completeness and hashes, the target project, the database revision, the plugin revisions, the encryption-key fingerprint, the repair chain's command and, on Compose, whether `plugins/` carries uncommitted changes — and writes nothing. `RESTORE_TARGET` names the project (Compose) or the context and namespace (k3s) the set is restored into; a mismatch refuses before anything is stopped. `--accept-key-mismatch` continues a deliberately partial restore whose encrypted values will stay unreadable. The login that closes the restore addresses `BASE_URL` when it is exported and the loopback address otherwise, taking `HTTPS_PORT` from the shell and then from the deployment env file — a plaintext `HTTP_PORT` is never used for an `https` URL. It verifies the endpoint's certificate: the loopback address the two local shapes serve keeps its self-signed exemption, any other address is verified against the system roots, and `RESTORE_CA_FILE` — read from the environment, and required to name a readable file — supplies a CA bundle for a self-signed remote target. A TLS rejection is reported as a certificate problem; only an HTTP 401 names the administrator password. The administrator's password is part of the restored database; the environment file's administrator value is read only when the first user is created, so the password the operator signs in with right after a restore is the one that was current when the set was taken.

#### Rotate the signing key after a disaster restore

A restore brings back every account exactly as the set recorded it — password, roles and the per-user token version that a password change or "sign out everywhere" raises. A password changed after the set was taken is therefore valid again, and every token those changes revoked becomes valid again until it expires. A set does not carry the cache: on the instance the set came from, the live token blocklist stays in place and the restore's cutover leaves it untouched, so single sign-outs stay revoked; on a new host the cache is empty, so every signed-out, not-yet-expired token is valid again as well. Rotate `JWT_SECRET_KEY` after every restore — on a new host it is mandatory — and change the passwords of accounts whose password was changed for a security reason after the set was taken. The restore prints the command — `openssl rand -hex 32` — and never writes the value itself.

#### What a set cannot do

A set is a consistent copy of the database, the file volume, the plugin code, the TLS material and the encrypted-value key fingerprint. It is not a point-in-time recovery log, it cannot be restored into the other installation shape, and it does not carry the encryption key: without the key from custody the encrypted values are unrecoverable. On Kubernetes the CA root is not written back; restoring it, or letting cert-manager re-issue the leaf, is an operator step. The re-issuable leaf certificate cert-manager manages is not in the set. An in-place restore leaves the search index's existing documents in place until the reindex, so an object deleted after the set was taken can still answer a search until then.

### Docker Compose

```bash
./backup_indramesh_docker.sh             # build one complete set
./backup_indramesh_docker.sh --status    # report the newest set and the retention state
./backup_indramesh_docker.sh --schedule  # print a timer and a cron line (installs nothing)
```

Run it from the checkout; the script resolves its own paths and works from any working directory. The
normal case takes no flags. Exactly one run at a time is enforced through a lock under
`~/.cache/indramesh/`, so a manual run and a scheduled run cannot overlap. The script runs against the
Compose project of the checkout it lives in, refuses to run from a git worktree, and prints the
project and the checkout path at the start of every run, so a run is attributable from its output
alone.

#### Operator variables

| Variable | Default | Meaning |
|---|---|---|
| `BACKUP_DIR` | `~/indramesh-backups` | Where sets are written and read; created mode 700 on the first run. It must lie outside the checkout — the set carries credentials, and a directory inside the checkout is one `git add` away from the repository's history. The script refuses a path inside it. |
| `BACKUP_ENV_FILE` | the checkout's environment file | The file the `env` copy is made from. Point it at another file only when a different file describes the stack you are backing up. |
| `BACKUP_REMOTE` | unset | Optional off-node target: an rclone remote of type `crypt`, written `<remote>:<path>`. Unset means no copy, with a warning — not a failure. |
| `BACKUP_MAX_AGE_DAYS` | `30` | Retention bound: complete sets older than this are removed. |
| `BACKUP_MAX_COUNT` | `14` | Retention bound: complete sets beyond this count are removed, keeping at least two. |

Put these in your own environment — the shell, the systemd unit or the crontab — never in the
stack's environment file: the backend reads that file, and a backup target, a remote name or a
retention bound has no business in the process that serves requests.

#### The set

```text
~/indramesh-backups/
  indramesh-20261202T023000Z/        # a complete, verified set
    database.dump                    # pg_dump -Fc output
    storage.tar.gz                   # the object-attachment volume
    plugins.tar.gz                   # the installed plugin code
    env                              # the environment copy, key lines redacted
    MANIFEST                         # key=value: versions, hashes, fingerprints, durations
    tls/                             # only when the installation has TLS material
  .tmp-indramesh-20261202T024500Z/   # a failed run, kept as evidence
```

The `MANIFEST` is plain `key=value` text, greppable without a parser. It carries the Core version and
its source, the Alembic head, a `plugin.<name>.version` / `plugin.<name>.head` /
`plugin.<name>.sha256` block per installed plugin, the SHA-256 of every file in the set, the
durations of the individual stages and the key fingerprints: the SHA-256 fingerprint of the
encryption key the set was taken under and, when one was configured, of the previous key.

#### Custody of the encryption key

A backup set records which encryption key it needs, never the key itself. The set carries the SHA-256 fingerprint of the key in use and, when one is configured, of the previous key. Keep the key material separately from the set, in custody you control. Without the matching key the encrypted values in the restored database are unrecoverable — this is a loss, not an inconvenience. When you rotate, archive the previous key before you remove it from the environment: a rotation removes it only after the rewrite reports that every stored value decrypts with the new key alone.

There is no separate custody list to maintain: the fingerprints in the `MANIFEST` are how a set
answers which key it needs, so compare them with the keys you hold before a restore. On k3s the
recorded fingerprint is the mounted Secret's, not the environment file's; the manifest line
`fernet_key_source` says which one it is.

Changing the key is a rotation, not an edit: [Fernet Key Rotation](./DEPLOYMENT.md#fernet-key-rotation)
in DEPLOYMENT.md is the only safe way to do it, and it removes the old key only after
`python -m app.maintenance rotate-fernet-key` exits `0` with the verdict that every stored value
decrypts with the new key alone.

#### Off-node copy

Without `BACKUP_REMOTE` a run writes the set locally and warns that no off-node copy is configured;
that is not a failure. To keep a copy off the host, describe an rclone remote of type `crypt` over
the backend you use — a directory, S3 or another storage — and name it:

```bash
rclone config        # create a remote of type `crypt` over your backend
export RCLONE_CONFIG="$HOME/.config/rclone/rclone.conf"   # rclone's own default location
chmod 600 "$RCLONE_CONFIG"
export BACKUP_REMOTE='mysets-crypt:indramesh/sets'
./backup_indramesh_docker.sh
```

The rclone configuration lives outside the checkout — at `RCLONE_CONFIG` when set, at
`~/.config/indramesh/rclone.conf` otherwise — and nobody but you may read it: it holds the crypt
password, its salt and the remote credentials, and the script refuses a config inside the checkout or
one that group or others can read. `BACKUP_REMOTE` must name a remote of type `crypt`, because the set's `env` copy carries
credentials. A bare path is refused before any container starts; a remote of another type is refused
before anything is copied (the script learns the type from the rclone container itself). For a crypt remote over a local directory the directory is mounted into the copy
container; a network backend such as S3 is reached through the configuration alone.

A configured run copies the new set with `copy --immutable` and then proves the copy with
`cryptcheck`, which compares the remote content against the local set, and records the verified set
and the UTC time in a state file beside the sets. A failing copy or check exits non-zero and
suspends retention, so an older set that was not copied is never deleted; the local set stays
complete either way.

An off-node copy is encrypted and add-only. The set contains credentials, so the destination must be an encrypted remote; the copy command never deletes or overwrites anything at the destination, and the copy is verified against the local set before it counts as taken. Cleanup at the destination is your task, not the script's: use object lock, versioning or snapshots, and do not give the backup host delete rights over the remote copy. Treat the crypt password, its salt and the remote credentials as part of the custody list, next to the encryption key.

#### `--status` and `--schedule`

`--status` answers "when was the last good backup taken" from the filesystem alone: the newest
complete set with its age and its recorded duration, the number of complete sets, both retention
bounds, how many sets a sweep would keep and remove, every `.tmp-indramesh-*` leftover with its age,
the key fingerprint recorded by the newest set together with its source, and the off-node state —
not configured, configured with no verified copy yet, or the last verified copy with its age. It
exits non-zero only when no complete set exists; a configured remote without a verified copy, an old
set or a leftover is reported, never an exit status.

`--schedule` prints both scheduling forms and installs nothing: a systemd user service plus timer
with an `OnCalendar` line in UTC and `Persistent=true`, and a crontab line that takes its own
`flock` lock and redirects into a log file. Every path in the printed text is absolute and names
`backup_indramesh_docker.sh`. Install whichever form the host offers by hand. A systemd user timer
that must run without an active login session needs `loginctl enable-linger <user>`; WSL2 does not
always run systemd, which is what the cron line is for.

#### Restore

The command owns this sequence; no step of it is manual. It stops every service first, then starts
only `postgres` and `valkey` and waits for both to become healthy. It recreates the application
database empty and empties the `storage_data` volume, and it runs the repair chain as the `cutover`
service — queue, Alembic, plugin role, application role and grants, cache — before the rest of the
stack starts. The order is the shape's own: on Compose the backend migrates and seeds an empty
database when it starts, so nothing may start before the load and the repair chain have finished.
[Restoring a set](#restoring-a-set) describes the command and its two flags.

The `env` copy in the set is not the file the stack runs with: its two encryption-key lines carry a
custody marker, and both install paths refuse that marker rather than generate a fresh key that
would make the restored ciphertext unreadable. Put the key the set was taken under — and, while a
rotation is in flight, the previous one — back into your environment file from custody before the
stack starts; the fingerprints in the `MANIFEST` tell you which key that is.

#### After a restore

The restore finishes with a consistency check that reports how many object files have a missing blob, an orphan sweep, and a reindex. The reindex signs in as the administrator with the password from the target environment file; that value must be the password the administrator had when the set was taken, or the login fails and the restore ends red — update the environment file before the run, never skip the reindex. Search is derived state and is rebuilt, never restored; until the reindex has run, search answers from an index that does not match the restored data. The sweep honours the 24-hour grace window, so a very recent orphan waits for the next run.

The three steps are the command's own post-run: `python -m app.maintenance check-consistency --json`
(see [DEPLOYMENT.md § Consistency Sweep](./DEPLOYMENT.md#consistency-sweep)) reports the
`missing_blobs` count, the same verb with `--apply` runs the orphan sweep, and the reindex is
`POST /api/v1/search/reindex/all`, the route that enqueues the worker's `reindex_all_job`. The cache
needs no equivalent step: it refills from normal use.

### k3s

The k3s deployment builds the same set through the same kind of run:

```bash
./backup_indramesh_k8s.sh             # build one complete set
./backup_indramesh_k8s.sh --status    # report the newest set and the retention state
./backup_indramesh_k8s.sh --schedule  # print a timer and a cron line (installs nothing)
```

Every byte is streamed out of the cluster with `kubectl exec` onto the host, so nothing in the set
is owned by root. The script runs as you, against your own kubeconfig: `INDRAMESH_K3S_KUBECONFIG`,
default `~/.kube/config`. The variable is read before the repository's cluster library loads, so the
root-only default path is never used, and a missing or unreadable kubeconfig stops the run before any
file is written. Prepare it once, from a root shell on the host:

```bash
sudo install -m 600 -o "$USER" /etc/rancher/k3s/k3s.yaml "$HOME/.kube/config"
```

After that copy no run needs an elevated prefix: you own the kubeconfig, the set and the printed
timer. The operator variables are the same as on Compose (`BACKUP_DIR`, `BACKUP_ENV_FILE`,
`BACKUP_REMOTE`, `BACKUP_MAX_AGE_DAYS`, `BACKUP_MAX_COUNT`), with the same defaults, and they belong
in your environment, not in `.env`.

#### Scope of the k3s set

The set covers the database, the storage blobs, the plugin code, the TLS material and the redacted
environment copy — the same scope as Compose. Its `MANIFEST` records `backup_shape=k3s` and takes the
key fingerprint from the `indramesh-backend-auth` Secret, because that is the key the running backend
actually uses; `fernet_key_source` says `secret` in that case. An environment file that differs from
the Secret is recorded as `fernet_key_env_sha256` and reported in the run and in `--status` as a loud
warning without stopping the set — align the two before the next installer run.

The `tls/` directory holds the local CA root (`indramesh-ca-root`, from the `cert-manager` namespace)
when one exists, and an nginx certificate and key only when nginx mounts an operator-supplied TLS
Secret. The re-issuable leaf certificate cert-manager manages is not exported: `tls.nginx.source`
records `cert-manager-leaf` when that is what nginx mounts. Missing TLS material is a warning that
leaves the `tls.present` line false, never a failed run.

#### The CronJob stays the database-only safety net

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

`restore_indramesh_*` is the disaster recovery: it restores into an empty instance and is destructive by design. `scripts/k8s/verify_backup_restore.sh` stays the cheap, non-destructive sanity check of the CronJob's database archive; it does not restore the complete set and is not a release proof.

The CronJob writes database dumps only. The complete backup is the set the host script writes; the
CronJob stays as the database-only safety net for the case where the host run has not happened, and
it is not a substitute for the set.

#### Restore

The command owns this sequence here as well. It scales the backend and the worker to zero and
suspends the backup CronJob before anything is written, then loads the database, empties and refills
the storage claim, writes the plugin archive onto the plugins claim, and runs the repair chain and the
plugin runner as one-shot Jobs before the tier comes back. When it finishes it restores the exact
replica counts and the CronJob suspension state it found. A step that fails before the scale-back
leaves the tier at zero and the CronJob suspended, and the command prints the two scale commands that
undo that by hand — one per deployment, each with the count it read. A step that fails during or after
the scale-back says the tier is scaled back instead; the CronJob is only ever unsuspended when it was
running before the restore. The plugin archive is always extracted on Kubernetes — the claim, not a
checkout, is the installation's copy — through the committed copy Pod that is the only writable
mount, never through `kubectl cp` into a running application pod. [Restoring a set](#restoring-a-set)
describes the command and its two flags.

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

1. **Back up first.** Take a complete set with `./backup_indramesh_docker.sh` as described in
   [Backup and Restore](#backup-and-restore). A release can migrate the schema, and a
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
   The installer and `./rebuild_indramesh_docker.sh` pass today's date as the build argument
   `APK_REFRESH`, so the operating-system package upgrade in each image runs again instead of coming
   from the build cache. A bare `docker compose up -d --build` reuses that cached layer; prefix it
   with `APK_REFRESH="$(date -u +%Y%m%d)"` to pick up the current package security fixes.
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

1. **Back up first** — a complete set with `./backup_indramesh_k8s.sh`; the nightly CronJob dump
   alone is the database-only safety net, as described in
   [Backup and Restore](#backup-and-restore).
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
- **Keep the AEAD-only TLS suite list.** The bundled nginx offers the TLS 1.3 defaults plus an
  explicit TLS 1.2 list of AEAD suites (AES-GCM and CHACHA20-POLY1305 with ECDHE/DHE key exchange);
  there is no CBC suite and no anonymous suite. Replacing the certificate does not change the suite
  list, and no operator action is needed for it.
- **Enable HSTS only after a trusted certificate is in place.** HSTS ships **off**: the line in
  `nginx/hsts.conf` is a comment. When the installation serves a real trusted certificate, uncomment
  the one line `add_header Strict-Transport-Security "max-age=31536000" always;` (Compose) or set
  `apps.nginx.hsts.enabled: true` (the chart renders the snippet) and recreate the nginx container.
  The value deliberately carries no `includeSubDomains` and no `preload`. The edit is a local change
  of a tracked file, exactly like an edit of one of the files under `nginx/limits/prod/`; it survives
  an upgrade checkout because these files do not change upstream, and the installer's nginx recreate
  picks it up.
- **The shipped rate limits are production values.** nginx answers `429` beyond `api_limit 200r/m`
  with `burst=200`, `public_limit 1000r/m` with `burst=200`, and `login_limit 5r/m` with `burst=3`.
  The four files under `nginx/limits/prod/` are the single number source for the Compose shape; the
  nginx configs only include them, so an adjustment means editing those four files.
  On Kubernetes the same four files are rendered from `apps.nginx.limits.*` into the nginx
  ConfigMap and mounted at `/etc/nginx/limits` — no bind mounts, no second ConfigMap. HSTS is
  switched with `apps.nginx.hsts.enabled: true` (default `false`). The four chart values must be
  kept equal to `nginx/limits/prod/*.conf`; `tests/bootstrap/test_nginx_in_cluster.sh` fails on a
  drift between the two install shapes.
- **The object-file upload is bounded at 64 MiB at the edge.** nginx accepts a body of up to `64m`
  on the object-file `POST`; the handler's own byte counter stays the authoritative limit (default
  50 MB per file, administrator maximum 2048 MB). A larger per-file policy needs both the setting and
  this edge bound raised.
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

**Several administrators on heavy pages.** A single backend process can saturate when several users
open heavy admin pages (the schema settings and its translation check) at the same time: the
candidate count runs through the one process and lengthens every other request while it runs. If
more than one administrator works on these pages at once, raise `BACKEND_WORKERS` with
`./optimization.sh` (a second backend process removes the measured delay; four roughly double the
request throughput). The production default stays `BACKEND_WORKERS=1`; the structural fix that moves
the candidate count out of the web process is planned for 1.1.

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
max_connections = ceil(required × 5 / 4), clamped to 120–500
```

and `opt_pool_size` splits 60 % of that budget over `backend_workers + worker_count` processes, half
pool and half overflow, within `4`–`20`. The lower clamp of `120` is the floor the own Postgres image
applies on every start, so a proposal never falls below what the server runs with. For the proposed 3 ARQ workers and 4 backend processes that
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
  answered `503` with `Retry-After: 5` and one fixed detail. Every occurrence is counted **per
  backend process** — the counter and the rate-limited log line live in that process, and the access
  log and the Prometheus label carry the cross-process view. The log line is rate-limited to one per
  30 s under the stable marker `pool_timeout_503` (route, configured wait, pool state) — the response
  body and the log line carry no connection string, credentials or principal. `Retry-After: 5` is a
  retry hint, not a capacity promise: it stays `5` whatever `DB_POOL_TIMEOUT` is, so clients spread
  their retries instead of retrying in one bulk. The ARQ worker keeps waiting up to
  `WORKER_DB_POOL_TIMEOUT` (default 30 s), and the maintenance/cut-over entrypoint keeps waiting
  beside it through `MAINTENANCE_DB_POOL_TIMEOUT` (default 30 s) — a job or a cut-over step that
  waits for a connection must not be failed by an import burst.
- **Why the request-side default stays `5`.** Measured on 2026-12-01 on the 100k profile with the
  shipped pool (10 / overflow 20) and one backend process: the `mixed` load in four stages of 60 s
  (25, 50, 75 and 100 concurrent users, a pause of the configured wait between the stages), with
  `DB_POOL_TIMEOUT` at 5, 10, 20 and 30 s, two rounds each. No stage of any round reached the wait:
  no `503`, no `504`, no pool-timeout marker. Successful requests per second at 100 users were
  49.8 / 60.5 at 5 s, 58.5 / 60.3 at 10 s, 58.4 / 56.2 at 20 s and 60.4 / 62.8 at 30 s, and the
  p99 of the per-iteration latency (one iteration is one to five requests, so this is not a request
  p99) 10.8–13.6 s at every value; the whole-run request p99, which mixes all four stages and
  every response, stayed between 3.9 and 4.6 s. The spread between two rounds of one value is
  larger than the difference between the values, so `5` stays. The limit at that load is the
  backend process's CPU — one core fully used, PostgreSQL with headroom, at most 14 database
  connections active at once — not the pool: more concurrent users only lengthen the queue in the
  process, they do not empty the pool. The wait is a guard for a slow database (lock waits, a long
  delete), and `Retry-After` stays `5` for the reason above.
- **Four backend processes roughly double the request throughput.** In the same measurement shape
  with `BACKEND_WORKERS=4` (pool 10 / overflow 20 per process, `max_connections` raised to hold
  every pool), one round served about 107–112 successful requests per second from 25 to 75 users
  and 94 at 100 users, against about 41–50 and 55 with one process at the same 5 s wait, at about half the iteration
  p99 (7.7 s at 100 users). Four processes kept four cores busy and still never reached the pool.
  Raise the process count through `./optimization.sh --apply` so the pool and `max_connections`
  are derived for it.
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
  `max_connections = ceil(89 × 5/4) = 112`, raised to the floor `120`, pool 18 / overflow 18, and
  `2 × 2 × 18 + 15 + 1 + 13 = 101 ≤ 120`. The 331.4 after rounds did not need it: the shipped shape
  never timed out.
- **ARQ job results are not stored; the Task row is the outcome.** `keep_result` is `0`, so a
  finished index or remove job writes no `arq:result:` key and frees its job id immediately. The
  `Task` row (and the `index_outbox` row for index jobs) carries what happened; a job id is only
  deduplicated while it is queued or executing. This is why Valkey's key count and snapshot volume
  now follow the queue rather than a growing 24 h history of finished jobs.

The technique for bounding very large DENY sets is an open product decision (BACKLOG `PERF-DENY-01`),
not a configuration option: there is no cap, no sampling and no cross-request cache of decisions.
