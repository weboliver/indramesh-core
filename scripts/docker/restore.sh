#!/bin/bash
# scripts/docker/restore.sh — the Compose host script that restores one
# complete backup set into the instance it names (Phase 337, BAK-08).
#
# One command, `RESTORE_TARGET=<project> ./restore_indramesh_docker.sh <set>`,
# stops the stack, empties the instance, loads the dump, restores storage,
# plugin code and TLS, runs the shipped `cutover` repair chain and starts the
# stack again. The set primitives (is_complete_set, verify_set,
# set_manifest_value) stay in the POSIX core deploy/helm/indramesh/backup.sh;
# this script sources it with BACKUP_SH_SOURCE_ONLY=1 and adds only the
# Compose-specific steps.
#
# Operator surface: one positional <set> plus exactly two flags, --check
# (read-only preflight, D-03) and --accept-key-mismatch (D-05), and the
# environment variable RESTORE_TARGET (D-06). BACKUP_ENV_FILE names the
# deployment env file explicitly; the default is $ROOT/.env. TEST_ENV_FILE is
# the project environment (`release/lib/test_env.sh`) and deliberately carries
# no DB_USER/DB_PASSWORD/FERNET_KEY/ADMIN_PASSWORD, so it is never the secret
# source.
#
# Every `docker compose exec` carries -T and </dev/null; every `run` carries
# -T --no-deps. Archives are fed through `<` redirection, never `cat |`
# (POSIX-pipefail trap). On any failure the script exits non-zero naming the
# step and leaves the stack stopped — no rollback and no automatic restart.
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
# shellcheck source=scripts/lib/restore_host.sh
. "$ROOT/scripts/lib/restore_host.sh"

CHECK_ONLY=0
ACCEPT_KEY_MISMATCH=0
SET_ARG=""
SET_DIR=""
RUN_TMP=""
RESTORE_TARGET_NAME=""
RESTORE_TLS_PLAN="none"
RESTORE_PLUGIN_EXTRACT="no"
RESTORE_PLUGIN_AFFECTED=""
RESTORE_CUTOVER_CHAIN=""
RESTORE_LOCK_FILE=""

usage() {
  cat >&2 <<'EOF'
usage: restore_indramesh_docker.sh <set> [--check] [--accept-key-mismatch]

  <set>                    a complete Compose backup set (indramesh-<UTC-TS>)
  --check                  run every pre-write check and stop; writes nothing
  --accept-key-mismatch    proceed despite a key-fingerprint mismatch (loud warning)

  The target project is mandatory and is named by the environment:
    RESTORE_TARGET=<compose-project> ./restore_indramesh_docker.sh <set>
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

# Repo rule (336 D-22): never run Compose from a git worktree. In the main
# checkout --git-common-dir and --git-dir resolve to the same path; in a linked
# worktree --git-dir lives below --git-common-dir. Both probes tolerate
# failure, so a checkout without .git or a host without git is not refused.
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
# DB_APP_USER and PLUGIN_DB_USER; the script never writes it.
restore_env_file() {
  printf '%s\n' "${BACKUP_ENV_FILE:-$ROOT/.env}"
}

# D-06: the target is mandatory. The actual project is resolved from
# `docker compose config`; when a container of that project exists, its
# com.docker.compose.project.working_dir label is compared with $ROOT. Nothing
# is stopped before both comparisons passed.
resolve_target() {
  local expected actual ids first workdir
  expected="${RESTORE_TARGET:-}"
  if [ -z "$expected" ]; then
    die_restore "RESTORE_TARGET is not set — the target is mandatory: RESTORE_TARGET=<compose-project> ./restore_indramesh_docker.sh <set> (D-06)"
  fi
  actual="$(docker compose config </dev/null 2>/dev/null | sed -n 's/^name:[[:space:]]*//p' | sed -n '1p' || true)"
  if [ -z "$actual" ]; then
    die_restore "could not resolve the actual Compose project from 'docker compose config' — expected RESTORE_TARGET=$expected, actual=<none> (D-06)"
  fi
  if [ "$actual" != "$expected" ]; then
    die_restore "the resolved Compose project ($actual) does not match RESTORE_TARGET ($expected) — refusing to restore into a different instance (D-06)"
  fi
  RESTORE_TARGET_NAME="$actual"
  ids="$(docker ps -a --filter "label=com.docker.compose.project=$actual" --format '{{.ID}}' </dev/null 2>/dev/null || true)"
  if [ -n "$ids" ]; then
    first="$(printf '%s\n' "$ids" | sed -n '1p')"
    workdir="$(docker inspect --format '{{ index .Config.Labels "com.docker.compose.project.working_dir" }}' "$first" </dev/null 2>/dev/null || true)"
    if [ -n "$workdir" ] && [ "$workdir" != "$ROOT" ]; then
      die_restore "the Compose project $actual belongs to $workdir, not to this checkout ($ROOT) — refusing to restore into another working tree (D-06)"
    fi
    if [ -n "$workdir" ]; then
      echo "restore: target project=$actual checkout=$workdir"
    else
      echo "restore: target project=$actual (the project's container carries no working-dir label)"
    fi
  else
    echo "restore: target project=$actual (no container carries the working-dir label; the project has never been started)"
  fi
}

# The set is proven complete and byte-intact before anything else reads its
# payload: is_complete_set, verify_set, then backup_shape=compose.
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
  if [ "$shape" != "compose" ]; then
    die_restore "the set $set carries backup_shape=${shape:-<missing>}; this is the Compose restore path and a k3s-shaped set is never restored into a Compose project (D-06)"
  fi
  SET_DIR="$set"
  echo "restore: set $set (complete, shape=compose, hashes verified)"
}

# D-05: the target's Fernet keys are compared as fingerprints. A target key
# the parser cannot read is `missing` with the parser's reason, never a silent
# mismatch. A missing deployment env file refuses here, before any comparison,
# and never falls back to TEST_ENV_FILE (which holds no key).
preflight_key() {
  local env_file fp old_fp rc verdict
  env_file="$(restore_env_file)"
  if [ ! -f "$env_file" ]; then
    die_restore "the deployment env file $env_file does not exist — lay the set's env copy down as .env (or name the file with BACKUP_ENV_FILE); TEST_ENV_FILE is the project environment and deliberately carries no key (D-02/D-05)"
  fi

  fp=""
  rc=0
  backup_env_key "$env_file" FERNET_KEY || rc=$?
  case "$rc" in
    0) fp="$(fingerprint_value "$BACKUP_ENV_KEY_VALUE")" ;;
    2) echo "restore: key source=env FERNET_KEY unreadable: $BACKUP_ENV_KEY_REASON" >&2 ;;
  esac

  old_fp=""
  rc=0
  backup_env_key "$env_file" FERNET_KEY_OLD || rc=$?
  case "$rc" in
    0) old_fp="$(fingerprint_value "$BACKUP_ENV_KEY_VALUE")" ;;
    2) echo "restore: WARNING: FERNET_KEY_OLD in $env_file is unreadable: $BACKUP_ENV_KEY_REASON" >&2 ;;
  esac

  verdict=0
  restore_key_verdict "$SET_DIR/MANIFEST" "env" "$fp" "$old_fp" || verdict=$?
  case "$verdict" in
    0) ;;
    2)
      die_restore "the deployment env file $env_file carries no usable Fernet key (FERNET_KEY missing/empty or unreadable) — the set's fernet_key_sha256 cannot be matched; restore the key from custody (D-05)"
      ;;
    1)
      if [ "$ACCEPT_KEY_MISMATCH" -eq 1 ]; then
        echo "restore: key source=env match=accepted-mismatch (--accept-key-mismatch)"
        echo "restore: WARNING: the Fernet keys differ from the set — values encrypted under the set's key now fail loudly (affected service accounts and plugin secrets answer a bounded decryption error until the key is fixed); python -m app.maintenance rotate-fernet-key --check lists them" >&2
      else
        die_restore "the target Fernet key does not match the set's fernet_key_sha256 — refusing the restore; pass --accept-key-mismatch to proceed with a loud decryption-failure warning"
      fi
      ;;
  esac
}

# D-04: the set's alembic_head must be a known revision in the target code —
# a set newer than the code is refused before the first write, an older set is
# allowed (the backend start migrates it forward). The spelling is validated
# once, before either branch: the container branch matches the head as a grep
# pattern, so an unvalidated `.*` or `[a-z_]+` from the manifest would match any
# history and defeat the guard. The known-revision source is
# the running backend (`alembic history`) when it answers, the checkout scan
# otherwise; the source is named either way. core_version is printed and a
# drift is a warning, never a refusal. Every plugin.<name>.head is checked the
# same way: an unknown head, or a plugin missing from the checkout, refuses —
# python -m app.plugin_system.migrate exits 0 on plugin errors and would leave
# a half-restored installation.
preflight_version() {
  local head source known=1 rc=0 history set_version checkout_version escaped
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
  if [ -n "$(docker compose ps -q backend </dev/null 2>/dev/null || true)" ]; then
    source="container"
    escaped="$(printf '%s' "$head" | sed 's/[.]/\\./g')"
    # The history is read into a variable first: a `… | grep -Eq` pipeline under
    # `set -o pipefail` reports 141 whenever grep exits before alembic finished
    # writing, so a known head was refused as unknown on the real Host-A run
    # (found 2026-12-03). A here-string has no producer to kill.
    history="$(docker compose exec -T backend alembic history </dev/null 2>/dev/null || true)"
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
    echo "restore: WARNING: the set was taken from core $set_version and the checkout is $checkout_version — an older set is migrated forward on start, this is not a refusal (D-04)" >&2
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

# D-14 (comparison precised in the Plan review 2026-12-03): the manifest's
# plugin.<name>.sha256 hashes plugin.toml alone, so a code change that kept
# plugin.toml would compare equal. The CONTENT is compared instead: the set's
# plugin tree is extracted into a temporary directory and every plugin is
# `diff -rq`'d against the checkout with the set's own exclusions. No
# difference means extract=no. Any difference, a plugin missing from the
# checkout or a member missing from the archive means extract=yes — but only
# when plugins/ carries no uncommitted changes; otherwise the restore refuses
# before the first write and names the affected plugins (a restore never
# overwrites a working tree). A checkout plugin the set does not carry is a
# warning: its tables are not in the restored database and the plugin runner
# creates them empty.
preflight_plugin_code() {
  local tmp name affected="" listed="" dir status
  RESTORE_PLUGIN_EXTRACT="no"
  RESTORE_PLUGIN_AFFECTED=""
  restore_tar_members_safe "$SET_DIR/plugins.tar.gz" "./" \
    || die_restore "the set's plugins.tar.gz failed the member-prefix check — refusing to extract a foreign archive"

  tmp="$RUN_TMP/plugins-compare"
  mkdir -p "$tmp"
  if ! tar xzf "$SET_DIR/plugins.tar.gz" -C "$tmp"; then
    die_restore "the set's plugins.tar.gz could not be extracted for the content comparison"
  fi

  while IFS= read -r name; do
    [ -n "$name" ] || continue
    case "$name" in
      .|..|*[!A-Za-z0-9._-]*)
        die_restore "the manifest names a plugin outside [A-Za-z0-9._-]: '$name' — refusing to derive a path from it"
        ;;
    esac
    if [ ! -d "$tmp/$name" ] || [ ! -d "$ROOT/plugins/$name" ]; then
      affected="${affected:+$affected }$name"
      continue
    fi
    if ! diff -rq --exclude=__pycache__ --exclude='*.pyc' --exclude=node_modules \
      "$tmp/$name" "$ROOT/plugins/$name" >/dev/null 2>&1; then
      affected="${affected:+$affected }$name"
    fi
  done < <(restore_manifest_plugin_names "$SET_DIR/MANIFEST")

  listed="$(restore_manifest_plugin_names "$SET_DIR/MANIFEST" | tr '\n' ' ')"
  for dir in "$ROOT"/plugins/*/; do
    [ -d "$dir" ] || continue
    name="$(basename "$dir")"
    case " $listed " in
      *" $name "*) ;;
      *) echo "restore: WARNING: plugins/$name exists in the checkout but not in the set — its tables are not in the restored database; the plugin runner creates them empty (D-14)" >&2 ;;
    esac
  done

  if [ -z "$affected" ]; then
    echo "restore: plugin code extract=no (content matches the set)"
    return 0
  fi

  status="$(git -C "$ROOT" status --porcelain -- plugins/ 2>/dev/null || true)"
  if [ -n "$status" ]; then
    die_restore "the plugin code in the set differs from the checkout for: $affected — but plugins/ carries uncommitted changes; a restore never overwrites a working tree, commit or move the changes first (D-14)"
  fi
  RESTORE_PLUGIN_EXTRACT="yes"
  RESTORE_PLUGIN_AFFECTED="$affected"
  echo "restore: plugin code extract=yes plugins=$affected (content differs from the set; the checkout tree is clean)"
}

# TLS: a Compose set records `compose-certs` and must carry both files, or
# `none` and plans nothing. Every other tls.nginx.source is a k3s shape and is
# refused (D-06).
preflight_tls() {
  local source
  source="$(set_manifest_value "$SET_DIR/MANIFEST" tls.nginx.source || true)"
  case "$source" in
    compose-certs)
      if [ ! -f "$SET_DIR/tls/nginx.crt" ] || [ ! -f "$SET_DIR/tls/nginx.key" ]; then
        die_restore "the set records tls.nginx.source=compose-certs but tls/nginx.crt or tls/nginx.key is missing — refusing a partial TLS restore"
      fi
      RESTORE_TLS_PLAN="compose-certs"
      echo "restore: tls source=compose-certs planned=nginx/certs/server.crt+server.key"
      ;;
    none|'')
      RESTORE_TLS_PLAN="none"
      echo "restore: tls source=${source:-none} planned=none"
      ;;
    *)
      die_restore "the set records tls.nginx.source=$source, which is a k3s TLS shape — the Compose restore installs compose-certs or nothing; refusing the shape mismatch (D-06)"
      ;;
  esac
}

print_preflight() {
  echo "restore: preflight ok (set=$SET_DIR target=$RESTORE_TARGET_NAME plugin_code=$RESTORE_PLUGIN_EXTRACT tls=$RESTORE_TLS_PLAN)"
}

# D-08: the script owns the lifecycle. `stop`, never `down`; only postgres and
# valkey start for the load; a failed step leaves the stack stopped and is
# named. No step deletes, rewrites or `down -v`s anything the script did not
# create.
stop_stack() {
  echo "restore: stopping the stack"
  docker compose stop || die_restore "docker compose stop failed — the stack state is unknown; not continuing"
}

start_data_services() {
  echo "restore: starting postgres and valkey"
  docker compose up -d --wait postgres valkey || die_restore "postgres/valkey did not become healthy — the stack stays stopped"
}

# The empty instance is the first write: the application database is dropped
# and recreated empty (never restored over the existing rows), which follows
# every pre-write check.
empty_database() {
  echo "restore: emptying the application database"
  docker compose exec -T postgres sh -c 'dropdb -U "$POSTGRES_USER" --if-exists "$POSTGRES_DB" && createdb -U "$POSTGRES_USER" "$POSTGRES_DB"' </dev/null \
    || die_restore "dropdb/createdb failed — the application database was not recreated; the stack stays stopped"
}

# The dump reaches pg_restore on stdin. The exit status and the captured stderr
# are BOTH the verdict: the missing-role class on an ownership/grant statement
# is tolerated and counted, everything else is red and named with its line, and
# a non-zero exit with no tolerated block is red whatever the stderr says — the
# exit status is the only signal for a refused exec, a killed process or a
# missing pg_restore (CR-01). The role names come from the target env file, so a
# role outside DB_APP_USER/PLUGIN_DB_USER is fatal. `pg_restore` runs without
# --exit-on-error and the ownership statements stay in the dump (never
# --no-owner/--no-acl).
restore_database() {
  local err="$RUN_TMP/pg_restore.err" rc=0 app_role="" plugin_role="" rrc=0
  echo "restore: loading the database dump"
  docker compose exec -T postgres sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
    < "$SET_DIR/database.dump" 2>"$err" || rc=$?

  rrc=0
  backup_env_key "$(restore_env_file)" DB_APP_USER || rrc=$?
  if [ "$rrc" -eq 0 ]; then app_role="$BACKUP_ENV_KEY_VALUE"; fi
  rrc=0
  backup_env_key "$(restore_env_file)" PLUGIN_DB_USER || rrc=$?
  if [ "$rrc" -eq 0 ]; then plugin_role="$BACKUP_ENV_KEY_VALUE"; fi

  if ! restore_classify_pg_restore "$err" "$rc" "$app_role" "$plugin_role"; then
    die_restore "the dump was not loaded: pg_restore exited $rc and its stderr carries an error outside the tolerated missing-role class (or an errors-ignored count mismatch) — the offending line is named above; the stack stays stopped"
  fi
  echo "restore: database loaded (tolerated role blocks: $RESTORE_PG_TOLERATED, errors ignored: $RESTORE_PG_IGNORED)"
}

empty_storage() {
  echo "restore: emptying the storage volume"
  docker compose run --rm --no-deps -T --entrypoint sh storage -c 'rm -rf /data/storage/*' </dev/null \
    || die_restore "emptying the storage volume failed — the stack stays stopped"
}

restore_storage() {
  restore_tar_members_safe "$SET_DIR/storage.tar.gz" "storage/" \
    || die_restore "the set's storage.tar.gz failed the member-prefix check — refusing to extract a foreign archive"
  echo "restore: extracting the storage archive"
  docker compose run --rm --no-deps -T --entrypoint sh storage -c 'tar xzf - -C /data' \
    < "$SET_DIR/storage.tar.gz" \
    || die_restore "restoring the storage archive failed — the stack stays stopped"
}

# D-14: extraction only when preflight_plugin_code planned it (content
# difference on a clean tree), after the archive passed the member-prefix
# check. The archive is the source, never the temporary comparison copy.
restore_plugin_code() {
  if [ "$RESTORE_PLUGIN_EXTRACT" != "yes" ]; then
    echo "restore: plugin code unchanged in the checkout"
    return 0
  fi
  restore_tar_members_safe "$SET_DIR/plugins.tar.gz" "./" \
    || die_restore "the set's plugins.tar.gz failed the member-prefix check — refusing to extract a foreign archive"
  tar xzf "$SET_DIR/plugins.tar.gz" -C "$ROOT/plugins" \
    || die_restore "the plugin archive could not be extracted into plugins/ — the stack stays stopped"
  echo "restore: plugin code extracted into plugins/ ($RESTORE_PLUGIN_AFFECTED)"
}

# TLS: only the planned compose-certs install, with the key at mode 600 and
# the certificate at mode 644. install -d makes the install work in a checkout
# that never had an nginx/certs/ directory.
restore_tls() {
  if [ "$RESTORE_TLS_PLAN" != "compose-certs" ]; then
    echo "restore: tls nothing installed (tls.nginx.source=none)"
    return 0
  fi
  install -d -m 755 "$ROOT/nginx/certs" \
    || die_restore "could not create $ROOT/nginx/certs — the TLS material was not installed"
  install -m 600 "$SET_DIR/tls/nginx.key" "$ROOT/nginx/certs/server.key" \
    || die_restore "could not install nginx/certs/server.key"
  install -m 644 "$SET_DIR/tls/nginx.crt" "$ROOT/nginx/certs/server.crt" \
    || die_restore "could not install nginx/certs/server.crt"
  echo "restore: tls installed nginx/certs/server.key (600) and nginx/certs/server.crt (644)"
}

# The repair chain is the shipped `cutover` service command, never a second
# copy: read it from docker-compose.yml, print it, and refuse when it cannot be
# read. It clears the queue, migrates, recreates roles/grants and purges the
# cache namespaces the restore must drop (D-09).
cutover_command_from_compose() {
  local line
  line="$(grep -F 'DB_APP_USER= python -m app.maintenance clear-queue' "$ROOT/docker-compose.yml" 2>/dev/null | sed -n '1p' || true)"
  [ -n "$line" ] || return 1
  line="$(printf '%s' "$line" | sed -e 's/^[[:space:]]*-[[:space:]]*//' -e 's/^"//' -e 's/"$//')"
  printf '%s\n' "$line"
}

# WR-07: the repair chain is read in the preflight, not after the database and
# the storage volume were emptied. It is a side-effect-free read of this
# checkout's docker-compose.yml, so `--check` covers it — which is what
# docs/OPERATIONS.md promises — and a renamed `cutover:` command can no longer
# turn a restore into "destroy the instance, then refuse".
preflight_repair_chain() {
  RESTORE_CUTOVER_CHAIN="$(cutover_command_from_compose || true)"
  if [ -z "$RESTORE_CUTOVER_CHAIN" ]; then
    die_restore "the cutover service command cannot be read from $ROOT/docker-compose.yml — the restore never substitutes its own copy of the repair chain (D-09)"
  fi
  echo "restore: repair chain read from docker-compose.yml"
}

run_repair_chain() {
  local chain="" chain_now=""
  chain="$RESTORE_CUTOVER_CHAIN"
  if [ -z "$chain" ]; then
    die_restore "the repair chain was not read in the preflight — refusing to run an empty chain (D-09)"
  fi
  chain_now="$(cutover_command_from_compose || true)"
  if [ "$chain_now" != "$chain" ]; then
    die_restore "the cutover service command changed between --check and the repair chain (read '$chain_now', planned '$chain') — docker-compose.yml was edited during the run; refusing a repair chain this run did not validate (D-09)"
  fi
  echo "restore: repair chain: $chain"
  docker compose --profile maintenance run -T --no-deps --rm cutover \
    || die_restore "the cutover repair chain failed — the stack stays stopped"
}

start_stack() {
  echo "restore: starting the rest of the stack"
  docker compose up -d --wait \
    || die_restore "the stack did not reach a healthy state after the restore — nothing half-restored keeps running"
}

# D-11 (Amendment 2026-12-03): the restore closes with the consistency report,
# the orphan sweep and the reindex. The maintenance verbs print their report as
# the report_text of ONE log record, so LOG_FORMAT=json is pinned in the
# container and the decoded record is read through the shared helpers; a count
# is never assumed. check-consistency exits 1 for findings (a report, green)
# and 2 when the run failed (red); the --apply sweep has the same contract, so
# every other non-zero exit is red as well (WR-08). The reindex goes through
# the locked admin login: no login-free verb exists and none is built. Its base
# URL resolves in this order: the exported BASE_URL, then the loopback address
# from restore_local_base_url — the shell's HTTPS_PORT, the deployment env
# file's HTTPS_PORT, then 8443; a plaintext HTTP_PORT is never used for an
# https URL (WR-4). A failed login names its cause: a TLS rejection is named as
# TLS, and only an HTTP 401/403 names ADMIN_PASSWORD (WR-3).
post_run() {
  local env_file out err rc=0 missing sweep_out sweep_err report_file sweep_line line
  local base_url token

  env_file="$(restore_env_file)"
  out="$RUN_TMP/consistency.out"
  err="$RUN_TMP/consistency.err"
  rc=0
  docker compose exec -T -e LOG_FORMAT=json backend python -m app.maintenance check-consistency --json \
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
  docker compose exec -T -e LOG_FORMAT=json backend python -m app.maintenance check-consistency --apply --json \
    >"$sweep_out" 2>"$sweep_err" </dev/null || rc=$?
  case "$rc" in
    0|1) ;;
    *) die_restore "the orphan sweep failed to run (exit $rc) — see $sweep_err; the stack is restored but the sweep did not complete" ;;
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
  [ -n "$base_url" ] || base_url="$(restore_local_base_url "$env_file" 8443)"
  base_url="${base_url%/}"
  token=""
  local token_file="$RUN_TMP/login.token"
  rc=0
  restore_api_login "$base_url" "$env_file" >"$token_file" || rc=$?
  chmod 600 "$token_file" 2>/dev/null || true
  token="$(sed -n '1p' "$token_file" 2>/dev/null || true)"
  if [ "$rc" -ne 0 ] || [ -z "$token" ]; then
    die_restore "the admin login at $base_url failed: $(restore_login_diagnosis)"
  fi
  restore_api_reindex_all "$base_url" "$token" 300 \
    || die_restore "the search reindex did not complete — the search index is part of the restored state (D-11)"
  echo "restore: reindex SUCCESS"

  docker compose exec -T postgres sh -c 'vacuumdb -U "$POSTGRES_USER" --analyze-in-stages "$POSTGRES_DB"' </dev/null \
    || echo "restore: WARNING: vacuumdb --analyze-in-stages failed — best effort only" >&2
  return 0
}

# D-07: no automatic JWT rotation (the script never writes .env). The closing
# block names both cases: on the same instance only tokens revoked after the
# backup become valid again (the blocklists survive the purged Valkey), on a
# new host every unexpired revoked token is valid again because Valkey is
# empty — there the rotation is mandatory.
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
  # Every docker call runs from the checkout, so `docker compose` finds its
  # project file without -f/-p and the caller's working directory is irrelevant.
  cd "$ROOT"
  RUN_TMP="$(mktemp -d "${TMPDIR:-/tmp}/indramesh-restore.XXXXXX")"
  trap cleanup_run_tmp EXIT

  preflight_set
  resolve_target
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

  restore_take_lock || exit 1
  stop_stack
  start_data_services
  empty_database
  restore_database
  empty_storage
  restore_storage
  restore_plugin_code
  restore_tls
  run_repair_chain
  start_stack
  post_run
  print_jwt_recommendation
  echo "restore: complete"
}

main "$@"
