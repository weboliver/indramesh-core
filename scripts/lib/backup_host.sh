#!/bin/bash
# backup_host.sh — bash helpers shared by the two host backup scripts
# (scripts/docker/backup.sh, scripts/k8s/backup.sh) of Phase 336.
#
# Sourceable; sources nothing itself. Bash only — this file never runs inside
# the CronJob; the POSIX core deploy/helm/indramesh/backup.sh stays the place
# for every set primitive (completeness, manifest reading, redaction,
# verification, retention), and the host scripts call those, never a second
# implementation in here.
#
# The first helpers below exist because they are needed identically by both host
# scripts and use bash-only facilities the busybox core cannot carry:
#   * backup_env_key / backup_env_key_required wrap the ONE env parser
#     (env_file_find in scripts/k8s/lib/common.sh), so the redactor, both
#     manifest fingerprints and the k3s Secret comparison read the same value
#     from the same spelling (Phase 336 CR-01/WR-03/WR-07);
#   * fingerprint_value hashes a value over stdin, so a secret never reaches
#     the argv of a child process;
#   * plugin_manifest_lines hashes the plugin.toml *inside the written archive*
#     (D-27), so the recorded hash cannot race an edit to the checkout.
#
# The off-node helpers below (offsite_validate, offsite_remote_type,
# offsite_local_root, write_offsite_state) are transport-independent: the only
# shape-specific part is the launcher — a function name the host script passes
# in and that runs one rclone command (Compose `run` on Docker, `docker run` on
# k3s). Both host scripts source this file so the safety rules exist once.

# fingerprint_value <value> — lowercase 64-hex SHA-256 of the value's bytes,
# without a trailing newline. The value travels on stdin, never in argv of a
# child. This is the canonical form the manifest, --status and the restore
# check compare; a CRLF, quoted or export-spelled .env value is read through
# backup_env_key/env_file_find before it gets here (Phase 336 WR-07).
fingerprint_value() {
  printf '%s' "${1-}" | sha256sum | awk '{print $1}'
}

# backup_env_key <env-file> <key> — the host scripts' front door to the ONE env
# parser (Phase 336 CR-01/WR-03/WR-07: `env_file_find` in
# scripts/k8s/lib/common.sh). Sets:
#   BACKUP_ENV_KEY_VALUE   the normalised value (may be empty when found)
#   BACKUP_ENV_KEY_REASON  the parser's reason when the value is unparseable
# Returns 0 found, 1 absent, 2 unparseable. A value that opens a quote and does
# not close on the same line, or that continues with a backslash, is never
# reported as "absent": an absent key and an unreadable one lead to different
# operator action, and treating the second as the first is how a manifest
# acquired the SHA-256 of the empty string (WR-07).
backup_env_key() {
  local env_file="$1" key="$2" rc=0
  BACKUP_ENV_KEY_VALUE=""
  BACKUP_ENV_KEY_REASON=""
  env_file_find "$env_file" "$key" || rc=$?
  case "$rc" in
    0) BACKUP_ENV_KEY_VALUE="$ENV_ASSIGNMENT_VALUE"; return 0 ;;
    2) BACKUP_ENV_KEY_REASON="$ENV_ASSIGNMENT_REASON"; return 2 ;;
    *) return 1 ;;
  esac
}

# backup_env_key_required <env-file> <key> <purpose>
# Dies unless the key is a present, non-empty, single-line assignment; on
# success BACKUP_ENV_KEY_VALUE holds the value. The purpose completes the
# message ("refusing to <purpose>"), so the operator sees which artifact was
# protected. No value is ever printed.
backup_env_key_required() {
  local env_file="$1" key="$2" purpose="$3" rc=0
  backup_env_key "$env_file" "$key" || rc=$?
  case "$rc" in
    0) ;;
    2) die "backup" "$key in $env_file is not a single-line assignment: $BACKUP_ENV_KEY_REASON — refusing to $purpose (D-09/D-24)" ;;
    *) die "backup" "$key is missing from $env_file — refusing to $purpose (D-09/D-24)" ;;
  esac
  [ -n "$BACKUP_ENV_KEY_VALUE" ] \
    || die "backup" "$key is empty in $env_file — refusing to $purpose (D-09/D-24)"
  return 0
}

# plugin_manifest_lines <plugins.tar.gz> <rows-file>
# Prints the plugin block of the set's MANIFEST, one key=value line each:
#   plugin_count=<n>
#   plugin.<name>.version=<version>
#   plugin.<name>.head=<revision or empty>
#   plugin.<name>.sha256=<hash of plugin.toml in the archive, or "missing">
#   plugins.missing=<comma-separated names without a plugin.toml>
# <rows-file> carries one `name|version|head` line per installed plugin,
# written by the host script after reading the plugins table and each
# per-plugin alembic version table. A missing archive member is recorded as
# `missing` with a warning; the archive's own sha256 remains the tree truth
# (research A8).
plugin_manifest_lines() {
  local archive="$1" rows="$2"
  local name version head member hash missing="" count=0 listing=""
  count="$(sed '/^$/d' "$rows" | wc -l | tr -d ' ')"
  printf 'plugin_count=%s\n' "$count"
  # The archive is listed ONCE and matched in a here-string. A
  # `tar tzf … | grep -Fxq` pipeline under the caller's `set -o pipefail`
  # reported 141 as soon as grep exited before tar finished writing, so a
  # present plugin.toml was recorded as `missing` (deferred item 1, the same
  # class as the restore drill's A3 — CR-02).
  if ! listing="$(tar tzf "$archive" 2>/dev/null)"; then
    echo "backup: WARNING: $archive cannot be listed — every plugin.toml is recorded as missing" >&2
    listing=""
  fi
  while IFS='|' read -r name version head; do
    [ -n "$name" ] || continue
    printf 'plugin.%s.version=%s\n' "$name" "$version"
    printf 'plugin.%s.head=%s\n' "$name" "$head"
    member="./$name/plugin.toml"
    if grep -Fxq -- "$member" <<< "$listing"; then
      hash="$(tar -xzOf "$archive" "$member" 2>/dev/null | sha256sum | awk '{print $1}')"
    else
      hash="missing"
      case " $missing " in
        *" $name "*) ;;
        *) missing="${missing:+$missing,}$name" ;;
      esac
      echo "backup: WARNING: $member is missing from $archive — recorded as missing" >&2
    fi
    printf 'plugin.%s.sha256=%s\n' "$name" "$hash"
  done < "$rows"
  printf 'plugins.missing=%s\n' "$missing"
}

# retention_value_is_decimal <value> — 0 for a plain decimal retention bound
# (D-18/WR-01). Empty, signed, fractional and leading-zero forms are refused;
# the last because shell arithmetic reads 014 as octal, so a count written that
# way would silently mean twelve sets rather than fourteen.
retention_value_is_decimal() {
  case "${1:-}" in
    ''|*[!0-9]*|0?*) return 1 ;;
  esac
  return 0
}

# retention_bounds_normalized <max_age_days> <max_count> — the --status form of
# the two bounds. Sets RETENTION_AGE_DAYS and RETENTION_MAX_COUNT: a valid value
# as given, an invalid one replaced by the documented default (30/14, D-18)
# with a named warning on stderr. --status keeps its one exit rule (non-zero
# only when no complete set exists, D-17); a real run refuses the same value
# before it deletes anything, so the two consumers can never disagree about a
# deletion, which is what the single arithmetic exists for.
retention_bounds_normalized() {
  RETENTION_AGE_DAYS="${1:-}"
  RETENTION_MAX_COUNT="${2:-}"
  if ! retention_value_is_decimal "$RETENTION_AGE_DAYS"; then
    echo "retention: WARNING: BACKUP_MAX_AGE_DAYS ($RETENTION_AGE_DAYS) is not a plain decimal number — showing the documented default 30; a real run refuses this value instead of pruning with it (D-18)" >&2
    RETENTION_AGE_DAYS=30
  fi
  if ! retention_value_is_decimal "$RETENTION_MAX_COUNT"; then
    echo "retention: WARNING: BACKUP_MAX_COUNT ($RETENTION_MAX_COUNT) is not a plain decimal number — showing the documented default 14; a real run refuses this value instead of pruning with it (D-18)" >&2
    RETENTION_MAX_COUNT=14
  fi
  return 0
}

# offsite_remote_type <listing> <remote-name>
# Prints the type word of <remote-name> from a `listremotes --long` listing
# (`name: type`); prints nothing when the listing does not name it. The listing
# carries names and types only — never a secret — so parsing it is safe.
offsite_remote_type() {
  printf '%s\n' "${1-}" | awk -v r="${2-}:" '$1 == r { print $2; exit }'
}

# offsite_local_root <launcher> <remote-name> <listing>
# Prints the local backend root when the crypt remote's `config show` answers
# `remote = /path` — the one form that must be bind-mounted into the container.
# Prints nothing for a wrapped network remote (S3, SFTP, …), which needs no
# extra mount. Returns 1 when `config show` fails, or when the wrapped value is
# `<name>:<path>` and the already-read listing gives `<name>` the type `local`:
# that path is never mounted, so rclone would write into the container instead
# of the operator's directory. `config show` masks passwords; its output is
# parsed and never printed.
offsite_local_root() {
  local launcher="$1" remote_name="$2" listing="$3"
  local shown wrapped wrapped_name wrapped_type
  if ! shown="$("$launcher" config show "$remote_name")"; then
    echo "backup: ERROR: reading the rclone config of '$remote_name' failed — the container could not read the config at $OFFSITE_CONFIG" >&2
    return 1
  fi
  wrapped="$(printf '%s\n' "$shown" | sed -n 's/^remote = //p' | sed -n '1p')"
  case "$wrapped" in
    /*)
      printf '%s\n' "$wrapped"
      return 0
      ;;
    *:*)
      wrapped_name="${wrapped%%:*}"
      wrapped_type="$(offsite_remote_type "$listing" "$wrapped_name")"
      if [ "$wrapped_type" = "local" ]; then
        echo "backup: ERROR: the crypt remote '$remote_name' wraps '$wrapped', a local remote — that path is never mounted into the container, so rclone would write inside the container instead; name the host path directly (remote = /path/on/host) instead" >&2
        return 1
      fi
      ;;
  esac
  return 0
}

# offsite_validate <launcher> <checkout-root> <set-name>
# The transport-independent off-node preflight shared by both host scripts.
# Returns 0 and sets OFFSITE_CONFIG, OFFSITE_LOCAL_ROOT and OFFSITE_TARGET when
# the copy may run; returns 2 when BACKUP_REMOTE is unset or empty (D-15: not a
# fault — no container is started); returns 1 on every refusal, naming the rule.
#
# Order is deliberate. The config is proven operator-only before it reaches the
# container: it holds the crypt password, the salt and the remote credentials,
# so a copy inside the checkout would be one commit away from history, and one
# readable by group or others leaks those credentials (T-336-07). The remote
# must exist and be of type `crypt` — a bare path or an unencrypted remote is
# refused because the set's env copy contains credentials (D-09/D-25). A crypt
# remote over a filesystem path must have that path mounted, or the encrypted
# files would land inside the container's read-only root (or its tmpfs) rather
# than on the operator's storage.
offsite_validate() {
  local launcher="${1:?offsite_validate: launcher function required}"
  local checkout_root="${2:?offsite_validate: checkout root required}"
  local set="${3:?offsite_validate: set name required}"
  local remote="${BACKUP_REMOTE:-}" remote_name type listing config mode
  local root_abs

  OFFSITE_CONFIG=""
  OFFSITE_LOCAL_ROOT=""
  OFFSITE_TARGET=""

  if [ -z "$remote" ]; then
    echo "backup: WARNING: no off-node copy configured (BACKUP_REMOTE is unset); the local set is complete" >&2
    return 2
  fi

  case "$remote" in
    *:*) ;;
    *)
      echo "backup: ERROR: BACKUP_REMOTE ($remote) is a bare filesystem path — it must name a crypt remote in the form name:path, because an unencrypted off-node copy of a set that contains credentials is refused (D-25)" >&2
      return 1
      ;;
  esac
  remote_name="${remote%%:*}"
  if [ -z "$remote_name" ]; then
    echo "backup: ERROR: BACKUP_REMOTE ($remote) names no rclone remote — the value must be name:path with a crypt remote name (D-25)" >&2
    return 1
  fi

  config="${RCLONE_CONFIG:-$HOME/.config/indramesh/rclone.conf}"
  if [ ! -f "$config" ]; then
    echo "backup: ERROR: the rclone config ($config) does not exist or is not a regular file — set RCLONE_CONFIG or create it outside the checkout with mode 600" >&2
    return 1
  fi
  config="$(realpath -m "$config")"
  root_abs="$(realpath -m "$checkout_root")"
  case "$config/" in
    "$root_abs"/*)
      echo "backup: ERROR: the rclone config ($config) lies inside the checkout ($root_abs) — it holds the crypt password, the salt and the remote credentials; move it outside and keep it mode 600" >&2
      return 1
      ;;
  esac
  mode="$(stat -c %a "$config" 2>/dev/null || true)"
  if [ "${mode: -2}" != "00" ]; then
    echo "backup: ERROR: the rclone config ($config) has mode ${mode:-unknown} — group and others must have no access; run: chmod 600 $config" >&2
    return 1
  fi
  OFFSITE_CONFIG="$config"

  if ! listing="$("$launcher" listremotes --long)"; then
    echo "backup: ERROR: rclone could not list the remotes from $OFFSITE_CONFIG — fix the config before an off-node copy is attempted" >&2
    return 1
  fi

  type="$(offsite_remote_type "$listing" "$remote_name")"
  if [ -z "$type" ]; then
    echo "backup: ERROR: BACKUP_REMOTE names the remote '$remote_name', which rclone does not list — configure it as a crypt remote in $OFFSITE_CONFIG" >&2
    return 1
  fi
  if [ "$type" != "crypt" ]; then
    echo "backup: ERROR: the remote '$remote_name' has type '$type', not 'crypt' — an unencrypted off-node copy is refused because the set contains credentials (D-09/D-25)" >&2
    return 1
  fi

  if ! OFFSITE_LOCAL_ROOT="$(offsite_local_root "$launcher" "$remote_name" "$listing")"; then
    OFFSITE_LOCAL_ROOT=""
    return 1
  fi
  if [ -n "$OFFSITE_LOCAL_ROOT" ] && [ ! -d "$OFFSITE_LOCAL_ROOT" ]; then
    echo "backup: ERROR: the crypt remote '$remote_name' wraps the local path $OFFSITE_LOCAL_ROOT, which is not an existing directory — refusing so the container runtime cannot create it silently" >&2
    OFFSITE_LOCAL_ROOT=""
    return 1
  fi

  remote="${remote%/}"
  OFFSITE_TARGET="$remote/$set"
  return 0
}

# write_offsite_state <backup-dir> <set-name>
# Writes .offsite-last atomically: a temporary file in the same directory, then
# mv into place. Carries the verified set and the UTC time of the check, and is
# the source for the off-node age in --status. It is not part of the set and is
# never copied.
write_offsite_state() {
  local dir="$1" set="$2" tmp
  tmp="$(mktemp "$dir/.offsite-last.XXXXXX")" || return 1
  {
    printf 'set=%s\n' "$set"
    printf 'verified_at=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  } > "$tmp" || { rm -f "$tmp"; return 1; }
  mv "$tmp" "$dir/.offsite-last" || { rm -f "$tmp"; return 1; }
  return 0
}

# status_offsite_line <backup-dir> <newest-set-name>
# The one rendering of the off-node state, shared by both host scripts so the
# Compose and k3s shapes cannot word it differently (D-15). Three states plus
# one warning, and none of them changes an exit status:
#   off-node: not configured                      BACKUP_REMOTE unset
#   off-node: configured, no verified copy yet    set, but no .offsite-last
#   off-node: last verified copy <set> (age <x>)  after a green cryptcheck
#   off-node: WARNING: newest set not yet copied  newest set newer than that file
# The absent .offsite-last is tested with -f and never stat'ed: "configured and
# broken" is the state a failed copy leaves behind (D-15), and an unhandled stat
# would turn --status into a non-zero exit for a backup that is perfectly good.
# The age formatter is the POSIX core's _bs_age_of, which both host scripts
# source anyway, so an age reads identically in every line of the output.
status_offsite_line() {
  local dir="${1:-}" newest="${2:-}" state last_set
  if [ -z "${BACKUP_REMOTE:-}" ]; then
    echo "off-node: not configured"
    return 0
  fi
  state="$dir/.offsite-last"
  if [ ! -f "$state" ]; then
    echo "off-node: configured, no verified copy yet"
    return 0
  fi
  last_set="$(sed -n 's/^set=//p' "$state" | sed -n '1p')"
  if [ -z "$last_set" ]; then
    echo "off-node: configured, .offsite-last does not name a set"
    return 0
  fi
  echo "off-node: last verified copy $last_set (age $(_bs_age_of "$state"))"
  if [ -n "$newest" ] && [[ "$newest" > "$last_set" ]]; then
    echo "off-node: WARNING: newest set not yet copied ($newest is newer than $last_set)"
  fi
  return 0
}
