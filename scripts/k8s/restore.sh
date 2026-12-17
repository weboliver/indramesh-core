#!/bin/bash
# scripts/k8s/restore.sh — the k3s host script that restores one complete
# backup set into the cluster its kubeconfig names (Phase 337, BAK-08).
#
# One command, `RESTORE_TARGET=<context>/<namespace> ./restore_indramesh_k8s.sh
# <set>`, quiesces the application tier, empties and loads the application
# database, empties and restores the storage claim, copies the plugin archive
# onto the plugins claim through the disposable copy Pod, runs the shipped
# `cutover` chain as a one-shot Job, runs the plugin runner as a second Job,
# and only then scales the tier back and restores the CronJob's suspension
# state. The set primitives (is_complete_set, verify_set, set_manifest_value)
# stay in the POSIX core deploy/helm/indramesh/backup.sh; the shared helpers
# (plugin names, revision lookup, key verdict, pg_restore classification,
# archive check, admin login/reindex, consistency report, backup lock) stay in
# scripts/lib/restore_host.sh (Plan 01). This script adds only the k3s steps.
#
# The k3s shape is not the Compose one with different verbs (research Q2): the
# backend container never runs start.sh, so the role/grant chain exists only in
# the Helm hooks and must run BEFORE the application tier starts — a configured
# postgres.appUser otherwise makes the backend unable to connect. The repair
# chain is therefore a Job whose command string is read from the `cutover`
# service of docker-compose.yml, never a second copy.
#
# Operator surface: one positional <set> plus exactly two flags, --check
# (read-only preflight, D-03) and --accept-key-mismatch (D-05), and the
# environment variable RESTORE_TARGET (D-06). BACKUP_ENV_FILE names the
# deployment env file explicitly; the default is $ROOT/.env. That file — never
# TEST_ENV_FILE — is the only env file this script reads for a secret
# (FERNET_KEY, FERNET_KEY_OLD, ADMIN_PASSWORD, DB_APP_USER, PLUGIN_DB_USER);
# TEST_ENV_FILE is the project environment (`release/lib/test_env.sh`) and
# deliberately carries none of those names. The file is never written (D-02).
#
# Every `kubectl exec` that streams data carries -i and never a TTY, every SQL
# call that names $POSTGRES_USER or $POSTGRES_DB runs through `sh -c` so both
# expand inside postgres-0, and no call escalates privileges. A step that fails
# before the scale-back leaves the application tier at zero and the CronJob
# suspended, and the script prints how to restore them by hand; a step that
# fails after the scale-back says the tier is scaled back instead — the marker
# is cleared as soon as the state it describes no longer holds (WR-01). Resume
# never invents a replica count.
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
# shellcheck source=scripts/lib/restore_host.sh
. "$ROOT/scripts/lib/restore_host.sh"

K3S_NAMESPACE="indramesh"
COPY_POD_NAME="indramesh-plugin-copy"

CHECK_ONLY=0
ACCEPT_KEY_MISMATCH=0
SET_ARG=""
SET_DIR=""
RUN_TMP=""
RESTORE_TARGET_CTX=""
RESTORE_TARGET_NAME=""
RESTORE_TLS_PLAN="none"
RESTORE_CA_PRESENT="false"
RESTORE_PLUGIN_EXTRACT="always"
RESTORE_CUTOVER_CHAIN=""
RESTORE_LOCK_FILE=""
BACKEND_REPLICAS=""
WORKER_REPLICAS=""
CRONJOB_SUSPENDED=""
TIER_QUIESCED=0
TIER_SCALED_BACK=0
BACKEND_RESTORED=0
COPY_POD_CREATED=0

usage() {
  cat >&2 <<'EOF'
usage: restore_indramesh_k8s.sh <set> [--check] [--accept-key-mismatch]

  <set>                    a complete k3s backup set (indramesh-<UTC-TS>)
  --check                  run every pre-write check and stop; writes nothing
  --accept-key-mismatch    proceed despite a key-fingerprint mismatch (loud warning)

  The target is mandatory and is named by the environment; it is the
  kube-context and the namespace:
    RESTORE_TARGET=<context>/<namespace> ./restore_indramesh_k8s.sh <set>
EOF
}

die_restore() {
  echo "restore: ERROR: $*" >&2
  exit 1
}

parse_args() {
  local positional=""
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --check) CHECK_ONLY=1 ;;
      --accept-key-mismatch) ACCEPT_KEY_MISMATCH=1 ;;
      --*) usage; exit 2 ;;
      *)
        if [ -n "$positional" ]; then
          usage
          exit 2
        fi
        positional="$1"
        ;;
    esac
    shift
  done
  if [ -z "$positional" ]; then
    usage
    exit 2
  fi
  SET_ARG="$positional"
}

cleanup_run_tmp() {
  [ -n "${RUN_TMP:-}" ] || return 0
  case "$RUN_TMP" in
    "${TMPDIR:-/tmp}"/indramesh-restore.*) rm -rf "$RUN_TMP" 2>/dev/null || true ;;
  esac
}

# The copy Pod is the only writable mount of the plugins claim; no application
# pod may be written into. It is deleted on every exit path, success or not.
copy_pod_cleanup() {
  [ "${COPY_POD_CREATED:-0}" = "1" ] || return 0
  kubectl_run delete pod "$COPY_POD_NAME" --ignore-not-found --wait=false </dev/null >/dev/null 2>&1 || true
  COPY_POD_CREATED=0
}

# A failed step never rolls back and never resumes on its own (D-08). The
# guidance states what is actually true at that moment: while the marker says
# the tier is quiesced, both deployments are at zero and the CronJob is
# suspended; once the scale-back has run the tier is scaled back and the marker
# is cleared, so the failure names the scaled-back tier instead of claiming a
# quiesce (WR-01). A scale-back that restored only the backend names exactly
# that and never re-scales the backend (WR-6). One recovery command per
# deployment, each carrying the count quiesce read for that deployment — never
# one flattened count (WR-02).
cleanup_on_exit() {
  local rc=$?
  copy_pod_cleanup
  cleanup_run_tmp
  if [ "$rc" -ne 0 ] && [ "${TIER_QUIESCED:-0}" = "1" ]; then
    if [ "${BACKEND_RESTORED:-0}" = "1" ]; then
      echo "restore: deploy/indramesh-backend is scaled back to ${BACKEND_REPLICAS}, but deploy/indramesh-worker is still at zero and the CronJob indramesh-backup stays suspended — finish the resume by hand once the failure above is fixed:" >&2
      echo "restore:   kubectl --kubeconfig $K3S_KUBECONFIG -n $K3S_NAMESPACE scale deploy/indramesh-worker --replicas=${WORKER_REPLICAS}" >&2
    else
      echo "restore: the application tier is left quiesced (backend=${BACKEND_REPLICAS} worker=${WORKER_REPLICAS} before the run, CronJob indramesh-backup suspended) — restore it by hand once the failure above is fixed:" >&2
      echo "restore:   kubectl --kubeconfig $K3S_KUBECONFIG -n $K3S_NAMESPACE scale deploy/indramesh-backend --replicas=${BACKEND_REPLICAS}" >&2
      echo "restore:   kubectl --kubeconfig $K3S_KUBECONFIG -n $K3S_NAMESPACE scale deploy/indramesh-worker --replicas=${WORKER_REPLICAS}" >&2
    fi
    if [ "$CRONJOB_SUSPENDED" != "true" ]; then
      echo "restore:   kubectl --kubeconfig $K3S_KUBECONFIG -n $K3S_NAMESPACE patch cronjob indramesh-backup -p '{\"spec\":{\"suspend\":false}}'" >&2
    else
      echo "restore:   the CronJob was already suspended before the run and stays suspended" >&2
    fi
  elif [ "$rc" -ne 0 ] && [ "${TIER_SCALED_BACK:-0}" = "1" ]; then
    echo "restore: the application tier is scaled back (backend=${BACKEND_REPLICAS} worker=${WORKER_REPLICAS}) but the run failed before the tier was proven healthy — inspect the backend and worker pods and the indramesh-backup CronJob before using the instance" >&2
  fi
  exit "$rc"
}

# D-04: a missing or unreadable kubeconfig aborts before any call, naming the
# path and the documented operator-copy step. The message never suggests a
# privilege-escalating prefix: the copy is a one-time root action on the host,
# every later run is the operator's own.
preflight_kubeconfig() {
  if [ ! -r "$K3S_KUBECONFIG" ]; then
    die_restore "the kubeconfig $K3S_KUBECONFIG is missing or unreadable — copy the root-only /etc/rancher/k3s/k3s.yaml to that path from a root shell once and set mode 600, or point INDRAMESH_K3S_KUBECONFIG at your own kubeconfig (D-04)"
  fi
}

# The same worktree rule as the Compose script and the k3s backup script
# (336 D-22): a restore run from a linked worktree would act with a checkout
# that disappears on merge. Both probes tolerate failure, so a checkout without
# .git or a host without git passes.
assert_main_checkout() {
  local common gitdir
  common="$(git -C "$ROOT" rev-parse --git-common-dir 2>/dev/null || true)"
  gitdir="$(git -C "$ROOT" rev-parse --git-dir 2>/dev/null || true)"
  if [ -n "$common" ] && [ -n "$gitdir" ] && [ "$common" != "$gitdir" ]; then
    die_restore "refusing to restore from a git worktree ($ROOT) — run from the main checkout (git common dir: $common, git dir: $gitdir)"
  fi
}

# D-02/D-05: the deployment env file is the one env file the script ever reads
# for a secret. It carries FERNET_KEY, FERNET_KEY_OLD, ADMIN_PASSWORD,
# DB_APP_USER and PLUGIN_DB_USER; the script never writes it. It is never
# TEST_ENV_FILE — the project environment carries none of those names.
restore_env_file() {
  printf '%s\n' "${BACKUP_ENV_FILE:-$ROOT/.env}"
}

# The file is refused before the first scale, never by falling back to
# TEST_ENV_FILE: both the .env/Secret drift comparison and the post-run admin
# login have no source without it.
preflight_env_file() {
  local env_file
  env_file="$(restore_env_file)"
  if [ ! -f "$env_file" ]; then
    die_restore "the deployment env file $env_file does not exist — lay the set's env copy down as .env (or name the file with BACKUP_ENV_FILE); TEST_ENV_FILE is the project environment and deliberately carries none of FERNET_KEY, FERNET_KEY_OLD, ADMIN_PASSWORD, DB_APP_USER or PLUGIN_DB_USER (D-02/D-05)"
  fi
}

# ---------------------------------------------------------------------------
# kubectl access. Every call runs as the operator against the operator's own
# kubeconfig; no call escalates and no call carries a value read from a Secret
# in its argv.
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
# the shared helper so a key containing a dot is read literally.
jsonpath_data_key() {
  printf "{.data['%s']}" "$(_jsonpath_escape_key "$1")"
}

# read_secret_value <secret> <key> — the decoded value, empty when absent (the
# scripts/k8s/backup.sh idiom). The value lives in a shell variable only; its
# bytes are hashed in-process and never printed.
read_secret_value() {
  local secret="$1" key="$2" expr b64
  expr="$(jsonpath_data_key "$key")"
  b64="$(kubectl_run get secret "$secret" -o "jsonpath=$expr" </dev/null 2>/dev/null | tr -d '\r' || true)"
  [ -n "$b64" ] || return 0
  printf '%s' "$b64" | base64 -d 2>/dev/null || true
}

# D-06 with the Context-Review addition: the namespace is fixed in the chart
# templates, so the namespace name alone cannot distinguish two clusters. The
# resolved target is the kube-context, the API-server URL and the namespace;
# RESTORE_TARGET names `<context>/<namespace>` and a mismatch names both sides
# before anything is scaled, patched or written.
resolve_target() {
  local expected ctx server
  expected="${RESTORE_TARGET:-}"
  if [ -z "$expected" ]; then
    die_restore "RESTORE_TARGET is not set — the target is mandatory: RESTORE_TARGET=<context>/<namespace> ./restore_indramesh_k8s.sh <set> (D-06)"
  fi
  case "$expected" in
    */*) ;;
    *) die_restore "RESTORE_TARGET ($expected) is not of the form <context>/<namespace> — the target names the kube-context as well as the namespace, because the namespace name alone does not distinguish two clusters (D-06)" ;;
  esac
  ctx="$(kubectl --kubeconfig "$K3S_KUBECONFIG" config current-context </dev/null 2>/dev/null | tr -d '\r' | sed -n '1p' || true)"
  server="$(kubectl --kubeconfig "$K3S_KUBECONFIG" config view --minify -o 'jsonpath={.clusters[0].cluster.server}' </dev/null 2>/dev/null | tr -d '\r' || true)"
  if [ -z "$ctx" ]; then
    die_restore "could not resolve the current kube-context from $K3S_KUBECONFIG — expected RESTORE_TARGET=$expected, resolved context=<none> namespace=$K3S_NAMESPACE (D-06)"
  fi
  echo "restore: target context=$ctx api-server=${server:-<none>} namespace=$K3S_NAMESPACE"
  if [ "$ctx" != "${expected%/*}" ]; then
    die_restore "the resolved kube-context ($ctx, API server ${server:-<none>}, namespace $K3S_NAMESPACE) does not match RESTORE_TARGET ($expected) — refusing to restore into a different cluster (D-06)"
  fi
  if [ "$K3S_NAMESPACE" != "${expected##*/}" ]; then
    die_restore "the resolved namespace ($K3S_NAMESPACE) does not match RESTORE_TARGET ($expected); resolved context=$ctx API server=${server:-<none>} (D-06)"
  fi
  RESTORE_TARGET_CTX="$ctx"
  RESTORE_TARGET_NAME="$K3S_NAMESPACE"
  echo "restore: target matches RESTORE_TARGET ($expected)"
}

# The set is proven complete and byte-intact before anything else reads its
# payload: is_complete_set, verify_set, then backup_shape=k3s.
preflight_set() {
  local set shape
  set="$(realpath -m "$SET_ARG")"
  if [ ! -d "$set" ]; then
    die_restore "the set $set does not exist or is not a directory"
  fi
  if ! is_complete_set "$set"; then
    die_restore "the directory $set is not a complete backup set (a valid indramesh-<UTC-TS> name plus MANIFEST, database.dump, storage.tar.gz, plugins.tar.gz and env)"
  fi
  if ! verify_set "$set"; then
    die_restore "the set $set failed its own sha256 verification — a truncated or corrupted set is never restored"
  fi
  shape="$(set_manifest_value "$set/MANIFEST" backup_shape || true)"
  if [ "$shape" != "k3s" ]; then
    die_restore "the set $set carries backup_shape=${shape:-<missing>}; this is the k3s restore path and only a k3s-shaped set is restored into the cluster — a Compose set is restored with restore_indramesh_docker.sh (D-06)"
  fi
  SET_DIR="$set"
  echo "restore: set $set (complete, shape=k3s, hashes verified)"
}

# A running backup Job is not stopped by suspending the CronJob: its pg_dump
# would either make dropdb fail or dump a half-restored database. The active
# Job is a refusal in a real run and in --check alike (the CronJob is only
# suspended later, after the lock is taken).
preflight_backup_cronjob() {
  local active
  active="$(kubectl_run get cronjob indramesh-backup -o 'jsonpath={.status.active}' </dev/null 2>/dev/null | tr -d '\r' || true)"
  if [ -n "$active" ]; then
    die_restore "the indramesh-backup CronJob has an active Job ($active) — suspending the CronJob stops new runs, not a running pg_dump; wait for that Job to finish before the restore"
  fi
}

# D-04: the set's alembic_head must be a known revision in the target code.
# The spelling is validated once, before either branch: the container branch
# matches the head as a grep pattern, so an unvalidated `.*` or `[a-z_]+` from
# the manifest would match any history and defeat the guard. The known-revision
# source is the running backend (`alembic history`) when the
# deployment has a ready replica — a read-only probe, allowed in --check — and
# the checkout scan otherwise; the source is named either way. Each
# plugin.<name>.head is checked against the checkout's plugin migrations, and a
# plugin missing from the checkout refuses: python -m app.plugin_system.migrate
# exits 0 on plugin errors and would leave a half-restored installation.
preflight_version() {
  local head source known=1 rc=0 ready history set_version checkout_version escaped
  local name plugin_head plugin_dir plugin_revisions prc
  head="$(set_manifest_value "$SET_DIR/MANIFEST" alembic_head || true)"
  if [ -z "$head" ]; then
    die_restore "the set does not name an alembic_head — the restore cannot prove the set is known to this code (D-04)"
  fi
  case "$head" in
    .|..|*[!A-Za-z0-9_.-]*)
      die_restore "the set names alembic_head=$head, which is not a valid revision spelling — refusing to look it up (D-04)"
      ;;
  esac
  if [ "${#head}" -gt 64 ]; then
    die_restore "the set names an alembic_head longer than 64 characters — refusing to look it up (D-04)"
  fi

  source="checkout"
  ready="$(kubectl_run get deploy indramesh-backend -o 'jsonpath={.status.readyReplicas}' </dev/null 2>/dev/null | tr -d '\r' || true)"
  if retention_value_is_decimal "$ready" && [ "$ready" -gt 0 ]; then
    source="container"
    escaped="$(printf '%s' "$head" | sed 's/[.]/\\./g')"
    # Captured first, then matched against a here-string: a `… | grep -Eq`
    # pipeline under `set -o pipefail` reports 141 whenever grep exits before
    # alembic finished writing, which refused a known head on the Compose path
    # (found 2026-12-03).
    history="$(kubectl_exec deploy/indramesh-backend -- alembic history 2>/dev/null || true)"
    # `alembic history` prints `<downrev> -> <rev> (head), …`, so the head is
    # never at the start of a line; the revision is matched as a whole token.
    if grep -Eq "(^|[^A-Za-z0-9_])${escaped}([^A-Za-z0-9_]|$)" <<< "$history"; then
      known=0
    fi
  else
    rc=0
    restore_revision_known "$ROOT/backend/alembic/versions/*.py" "$head" || rc=$?
    case "$rc" in
      0) known=0 ;;
      2) die_restore "the set names alembic_head=$head, which is not a valid revision spelling — refusing to look it up (D-04)" ;;
      *) known=1 ;;
    esac
  fi
  if [ "$known" -ne 0 ]; then
    die_restore "the set's alembic_head=$head is not a known revision in the target code (source=$source) — a set newer than the code cannot be restored; upgrade the code first (D-04)"
  fi

  set_version="$(set_manifest_value "$SET_DIR/MANIFEST" core_version || true)"
  checkout_version="$(sed -n 's/^__version__[[:space:]]*=[[:space:]]*"\(.*\)".*/\1/p' "$ROOT/backend/app/version.py" 2>/dev/null | sed -n '1p' || true)"
  echo "restore: version alembic_head=$head source=$source core_version=${set_version:-<not recorded>} checkout=${checkout_version:-<unknown>}"
  if [ -n "$set_version" ] && [ -n "$checkout_version" ] && [ "$set_version" != "$checkout_version" ]; then
    echo "restore: WARNING: the set was taken from core $set_version and the checkout is $checkout_version — an older set is migrated forward by the repair chain, this is not a refusal (D-04)" >&2
  fi

  while IFS= read -r name; do
    [ -n "$name" ] || continue
    case "$name" in
      .|..|*[!A-Za-z0-9._-]*)
        die_restore "the manifest names a plugin outside [A-Za-z0-9._-]: '$name' — refusing to derive a path from it"
        ;;
    esac
    plugin_head="$(set_manifest_value "$SET_DIR/MANIFEST" "plugin.$name.head" || true)"
    plugin_dir="$ROOT/plugins/$name"
    if [ ! -d "$plugin_dir" ]; then
      die_restore "the set carries plugin $name (head=${plugin_head:-none}) but the checkout has no plugins/$name — python -m app.plugin_system.migrate exits 0 on plugin errors, so a missing plugin would leave a half-restored installation (D-04)"
    fi
    [ -n "$plugin_head" ] || continue
    prc=0
    # Same rule as backend/app/plugin_system/migrations.py:resolve_revisions_dir:
    # a plugin may keep its revisions directly in migrations/ (ai-translation
    # does), so the conventional versions/ glob is only used when it exists.
    plugin_revisions="$plugin_dir/migrations/versions/*.py"
    if [ ! -d "$plugin_dir/migrations/versions" ]; then
      plugin_revisions="$plugin_dir/migrations/*.py"
    fi
    restore_revision_known "$plugin_revisions" "$plugin_head" || prc=$?
    case "$prc" in
      0) ;;
      2) die_restore "plugin $name names an invalid head '$plugin_head' — refusing to look it up (D-04)" ;;
      *) die_restore "plugin $name names head $plugin_head, which is not a known revision in plugins/$name — python -m app.plugin_system.migrate exits 0 on plugin errors and would leave a half-restored installation (D-04)" ;;
    esac
  done < <(restore_manifest_plugin_names "$SET_DIR/MANIFEST")
  echo "restore: plugin heads known for every plugin in the set"
}

# D-05: the target's Fernet keys are the `indramesh-backend-auth` Secret's
# FERNET_KEY and FERNET_KEY_OLD (336 D-11), read with the backup script's
# reader, hashed with fingerprint_value and handed to the SAME shared verdict as
# Compose — `source=secret`, fingerprints only. A key the reader cannot read is
# `missing` with a named consequence, never a silent mismatch. The deployment
# env file's own keys are compared against the Secret's for an additional loud
# drift warning: the Secret stays the verdict source, and neither value nor a
# base64 form of one is ever printed (T-337-07).
preflight_key() {
  local env_file secret_key secret_old secret_fp secret_old_fp env_fp env_old_fp rc verdict
  env_file="$(restore_env_file)"

  secret_key="$(read_secret_value indramesh-backend-auth FERNET_KEY)"
  secret_old="$(read_secret_value indramesh-backend-auth FERNET_KEY_OLD)"
  secret_fp=""
  secret_old_fp=""
  [ -z "$secret_key" ] || secret_fp="$(fingerprint_value "$secret_key")"
  [ -z "$secret_old" ] || secret_old_fp="$(fingerprint_value "$secret_old")"

  verdict=0
  restore_key_verdict "$SET_DIR/MANIFEST" "secret" "$secret_fp" "$secret_old_fp" || verdict=$?
  case "$verdict" in
    0) ;;
    2)
      die_restore "the Secret indramesh-backend-auth carries no usable Fernet key (FERNET_KEY missing/empty or unreadable) — the set's fernet_key_sha256 cannot be matched; restore the key from custody (D-05)"
      ;;
    1)
      if [ "$ACCEPT_KEY_MISMATCH" -eq 1 ]; then
        echo "restore: key source=secret match=accepted-mismatch (--accept-key-mismatch)"
        echo "restore: WARNING: the Secret's Fernet key differs from the set — values encrypted under the set's key now fail loudly (affected service accounts and plugin secrets answer a bounded decryption error until the key is fixed); python -m app.maintenance rotate-fernet-key --check lists them" >&2
      else
        die_restore "the Secret indramesh-backend-auth's Fernet key does not match the set's fernet_key_sha256 — refusing the restore; pass --accept-key-mismatch to proceed with a loud decryption-failure warning"
      fi
      ;;
  esac

  env_fp=""
  env_old_fp=""
  rc=0
  backup_env_key "$env_file" FERNET_KEY || rc=$?
  case "$rc" in
    0)
      # An absent/empty value is not a drift: it is the documented "align the
      # file later" state and is reported by nothing, never as a fingerprint of
      # the empty string.
      if [ -n "$BACKUP_ENV_KEY_VALUE" ]; then env_fp="$(fingerprint_value "$BACKUP_ENV_KEY_VALUE")"; fi
      ;;
    2) echo "restore: WARNING: FERNET_KEY in $env_file is unreadable: $BACKUP_ENV_KEY_REASON" >&2 ;;
  esac
  rc=0
  backup_env_key "$env_file" FERNET_KEY_OLD || rc=$?
  case "$rc" in
    0)
      if [ -n "$BACKUP_ENV_KEY_VALUE" ]; then env_old_fp="$(fingerprint_value "$BACKUP_ENV_KEY_VALUE")"; fi
      ;;
    2) echo "restore: WARNING: FERNET_KEY_OLD in $env_file is unreadable: $BACKUP_ENV_KEY_REASON" >&2 ;;
  esac
  if [ -n "$env_fp" ] && [ -n "$secret_fp" ] && [ "$env_fp" != "$secret_fp" ]; then
    echo "restore: WARNING: FERNET_KEY in $env_file differs from indramesh-backend-auth (env=$env_fp secret=$secret_fp) — the Secret is the key truth; align the deployment env file and the Secret (D-05)" >&2
  fi
  if [ -n "$env_old_fp" ] && [ -n "$secret_old_fp" ] && [ "$env_old_fp" != "$secret_old_fp" ]; then
    echo "restore: WARNING: FERNET_KEY_OLD in $env_file differs from indramesh-backend-auth (env=$env_old_fp secret=$secret_old_fp) (D-05)" >&2
  fi
}

# D-14 on k3s: the plugins claim is the only copy of the plugin code, so the
# archive is always extracted into it — there is no working tree to compare
# against and no uncommitted state to protect. The archive still passes the
# member-prefix check before anything is extracted (research Pitfall 8).
preflight_plugin_code() {
  restore_tar_members_safe "$SET_DIR/plugins.tar.gz" "./" \
    || die_restore "the set's plugins.tar.gz failed the member-prefix check — refusing to extract a foreign archive"
  RESTORE_PLUGIN_EXTRACT="always"
  echo "restore: plugin code extract=always (the plugins claim is the only copy; k3s has no working tree to compare)"
}

# D-15: TLS follows the manifest exactly. `cert-manager-leaf` writes nothing for
# nginx (cert-manager re-issues the leaf); `k8s-secret:<name>` writes that TLS
# Secret from the set's files; `none` writes nothing. A set carrying `tls/ca.*`
# never writes indramesh-ca-root — the CA is an operator step.
preflight_tls() {
  local source name
  source="$(set_manifest_value "$SET_DIR/MANIFEST" tls.nginx.source || true)"
  RESTORE_CA_PRESENT="$(set_manifest_value "$SET_DIR/MANIFEST" tls.ca.present || true)"
  [ -n "$RESTORE_CA_PRESENT" ] || RESTORE_CA_PRESENT="false"
  case "$source" in
    none|'')
      RESTORE_TLS_PLAN="none"
      ;;
    cert-manager-leaf)
      RESTORE_TLS_PLAN="cert-manager-leaf"
      ;;
    k8s-secret:*)
      name="${source#k8s-secret:}"
      case "$name" in
        ''|*[!A-Za-z0-9._-]*)
          die_restore "the set records tls.nginx.source=$source, whose Secret name is outside [A-Za-z0-9._-] — refusing to derive a Secret name from it (D-15)"
          ;;
      esac
      if [ ! -f "$SET_DIR/tls/nginx.crt" ] || [ ! -f "$SET_DIR/tls/nginx.key" ]; then
        die_restore "the set records tls.nginx.source=$source but tls/nginx.crt or tls/nginx.key is missing — refusing a partial TLS restore (D-15)"
      fi
      RESTORE_TLS_PLAN="k8s-secret:$name"
      ;;
    *)
      die_restore "the set records tls.nginx.source=$source, which is not a k3s TLS shape (cert-manager-leaf, k8s-secret:<name> or none) — refusing the shape mismatch (D-15/D-06)"
      ;;
  esac
  echo "restore: tls source=${source:-none} planned=$RESTORE_TLS_PLAN ca.present=$RESTORE_CA_PRESENT"
  if [ "$RESTORE_CA_PRESENT" = "true" ] && [ ! -f "$SET_DIR/tls/ca.crt" ]; then
    die_restore "the set records tls.ca.present=true but tls/ca.crt is missing — the manifest and the payload disagree"
  fi
}

print_preflight() {
  echo "restore: preflight ok (set=$SET_DIR target=$RESTORE_TARGET_CTX/$RESTORE_TARGET_NAME plugin_code=$RESTORE_PLUGIN_EXTRACT tls=$RESTORE_TLS_PLAN)"
}

# D-08 / T-337-08: the three values resume needs are read BEFORE anything is
# changed, and every one of them must produce a value. A replica count that is
# empty or not a plain decimal refuses here, naming the deployment and the read
# — resume never invents a count. Only then are both deployments scaled to zero
# and the CronJob suspended.
quiesce() {
  echo "restore: quiescing the application tier"
  BACKEND_REPLICAS="$(kubectl_run get deploy indramesh-backend -o 'jsonpath={.spec.replicas}' </dev/null 2>/dev/null | tr -d '\r' || true)"
  if ! retention_value_is_decimal "$BACKEND_REPLICAS"; then
    die_restore "could not read the replica count of deploy/indramesh-backend (read '${BACKEND_REPLICAS:-<empty>}') — resume never invents a count, so the run refuses before the first scale (D-08)"
  fi
  WORKER_REPLICAS="$(kubectl_run get deploy indramesh-worker -o 'jsonpath={.spec.replicas}' </dev/null 2>/dev/null | tr -d '\r' || true)"
  if ! retention_value_is_decimal "$WORKER_REPLICAS"; then
    die_restore "could not read the replica count of deploy/indramesh-worker (read '${WORKER_REPLICAS:-<empty>}') — resume never invents a count, so the run refuses before the first scale (D-08)"
  fi
  CRONJOB_SUSPENDED="$(kubectl_run get cronjob indramesh-backup -o 'jsonpath={.spec.suspend}' </dev/null 2>/dev/null | tr -d '\r' || true)"
  # An absent suspension flag means "not suspended" and is written back as
  # such; any other answer is compared literally against "true".
  case "$CRONJOB_SUSPENDED" in
    true|True) CRONJOB_SUSPENDED="true" ;;
    *) CRONJOB_SUSPENDED="false" ;;
  esac
  TIER_QUIESCED=1
  echo "restore: quiesce backend=$BACKEND_REPLICAS worker=$WORKER_REPLICAS cronjob_suspended=$CRONJOB_SUSPENDED"

  kubectl_run scale deploy indramesh-backend --replicas=0 </dev/null \
    || die_restore "scaling deploy/indramesh-backend to zero failed — the tier state is unknown; nothing is restored and nothing is resumed automatically"
  kubectl_run scale deploy indramesh-worker --replicas=0 </dev/null \
    || die_restore "scaling deploy/indramesh-worker to zero failed — the tier state is unknown; nothing is restored and nothing is resumed automatically"
  kubectl_run wait --for=delete pod -l app.kubernetes.io/name=indramesh-backend --timeout=300s </dev/null \
    || die_restore "the backend pods did not terminate within 300s — a restore over a running backend is never attempted"
  kubectl_run wait --for=delete pod -l app.kubernetes.io/name=indramesh-worker --timeout=300s </dev/null \
    || die_restore "the worker pods did not terminate within 300s — a restore over a running worker is never attempted"
  kubectl_run patch cronjob indramesh-backup -p '{"spec":{"suspend":true}}' </dev/null \
    || die_restore "suspending the indramesh-backup CronJob failed — a scheduled dump could race the restore"
  echo "restore: application tier quiesced (backend and worker at zero, CronJob suspended)"
}

# The empty instance is the first data write and follows every pre-write check.
# The statement runs through `sh -c` so $POSTGRES_USER/$POSTGRES_DB expand
# inside postgres-0: the target environment carries DB_USER/DB_NAME, never
# POSTGRES_*, so a host-expanded -U would be an empty argument and the database
# would be the pod's default one (scripts/k8s/backup.sh:443 does the same).
empty_database() {
  echo "restore: emptying the application database"
  kubectl_run exec -i postgres-0 -- sh -c 'dropdb -U "$POSTGRES_USER" --if-exists "$POSTGRES_DB" && createdb -U "$POSTGRES_USER" "$POSTGRES_DB"' </dev/null \
    || die_restore "dropdb/createdb failed — the application database was not recreated; the tier stays quiesced"
}

# The dump reaches pg_restore on stdin through `kubectl exec -i` (never a TTY).
# The exit status and the captured stderr are BOTH the verdict: the missing-role
# class on an ownership/grant statement is tolerated and counted, everything else
# is red and named with its line, and a non-zero exit with no tolerated block is
# red whatever the stderr says — that is the only signal for an exec that never
# attached, a killed process or a missing pg_restore (CR-01). The role names come
# from the deployment env file, so a role outside DB_APP_USER/PLUGIN_DB_USER is
# fatal.
restore_database() {
  local err="$RUN_TMP/pg_restore.err" rc=0 app_role="" plugin_role="" rrc=0
  echo "restore: loading the database dump"
  kubectl_run exec -i postgres-0 -- sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
    < "$SET_DIR/database.dump" 2>"$err" || rc=$?

  rrc=0
  backup_env_key "$(restore_env_file)" DB_APP_USER || rrc=$?
  if [ "$rrc" -eq 0 ]; then app_role="$BACKUP_ENV_KEY_VALUE"; fi
  rrc=0
  backup_env_key "$(restore_env_file)" PLUGIN_DB_USER || rrc=$?
  if [ "$rrc" -eq 0 ]; then plugin_role="$BACKUP_ENV_KEY_VALUE"; fi

  if ! restore_classify_pg_restore "$err" "$rc" "$app_role" "$plugin_role"; then
    die_restore "the dump was not loaded: pg_restore exited $rc and its stderr carries an error outside the tolerated missing-role class (or an errors-ignored count mismatch) — the offending line is named above; the tier stays quiesced"
  fi
  echo "restore: database loaded (tolerated role blocks: $RESTORE_PG_TOLERATED, errors ignored: $RESTORE_PG_IGNORED)"
}

# The storage StatefulSet stays up: the claim is emptied and re-filled inside
# storage-0 (fsGroup 0, /data/storage), never through a second Pod.
empty_storage() {
  echo "restore: emptying the storage claim"
  kubectl_run exec -i storage-0 -- sh -c 'rm -rf /data/storage/*' </dev/null \
    || die_restore "emptying the storage claim failed — the tier stays quiesced"
}

# /data/storage is the claim's mount root: root-owned, and storage-0 runs as
# appuser, so tar cannot chmod or utime it. Extracting the archive's top-level
# storage/ member onto it would fail with exit 2 after every file had landed.
# Stripping that one component writes only the claim's contents and leaves the
# mount root as the volume set it up.
restore_storage() {
  restore_tar_members_safe "$SET_DIR/storage.tar.gz" "storage/" \
    || die_restore "the set's storage.tar.gz failed the member-prefix check — refusing to extract a foreign archive"
  echo "restore: extracting the storage archive"
  kubectl_run exec -i storage-0 -- tar xzf - -C /data/storage --strip-components=1 \
    < "$SET_DIR/storage.tar.gz" \
    || die_restore "restoring the storage archive failed — the tier stays quiesced"
}

# The plugins claim is written through the committed, disposable copy Pod — the
# one writable mount (scripts/k8s/plugin-copy-pod.yaml). No `kubectl cp` ever
# targets a running application pod. The Pod is deleted on every exit path.
restore_plugin_code() {
  local tmp image manifest
  tmp="$RUN_TMP/plugins"
  manifest="$RUN_TMP/plugin-copy-pod.yaml"
  mkdir -p "$tmp"
  restore_tar_members_safe "$SET_DIR/plugins.tar.gz" "./" \
    || die_restore "the set's plugins.tar.gz failed the member-prefix check — refusing to extract a foreign archive"
  tar xzf "$SET_DIR/plugins.tar.gz" -C "$tmp" \
    || die_restore "the plugin archive could not be extracted for the claim copy"

  image="$(kubectl_run get deploy indramesh-backend -o 'jsonpath={.spec.template.spec.containers[0].image}' </dev/null 2>/dev/null | tr -d '\r' || true)"
  if [ -z "$image" ]; then
    die_restore "could not read the deployed backend image from deploy/indramesh-backend — the copy Pod reuses it rather than pulling a second one"
  fi
  sed "s|__IMAGE__|$image|g" "$ROOT/scripts/k8s/plugin-copy-pod.yaml" > "$manifest" \
    || die_restore "could not render scripts/k8s/plugin-copy-pod.yaml"

  echo "restore: copying the plugin code onto the plugins-storage claim"
  kubectl_run apply -f - < "$manifest" \
    || die_restore "the plugin copy Pod could not be applied — the tier stays quiesced"
  COPY_POD_CREATED=1
  kubectl_run wait --for=condition=Ready "pod/$COPY_POD_NAME" --timeout=180s </dev/null \
    || die_restore "the plugin copy Pod did not become Ready within 180s — its events are the diagnosis; the tier stays quiesced"
  kubectl_run exec -i "$COPY_POD_NAME" -- sh -c 'rm -rf /opt/indramesh/plugins/*' </dev/null \
    || die_restore "emptying the plugins claim through the copy Pod failed — the tier stays quiesced"
  kubectl_run cp "$tmp/." "$COPY_POD_NAME:/opt/indramesh/plugins" \
    || die_restore "kubectl cp into the plugin copy Pod failed — the plugins claim is incomplete; the tier stays quiesced"
  copy_pod_cleanup
  echo "restore: plugin code restored into the plugins-storage claim"
}

# D-15. Exactly three behaviours: a `k8s-secret:<name>` set rewrites that TLS
# Secret from the set's files; `cert-manager-leaf` writes nothing for nginx;
# a set carrying tls/ca.* never writes indramesh-ca-root and prints the loud
# operator warning instead.
restore_tls() {
  local name manifest
  case "$RESTORE_TLS_PLAN" in
    none)
      echo "restore: tls nothing installed (tls.nginx.source=none)"
      ;;
    cert-manager-leaf)
      echo "restore: tls nothing written for nginx — cert-manager re-issues the leaf indramesh-local-tls (D-15)"
      ;;
    k8s-secret:*)
      name="${RESTORE_TLS_PLAN#k8s-secret:}"
      manifest="$RUN_TMP/tls-secret.yaml"
      {
        printf 'apiVersion: v1\n'
        printf 'kind: Secret\n'
        printf 'metadata:\n'
        printf '  name: %s\n' "$name"
        printf '  namespace: %s\n' "$K3S_NAMESPACE"
        printf 'type: kubernetes.io/tls\n'
        printf 'data:\n'
        printf '  tls.crt: %s\n' "$(base64 < "$SET_DIR/tls/nginx.crt" | tr -d '\n')"
        printf '  tls.key: %s\n' "$(base64 < "$SET_DIR/tls/nginx.key" | tr -d '\n')"
      } > "$manifest"
      kubectl_run apply -f - < "$manifest" \
        || die_restore "writing the TLS Secret $name from the set failed — the tier stays quiesced"
      echo "restore: tls wrote Secret $name from the set (tls.nginx.source=k8s-secret)"
      ;;
  esac
  if [ "$RESTORE_CA_PRESENT" = "true" ]; then
    echo "restore: WARNING: the CA root is in the set (tls/ca.crt); this script never writes the CA Secret — restore it as an operator step, or let cert-manager re-issue the leaf (D-15)" >&2
  fi
}

# The repair chain is the shipped `cutover` service command read from
# docker-compose.yml, never a second copy: the Helm hooks split the chain over
# several Jobs (clear-queue, migration, purge-cache) and only the `cutover`
# string carries all five steps in order (research Q2).
cutover_command_from_compose() {
  local line
  line="$(grep -F 'DB_APP_USER= python -m app.maintenance clear-queue' "$ROOT/docker-compose.yml" 2>/dev/null | sed -n '1p' || true)"
  [ -n "$line" ] || return 1
  line="$(printf '%s' "$line" | sed -e 's/^[[:space:]]*-[[:space:]]*//' -e 's/^"//' -e 's/"$//')"
  printf '%s\n' "$line"
}

# WR-07: the repair chain is read in the preflight, not after the database and
# the storage claim were emptied. It is a side-effect-free read of this
# checkout's docker-compose.yml, so `--check` covers it — which is what
# docs/OPERATIONS.md promises — and a renamed `cutover:` command can no longer
# turn a restore into "destroy the instance, then refuse".
preflight_repair_chain() {
  RESTORE_CUTOVER_CHAIN="$(cutover_command_from_compose || true)"
  if [ -z "$RESTORE_CUTOVER_CHAIN" ]; then
    die_restore "the cutover service command cannot be read from $ROOT/docker-compose.yml — the restore never substitutes its own copy of the repair chain (D-09/Q2)"
  fi
  echo "restore: repair chain read from docker-compose.yml"
}

# yaml_dq <value> — escape a value for a double-quoted YAML scalar.
yaml_dq() {
  printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'
}

# The non-secret chart values the Job env needs: DB_USER/DB_NAME are read from
# the postgres StatefulSet's own environment (never invented), the deployment
# env file supplies DB_APP_USER and PLUGIN_DB_USER, and the chart's default
# maintenance pool wait is 30 seconds.
read_job_inputs() {
  K8S_DB_USER="$(kubectl_run get statefulset postgres -o 'jsonpath={.spec.template.spec.containers[0].env[?(@.name=="POSTGRES_USER")].value}' </dev/null 2>/dev/null | tr -d '\r' || true)"
  K8S_DB_NAME="$(kubectl_run get statefulset postgres -o 'jsonpath={.spec.template.spec.containers[0].env[?(@.name=="POSTGRES_DB")].value}' </dev/null 2>/dev/null | tr -d '\r' || true)"
  if [ -z "$K8S_DB_USER" ] || [ -z "$K8S_DB_NAME" ]; then
    die_restore "could not read POSTGRES_USER/POSTGRES_DB from statefulset/postgres (read user='${K8S_DB_USER:-<empty>}' db='${K8S_DB_NAME:-<empty>}') — the repair Job's env is the shipped hook's contract, not a guess"
  fi
  K8S_BACKEND_IMAGE="$(kubectl_run get deploy indramesh-backend -o 'jsonpath={.spec.template.spec.containers[0].image}' </dev/null 2>/dev/null | tr -d '\r' || true)"
  if [ -z "$K8S_BACKEND_IMAGE" ]; then
    die_restore "could not read the deployed backend image from deploy/indramesh-backend — the Jobs reuse it rather than pulling a second one"
  fi
  K8S_DB_APP_USER=""
  K8S_PLUGIN_DB_USER=""
  local rc=0
  backup_env_key "$(restore_env_file)" DB_APP_USER || rc=$?
  [ "$rc" -eq 0 ] && K8S_DB_APP_USER="$BACKUP_ENV_KEY_VALUE"
  rc=0
  backup_env_key "$(restore_env_file)" PLUGIN_DB_USER || rc=$?
  [ "$rc" -eq 0 ] && K8S_PLUGIN_DB_USER="$BACKUP_ENV_KEY_VALUE"
  K8S_POOL_TIMEOUT="${MAINTENANCE_DB_POOL_TIMEOUT:-30}"
}

# print_job_env <include-maintenance-extras> — the environment list of the
# shipped hooks (deploy/helm/indramesh/templates/maintenance-job.yaml and
# migration-job.yaml): LOG_FORMAT, the privileged DB identity, the DML-only
# application role and the plugin role. VALKEY_PASSWORD precedes VALKEY_URL so
# Kubernetes expands $(VALKEY_PASSWORD), and FERNET_KEY comes from the Secret
# (historical Alembic data migrations call init_fernet()). No value is ever
# written into the manifest.
print_job_env() {
  local extras="${1:-0}"
  printf '          env:\n'
  printf '            - name: LOG_FORMAT\n              value: "json"\n'
  printf '            - name: LOG_LEVEL\n              value: ""\n'
  printf '            - name: LOG_LEVELS\n              value: ""\n'
  printf '            - name: DB_HOST\n              value: "postgres"\n'
  printf '            - name: DB_PORT\n              value: "5432"\n'
  printf '            - name: DB_USER\n              value: "%s"\n' "$(yaml_dq "$K8S_DB_USER")"
  printf '            - name: DB_PASSWORD\n              valueFrom:\n                secretKeyRef:\n                  name: indramesh-database\n                  key: DB_PASSWORD\n'
  printf '            - name: DB_NAME\n              value: "%s"\n' "$(yaml_dq "$K8S_DB_NAME")"
  printf '            - name: DB_APP_USER\n              value: "%s"\n' "$(yaml_dq "$K8S_DB_APP_USER")"
  printf '            - name: DB_APP_PASSWORD\n              valueFrom:\n                secretKeyRef:\n                  name: indramesh-database\n                  key: DB_APP_PASSWORD\n                  optional: true\n'
  if [ -n "$K8S_PLUGIN_DB_USER" ]; then
    printf '            - name: PLUGIN_DB_USER\n              value: "%s"\n' "$(yaml_dq "$K8S_PLUGIN_DB_USER")"
    printf '            - name: PLUGIN_DB_PASSWORD\n              valueFrom:\n                secretKeyRef:\n                  name: indramesh-database\n                  key: PLUGIN_DB_PASSWORD\n                  optional: true\n'
  fi
  if [ "$extras" = "1" ]; then
    printf '            - name: MAINTENANCE_DB_POOL_TIMEOUT\n              value: "%s"\n' "$(yaml_dq "$K8S_POOL_TIMEOUT")"
    printf '            - name: VALKEY_PASSWORD\n              valueFrom:\n                secretKeyRef:\n                  name: indramesh-valkey\n                  key: VALKEY_PASSWORD\n'
    printf '            - name: VALKEY_URL\n              value: "redis://:$(VALKEY_PASSWORD)@valkey:6379/0"\n'
    printf '            - name: FERNET_KEY\n              valueFrom:\n                secretKeyRef:\n                  name: indramesh-backend-auth\n                  key: FERNET_KEY\n'
  fi
}

# A Job name must be a lowercase RFC 1123 subdomain: the backup set's
# 20261217T193013Z stamp is refused by the API server for its T and Z, so the
# Jobs carry a lowercase stamp of their own.
job_name_stamp() {
  date -u +%Y%m%d-%H%M%S
}

# wait_for_job <name> — 0 once the Job succeeded, 1 once it failed or after
# 1800s. `kubectl wait --for=condition=complete` cannot see a failed Job: with
# backoffLimit 0 a failed repair would still hold the run for the full timeout.
wait_for_job() {
  local name="$1" waited=0 status succeeded failed
  while [ "$waited" -lt 1800 ]; do
    status="$(kubectl_run get "job/$name" -o 'jsonpath={.status.succeeded} {.status.failed}' </dev/null 2>/dev/null | tr -d '\r' || true)"
    succeeded="${status%% *}"
    failed="${status#* }"
    if [ "${succeeded:-0}" -ge 1 ] 2>/dev/null; then
      return 0
    fi
    if [ "${failed:-0}" -ge 1 ] 2>/dev/null; then
      echo "restore: Job $name failed" >&2
      return 1
    fi
    sleep "${RESTORE_JOB_POLL_SECONDS:-5}"
    waited=$((waited + ${RESTORE_JOB_POLL_SECONDS:-5}))
  done
  echo "restore: Job $name did not finish within 1800s" >&2
  return 1
}

# The pods of both Jobs carry the label of the chart hook that runs the same
# commands (indramesh-maintenance-clear-queue for the cutover chain,
# indramesh-plugin-migration for the plugin runner). The chart's default-deny
# NetworkPolicies admit Postgres and Valkey traffic only for the labels they
# name; a restore-only label would leave the Job without a network. The Job
# object keeps its own label, so the restore's Jobs stay easy to find.
#
# The repair Job: the cutover chain, the restricted security context, a /tmp
# emptyDir (read-only root) and the shipped hook env. A failed Job keeps its
# pod: the logs are printed, the Job is not deleted, the tier stays quiesced.
run_repair_chain() {
  local chain name manifest chain_now=""
  chain="$RESTORE_CUTOVER_CHAIN"
  if [ -z "$chain" ]; then
    die_restore "the repair chain was not read in the preflight — refusing to run an empty chain (D-09/Q2)"
  fi
  chain_now="$(cutover_command_from_compose || true)"
  if [ "$chain_now" != "$chain" ]; then
    die_restore "the cutover service command changed between --check and the repair chain (read '$chain_now', planned '$chain') — docker-compose.yml was edited during the run; refusing a repair chain this run did not validate (D-09/Q2)"
  fi
  echo "restore: repair chain: $chain"
  read_job_inputs
  name="indramesh-restore-repair-$(job_name_stamp)"
  manifest="$RUN_TMP/repair-job.yaml"
  {
    printf 'apiVersion: batch/v1\n'
    printf 'kind: Job\n'
    printf 'metadata:\n'
    printf '  name: %s\n' "$name"
    printf '  namespace: %s\n' "$K3S_NAMESPACE"
    printf '  labels:\n    app.kubernetes.io/name: indramesh-restore-repair\n'
    printf 'spec:\n'
    printf '  backoffLimit: 0\n'
    printf '  activeDeadlineSeconds: 1800\n'
    printf '  template:\n'
    printf '    metadata:\n      labels:\n        app.kubernetes.io/name: indramesh-maintenance-clear-queue\n        app.kubernetes.io/component: restore-repair\n'
    printf '    spec:\n'
    printf '      restartPolicy: Never\n'
    printf '      containers:\n'
    printf '        - name: repair\n'
    printf '          image: "%s"\n' "$(yaml_dq "$K8S_BACKEND_IMAGE")"
    printf '          imagePullPolicy: IfNotPresent\n'
    printf '          command:\n            - sh\n            - -ec\n            - "%s"\n' "$(yaml_dq "$chain")"
    printf '          securityContext:\n'
    printf '            runAsNonRoot: true\n'
    printf '            allowPrivilegeEscalation: false\n'
    printf '            readOnlyRootFilesystem: true\n'
    printf '            seccompProfile:\n              type: RuntimeDefault\n'
    printf '            capabilities:\n              drop:\n                - ALL\n'
    print_job_env 1
    printf '          volumeMounts:\n'
    printf '            - name: job-tmp\n              mountPath: /tmp\n'
    printf '      volumes:\n'
    printf '        - name: job-tmp\n          emptyDir: {}\n'
  } > "$manifest"

  kubectl_run apply -f - < "$manifest" \
    || die_restore "the repair Job $name could not be applied — the tier stays quiesced"
  if ! wait_for_job "$name"; then
    kubectl_run logs "job/$name" --tail=-1 </dev/null >&2 || true
    die_restore "the repair Job $name failed or did not complete within 1800s — its pod and logs are kept for diagnosis; the tier stays quiesced and the CronJob stays suspended"
  fi
  kubectl_run delete job "$name" --ignore-not-found --wait=false </dev/null >/dev/null 2>&1 || true
  echo "restore: repair Job $name completed"
}

# The plugin runner: the post-upgrade hook's contract (command, env, the
# plugins-storage claim mounted read-only at the plugins mount path). Its own
# module entry point decides the exit code; a failed Job keeps its pod.
run_plugin_runner() {
  local name manifest
  read_job_inputs
  name="indramesh-restore-plugins-$(job_name_stamp)"
  manifest="$RUN_TMP/plugin-job.yaml"
  {
    printf 'apiVersion: batch/v1\n'
    printf 'kind: Job\n'
    printf 'metadata:\n'
    printf '  name: %s\n' "$name"
    printf '  namespace: %s\n' "$K3S_NAMESPACE"
    printf '  labels:\n    app.kubernetes.io/name: indramesh-restore-plugins\n'
    printf 'spec:\n'
    printf '  backoffLimit: 0\n'
    printf '  activeDeadlineSeconds: 1800\n'
    printf '  template:\n'
    printf '    metadata:\n      labels:\n        app.kubernetes.io/name: indramesh-plugin-migration\n        app.kubernetes.io/component: restore-plugins\n'
    printf '    spec:\n'
    printf '      restartPolicy: Never\n'
    printf '      containers:\n'
    printf '        - name: plugin-migration\n'
    printf '          image: "%s"\n' "$(yaml_dq "$K8S_BACKEND_IMAGE")"
    printf '          imagePullPolicy: IfNotPresent\n'
    printf '          command:\n            - python\n            - -m\n            - app.plugin_system.migrate\n'
    printf '          securityContext:\n'
    printf '            runAsNonRoot: true\n'
    printf '            allowPrivilegeEscalation: false\n'
    printf '            readOnlyRootFilesystem: true\n'
    printf '            seccompProfile:\n              type: RuntimeDefault\n'
    printf '            capabilities:\n              drop:\n                - ALL\n'
    print_job_env 0
    printf '            - name: INDRAMESH_PLUGINS_DIR\n              value: "/opt/indramesh/plugins"\n'
    printf '          volumeMounts:\n'
    printf '            - name: job-tmp\n              mountPath: /tmp\n'
    printf '            - name: plugins\n              mountPath: /opt/indramesh/plugins\n              readOnly: true\n'
    printf '      volumes:\n'
    printf '        - name: job-tmp\n          emptyDir: {}\n'
    printf '        - name: plugins\n          persistentVolumeClaim:\n            claimName: plugins-storage\n'
  } > "$manifest"

  kubectl_run apply -f - < "$manifest" \
    || die_restore "the plugin-runner Job $name could not be applied — the tier stays quiesced"
  if ! wait_for_job "$name"; then
    kubectl_run logs "job/$name" --tail=-1 </dev/null >&2 || true
    die_restore "the plugin-runner Job $name failed or did not complete within 1800s — its pod and logs are kept for diagnosis; the tier stays quiesced and the CronJob stays suspended"
  fi
  kubectl_run delete job "$name" --ignore-not-found --wait=false </dev/null >/dev/null 2>&1 || true
  echo "restore: plugin-runner Job $name completed"
}

# D-08: scale back to the counts quiesce read — never a guessed number — and
# restore the suspension flag it read. A CronJob the operator had turned off
# stays off; only a CronJob this run suspended is unsuspended again. The
# quiesce marker is cleared as soon as both deployments are scaled back: from
# there the tier is no longer at zero, so a late failure (the CronJob patch, a
# rollout) must report the scaled-back state instead of claiming a quiesce
# (WR-01).
resume() {
  echo "restore: scaling the application tier back (backend=$BACKEND_REPLICAS worker=$WORKER_REPLICAS)"
  kubectl_run scale deploy indramesh-backend --replicas="$BACKEND_REPLICAS" </dev/null \
    || die_restore "scaling deploy/indramesh-backend back to $BACKEND_REPLICAS failed — resume never invents a different count; the tier stays quiesced"
  BACKEND_RESTORED=1
  kubectl_run scale deploy indramesh-worker --replicas="$WORKER_REPLICAS" </dev/null \
    || die_restore "scaling deploy/indramesh-worker back to $WORKER_REPLICAS failed while deploy/indramesh-backend is already back at $BACKEND_REPLICAS — resume never invents a different count; scale the worker by hand"
  # Both deployments are back at their counts: the tier is scaled back, not
  # quiesced, whatever fails next.
  TIER_QUIESCED=0
  TIER_SCALED_BACK=1
  if [ "$CRONJOB_SUSPENDED" = "true" ]; then
    echo "restore: CronJob indramesh-backup was already suspended before the restore; it stays suspended rather than waking a CronJob the operator turned off"
  else
    kubectl_run patch cronjob indramesh-backup -p '{"spec":{"suspend":false}}' </dev/null \
      || die_restore "unsuspending the indramesh-backup CronJob failed — the tier is scaled back (backend=$BACKEND_REPLICAS worker=$WORKER_REPLICAS) but the CronJob stays suspended until an operator patches it"
    echo "restore: CronJob indramesh-backup unsuspended"
  fi
  kubectl_run rollout status deploy/indramesh-backend --timeout=300s </dev/null \
    || die_restore "the backend rollout did not become ready within 300s after being scaled to $BACKEND_REPLICAS — the tier is scaled back and the CronJob is handled; inspect the pods"
  kubectl_run rollout status deploy/indramesh-worker --timeout=300s </dev/null \
    || die_restore "the worker rollout did not become ready within 300s after being scaled to $WORKER_REPLICAS — the tier is scaled back; inspect the pods"
  echo "restore: application tier restored (backend=$BACKEND_REPLICAS worker=$WORKER_REPLICAS)"
}

# D-11 (Amendment 2026-12-03): the restore closes with the consistency report,
# the orphan sweep and a reindex through the locked admin login. LOG_FORMAT=json
# is pinned in the pod and the decoded log record is read through the shared
# helpers; a count is never assumed. The base URL is ${BASE_URL} when exported
# (an operator whose kubeconfig points at a remote cluster names its address)
# and restore_local_base_url otherwise: the shell's HTTPS_PORT, the deployment
# env file's HTTPS_PORT, then the bare https://localhost of the chart's ingress
# on 443. A failed login names its cause — TLS is named as TLS, and only an
# HTTP 401/403 names ADMIN_PASSWORD (WR-3/WR-4). The login password comes
# from the deployment env file — never TEST_ENV_FILE — and a failed login is red.
post_run() {
  local out err rc=0 missing sweep_out sweep_err report_file sweep_line line
  local base_url token token_file

  out="$RUN_TMP/consistency.out"
  err="$RUN_TMP/consistency.err"
  rc=0
  kubectl_run exec -i deploy/indramesh-backend -- env LOG_FORMAT=json python -m app.maintenance check-consistency --json \
    >"$out" 2>"$err" </dev/null || rc=$?
  case "$rc" in
    0|1) ;;
    *) die_restore "check-consistency failed to run (exit $rc) — the consistency report is part of the restored state; see $err" ;;
  esac
  missing="$(restore_consistency_missing_blobs "$out")" \
    || die_restore "the consistency report could not be read (no consistency check report record, an undecodable report_text, or an unreadable/refused missing_blobs category) — the count is never assumed to be zero"
  echo "restore: consistency missing_blobs=${missing#* }"

  sweep_out="$RUN_TMP/consistency-apply.out"
  sweep_err="$RUN_TMP/consistency-apply.err"
  rc=0
  kubectl_run exec -i deploy/indramesh-backend -- env LOG_FORMAT=json python -m app.maintenance check-consistency --apply --json \
    >"$sweep_out" 2>"$sweep_err" </dev/null || rc=$?
  case "$rc" in
    0|1) ;;
    *) die_restore "the orphan sweep failed to run (exit $rc) — see $sweep_err; the tier is restored but the sweep did not complete" ;;
  esac
  report_file="$RUN_TMP/consistency-apply.report"
  restore_consistency_report_json "$sweep_out" "$report_file" \
    || die_restore "the orphan sweep report could not be read"
  sweep_line="$(python3 - "$report_file" <<'PY'
import json
import sys

report = json.load(open(sys.argv[1], encoding="utf-8"))
summary = report.get("summary", {})
print(f"deleted={int(summary.get('deleted', 0))} failed={int(summary.get('failed', 0))}")
for entry in report.get("categories", []):
    if isinstance(entry, dict) and entry.get("state") == "refused":
        print(f"refused:{entry.get('name', '<unknown>')}:{entry.get('reason') or '<no reason>'}")
PY
)" || die_restore "the orphan sweep report could not be read"
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    case "$line" in
      refused:*)
        echo "restore: sweep WARNING: category ${line#refused:} — a named safety brake, not a restore failure (D-11)"
        ;;
      *)
        echo "restore: sweep $line"
        ;;
    esac
  done <<< "$sweep_line"

  base_url="${BASE_URL:-}"
  [ -n "$base_url" ] || base_url="$(restore_local_base_url "$(restore_env_file)" "")"
  base_url="${base_url%/}"
  token_file="$RUN_TMP/login.token"
  rc=0
  restore_api_login "$base_url" "$(restore_env_file)" >"$token_file" || rc=$?
  chmod 600 "$token_file" 2>/dev/null || true
  token="$(sed -n '1p' "$token_file" 2>/dev/null || true)"
  if [ "$rc" -ne 0 ] || [ -z "$token" ]; then
    die_restore "the admin login at $base_url failed: $(restore_login_diagnosis); TEST_ENV_FILE is never the source (D-11)"
  fi
  restore_api_reindex_all "$base_url" "$token" 300 \
    || die_restore "the search reindex did not complete — the search index is part of the restored state (D-11)"
  echo "restore: reindex SUCCESS"
}

# D-07: no automatic JWT rotation (the script never writes .env). On the same
# instance only tokens revoked after the backup become valid again (the
# blocklists survive the purged Valkey); on a new host Valkey is empty and every
# unexpired revoked token is valid again, so the rotation is mandatory there.
print_jwt_recommendation() {
  cat <<'EOF'
restore: ============================================================================
restore: JWT_SECRET_KEY must be rotated after a disaster restore.
restore: Generate a new key with:  openssl rand -hex 32
restore:   Same instance: only tokens revoked after the backup become valid again —
restore:   the token blocklists survive the Valkey purge, so the rotation closes that gap.
restore:   New host: Valkey is empty and there is no blocklist — every revoked,
restore:   unexpired token is valid again, so the rotation is mandatory there.
restore: Update JWT_SECRET_KEY in the deployment env file yourself; this script never
restore: writes it (D-02/D-07).
restore: ============================================================================
EOF
}

main() {
  parse_args "$@"
  assert_main_checkout
  preflight_kubeconfig
  preflight_env_file
  preflight_set
  resolve_target
  preflight_backup_cronjob
  preflight_version
  preflight_key
  preflight_plugin_code
  preflight_tls
  preflight_repair_chain
  print_preflight
  if [ "$CHECK_ONLY" -eq 1 ]; then
    echo "restore: check passed"
    exit 0
  fi

  cd "$ROOT"
  RUN_TMP="$(mktemp -d "${TMPDIR:-/tmp}/indramesh-restore.XXXXXX")"
  trap cleanup_on_exit EXIT
  restore_take_lock || exit 1
  quiesce
  empty_database
  restore_database
  empty_storage
  restore_storage
  restore_plugin_code
  restore_tls
  run_repair_chain
  run_plugin_runner
  resume
  post_run
  print_jwt_recommendation
  echo "restore: complete"
}

main "$@"
