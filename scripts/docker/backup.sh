#!/bin/bash
# scripts/docker/backup.sh — the Compose host script that owns one backup run
# (Phase 336, BAK-03, D-01/D-03/D-05..D-09/D-18/D-21/D-22).
#
# One run builds a complete, verified set under $BACKUP_DIR:
#   indramesh-<UTC-TS>/{database.dump,storage.tar.gz,plugins.tar.gz,env,MANIFEST,tls/}
# The set only appears under its final name after the database dump passed a
# full data read, both archives passed a listing check and every file hash
# recomputes; an interrupted run leaves .tmp-indramesh-<UTC-TS>/ behind as
# evidence and is never deleted or renamed automatically.
#
# The set primitives (is_complete_set, redact_env_copy, verify_set,
# retention_sweep_sets) live in deploy/helm/indramesh/backup.sh, the POSIX core
# the CronJob already embeds; this script sources it with BACKUP_SH_SOURCE_ONLY=1
# and adds only the Compose-specific steps. Operator surface (D-03): the
# environment variables BACKUP_DIR, BACKUP_REMOTE, BACKUP_ENV_FILE,
# BACKUP_MAX_AGE_DAYS, BACKUP_MAX_COUNT and exactly the verbs --status,
# --schedule.
#
# Every docker invocation runs from $ROOT with no -f/-p: a manual run from any
# working directory works, and `./test-env run` keeps its exported COMPOSE_FILE
# and COMPOSE_PROJECT_NAME in force. Every non-streaming `docker compose exec`
# carries </dev/null, because exec forwards stdin by default and a per-plugin
# query inside a while-read loop would otherwise swallow the remaining rows.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

# shellcheck source=scripts/docker/lib/common.sh
. "$SCRIPT_DIR/lib/common.sh"
# shellcheck source=scripts/lib/secrets.sh
. "$ROOT/scripts/lib/secrets.sh"
# shellcheck source=scripts/lib/backup_host.sh
. "$ROOT/scripts/lib/backup_host.sh"
# shellcheck source=deploy/helm/indramesh/backup.sh
BACKUP_SH_SOURCE_ONLY=1 . "$ROOT/deploy/helm/indramesh/backup.sh"

BACKUP_DIR="${BACKUP_DIR:-$HOME/indramesh-backups}"
BACKUP_ENV_FILE="${BACKUP_ENV_FILE:-$ROOT/.env}"
BACKUP_MAX_AGE_DAYS="${BACKUP_MAX_AGE_DAYS:-30}"
BACKUP_MAX_COUNT="${BACKUP_MAX_COUNT:-14}"

# WR-01/D-18: the two retention bounds are configuration input, never a guess.
# They are validated once, before a run reads them, so status_local and
# retention_sweep_sets always receive the same value and a typo can never prune:
# an invalid bound refuses the run instead of silently meaning "keep two".
validate_retention_inputs() {
  if ! retention_value_is_decimal "$BACKUP_MAX_AGE_DAYS"; then
    die "backup" "BACKUP_MAX_AGE_DAYS ($BACKUP_MAX_AGE_DAYS) is not a plain decimal number (no sign, no fraction, no leading zero — shell arithmetic would read 014 as octal) — refusing the run instead of pruning with a bound it cannot honour; leave it unset for the default 30 (D-18)"
  fi
  if ! retention_value_is_decimal "$BACKUP_MAX_COUNT"; then
    die "backup" "BACKUP_MAX_COUNT ($BACKUP_MAX_COUNT) is not a plain decimal number (no sign, no fraction, no leading zero — shell arithmetic would read 014 as octal) — refusing the run instead of pruning with a bound it cannot honour; leave it unset for the default 14 (D-18)"
  fi
}

# One fixed lock path for both host scripts and every context. A lock path is
# deliberately not derived from a session-dependent runtime directory: that
# variable is set in an interactive session and unset under cron, so a manual
# run and a cron run would take two different locks and both would proceed.
# The lock is local, never on the backup target (research Q4).
BACKUP_LOCK_DIR="$HOME/.cache/indramesh"
BACKUP_LOCK_FILE="$BACKUP_LOCK_DIR/backup.lock"

RUN_TMP=""
RUN_STARTED_EPOCH=0
started_at=""
metadata_read_at=""
ts=""
tmp=""
final=""
core_version=""
core_version_source=""
postgres_server_version_num=""
alembic_head=""
age_graph_count=0
plugin_rows_file=""
fernet_key_sha256=""
fernet_key_old_sha256=""
tls_present=false
tls_nginx_source=none
tls_ca_present=false
duration_database_dump=0
duration_full_read=0
duration_storage_tar=0
duration_plugins_tar=0

usage() {
  cat >&2 <<'EOF'
usage: backup_indramesh_docker.sh [--status | --schedule]

  (no argument)  build one complete, verified backup set
  --status       report the newest complete set and the retention state
  --schedule     print a systemd timer and a cron line (installs nothing)
EOF
}

# D-03: no argument runs a set. --status and --schedule are the only other
# accepted tokens, each accepted alone and nowhere in combination; anything else
# prints the usage block and exits 2 without invoking docker. A verb never
# returns into a run: main's work starts only after this function returns.
parse_args() {
  case "${1:-}" in
    "")
      [ "$#" -eq 0 ] || { usage; exit 2; }
      # WR-01: only a real run deletes, so only a real run refuses an invalid
      # bound. --status normalises the same value instead (D-17).
      validate_retention_inputs
      ;;
    --status)
      [ "$#" -eq 1 ] || { usage; exit 2; }
      if status_main; then
        exit 0
      fi
      exit 1
      ;;
    --schedule)
      [ "$#" -eq 1 ] || { usage; exit 2; }
      schedule_main
      exit 0
      ;;
    *)
      usage
      exit 2
      ;;
  esac
}

cleanup_run_tmp() {
  [ -n "${RUN_TMP:-}" ] || return 0
  case "$RUN_TMP" in
    "${TMPDIR:-/tmp}"/indramesh-backup.*) rm -r "$RUN_TMP" 2>/dev/null || true ;;
  esac
}

# D-22 / repo rule: never run Compose from a git worktree. In the main checkout
# --git-common-dir and --git-dir resolve to the same path; in a linked worktree
# --git-dir lives below --git-common-dir. A checkout without .git (an unpacked
# release archive) or a host without git is not a worktree and passes: both
# probes tolerate failure, so `set -e` cannot abort every such run.
assert_main_checkout() {
  local common gitdir
  common="$(git -C "$ROOT" rev-parse --git-common-dir 2>/dev/null || true)"
  gitdir="$(git -C "$ROOT" rev-parse --git-dir 2>/dev/null || true)"
  if [ -n "$common" ] && [ -n "$gitdir" ] && [ "$common" != "$gitdir" ]; then
    die "backup" "refusing to run from a git worktree ($ROOT) — run from the main checkout (git common dir: $common, git dir: $gitdir)"
  fi
}

# ---------------------------------------------------------------------------
# Operator verbs (BAK-07, D-03/D-16/D-17). Both are read-only by construction:
# neither takes the run lock, starts a container or writes a file. They are the
# complete flag surface and they are the only two.
# ---------------------------------------------------------------------------

# D-17: --status answers "when was the last good backup taken" from the
# filesystem and the manifests alone. status_local prints the block shared with
# the k3s script; this function adds the two Compose-side lines — the key
# fingerprint from the newest manifest (never a key value, T-336-09) and the
# off-node state through the shared renderer. The exit status distinguishes
# exactly one condition: no complete set at all. Every warning (key drift, a
# .tmp leftover, an uncopied newest set, a configured remote without a verified
# copy) leaves it at 0, and there is deliberately no age threshold — the
# monitoring owns that judgement.
status_main() {
  local newest fingerprint source
  # The same working directory a run uses, so a relative BACKUP_DIR resolves to
  # the same path in --status as in a run. cd writes nothing.
  cd "$ROOT"
  BACKUP_DIR="$(realpath -m "$BACKUP_DIR")"
  # WR-01: --status prints the same numbers a run would use, or the documented
  # default with a warning — never an invented third value.
  retention_bounds_normalized "$BACKUP_MAX_AGE_DAYS" "$BACKUP_MAX_COUNT"
  status_local "$BACKUP_DIR" "$RETENTION_AGE_DAYS" "$RETENTION_MAX_COUNT"
  newest="${BACKUP_STATUS_NEWEST:-}"
  if [ -n "$newest" ]; then
    fingerprint="$(set_manifest_value "$BACKUP_DIR/$newest/MANIFEST" fernet_key_sha256 || true)"
    source="$(set_manifest_value "$BACKUP_DIR/$newest/MANIFEST" fernet_key_source || true)"
    [ -n "$fingerprint" ] || fingerprint="not recorded"
    [ -n "$source" ] || source="unknown"
    echo "key: fernet_key_sha256=$fingerprint (source=$source)"
  else
    echo "key: not available (no complete set carries a fingerprint)"
  fi
  status_offsite_line "$BACKUP_DIR" "$newest"
  if [ "${BACKUP_STATUS_SETS:-0}" -gt 0 ]; then
    return 0
  fi
  echo "backup: ERROR: no complete backup set in $BACKUP_DIR — BACKUP_DIR is missing, unreadable, or holds no complete set (D-17)" >&2
  return 1
}

# D-16: --schedule prints both scheduling forms — a systemd user service plus
# timer and a crontab line — with absolute paths resolved from this checkout,
# and installs nothing. The worktree guard runs first: printed paths from a
# linked worktree would point into a directory that is deleted after the merge.
# The cron lock is $BACKUP_LOCK_DIR/backup.cron.lock, a second path: the run
# lock would be held by the wrapper and the script's own non-blocking flock
# would then refuse every scheduled run (research Q4, T-336-10).
schedule_main() {
  assert_main_checkout
  print_schedule \
    "$ROOT/backup_indramesh_docker.sh" \
    "$BACKUP_LOCK_DIR/backup.cron.lock" \
    "$BACKUP_LOCK_DIR/backup.log"
}

# Single runner: an advisory lock on one fixed local path. The parent directory
# is created with mode 700 first; the lock file names itself in the refusal.
acquire_lock() {
  mkdir -p "$BACKUP_LOCK_DIR"
  chmod 700 "$BACKUP_LOCK_DIR" 2>/dev/null || true
  exec 9>"$BACKUP_LOCK_FILE"
  flock -n 9 || die "backup" "another backup run holds the lock $BACKUP_LOCK_FILE — waiting is not supported; rerun after it has finished"
}

# The set carries credentials, so it must never live inside the checkout where
# one `git add` could reach it. Resolve both paths before comparing; create the
# directory with owner-only access.
preflight_backup_dir() {
  local root_abs dir_abs
  root_abs="$(realpath -m "$ROOT")"
  dir_abs="$(realpath -m "$BACKUP_DIR")"
  BACKUP_DIR="$dir_abs"
  case "$BACKUP_DIR/" in
    "$root_abs"/*)
      die "backup" "BACKUP_DIR ($BACKUP_DIR) lies inside the checkout ($root_abs) — the set carries credentials and must stay outside the repository"
      ;;
  esac
  mkdir -p "$BACKUP_DIR"
  chmod 700 "$BACKUP_DIR"
}

# D-22: the first lines of a run name the resolved Compose project and the
# checkout path, so a run is attributable even when COMPOSE_FILE or the project
# name came from the caller's environment.
print_context() {
  local project
  project="$(docker compose config </dev/null 2>/dev/null | sed -n 's/^name:[[:space:]]*//p' | sed -n '1p' || true)"
  [ -n "$project" ] || project="unknown"
  echo "backup: compose project: $project"
  echo "backup: checkout: $ROOT"
  echo "backup: backup dir: $BACKUP_DIR"
}

# Both services must be running before the first byte is written; an empty
# container id names the missing service.
assert_stack_running() {
  local container
  container="$(docker compose ps -q postgres </dev/null || true)"
  [ -n "$container" ] || die "backup" "the postgres service is not running (docker compose ps -q postgres is empty) — start the stack first"
  container="$(docker compose ps -q storage </dev/null || true)"
  [ -n "$container" ] || die "backup" "the storage service is not running (docker compose ps -q storage is empty) — start the stack first"
}

# One non-streaming exec: stdin is /dev/null so a query inside a loop never
# drains the loop's input.
compose_exec() {
  docker compose exec -T "$@" </dev/null
}

# Metadata is read before the dump (research Q8, Pitfall 13): a version read
# after the dump could describe a stack the archive does not contain. The
# plugin rows are enriched with each plugin's own alembic head here — this is
# the only producer of plugin.<name>.head. A table name is interpolated into
# SQL only after matching ^alembic_version_[a-z0-9_]+$ (research security V5);
# anything else is recorded as an empty head with a warning.
read_metadata() {
  local raw_rows p_name p_version p_table p_head table_sql
  metadata_read_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

  core_version="$(compose_exec backend python -c 'from app.version import __version__; print(__version__)' | tr -d '\r' | sed '/^$/d' | sed -n '$p' || true)"
  if [ -n "$core_version" ]; then
    core_version_source="running"
  else
    core_version="$(sed -n 's/^__version__[[:space:]]*=[[:space:]]*"\(.*\)".*/\1/p' "$ROOT/backend/app/version.py" 2>/dev/null | sed -n '1p' || true)"
    core_version_source="checkout"
  fi

  postgres_server_version_num="$(compose_exec postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "SHOW server_version_num"' | tr -d '\r' | sed '/^$/d' | sed -n '1p' || true)"
  alembic_head="$(compose_exec postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "SELECT version_num FROM alembic_version"' | tr -d '\r' | sed '/^$/d' | sed -n '1p' || true)"
  age_graph_count="$(compose_exec postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "SELECT count(*) FROM ag_catalog.ag_graph"' | tr -d '\r' | sed '/^$/d' | sed -n '1p' || true)"
  case "$age_graph_count" in
    ''|*[!0-9]*) age_graph_count=0 ;;
  esac

  RUN_TMP="$(mktemp -d "${TMPDIR:-/tmp}/indramesh-backup.XXXXXX")"
  plugin_rows_file="$RUN_TMP/plugin-rows"
  : > "$plugin_rows_file"
  compose_exec postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tA -F "|" -c "SELECT name, version, database_version_table FROM plugins ORDER BY name"' \
    | tr -d '\r' | sed '/^$/d' > "$RUN_TMP/plugin-rows.raw"
  while IFS='|' read -r p_name p_version p_table; do
    [ -n "$p_name" ] || continue
    # CR-02: a plugin name reaches `plugin.<name>.<field>=` manifest lines, so a
    # character outside [A-Za-z0-9._-] could forge or split those lines (a
    # newline in the row is enough). Such a row is skipped, never written.
    case "$p_name" in
      *[!A-Za-z0-9._-]*)
        echo "backup: WARNING: the plugins table reports a name outside [A-Za-z0-9._-] — the row is skipped and never written to the manifest" >&2
        continue
        ;;
    esac
    # A version reaches the same manifest line: an unexpected character is
    # recorded empty instead of being written verbatim.
    case "$p_version" in
      *[!A-Za-z0-9._+-]*)
        echo "backup: WARNING: plugin $p_name reports a version outside [A-Za-z0-9._+-] — recorded empty" >&2
        p_version=""
        ;;
    esac
    p_head=""
    # CR-02: the table name is interpolated into an SQL string that runs through
    # `sh -c` in the postgres container, so it must be exactly
    # ^alembic_version_[a-z0-9_]+$. A shell case glob with a trailing '*' is not
    # that check — it also accepts quotes, ';' and $( ). Here every character
    # must be [a-z0-9_], the prefix must match, and at least one character must
    # follow it; everything else records an empty head and is never queried.
    case "$p_table" in
      '')
        ;;
      *[!a-z0-9_]*)
        echo "backup: WARNING: plugin $p_name names a version table outside the alembic-version pattern — its head is recorded empty and never queried" >&2
        ;;
      alembic_version_?*)
        table_sql="psql -U \"\$POSTGRES_USER\" -d \"\$POSTGRES_DB\" -tAc 'SELECT version_num FROM \"$p_table\"'"
        p_head="$(compose_exec postgres sh -c "$table_sql" | tr -d '\r' | sed '/^$/d' | sed -n '1p' || true)"
        ;;
      *)
        echo "backup: WARNING: plugin $p_name names a version table outside the alembic-version pattern — its head is recorded empty and never queried" >&2
        ;;
    esac
    printf '%s|%s|%s\n' "$p_name" "$p_version" "$p_head" >> "$plugin_rows_file"
  done < "$RUN_TMP/plugin-rows.raw"
}

# The set name's UTC timestamp has no environment override: any variable that
# changed it would change set identity and therefore retention. The suite
# freezes time with a date stub on PATH instead. `mkdir` without -p is the
# race-proof collision guard behind the explicit final-name check.
create_set_dir() {
  ts="$(date -u +%Y%m%dT%H%M%SZ)"
  final="$BACKUP_DIR/indramesh-$ts"
  tmp="$BACKUP_DIR/.tmp-indramesh-$ts"
  if [ -e "$final" ]; then
    die "backup" "the final set name already exists: $final — an existing set is never overwritten; move it away or rerun in a later second"
  fi
  if ! ( umask 077; mkdir "$tmp" ); then
    die "backup" "could not create the temporary set directory $tmp — a leftover from an interrupted run is never deleted automatically; inspect it and move it away"
  fi
}

dump_database() {
  local stage_start
  stage_start="$(date -u +%s)"
  docker compose exec -T postgres sh -c 'pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"' </dev/null > "$tmp/database.dump"
  duration_database_dump=$(( $(date -u +%s) - stage_start ))
}

# BAK-03: the full data read is the gate, not a table-of-contents listing. It
# renders every data block into /dev/null inside the Postgres container; no
# -d/--dbname is ever passed beside -f. The archive reaches it on stdin, which
# is the only intentional stdin of the run.
full_data_read() {
  local stage_start
  stage_start="$(date -u +%s)"
  docker compose exec -T postgres pg_restore -f /dev/null < "$tmp/database.dump"
  duration_full_read=$(( $(date -u +%s) - stage_start ))
}

archive_storage() {
  local stage_start
  stage_start="$(date -u +%s)"
  docker compose exec -T storage tar czf - -C /data storage </dev/null > "$tmp/storage.tar.gz"
  tar tzf "$tmp/storage.tar.gz" >/dev/null
  duration_storage_tar=$(( $(date -u +%s) - stage_start ))
}

archive_plugins() {
  local stage_start
  stage_start="$(date -u +%s)"
  tar czf "$tmp/plugins.tar.gz" --exclude=__pycache__ --exclude='*.pyc' --exclude=node_modules -C "$ROOT/plugins" .
  tar tzf "$tmp/plugins.tar.gz" >/dev/null
  duration_plugins_tar=$(( $(date -u +%s) - stage_start ))
}

write_env_copy() {
  redact_env_copy "$BACKUP_ENV_FILE" "$tmp/env" "$BACKUP_ENV_REDACTED_MARKER" \
    || die "backup" "the env copy of $BACKUP_ENV_FILE could not be written — FERNET_KEY is missing or empty, a FERNET_KEY line cannot be read as one physical line (see the error above), or a key value survived the redaction; refusing a set that cannot name its key or would carry one (D-09/D-24)"
}

copy_tls() {
  tls_present=false
  tls_nginx_source=none
  tls_ca_present=false
  if [ -f "$ROOT/nginx/certs/server.crt" ] && [ -f "$ROOT/nginx/certs/server.key" ]; then
    mkdir "$tmp/tls"
    cp "$ROOT/nginx/certs/server.crt" "$tmp/tls/nginx.crt"
    cp "$ROOT/nginx/certs/server.key" "$tmp/tls/nginx.key"
    chmod 600 "$tmp/tls/nginx.key"
    tls_present=true
    tls_nginx_source="compose-certs"
  fi
}

hash_file() {
  sha256sum "$1" | awk '{print $1}'
}

file_size() {
  wc -c < "$1" | tr -d ' '
}

# The manifest is the last file written, as one final redirection: every hash
# is computed before MANIFEST exists, so no payload is hashed while a manifest
# for it is already present, and a half-written manifest cannot be left behind.
write_manifest() {
  local finished_at total sha_database sha_storage sha_plugins sha_env sha_tls_crt sha_tls_key
  local size_database size_storage size_plugins old_key rc
  finished_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  total=$(( $(date -u +%s) - RUN_STARTED_EPOCH ))

  sha_database="$(hash_file "$tmp/database.dump")"
  sha_storage="$(hash_file "$tmp/storage.tar.gz")"
  sha_plugins="$(hash_file "$tmp/plugins.tar.gz")"
  sha_env="$(hash_file "$tmp/env")"
  size_database="$(file_size "$tmp/database.dump")"
  size_storage="$(file_size "$tmp/storage.tar.gz")"
  size_plugins="$(file_size "$tmp/plugins.tar.gz")"

  # WR-07: the fingerprint must be the value the redactor actually used, read
  # through the same parser — never the SHA-256 of the empty string because the
  # active spelling was `export FERNET_KEY=…` or `FERNET_KEY = …`. An
  # unparseable value (a quote that does not close on the line, a backslash
  # continuation) refuses the run: a manifest that cannot name its key is worse
  # than no set.
  backup_env_key_required "$BACKUP_ENV_FILE" FERNET_KEY \
    "write a manifest whose key fingerprint would be empty; carry the value on one physical line and rerun"
  fernet_key_sha256="$(fingerprint_value "$BACKUP_ENV_KEY_VALUE")"
  rc=0
  backup_env_key "$BACKUP_ENV_FILE" FERNET_KEY_OLD || rc=$?
  case "$rc" in
    2) die "backup" "FERNET_KEY_OLD in $BACKUP_ENV_FILE is not a single-line assignment: $BACKUP_ENV_KEY_REASON — refusing to write a manifest that cannot fingerprint the old key; carry the value on one physical line and rerun (D-24)" ;;
    0) old_key="$BACKUP_ENV_KEY_VALUE" ;;
    *) old_key="" ;;
  esac
  fernet_key_old_sha256=""
  if [ -n "$old_key" ]; then
    fernet_key_old_sha256="$(fingerprint_value "$old_key")"
  fi

  if [ "$tls_present" = "true" ]; then
    sha_tls_crt="$(hash_file "$tmp/tls/nginx.crt")"
    sha_tls_key="$(hash_file "$tmp/tls/nginx.key")"
  fi

  {
    printf 'manifest_version=1\n'
    printf 'created_at=%s\n' "$finished_at"
    printf 'started_at=%s\n' "$started_at"
    printf 'finished_at=%s\n' "$finished_at"
    printf 'duration_seconds=%s\n' "$total"
    printf 'duration.database_dump=%s\n' "$duration_database_dump"
    printf 'duration.full_read=%s\n' "$duration_full_read"
    printf 'duration.storage_tar=%s\n' "$duration_storage_tar"
    printf 'duration.plugins_tar=%s\n' "$duration_plugins_tar"
    printf 'metadata_read_at=%s\n' "$metadata_read_at"
    printf 'core_version=%s\n' "$core_version"
    printf 'core_version_source=%s\n' "$core_version_source"
    printf 'postgres_server_version_num=%s\n' "$postgres_server_version_num"
    printf 'alembic_head=%s\n' "$alembic_head"
    plugin_manifest_lines "$tmp/plugins.tar.gz" "$plugin_rows_file"
    printf 'plugins.excludes=__pycache__,*.pyc,node_modules\n'
    printf 'age_graph_count=%s\n' "$age_graph_count"
    printf 'fernet_key_sha256=%s\n' "$fernet_key_sha256"
    if [ -n "$fernet_key_old_sha256" ]; then
      printf 'fernet_key_old_sha256=%s\n' "$fernet_key_old_sha256"
    fi
    printf 'fernet_key_source=env\n'
    printf 'tls.present=%s\n' "$tls_present"
    printf 'tls.nginx.source=%s\n' "$tls_nginx_source"
    printf 'tls.ca.present=%s\n' "$tls_ca_present"
    printf 'sha256.database.dump=%s\n' "$sha_database"
    printf 'sha256.storage.tar.gz=%s\n' "$sha_storage"
    printf 'sha256.plugins.tar.gz=%s\n' "$sha_plugins"
    printf 'sha256.env=%s\n' "$sha_env"
    if [ "$tls_present" = "true" ]; then
      printf 'sha256.tls.nginx.crt=%s\n' "$sha_tls_crt"
      printf 'sha256.tls.nginx.key=%s\n' "$sha_tls_key"
    fi
    printf 'size.database.dump=%s\n' "$size_database"
    printf 'size.storage.tar.gz=%s\n' "$size_storage"
    printf 'size.plugins.tar.gz=%s\n' "$size_plugins"
    printf 'verification=full-read,tar,sha256\n'
    printf 'backup_shape=compose\n'
  } > "$tmp/MANIFEST"
}

# ---------------------------------------------------------------------------
# Off-node copy (BAK-06, D-13..D-15, D-19, D-25).
#
# One encrypted, add-only copy of the finished set, verified byte-for-byte
# against the local files. `copy --immutable` never overwrites and never
# deletes; `cryptcheck` proves the remote bytes match the local set. The only
# rclone subcommands the script can issue are listremotes, config show, copy
# and cryptcheck — no sync, delete, purge or move anywhere.
# ---------------------------------------------------------------------------

# offsite_launcher <rclone args...> — one rclone invocation inside the
# backup-offsite service. The maintenance profile is mandatory (the service
# declares it), -T disables TTY allocation, --no-deps never touches the running
# stack and --rm removes the one-shot container. Mounts are a bash array, never
# one string with embedded spaces: the backup dir is always read-only, the
# rclone config is a file mount and the crypt remote's local backend root (when
# it wraps one) stays writable because the encrypted files land there.
offsite_launcher() {
  local -a mounts
  mounts=(-v "$BACKUP_DIR:/backups:ro")
  if [ -n "${OFFSITE_CONFIG:-}" ]; then
    mounts+=(-v "$OFFSITE_CONFIG:/config/rclone/rclone.conf:ro")
  fi
  if [ -n "${OFFSITE_LOCAL_ROOT:-}" ]; then
    mounts+=(-v "$OFFSITE_LOCAL_ROOT:$OFFSITE_LOCAL_ROOT")
  fi
  # D-13: the service runs as the operator. UID is not exported in bash and GID
  # does not exist, so the two Compose variables are exported here instead of
  # relying on ${UID}/${GID}.
  BACKUP_UID="$(id -u)"
  BACKUP_GID="$(id -g)"
  export BACKUP_UID BACKUP_GID
  docker compose --profile maintenance run -T --no-deps --rm "${mounts[@]}" backup-offsite "$@"
}

# offsite_copy <set-name> — returns 0 when the copy is verified, 2 when no
# remote is configured (D-15: not a fault, no container starts), 1 when
# validation, the local re-verification, the copy or cryptcheck failed. A
# failure never deletes, moves or alters the local set and never updates
# .offsite-last; main stops the run before retention (D-28).
offsite_copy() {
  local set="${1:?offsite_copy: set name required}" validate_status=0
  OFFSITE_CONFIG=""
  OFFSITE_LOCAL_ROOT=""
  OFFSITE_TARGET=""
  offsite_validate offsite_launcher "$ROOT" "$set" || validate_status=$?
  case "$validate_status" in
    0) ;;
    2) return 2 ;;
    *) return 1 ;;
  esac

  # Research verification matrix #7: the local set is re-verified before it
  # leaves the host, so corruption between manifest and copy is caught here.
  if ! verify_set "$BACKUP_DIR/$set"; then
    echo "backup: ERROR: the local set $BACKUP_DIR/$set failed its own verification before the off-node copy — nothing was copied and retention is suspended for this run" >&2
    return 1
  fi

  if ! offsite_launcher copy --immutable "/backups/$set" "$OFFSITE_TARGET"; then
    echo "backup: ERROR: the off-node copy of $set to $OFFSITE_TARGET failed — the local set remains complete and retention is suspended for this run" >&2
    return 1
  fi

  if ! offsite_launcher cryptcheck "/backups/$set" "$OFFSITE_TARGET"; then
    echo "backup: ERROR: cryptcheck reports that the remote copy of $set does not match the local set — .offsite-last is not updated and retention is suspended for this run" >&2
    return 1
  fi

  if ! write_offsite_state "$BACKUP_DIR" "$set"; then
    echo "backup: ERROR: the off-node copy verified but .offsite-last could not be written in $BACKUP_DIR — retention is suspended for this run" >&2
    return 1
  fi
  echo "backup: off-node copy verified: $OFFSITE_TARGET"
  return 0
}

# D-08: database first, then the storage tar, never paused. The off-node copy
# runs after the rename; retention is the last statement and only skipped=2 and
# verified=0 reach it — a failed off-node run exits non-zero first (D-15/D-28),
# so the run that could not prove the remote copy deletes nothing locally.
main() {
  parse_args "$@"
  assert_main_checkout
  # Every docker call runs from the checkout, so `docker compose` finds its
  # project file without -f/-p and the caller's working directory is irrelevant.
  cd "$ROOT"
  acquire_lock
  preflight_backup_dir
  print_context
  assert_stack_running

  trap cleanup_run_tmp EXIT
  RUN_STARTED_EPOCH="$(date -u +%s)"
  started_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

  read_metadata
  create_set_dir
  dump_database
  full_data_read
  archive_storage
  archive_plugins
  write_env_copy
  copy_tls
  write_manifest

  verify_set "$tmp" || die "backup" "the set failed its own hash verification before the rename — the temporary directory was left in place: $tmp"
  # WR-02: the final name was checked when the temporary directory was created,
  # minutes before this rename; a foreign process (or a second host backing up
  # into the same shared BACKUP_DIR) can claim it in between. A plain `mv`
  # would then move the set *inside* that directory and still report success.
  # Re-check here and use -T (GNU coreutils; both host scripts are Linux/bash)
  # so the rename fails instead of nesting.
  if [ -e "$final" ]; then
    die "backup" "the final set name appeared while the set was being built: $final — refusing to rename; the temporary set is kept as evidence: $tmp"
  fi
  mv -T "$tmp" "$final" || die "backup" "could not rename $tmp to $final (the final name may have appeared concurrently) — the temporary set is kept as evidence"
  # Never report success for a set that does not verify under its final name.
  verify_set "$final" || die "backup" "the set failed its own verification under its final name: $final — the run is not reported as complete"
  echo "backup: complete set written to $final"

  offsite_status=0
  offsite_copy "indramesh-$ts" || offsite_status=$?
  case "$offsite_status" in
    0|2) ;;
    *)
      die "backup" "the run stops before retention because the off-node copy did not verify — the local set $final is complete and untouched (D-15/D-28)"
      ;;
  esac

  retention_sweep_sets "$BACKUP_DIR" "$BACKUP_MAX_AGE_DAYS" "$BACKUP_MAX_COUNT"
}

main "$@"
