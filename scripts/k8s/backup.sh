#!/bin/bash
# scripts/k8s/backup.sh — the k3s host script that owns one backup run
# (Phase 336, BAK-04, D-01/D-02/D-04/D-05..D-11/D-13/D-18/D-21/D-23).
#
# One run builds the same complete, verified set the Compose script builds:
#   indramesh-<UTC-TS>/{database.dump,storage.tar.gz,plugins.tar.gz,env,MANIFEST,tls/}
# The transport differs: every byte is streamed from the pod to this host
# through `kubectl exec`, so no file under $BACKUP_DIR is owned by root. The
# set primitives (is_complete_set, redact_env_copy, verify_set,
# retention_sweep_sets, status_local, print_schedule) live in
# deploy/helm/indramesh/backup.sh, the POSIX core the CronJob already embeds;
# this script sources it with BACKUP_SH_SOURCE_ONLY=1 and adds only the k3s
# steps. The in-cluster CronJob is neither read nor triggered and stays
# byte-unchanged (BAK-04).
#
# The script runs as the operator who called it against the operator's own
# kubeconfig: no privilege escalation anywhere, no root-owned file in the set.
# Operator surface (D-03): the environment variables BACKUP_DIR, BACKUP_REMOTE,
# BACKUP_ENV_FILE, BACKUP_MAX_AGE_DAYS, BACKUP_MAX_COUNT and exactly the verbs
# --status, --schedule.
#
# A Kubernetes Secret value is read to be hashed, never to be stored or
# printed: only its SHA-256 fingerprint reaches the manifest or a log line
# (D-11, T-336-13).
set -euo pipefail

# D-04: the operator's own kubeconfig. This assignment must stay ahead of the
# common.sh source line below — that library resolves K3S_KUBECONFIG from this
# variable at source time and otherwise falls back to the root-only
# /etc/rancher/k3s/k3s.yaml default, which this script never uses.
INDRAMESH_K3S_KUBECONFIG="${INDRAMESH_K3S_KUBECONFIG:-$HOME/.kube/config}"
export INDRAMESH_K3S_KUBECONFIG

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

# shellcheck source=scripts/k8s/lib/common.sh
. "$SCRIPT_DIR/lib/common.sh"
# shellcheck source=scripts/lib/secrets.sh
. "$ROOT/scripts/lib/secrets.sh"
# shellcheck source=scripts/lib/backup_host.sh
. "$ROOT/scripts/lib/backup_host.sh"
# shellcheck source=deploy/helm/indramesh/backup.sh
BACKUP_SH_SOURCE_ONLY=1 . "$ROOT/deploy/helm/indramesh/backup.sh"

K3S_NAMESPACE="indramesh"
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

# D-13/D-19: the same digest-pinned rclone image the Compose shape declares in
# docker-compose.yml (`backup-offsite`). The string is duplicated deliberately:
# a digest bump must move both places, and the suite asserts the two strings
# are identical so they cannot drift apart silently.
OFFSITE_IMAGE="rclone/rclone:1.76.1@sha256:62dae32d3bf7a5d665b6bdb184ae8a154f94a4ef3481de0172d9f25768166134"

# One fixed lock path for both host scripts and every context (same path as
# scripts/docker/backup.sh). Never derived from XDG_RUNTIME_DIR: that variable
# is set interactively and unset under cron, so two contexts would take two
# different locks and both would proceed.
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
fernet_key_env_sha256=""
fernet_key_source=""
tls_present=false
tls_nginx_source=none
tls_ca_present=false
duration_database_dump=0
duration_full_read=0
duration_storage_tar=0
duration_plugins_tar=0

usage() {
  cat >&2 <<'EOF'
usage: backup_indramesh_k8s.sh [--status | --schedule]

  (no argument)  build one complete, verified backup set from the k3s cluster
  --status       report the newest complete set and the key comparison
  --schedule     print a systemd timer and a cron line (installs nothing)
EOF
}

# D-03: no argument runs a set. --status and --schedule are the only other
# accepted tokens, each accepted alone and nowhere in combination; anything else
# prints the usage block and exits 2 without touching the cluster.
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

# D-04: a missing or unreadable kubeconfig aborts before any file is written,
# naming the path and the documented copy step. The message never suggests a
# privilege-escalating prefix: the copy is a one-time root action on the host,
# every later run is the operator's own.
preflight_kubeconfig() {
  if [ ! -r "$K3S_KUBECONFIG" ]; then
    die "backup" "the kubeconfig $K3S_KUBECONFIG is missing or unreadable — copy the root-only /etc/rancher/k3s/k3s.yaml to that path from a root shell once and set mode 600, or point INDRAMESH_K3S_KUBECONFIG at your own kubeconfig (D-04)"
  fi
}

# The same worktree rule as the Compose script: --schedule prints absolute
# paths, and paths from a linked worktree dangle after the merge. A checkout
# without .git or a host without git is not a worktree and passes.
assert_main_checkout() {
  local common gitdir
  common="$(git -C "$ROOT" rev-parse --git-common-dir 2>/dev/null || true)"
  gitdir="$(git -C "$ROOT" rev-parse --git-dir 2>/dev/null || true)"
  if [ -n "$common" ] && [ -n "$gitdir" ] && [ "$common" != "$gitdir" ]; then
    die "backup" "refusing to print schedule paths from a git worktree ($ROOT) — run from the main checkout (git common dir: $common, git dir: $gitdir)"
  fi
}

# ---------------------------------------------------------------------------
# kubectl access. Every call is the operator's own read/write-less exec against
# the namespace; no call escalates and no call carries a value read from a
# Secret in its argv.
# ---------------------------------------------------------------------------

kubectl_run() {  # kubectl_run <args...> — kubectl against the operator kubeconfig
  kubectl --kubeconfig "$K3S_KUBECONFIG" -n "$K3S_NAMESPACE" "$@"
}

# The non-streaming form: stdin is /dev/null, so a query inside a while-read
# loop never drains the loop's input.
kubectl_exec() {
  kubectl_run exec "$@" </dev/null
}

# jsonpath_data_key <key> — the bracket form of one Secret data key, escaped by
# the shared helper so a key containing a dot (tls.crt) is read literally.
jsonpath_data_key() {
  printf "{.data['%s']}" "$(_jsonpath_escape_key "$1")"
}

# read_secret_b64 <secret> <key> — echo the base64 data value, empty when the
# Secret or the key is absent or unreadable. Never prints anything else.
read_secret_b64() {
  local secret="$1" key="$2" expr
  expr="$(jsonpath_data_key "$key")"
  kubectl_run get secret "$secret" -o "jsonpath=$expr" </dev/null 2>/dev/null | tr -d '\r' || true
}

# read_secret_value <secret> <key> — the decoded value, empty when absent. The
# value lives in a shell variable only; its bytes are hashed in-process.
read_secret_value() {
  local b64
  b64="$(read_secret_b64 "$1" "$2")"
  [ -n "$b64" ] || return 0
  printf '%s' "$b64" | base64 -d 2>/dev/null || true
}

# read_ca_b64 <key> — one data key of the cert-manager CA root. A separate
# reader because that Secret lives in the cert-manager namespace, not the
# application one.
read_ca_b64() {
  local expr
  expr="$(jsonpath_data_key "$1")"
  kubectl --kubeconfig "$K3S_KUBECONFIG" -n cert-manager get secret indramesh-ca-root -o "jsonpath=$expr" </dev/null 2>/dev/null | tr -d '\r' || true
}

# ---------------------------------------------------------------------------
# Operator verbs (BAK-07, D-03/D-16/D-17). Both are read-only: neither takes
# the run lock, starts a pod or writes a file. --status reads pod-free data
# only (`get`), so a degraded or absent cluster degrades one line and never the
# exit status (D-17).
# ---------------------------------------------------------------------------

# D-11: the Secret comparison. `env matches indramesh-backend-auth` or a loud
# warning naming both fingerprints; an unreadable kubeconfig or an unreadable
# Secret degrades this one line to a warning. The exit status of --status is
# untouched (non-zero only when no complete set exists).
status_secret_comparison() {
  local env_value secret_value env_fp secret_fp rc
  if [ ! -r "$K3S_KUBECONFIG" ]; then
    echo "key: WARNING: kubeconfig $K3S_KUBECONFIG is missing or unreadable — the FERNET_KEY comparison against indramesh-backend-auth is skipped"
    return 0
  fi
  # WR-07: read the .env side through the ONE parser. `export FERNET_KEY=…` and
  # `FERNET_KEY = …` must compare as values, not be reported as "carries no
  # FERNET_KEY"; an unparseable assignment is reported as such, never as a
  # missing key, and never as a valid fingerprint. --status keeps its exit rule
  # (D-17): this line is informational only.
  env_value=""
  rc=0
  backup_env_key "$BACKUP_ENV_FILE" FERNET_KEY || rc=$?
  if [ "$rc" -eq 2 ]; then
    echo "key: WARNING: FERNET_KEY in $BACKUP_ENV_FILE is not a single-line assignment: $BACKUP_ENV_KEY_REASON — the env/Secret comparison is skipped"
    return 0
  fi
  if [ "$rc" -eq 0 ]; then env_value="$BACKUP_ENV_KEY_VALUE"; fi
  secret_value="$(read_secret_value indramesh-backend-auth FERNET_KEY)"
  if [ -z "$secret_value" ]; then
    echo "key: WARNING: FERNET_KEY could not be read from indramesh-backend-auth — the env/Secret comparison is skipped"
    return 0
  fi
  if [ -z "$env_value" ]; then
    echo "key: WARNING: $BACKUP_ENV_FILE carries no FERNET_KEY — cannot compare it with indramesh-backend-auth"
    return 0
  fi
  env_fp="$(fingerprint_value "$env_value")"
  secret_fp="$(fingerprint_value "$secret_value")"
  if [ "$env_fp" = "$secret_fp" ]; then
    echo "key: env matches indramesh-backend-auth"
  else
    echo "key: WARNING: env differs (env=$env_fp secret=$secret_fp) — the set records the Secret fingerprint; align .env and the Secret before the next installer run (D-11)"
  fi
  return 0
}

# D-17: the shared status block, the key line, the k3s Secret comparison and
# the shared off-node line. Exit 0 whenever at least one complete set exists.
status_main() {
  local newest fingerprint source
  # The same working directory a run uses, so a relative BACKUP_DIR resolves
  # the same way in --status as in a run. cd writes nothing.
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
  status_secret_comparison
  status_offsite_line "$BACKUP_DIR" "$newest"
  if [ "${BACKUP_STATUS_SETS:-0}" -gt 0 ]; then
    return 0
  fi
  echo "backup: ERROR: no complete backup set in $BACKUP_DIR — BACKUP_DIR is missing, unreadable, or holds no complete set (D-17)" >&2
  return 1
}

# D-16: both scheduling forms printed through the shared printer, naming the
# public k3s wrapper and carrying the kubeconfig in the [Service] block. The
# lock is the second cron path, never the script's own run lock.
schedule_main() {
  assert_main_checkout
  print_schedule \
    "$ROOT/backup_indramesh_k8s.sh" \
    "$BACKUP_LOCK_DIR/backup.cron.lock" \
    "$BACKUP_LOCK_DIR/backup.log" \
    "Environment=INDRAMESH_K3S_KUBECONFIG=%h/.kube/config"
}

# Single runner: an advisory lock on one fixed local path, same file the
# Compose script uses.
acquire_lock() {
  mkdir -p "$BACKUP_LOCK_DIR"
  chmod 700 "$BACKUP_LOCK_DIR" 2>/dev/null || true
  exec 9>"$BACKUP_LOCK_FILE"
  flock -n 9 || die "backup" "another backup run holds the lock $BACKUP_LOCK_FILE — waiting is not supported; rerun after it has finished"
}

# The set carries credentials, so it must never live inside the checkout where
# one `git add` could reach it. Create the directory with owner-only access.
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

print_context() {
  echo "backup: kubeconfig: $K3S_KUBECONFIG"
  echo "backup: checkout: $ROOT"
  echo "backup: backup dir: $BACKUP_DIR"
}

# Metadata is read before the dump (research Q8, Pitfall 13): a version read
# after the dump could describe a stack the archive does not contain. The
# plugin rows are enriched with each plugin's own alembic head here — the only
# producer of plugin.<name>.head. A table name is interpolated into SQL only
# after matching ^alembic_version_[a-z0-9_]+$; anything else records an empty
# head plus a warning and is never queried.
read_metadata() {
  local raw_rows p_name p_version p_table p_head table_sql
  metadata_read_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

  core_version="$(kubectl_exec deploy/indramesh-backend -- python -c 'from app.version import __version__; print(__version__)' 2>/dev/null | tr -d '\r' | sed '/^$/d' | sed -n '$p' || true)"
  if [ -n "$core_version" ]; then
    core_version_source="running"
  else
    core_version="$(sed -n 's/^__version__[[:space:]]*=[[:space:]]*"\(.*\)".*/\1/p' "$ROOT/backend/app/version.py" 2>/dev/null | sed -n '1p' || true)"
    core_version_source="checkout"
  fi

  # WR-06: no 2>/dev/null and no `|| true` on these three reads. A psql that
  # cannot answer (AGE/ag_catalog absent, a missing table, an auth error) must
  # abort the run with psql's own message on stderr — an empty metadata line in
  # the manifest, or an abort with no explanation, are both worse. Only the
  # core_version read above keeps its deliberate `|| true`: it has a documented
  # checkout fallback.
  postgres_server_version_num="$(kubectl_exec postgres-0 -- sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "SHOW server_version_num"' | tr -d '\r' | sed '/^$/d' | sed -n '1p')"
  alembic_head="$(kubectl_exec postgres-0 -- sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "SELECT version_num FROM alembic_version"' | tr -d '\r' | sed '/^$/d' | sed -n '1p')"
  age_graph_count="$(kubectl_exec postgres-0 -- sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "SELECT count(*) FROM ag_catalog.ag_graph"' | tr -d '\r' | sed '/^$/d' | sed -n '1p')"
  case "$age_graph_count" in
    ''|*[!0-9]*) age_graph_count=0 ;;
  esac

  RUN_TMP="$(mktemp -d "${TMPDIR:-/tmp}/indramesh-backup.XXXXXX")"
  plugin_rows_file="$RUN_TMP/plugin-rows"
  : > "$plugin_rows_file"
  # Same rule as the three reads above: the plugin table read is fatal as it
  # was, but its error text is no longer discarded.
  kubectl_exec postgres-0 -- sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tA -F "|" -c "SELECT name, version, database_version_table FROM plugins ORDER BY name"' \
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
    # `sh -c` in the postgres pod, so it must be exactly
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
        p_head="$(kubectl_exec postgres-0 -- sh -c "$table_sql" 2>/dev/null | tr -d '\r' | sed '/^$/d' | sed -n '1p' || true)"
        ;;
      *)
        echo "backup: WARNING: plugin $p_name names a version table outside the alembic-version pattern — its head is recorded empty and never queried" >&2
        ;;
    esac
    printf '%s|%s|%s\n' "$p_name" "$p_version" "$p_head" >> "$plugin_rows_file"
  done < "$RUN_TMP/plugin-rows.raw"
}

# The set name's UTC timestamp has no environment override: any variable that
# changed it would change set identity and therefore retention. `mkdir` without
# -p is the race-proof collision guard behind the explicit final-name check.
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
  kubectl_exec postgres-0 -- sh -c 'pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"' > "$tmp/database.dump"
  duration_database_dump=$(( $(date -u +%s) - stage_start ))
}

# BAK-03: the full data read is the gate, not a table-of-contents listing. It
# renders every data block into /dev/null inside the Postgres pod; no
# -d/--dbname is ever passed beside -f. The archive reaches it on stdin, which
# is the only intentional stdin of the run — hence `exec -i`, never a TTY.
full_data_read() {
  local stage_start
  stage_start="$(date -u +%s)"
  kubectl_run exec -i postgres-0 -- pg_restore -f /dev/null < "$tmp/database.dump"
  duration_full_read=$(( $(date -u +%s) - stage_start ))
}

archive_storage() {
  local stage_start
  stage_start="$(date -u +%s)"
  kubectl_exec storage-0 -- tar czf - -C /data storage > "$tmp/storage.tar.gz"
  tar tzf "$tmp/storage.tar.gz" >/dev/null
  duration_storage_tar=$(( $(date -u +%s) - stage_start ))
}

# D-26: the installed plugin tree from the backend pod, where the plugins PVC is
# already mounted read-only. `tar` runs without -h, so a symlink is archived as
# a symlink and never pulls its target into the set (T-336-14). Build caches
# stay out.
archive_plugins() {
  local stage_start
  stage_start="$(date -u +%s)"
  kubectl_exec deploy/indramesh-backend -- tar czf - --exclude=__pycache__ --exclude='*.pyc' --exclude=node_modules -C /opt/indramesh/plugins . > "$tmp/plugins.tar.gz"
  tar tzf "$tmp/plugins.tar.gz" >/dev/null
  duration_plugins_tar=$(( $(date -u +%s) - stage_start ))
}

write_env_copy() {
  redact_env_copy "$BACKUP_ENV_FILE" "$tmp/env" "$BACKUP_ENV_REDACTED_MARKER" \
    || die "backup" "the env copy of $BACKUP_ENV_FILE could not be written — FERNET_KEY is missing or empty, a FERNET_KEY line cannot be read as one physical line (see the error above), or a key value survived the redaction; refusing a set that cannot name its key or would carry one (D-09/D-24)"
}

# D-07 (corrected in the plan review 2026-12-02): read the Secret nginx
# actually mounts. The cert-manager leaf `indramesh-local-tls` is re-issuable
# from the CA and is never read or exported; the superseded installer Secret
# `indramesh-nginx-tls` (not created since Phase 259) is never read either.
# Any other name is an operator-owned certificate and is exported. An absent
# nginx Deployment records `tls.nginx.source=none`. The CA root in the
# cert-manager namespace is exported whenever present. Missing certificate
# material is a warning, never an abort: the set is complete without it.
copy_tls() {
  local secret crt_b64 key_b64 ca_crt ca_key ca_bundle
  tls_present=false
  tls_nginx_source=none
  tls_ca_present=false

  secret="$(kubectl_run get deploy nginx -o 'jsonpath={.spec.template.spec.volumes[?(@.name=="nginx-certs")].secret.secretName}' </dev/null 2>/dev/null | tr -d '\r' || true)"
  case "$secret" in
    "")
      tls_nginx_source=none
      ;;
    indramesh-local-tls)
      # The chart default since Phase 259: a leaf the CA re-issues on restore.
      tls_nginx_source=cert-manager-leaf
      ;;
    *)
      crt_b64="$(read_secret_b64 "$secret" tls.crt)"
      key_b64="$(read_secret_b64 "$secret" tls.key)"
      if [ -n "$crt_b64" ] && [ -n "$key_b64" ]; then
        [ -d "$tmp/tls" ] || mkdir "$tmp/tls"
        printf '%s' "$crt_b64" | base64 -d > "$tmp/tls/nginx.crt"
        printf '%s' "$key_b64" | base64 -d > "$tmp/tls/nginx.key"
        chmod 600 "$tmp/tls/nginx.key"
        tls_present=true
        tls_nginx_source="k8s-secret:$secret"
      else
        echo "backup: WARNING: the operator TLS Secret $secret could not be read — no nginx certificate is exported (tls.nginx.source=none)" >&2
        tls_nginx_source=none
      fi
      ;;
  esac

  ca_crt="$(read_ca_b64 tls.crt)"
  if [ -z "$ca_crt" ]; then
    echo "backup: WARNING: the cert-manager CA Secret indramesh-ca-root was not found in the cert-manager namespace — tls.ca.present=false (D-07)" >&2
  else
    [ -d "$tmp/tls" ] || mkdir "$tmp/tls"
    printf '%s' "$ca_crt" | base64 -d > "$tmp/tls/ca.crt"
    ca_key="$(read_ca_b64 tls.key)"
    if [ -n "$ca_key" ]; then
      printf '%s' "$ca_key" | base64 -d > "$tmp/tls/ca.key"
      chmod 600 "$tmp/tls/ca.key"
    fi
    ca_bundle="$(read_ca_b64 ca.crt)"
    if [ -n "$ca_bundle" ]; then
      printf '%s' "$ca_bundle" | base64 -d > "$tmp/tls/ca-bundle.crt"
    fi
    tls_present=true
    tls_ca_present=true
  fi
}

hash_file() {
  sha256sum "$1" | awk '{print $1}'
}

file_size() {
  wc -c < "$1" | tr -d ' '
}

# D-11: the Secret fingerprint is the manifest's key truth. A differing .env
# fingerprint is recorded as fernet_key_env_sha256 with one loud warning — the
# run continues and the set is built. An unreadable Secret falls back to the
# .env fingerprint with fernet_key_source=env, again without aborting. Only
# fingerprints are written; no value and no base64 form ever leaves the
# process (T-336-13).
write_manifest() {
  local finished_at total sha_database sha_storage sha_plugins sha_env
  local sha_tls_nginx_crt sha_tls_nginx_key sha_tls_ca_crt sha_tls_ca_key sha_tls_ca_bundle
  local size_database size_storage size_plugins
  local secret_key env_key secret_old env_fp env_old rc
  finished_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  total=$(( $(date -u +%s) - RUN_STARTED_EPOCH ))

  sha_database="$(hash_file "$tmp/database.dump")"
  sha_storage="$(hash_file "$tmp/storage.tar.gz")"
  sha_plugins="$(hash_file "$tmp/plugins.tar.gz")"
  sha_env="$(hash_file "$tmp/env")"
  size_database="$(file_size "$tmp/database.dump")"
  size_storage="$(file_size "$tmp/storage.tar.gz")"
  size_plugins="$(file_size "$tmp/plugins.tar.gz")"

  # WR-07: the .env side of every comparison is read through the ONE parser.
  # `export FERNET_KEY=…` and `FERNET_KEY = …` are valid Compose spellings and
  # must yield the real value here, not an empty string that hashes to
  # e3b0c442…; an unparseable value refuses the manifest.
  env_key=""
  rc=0
  backup_env_key "$BACKUP_ENV_FILE" FERNET_KEY || rc=$?
  if [ "$rc" -eq 2 ]; then
    die "backup" "FERNET_KEY in $BACKUP_ENV_FILE is not a single-line assignment: $BACKUP_ENV_KEY_REASON — refusing to write a manifest that cannot name the key; carry the value on one physical line and rerun (D-11)"
  fi
  if [ "$rc" -eq 0 ]; then env_key="$BACKUP_ENV_KEY_VALUE"; fi

  env_old=""
  rc=0
  backup_env_key "$BACKUP_ENV_FILE" FERNET_KEY_OLD || rc=$?
  if [ "$rc" -eq 2 ]; then
    die "backup" "FERNET_KEY_OLD in $BACKUP_ENV_FILE is not a single-line assignment: $BACKUP_ENV_KEY_REASON — refusing to write a manifest that cannot fingerprint the old key; carry the value on one physical line and rerun (D-24)"
  fi
  if [ "$rc" -eq 0 ]; then env_old="$BACKUP_ENV_KEY_VALUE"; fi

  secret_key="$(read_secret_value indramesh-backend-auth FERNET_KEY)"
  fernet_key_env_sha256=""
  fernet_key_old_sha256=""
  if [ -n "$secret_key" ]; then
    fernet_key_sha256="$(fingerprint_value "$secret_key")"
    fernet_key_source="secret"
    if [ -n "$env_key" ]; then
      env_fp="$(fingerprint_value "$env_key")"
      if [ "$env_fp" != "$fernet_key_sha256" ]; then
        fernet_key_env_sha256="$env_fp"
        echo "backup: WARNING: FERNET_KEY in $BACKUP_ENV_FILE differs from indramesh-backend-auth (env=$env_fp secret=$fernet_key_sha256) — the set records the Secret fingerprint; align .env and the Secret before the next installer run (D-11)" >&2
      fi
    fi
    secret_old="$(read_secret_value indramesh-backend-auth FERNET_KEY_OLD)"
  else
    echo "backup: WARNING: FERNET_KEY could not be read from indramesh-backend-auth — the manifest records the .env fingerprint (fernet_key_source=env) (D-11)" >&2
    # The redactor already refused an absent/empty/unparseable FERNET_KEY, so
    # this is belt and braces: never fingerprint the empty string.
    [ -n "$env_key" ] \
      || die "backup" "FERNET_KEY is missing or empty in $BACKUP_ENV_FILE and indramesh-backend-auth could not be read — refusing to record the fingerprint of an empty value (D-11/WR-07)"
    fernet_key_sha256="$(fingerprint_value "$env_key")"
    fernet_key_source="env"
    secret_old="$env_old"
  fi
  if [ -n "$secret_old" ]; then
    fernet_key_old_sha256="$(fingerprint_value "$secret_old")"
  fi

  if [ -f "$tmp/tls/nginx.crt" ]; then
    sha_tls_nginx_crt="$(hash_file "$tmp/tls/nginx.crt")"
    sha_tls_nginx_key="$(hash_file "$tmp/tls/nginx.key")"
  fi
  if [ -f "$tmp/tls/ca.crt" ]; then
    sha_tls_ca_crt="$(hash_file "$tmp/tls/ca.crt")"
  fi
  if [ -f "$tmp/tls/ca.key" ]; then
    sha_tls_ca_key="$(hash_file "$tmp/tls/ca.key")"
  fi
  if [ -f "$tmp/tls/ca-bundle.crt" ]; then
    sha_tls_ca_bundle="$(hash_file "$tmp/tls/ca-bundle.crt")"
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
    # D-11 ordering: the current fingerprint, then the optional old key, then
    # the drift line only when it differs, and fernet_key_source last.
    printf 'fernet_key_sha256=%s\n' "$fernet_key_sha256"
    if [ -n "$fernet_key_old_sha256" ]; then
      printf 'fernet_key_old_sha256=%s\n' "$fernet_key_old_sha256"
    fi
    if [ -n "$fernet_key_env_sha256" ]; then
      printf 'fernet_key_env_sha256=%s\n' "$fernet_key_env_sha256"
    fi
    printf 'fernet_key_source=%s\n' "$fernet_key_source"
    printf 'tls.present=%s\n' "$tls_present"
    printf 'tls.nginx.source=%s\n' "$tls_nginx_source"
    printf 'tls.ca.present=%s\n' "$tls_ca_present"
    printf 'sha256.database.dump=%s\n' "$sha_database"
    printf 'sha256.storage.tar.gz=%s\n' "$sha_storage"
    printf 'sha256.plugins.tar.gz=%s\n' "$sha_plugins"
    printf 'sha256.env=%s\n' "$sha_env"
    if [ -f "$tmp/tls/nginx.crt" ]; then
      printf 'sha256.tls.nginx.crt=%s\n' "$sha_tls_nginx_crt"
      printf 'sha256.tls.nginx.key=%s\n' "$sha_tls_nginx_key"
    fi
    if [ -f "$tmp/tls/ca.crt" ]; then
      printf 'sha256.tls.ca.crt=%s\n' "$sha_tls_ca_crt"
    fi
    if [ -f "$tmp/tls/ca.key" ]; then
      printf 'sha256.tls.ca.key=%s\n' "$sha_tls_ca_key"
    fi
    if [ -f "$tmp/tls/ca-bundle.crt" ]; then
      printf 'sha256.tls.ca-bundle.crt=%s\n' "$sha_tls_ca_bundle"
    fi
    printf 'size.database.dump=%s\n' "$size_database"
    printf 'size.storage.tar.gz=%s\n' "$size_storage"
    printf 'size.plugins.tar.gz=%s\n' "$size_plugins"
    printf 'verification=full-read,tar,sha256\n'
    printf 'backup_shape=k3s\n'
  } > "$tmp/MANIFEST"
}

# ---------------------------------------------------------------------------
# Off-node copy (BAK-06, D-13..D-15, D-19, D-25). The same pinned image, the
# same add-only `copy --immutable` plus `cryptcheck`, the same exit rules and
# the same `.offsite-last` state as the Compose shape; only the launcher
# differs — `docker run` instead of `docker compose run` (Docker is a hard
# prerequisite of the k3s installer).
# ---------------------------------------------------------------------------

offsite_launcher() {
  local -a mounts
  mounts=(-v "$BACKUP_DIR:/backups:ro")
  if [ -n "${OFFSITE_CONFIG:-}" ]; then
    mounts+=(-v "$OFFSITE_CONFIG:/config/rclone/rclone.conf:ro")
  fi
  if [ -n "${OFFSITE_LOCAL_ROOT:-}" ]; then
    mounts+=(-v "$OFFSITE_LOCAL_ROOT:$OFFSITE_LOCAL_ROOT")
  fi
  docker run --rm --read-only --cap-drop ALL --security-opt no-new-privileges \
    --user "$(id -u):$(id -g)" --tmpfs /tmp -e HOME=/tmp \
    -e RCLONE_CONFIG=/config/rclone/rclone.conf \
    "${mounts[@]}" \
    "$OFFSITE_IMAGE" "$@"
}

# offsite_copy <set-name> — 0 verified, 2 no remote configured (D-15: not a
# fault, no container starts), 1 refused or failed. A failure never alters the
# local set and never updates .offsite-last; main stops before retention (D-28).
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
# verified=0 reach it — a failed off-node run exits non-zero first (D-15/D-28).
main() {
  parse_args "$@"
  preflight_kubeconfig
  cd "$ROOT"
  acquire_lock
  preflight_backup_dir
  print_context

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
