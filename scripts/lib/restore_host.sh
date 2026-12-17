#!/bin/bash
# restore_host.sh — bash helpers shared by the two host restore scripts
# (scripts/docker/restore.sh, scripts/k8s/restore.sh) and the release drill
# (Phase 337, BAK-08).
#
# Sourceable; sources nothing itself. The set primitives stay where Phase 336
# put them (is_complete_set, verify_set, set_manifest_value in
# deploy/helm/indramesh/backup.sh), the one env parser and the fingerprint
# helper come from scripts/k8s/lib/common.sh and scripts/lib/backup_host.sh,
# and every caller sources those before this file.
#
# Conventions shared with the backup side:
#   * every refusal and failure line starts with `restore: ERROR:` and names
#     the value it refused;
#   * secrets travel through backup_env_key (the ONE parser) and are hashed
#     with fingerprint_value — a value never reaches argv, stdout or stderr;
#   * `pg_restore`'s exit status is the transport verdict and its stderr is the
#     error verdict: restore_classify_pg_restore tolerates a non-zero exit only
#     when the stderr names the missing-role blocks it counts, and cross-checks
#     the `errors ignored on restore` count. A non-zero exit with no tolerated
#     block — a refused exec, a killed process, a missing binary — is never
#     "database loaded";
#   * an archive is listed and prefix-checked before extraction.

# restore_manifest_plugin_names <manifest>
# One plugin name per line, taken from the plugin.<name>.head lines — the
# manifest's complete plugin list. plugin_count is the cross-check, not the
# source: a hand-edited manifest cannot hide a plugin from the preflight.
restore_manifest_plugin_names() {
  local manifest="${1:-}"
  [ -f "$manifest" ] || return 1
  sed -n 's|^plugin\.\(.*\)\.head=.*$|\1|p' "$manifest" | sort -u
}

# restore_revision_known <versions-glob> <revision>
#   0  the revision is known under the glob (or the revision is empty: a plugin
#      without a database contract has no head to look up)
#   1  the revision is unknown — a set newer than the code
#   2  the revision is not a valid revision spelling (refuse before grep)
# Both the Core and the plugin revisions spell themselves `revision: str = "…"`.
# The revision reaches grep only after the ^[A-Za-z0-9_.-]{1,64}$ check, so a
# manifest cannot inject a pattern; a literal dot is escaped for the same
# reason.
restore_revision_known() {
  local glob="${1:-}" revision="${2:-}" file escaped
  if [ -z "$revision" ]; then
    return 0
  fi
  case "$revision" in
    .|..) return 2 ;;
  esac
  case "$revision" in
    *[!A-Za-z0-9_.-]*) return 2 ;;
  esac
  [ "${#revision}" -le 64 ] || return 2
  escaped="$(printf '%s' "$revision" | sed 's/[.]/\\./g')"
  for file in $glob; do
    [ -f "$file" ] || continue
    if grep -Eq "^revision[[:space:]]*:[[:space:]]*str[[:space:]]*=[[:space:]]*[\"']${escaped}[\"'][[:space:]]*$" "$file"; then
      return 0
    fi
  done
  return 1
}

# restore_key_verdict <manifest> <source-label> <fernet-fingerprint> <old-fingerprint-or-empty>
# Compares FINGERPRINTS the caller computed with fingerprint_value — never a
# value and never a fixed env path — so the Compose script (values from the
# deployment env file), the k3s script (values from the backend-auth Secret)
# and the drill reach one comparison. Sets RESTORE_KEY_STATE to
# match|old-match|mismatch|missing and prints one `restore: key …` line naming
# the source label, the set fingerprint and, for a match, which target key
# matched.
#   0  the set's fernet_key_sha256 matches FERNET_KEY or FERNET_KEY_OLD
#   1  mismatch (the caller refuses unless --accept-key-mismatch was passed)
#   2  missing: the target carries no usable key at all
# A set that carries fernet_key_old_sha256 which matches neither target key is
# a loud warning, never an abort: values from the rotation window now fail to
# decrypt loudly and rotate-fernet-key --check lists them.
restore_key_verdict() {
  local manifest="${1:-}" source_label="${2:-}" target_fp="${3:-}" target_old_fp="${4:-}"
  local set_fp set_old_fp
  RESTORE_KEY_STATE="missing"
  set_fp="$(set_manifest_value "$manifest" fernet_key_sha256 || true)"
  set_old_fp="$(set_manifest_value "$manifest" fernet_key_old_sha256 || true)"
  if [ -z "$set_fp" ]; then
    echo "restore: key source=$source_label set=<missing> match=none — the set names no fernet_key_sha256" >&2
    return 2
  fi
  if [ -z "$target_fp" ] && [ -z "$target_old_fp" ]; then
    echo "restore: key source=$source_label set=$set_fp match=none — the target carries no Fernet key" >&2
    return 2
  fi
  if [ -n "$target_fp" ] && [ "$set_fp" = "$target_fp" ]; then
    RESTORE_KEY_STATE="match"
    echo "restore: key source=$source_label set=$set_fp match=FERNET_KEY"
  elif [ -n "$target_old_fp" ] && [ "$set_fp" = "$target_old_fp" ]; then
    RESTORE_KEY_STATE="old-match"
    echo "restore: key source=$source_label set=$set_fp match=FERNET_KEY_OLD"
  else
    RESTORE_KEY_STATE="mismatch"
    echo "restore: key source=$source_label set=$set_fp target=${target_fp:-none} target_old=${target_old_fp:-none} match=none"
    return 1
  fi
  if [ -n "$set_old_fp" ] && [ "$set_old_fp" != "$target_fp" ] && [ "$set_old_fp" != "$target_old_fp" ]; then
    echo "restore: WARNING: the set carries fernet_key_old_sha256=$set_old_fp, which matches neither target key — values encrypted under the rotation-window key now fail to decrypt loudly; python -m app.maintenance rotate-fernet-key --check lists them" >&2
  fi
  return 0
}

# restore_classify_pg_restore <stderr-file> <exit-status> <app-role> <plugin-role>
# `pg_restore` keeps going after an error and summarises at the end, so its
# stderr carries the error detail; its exit status carries the transport
# verdict (a refused `docker compose exec`, a `kubectl exec` that never
# attached, a process killed mid-stream, a missing pg_restore). Both are read:
#   * an error block whose text is `role "<name>" does not exist` is tolerated
#     only when its following `Command was:` statement is an ownership or grant
#     statement (ALTER TABLE/SEQUENCE … OWNER TO, ALTER DEFAULT PRIVILEGES,
#     GRANT, REVOKE) and the named role is the target's DB_APP_USER or
#     PLUGIN_DB_USER (when either is non-empty);
#   * every other `pg_restore: error:` line is fatal and is printed with its
#     line number;
#   * the final `errors ignored on restore: N` must equal the tolerated count
#     whenever it is printed. With no error block and no summary line the run
#     is tolerated=0 / ignored=0: pg_restore omits the summary line when it
#     ignored nothing. A tolerated block without the summary line is red.
#   * a non-zero exit status is tolerated ONLY when at least one role block was
#     tolerated (exit 1 with tolerated>0 is the missing-role load); with
#     tolerated=0 it is red, because the exit status is the only signal for a
#     refused transport or a killed process, and the stderr may be empty then.
# Returns 0 (sets RESTORE_PG_TOLERATED, RESTORE_PG_IGNORED and RESTORE_PG_RC)
# or 1 with the offending line named on stderr. The status parameter has no
# default for an explicitly empty value: an UNSET second argument is exit 0
# (the helper's documented default), an empty one is refused as unreadable
# (WR-1 — `${2:-0}` silently turned "" into success).
restore_classify_pg_restore() {
  local err_file="${1:-}" raw_rc="${2-0}" app_role="${3:-}" plugin_role="${4:-}" result="" rc=0
  RESTORE_PG_TOLERATED=""
  RESTORE_PG_IGNORED=""
  RESTORE_PG_RC=""
  case "$raw_rc" in
    ''|*[!0-9]*)
      echo "restore: ERROR: pg_restore's exit status could not be read (got '$raw_rc') — an unreadable status is never a clean load" >&2
      return 1
      ;;
  esac
  RESTORE_PG_RC="$raw_rc"
  if [ ! -f "$err_file" ]; then
    echo "restore: ERROR: the pg_restore stderr file is missing: $err_file" >&2
    return 1
  fi
  result="$(awk -v app_role="$app_role" -v plugin_role="$plugin_role" '
    BEGIN { tolerated = 0; ignored = -1; need_command = 0; err_line = 0; fatal = 0 }
    {
      line = $0
      if (need_command) {
        if (line ~ /^Command was: /) {
          stmt = line
          sub(/^Command was: /, "", stmt)
          if (stmt ~ /^(ALTER TABLE|ALTER SEQUENCE) .* OWNER TO / || stmt ~ /^(ALTER DEFAULT PRIVILEGES|GRANT|REVOKE) /) {
            tolerated++
            need_command = 0
            next
          }
          printf "restore: ERROR: the pg_restore error block at line %d owns a statement outside the tolerated ownership/grant class: %s\n", err_line, stmt > "/dev/stderr"
          fatal = 1
          need_command = 0
          next
        }
        printf "restore: ERROR: the pg_restore error block at line %d carries no Command was: line\n", err_line > "/dev/stderr"
        fatal = 1
        need_command = 0
        next
      }
      if (line ~ /^pg_restore: error:/) {
        if (line ~ /role "[^"]*" does not exist/) {
          role = line
          sub(/^.*role "/, "", role)
          sub(/".*$/, "", role)
          if ((app_role != "" || plugin_role != "") && role != app_role && role != plugin_role) {
            printf "restore: ERROR: pg_restore hit the missing role \"%s\" at line %d, which is neither DB_APP_USER nor PLUGIN_DB_USER\n", role, NR > "/dev/stderr"
            fatal = 1
            next
          }
          need_command = 1
          err_line = NR
          next
        }
        printf "restore: ERROR: unexpected pg_restore error at line %d: %s\n", NR, line > "/dev/stderr"
        fatal = 1
        next
      }
      if (line ~ /^pg_restore: warning: errors ignored on restore: [0-9]+$/) {
        n = line
        sub(/^.*errors ignored on restore: /, "", n)
        ignored = n + 0
      }
    }
    END {
      if (need_command) {
        printf "restore: ERROR: the last pg_restore error block carries no Command was: line\n" > "/dev/stderr"
        fatal = 1
      }
      if (fatal) exit 1
      if (ignored == -1 && tolerated > 0) {
        printf "restore: ERROR: %d tolerated role error block(s) but no \"errors ignored on restore\" summary line — refusing a partial count\n", tolerated > "/dev/stderr"
        exit 1
      }
      if (ignored >= 0 && ignored != tolerated) {
        printf "restore: ERROR: the pg_restore summary reports %d ignored error(s) but %d role block(s) were tolerated — an unexpected error was swallowed\n", ignored, tolerated > "/dev/stderr"
        exit 1
      }
      if (ignored == -1) ignored = 0
      printf "%d %d\n", tolerated, ignored
    }
  ' "$err_file")" || rc=$?
  if [ "$rc" -ne 0 ]; then
    return 1
  fi
  RESTORE_PG_TOLERATED="${result%% *}"
  RESTORE_PG_IGNORED="${result##* }"
  if [ "$RESTORE_PG_RC" -ne 0 ] && [ "$RESTORE_PG_TOLERATED" -eq 0 ]; then
    echo "restore: ERROR: pg_restore exited $RESTORE_PG_RC and its stderr names no tolerated role block — the load did not complete (a refused exec, a killed process or a broken archive), and an empty or partial database is never 'loaded'" >&2
    if [ -s "$err_file" ]; then
      echo "restore: ERROR: the first stderr line was: $(sed -n '/[^[:space:]]/{p;q;}' "$err_file")" >&2
    fi
    return 1
  fi
  return 0
}

# restore_tar_members_safe <archive> <required-prefix>
# `tar tzf` must succeed, every member must start with the required prefix
# (storage/ for the storage archive, ./ for the plugin archive) and no member
# may be absolute or carry a `..` path segment. On refusal the offending member
# is printed and the function returns 1 — the archive is never extracted then
# (research Pitfall 8).
restore_tar_members_safe() {
  local archive="${1:-}" prefix="${2:-}" member listing
  if [ ! -f "$archive" ]; then
    echo "restore: ERROR: archive is missing: $archive" >&2
    return 1
  fi
  if ! listing="$(tar tzf "$archive" 2>/dev/null)"; then
    echo "restore: ERROR: archive cannot be listed (tar tzf failed): $archive" >&2
    return 1
  fi
  while IFS= read -r member; do
    [ -n "$member" ] || continue
    case "$member" in
      /*)
        echo "restore: ERROR: archive member is an absolute path: $member" >&2
        return 1
        ;;
    esac
    case "/$member/" in
      *"/../"*)
        echo "restore: ERROR: archive member carries a .. path segment: $member" >&2
        return 1
        ;;
    esac
    if [ "$prefix" = "./" ] && { [ "$member" = "." ] || [ "$member" = "./" ]; }; then
      continue
    fi
    case "$member" in
      "$prefix"*) ;;
      *)
        echo "restore: ERROR: archive member does not start with the required prefix $prefix: $member" >&2
        return 1
        ;;
    esac
  done <<< "$listing"
  return 0
}

# restore_login_retry_wait <headers-file> — seconds to wait after a 429: the
# answer's Retry-After when it names a positive number, 15 otherwise (slowapi
# computes it against the Unix epoch, so its value is not always usable),
# clamped to 1..60 like the track's own login.
restore_login_retry_wait() {
  local value
  value="$(sed -n 's/^[Rr]etry-[Aa]fter:[[:space:]]*//p' "${1:-}" 2>/dev/null |
    head -n 1 | tr -d '[:space:]')"
  case "$value" in
    ''|*[!0-9]*) value=15 ;;
  esac
  [ "$value" -ge 1 ] || value=1
  [ "$value" -le 60 ] || value=60
  printf '%s' "$value"
}

# restore_curl_tls_args <base-url> — fills RESTORE_CURL_TLS with `-s` plus the
# TLS policy of the address: `-k` only for the loopback endpoint the two local
# shapes serve (their certificate is self-signed by construction), a
# caller-named bundle via RESTORE_CA_FILE otherwise, and verification against
# the system roots when neither applies. A remote target — the k3s script's
# documented "kubeconfig points at a remote cluster" case, or any
# RESTORE_DRILL_BASE_URL — is therefore verified before a password is posted to
# it. No flag ever carries a value.
# A RESTORE_CA_FILE the request would use (a non-loopback address) must name a
# readable file: an unusable bundle can only fail the handshake later, and that
# failure used to be reported as a wrong password (WR-3). An unusable value is
# refused here, with one `restore: ERROR:` line naming the path, and
# RESTORE_TLS_ERROR carries the reason (never a secret) for the caller's own
# message. Returns 1 on that refusal.
restore_curl_tls_args() {
  local base="${1:-}"
  RESTORE_TLS_ERROR=""
  RESTORE_CURL_TLS=(-s)
  if [[ "$base" =~ ^https://(localhost|127\.0\.0\.1|\[::1\])(:[0-9]+)?/?$ ]]; then
    RESTORE_CURL_TLS+=(-k)
  elif [ -n "${RESTORE_CA_FILE:-}" ]; then
    case "$RESTORE_CA_FILE" in
      /*) ;;
      *)
        RESTORE_TLS_ERROR="RESTORE_CA_FILE ($RESTORE_CA_FILE) is not an absolute path"
        echo "restore: ERROR: $RESTORE_TLS_ERROR — name the CA bundle with its full path" >&2
        return 1
        ;;
    esac
    if [ ! -f "$RESTORE_CA_FILE" ] || [ ! -r "$RESTORE_CA_FILE" ]; then
      RESTORE_TLS_ERROR="RESTORE_CA_FILE ($RESTORE_CA_FILE) is not a readable file"
      echo "restore: ERROR: $RESTORE_TLS_ERROR — refusing to hand curl an unusable CA bundle; point it at the PEM that signs the endpoint" >&2
      return 1
    fi
    RESTORE_CURL_TLS+=(--cacert "$RESTORE_CA_FILE")
  fi
  return 0
}

# restore_login_diagnosis — one sentence naming the cause of a failed admin
# login, never the password (WR-3). RESTORE_LOGIN_CURL_RC is curl's own exit
# status of the last attempt: the TLS class (certificate, handshake, CA bundle)
# names TLS; HTTP 401/403 is the only answer that names ADMIN_PASSWORD;
# everything else names the address. `none` means the password could not be
# read at all, or no base URL was given.
restore_login_diagnosis() {
  local rc="${RESTORE_LOGIN_CURL_RC:-none}" code="${RESTORE_LOGIN_CODE:-}"
  case "$rc" in
    none)
      printf 'no login was attempted — the deployment env file carries no readable ADMIN_PASSWORD (or no base URL was named)'
      ;;
    0)
      case "$code" in
        401|403)
          printf 'the endpoint rejected the administrator password (HTTP %s) — the deployment env ADMIN_PASSWORD must equal the password the administrator had when the set was taken' "$code"
          ;;
        *)
          printf 'the endpoint answered HTTP %s without a token' "${code:-<none>}"
          ;;
      esac
      ;;
    35|51|53|54|58|59|60|64|66|77|80|83|90|91)
      printf 'the TLS handshake with the endpoint failed (curl exit %s, HTTP %s) — its certificate is not trusted; point RESTORE_CA_FILE at the CA bundle that signs it, or use the loopback address the local shapes serve' "$rc" "${code:-<none>}"
      ;;
    *)
      printf 'the request to the endpoint failed (curl exit %s, HTTP %s) — the address is unreachable or its certificate is not trusted; ADMIN_PASSWORD is only the cause when the endpoint answers 401' "$rc" "${code:-<none>}"
      ;;
  esac
}

# restore_local_base_url <env-file> [default-port]
# The loopback address of a local shape. HTTPS only, so a plaintext HTTP_PORT is
# never used for it: the port resolves from the shell's HTTPS_PORT first, then
# from the deployment env file's HTTPS_PORT, then from <default-port> (the
# Compose mapping, 8443); with no default the bare `https://localhost` is
# returned, which is what the k3s ingress serves on 443 (WR-4: one rule for both
# shapes — the env file's HTTPS_PORT outranks an unrelated HTTP_PORT).
restore_local_base_url() {
  local env_file="${1:-}" default_port="${2:-}" port=""
  port="${HTTPS_PORT:-}"
  if [ -z "$port" ] && [ -n "$env_file" ] && [ -f "$env_file" ]; then
    backup_env_key "$env_file" HTTPS_PORT || true
    port="$BACKUP_ENV_KEY_VALUE"
  fi
  if [ -n "$port" ]; then
    printf 'https://localhost:%s\n' "$port"
  elif [ -n "$default_port" ]; then
    printf 'https://localhost:%s\n' "$default_port"
  else
    printf 'https://localhost\n'
  fi
}

# restore_api_login <base-url> <env-file>
# Reads ADMIN_PASSWORD through backup_env_key (never `cat`), posts
# `username=admin&password=…` to /api/v1/auth/login with the body on stdin
# (curl -d @-), captures the response headers into a mode-600 file and prints
# the access_token on 200. Sets RESTORE_LOGIN_CODE to the last HTTP code and
# RESTORE_LOGIN_CURL_RC to curl's exit status (`none` before any attempt), so
# the caller can name a TLS failure as TLS (WR-3).
# Retries the transient answers the track's own login retries — 502/503/504
# after 2 s, a 000/transport failure after 2 s, and 429 after the Retry-After
# window — because the restore, the drill's logins and the post-run share the
# 5/minute limiter. A TLS-class curl exit, 401 and every other answer stop at
# once: retrying a certificate failure cannot help. Returns 1 without printing
# anything on failure, so the caller can name the cause without the password.
# The password never reaches argv, stdout or stderr.
restore_api_login() {
  local base="${1:-}" env_file="${2:-}"
  local password="" body="" headers="" code="" token="" attempt delay rc=0 curl_rc=0
  RESTORE_LOGIN_CODE=""
  RESTORE_LOGIN_CURL_RC="none"
  [ -n "$base" ] || return 1
  backup_env_key "$env_file" ADMIN_PASSWORD || rc=$?
  if [ "$rc" -ne 0 ]; then
    return 1
  fi
  password="$BACKUP_ENV_KEY_VALUE"
  [ -n "$password" ] || return 1
  body="$(mktemp "${TMPDIR:-/tmp}/indramesh-restore-login-body.XXXXXX")" || return 1
  headers="$(mktemp "${TMPDIR:-/tmp}/indramesh-restore-login-headers.XXXXXX")" || { rm -f "$body"; return 1; }
  chmod 600 "$body" "$headers" 2>/dev/null || true
  restore_curl_tls_args "$base" || { rm -f "$body" "$headers"; return 1; }

  for attempt in 1 2 3 4 5 6; do
    : > "$headers"
    # The request body goes to curl on stdin from a process substitution: no
    # newline is appended (a here-string would change the password value), the
    # value never reaches argv, and curl's own exit status survives.
    curl_rc=0
    code="$(curl "${RESTORE_CURL_TLS[@]}" -D "$headers" -o "$body" -w '%{http_code}' -X POST \
      -H 'Content-Type: application/x-www-form-urlencoded' -d @- \
      "$base/api/v1/auth/login" 2>/dev/null \
      < <(printf 'username=admin&password=%s' "$password"))" || curl_rc=$?
    RESTORE_LOGIN_CURL_RC="$curl_rc"
    token="$(python3 -c 'import json,sys
try:
    print(json.load(sys.stdin).get("access_token", ""))
except Exception:
    print("")' < "$body" 2>/dev/null || true)"
    [ -n "$token" ] && break
    if [ "$curl_rc" -ne 0 ]; then
      # Only the transport-level failures are worth retrying; a TLS or
      # certificate failure is permanent and is named as such instead.
      case "$curl_rc" in
        7|28|52|56) sleep 2 ;;
        *) break ;;
      esac
      continue
    fi
    case "$code" in
      000|502|503|504) sleep 2 ;;
      429)
        delay="$(restore_login_retry_wait "$headers")"
        sleep "$delay"
        ;;
      *) break ;;
    esac
  done
  RESTORE_LOGIN_CODE="${code:-}"
  if [ -z "$token" ]; then
    rm -f "$body" "$headers"
    return 1
  fi
  printf '%s\n' "$token"
  rm -f "$body" "$headers"
  return 0
}

# restore_api_reindex_all <base-url> <token> <deadline-seconds>
# POST /api/v1/search/reindex/all with the token in a mode-600 curl -K config
# file (never in argv), then polls GET /api/v1/tasks/<id> until SUCCESS.
# FAILED/DEAD_LETTER or the deadline returns 1 and names the task and its last
# status. D-11 (Amendment 2026-12-03) locks this admin-login path: there is no
# login-free reindex verb and none is built here.
restore_api_reindex_all() {
  local base="${1:-}" token="${2:-}" deadline_seconds="${3:-300}"
  local conf="" body="" code="" task_id="" status="" deadline
  [ -n "$base" ] && [ -n "$token" ] || return 1
  case "$deadline_seconds" in
    ''|*[!0-9]*) deadline_seconds=300 ;;
  esac
  conf="$(mktemp "${TMPDIR:-/tmp}/indramesh-restore-curl.XXXXXX")" || return 1
  chmod 600 "$conf" 2>/dev/null || true
  printf 'header = "Authorization: Bearer %s"\n' "$token" > "$conf"
  body="$(mktemp "${TMPDIR:-/tmp}/indramesh-restore-reindex.XXXXXX")" || { rm -f "$conf"; return 1; }
  restore_curl_tls_args "$base" || { rm -f "$conf" "$body"; return 1; }

  code="$(curl "${RESTORE_CURL_TLS[@]}" -K "$conf" -o "$body" -w '%{http_code}' -X POST \
    "$base/api/v1/search/reindex/all" 2>/dev/null || true)"
  task_id="$(python3 -c 'import json,sys
try:
    print(json.load(sys.stdin).get("task_id", ""))
except Exception:
    print("")' < "$body" 2>/dev/null || true)"
  rm -f "$body"
  if [ "$code" != "202" ] || [ -z "$task_id" ]; then
    echo "restore: ERROR: POST /api/v1/search/reindex/all answered HTTP ${code:-<none>} without a task id — the search index is part of the restored state" >&2
    rm -f "$conf"
    return 1
  fi

  deadline=$(( $(date -u +%s) + deadline_seconds ))
  while :; do
    status="$(curl "${RESTORE_CURL_TLS[@]}" -K "$conf" "$base/api/v1/tasks/$task_id" 2>/dev/null |
      python3 -c 'import json,sys
try:
    print(json.load(sys.stdin).get("current_status", ""))
except Exception:
    print("")' 2>/dev/null || true)"
    case "$status" in
      SUCCESS)
        echo "restore: reindex task $task_id SUCCESS"
        rm -f "$conf"
        return 0
        ;;
      FAILED|DEAD_LETTER)
        echo "restore: ERROR: reindex task $task_id ended $status — the search index is not restored" >&2
        rm -f "$conf"
        return 1
        ;;
    esac
    if [ "$(date -u +%s)" -ge "$deadline" ]; then
      echo "restore: ERROR: reindex task $task_id did not reach SUCCESS within ${deadline_seconds}s (last status: ${status:-<none>})" >&2
      rm -f "$conf"
      return 1
    fi
    sleep 2
  done
}

# restore_consistency_report_json <stdout-file> <out-file>
# The maintenance verbs print no bare JSON document: `check-consistency --json`
# emits its report as the `report_text` field of ONE log record, rendered by
# LOG_FORMAT (json under ENVIRONMENT=production, console otherwise). Every
# caller therefore pins LOG_FORMAT=json in the container and hands the captured
# stdout to this helper. It reads the stream line by line, skips lines that are
# not JSON objects, takes the record whose msg is `consistency check report`,
# decodes report_text as JSON and writes the decoded report to <out-file>.
# Returns 1 with a named reason when no such record exists or report_text is
# not valid JSON.
restore_consistency_report_json() {
  local stdout_file="${1:-}" out_file="${2:-}"
  if [ ! -f "$stdout_file" ]; then
    echo "restore: ERROR: the consistency stdout file is missing: $stdout_file" >&2
    return 1
  fi
  [ -n "$out_file" ] || return 1
  python3 - "$stdout_file" "$out_file" <<'PY'
import json
import sys

src, dst = sys.argv[1], sys.argv[2]
found = False
for line in open(src, encoding="utf-8", errors="replace"):
    line = line.strip()
    if not line:
        continue
    try:
        record = json.loads(line)
    except ValueError:
        continue
    if not isinstance(record, dict):
        continue
    if record.get("msg") != "consistency check report":
        continue
    text = record.get("report_text")
    if not isinstance(text, str):
        continue
    try:
        report = json.loads(text)
    except ValueError:
        print(
            "the consistency check report_text is not valid JSON",
            file=sys.stderr,
        )
        sys.exit(1)
    with open(dst, "w", encoding="utf-8") as fh:
        json.dump(report, fh)
    found = True
    break
if not found:
    print(
        "no 'consistency check report' log record was found on stdout",
        file=sys.stderr,
    )
    sys.exit(1)
PY
}

# restore_consistency_missing_blobs <stdout-file>
# Prints `<state> <candidates>` for the category named missing_blobs, read from
# the decoded report of restore_consistency_report_json. No record, an
# undecodable report_text or no missing_blobs category is 1 with the reason. A
# missing_blobs category in state unreadable or refused is also 1: such a
# category reports candidates: 0 by construction, so its zero is no evidence
# and is never printed as missing_blobs=0.
restore_consistency_missing_blobs() {
  local stdout_file="${1:-}" report_file rc=0 out=""
  report_file="$(mktemp "${TMPDIR:-/tmp}/indramesh-restore-consistency.XXXXXX")" || return 1
  if ! restore_consistency_report_json "$stdout_file" "$report_file"; then
    rm -f "$report_file"
    return 1
  fi
  out="$(python3 - "$report_file" <<'PY'
import json
import sys

report = json.load(open(sys.argv[1], encoding="utf-8"))
category = None
for entry in report.get("categories", []):
    if isinstance(entry, dict) and entry.get("name") == "missing_blobs":
        category = entry
        break
if category is None:
    print("the report carries no missing_blobs category", file=sys.stderr)
    sys.exit(1)
state = category.get("state", "")
if state in ("unreadable", "refused"):
    reason = category.get("reason") or "<no reason>"
    print(
        f"the missing_blobs category is {state} ({reason}) — its candidate count is no evidence",
        file=sys.stderr,
    )
    sys.exit(1)
print(f"{state} {int(category.get('candidates', 0))}")
PY
)" || rc=$?
  rm -f "$report_file"
  if [ "$rc" -ne 0 ]; then
    return 1
  fi
  printf '%s\n' "$out"
  return 0
}

# restore_take_lock — opens the backup scripts' own lock file
# ($HOME/.cache/indramesh/backup.lock, the one fixed path of Phase 336; it is
# never derived from a session-dependent runtime directory) on fd 9 and takes
# flock -n. A held lock refuses with `restore: ERROR:` naming the file and that
# a backup run is active; waiting is not supported. The lock is held until the
# script exits, so a scheduled backup can never dump a half-restored database
# and a running pg_dump can never make dropdb fail mid-restore.
restore_take_lock() {
  local lock_dir="$HOME/.cache/indramesh" lock_file
  lock_file="$lock_dir/backup.lock"
  if ! mkdir -p "$lock_dir"; then
    echo "restore: ERROR: could not create the lock directory $lock_dir" >&2
    return 1
  fi
  chmod 700 "$lock_dir" 2>/dev/null || true
  if ! exec 9>"$lock_file"; then
    echo "restore: ERROR: could not open the lock file $lock_file" >&2
    return 1
  fi
  if ! flock -n 9; then
    echo "restore: ERROR: another backup or restore run holds the lock $lock_file — waiting is not supported; rerun after it has finished" >&2
    return 1
  fi
  RESTORE_LOCK_FILE="$lock_file"
  return 0
}
