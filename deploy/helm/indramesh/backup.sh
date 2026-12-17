#!/bin/sh
# backup.sh — dump/verify/atomic-rename (D-04, research Pattern 2) for the
# indramesh-backup CronJob (BAK-01/BAK-02). Embedded into the indramesh-backup-
# script ConfigMap via .Files.Get (the exact nginx-configmap.yaml idiom used
# for nginx.conf) and mounted read-only at /scripts/backup.sh, run as
# `sh /scripts/backup.sh`.
#
# Sourceable for hermetic testing: BACKUP_SH_SOURCE_ONLY=1 defines
# run_dump/retention_sweep/main without invoking main
# (tests/bootstrap/test_backup.sh). Plain POSIX sh only — no bashisms, no
# GNU-only find/sed extensions — so it runs unmodified against the Postgres
# image's busybox /bin/sh.
#
# Environment (set by templates/backup-cronjob.yaml from the backup: values
# block): PGHOST, PGPORT, PGUSER, PGPASSWORD, PGDATABASE (standard libpq
# variables consumed implicitly by pg_dump/pg_restore, D-12/D-18),
# BACKUP_DIR, BACKUP_MAX_AGE_DAYS, BACKUP_MAX_COUNT (consumed by
# retention_sweep).
set -eu

# run_dump — writes a pg_dump -Fc archive to a temp name, verifies it with
# pg_restore --list (an independent signal beyond pg_dump's own exit code —
# see 260-RESEARCH.md Pitfall 1), and only then atomically renames it to the
# final indramesh-<UTC-timestamp>.dump name (D-04/D-13). A killed/failed run
# leaves only the orphaned .tmp-* file — diagnostic evidence, never renamed,
# never deleted automatically (D-04).
run_dump() {
  ts="$(date -u +%Y%m%dT%H%M%SZ)"
  tmp="$BACKUP_DIR/.tmp-indramesh-${ts}.dump"
  final="$BACKUP_DIR/indramesh-${ts}.dump"

  echo "backup: dumping indramesh database to $tmp"
  pg_dump -Fc -f "$tmp"

  echo "backup: verifying archive integrity of $tmp"
  pg_restore --list "$tmp" >/dev/null

  echo "backup: renaming $tmp -> $final"
  mv "$tmp" "$final"
}

# retention_sweep <dir> <max_age_days> <max_count> — deletes only complete
# indramesh-*.dump files (never .tmp-indramesh-* or foreign files, D-04) that are
# older than max_age_days OR fall beyond the newest max_count files by
# lexicographic rank (D-02's union-of-both-bounds rule). The single
# lexicographically newest indramesh-*.dump file is never deleted, even if it is
# also older than max_age_days or the directory contains only that one file
# (D-05's last-good-dump floor). Lexicographic order equals chronological
# order per the D-13 UTC-timestamp filename format. Only POSIX-portable find/
# sed idioms are used (confirmed against the pinned Alpine/busybox image,
# research Assumption A3) — never GNU-only extensions such as `head -n -N`.
retention_sweep() {
  dir="$1"
  max_age_days="$2"
  max_count="$3"

  all_sorted="$(find "$dir" -maxdepth 1 -type f -name 'indramesh-*.dump' 2>/dev/null | sort)"
  [ -n "$all_sorted" ] || return 0

  total="$(printf '%s\n' "$all_sorted" | wc -l)"
  [ "$total" -gt 1 ] || return 0

  newest="$(printf '%s\n' "$all_sorted" | tail -n 1)"
  # every candidate for deletion excludes the newest file unconditionally.
  candidates="$(printf '%s\n' "$all_sorted" | sed '$d')"

  age_candidates="$(find "$dir" -maxdepth 1 -type f -name 'indramesh-*.dump' -mtime "+$max_age_days" 2>/dev/null | sort)"
  age_set="$(printf '%s\n' "$age_candidates" | grep -vFx "$newest" 2>/dev/null || true)"

  candidate_count="$(printf '%s\n' "$candidates" | wc -l)"
  excess=$((candidate_count - (max_count - 1)))
  count_set=""
  if [ "$excess" -gt 0 ]; then
    count_set="$(printf '%s\n' "$candidates" | sed -n "1,${excess}p")"
  fi

  union="$(printf '%s\n%s\n' "$age_set" "$count_set" | sed '/^$/d' | sort -u)"
  [ -n "$union" ] || return 0

  printf '%s\n' "$union" | while IFS= read -r f; do
    [ -n "$f" ] || continue
    echo "backup: retention removing $f"
    rm -f "$f"
  done
}

# main — D-07: retention runs only after a successful dump, in the same job
# run. set -eu already means a failing run_dump aborts the script before
# retention_sweep is ever reached; run_dump is never wrapped in an
# error-swallowing conditional.
main() {
  run_dump
  retention_sweep "$BACKUP_DIR" "${BACKUP_MAX_AGE_DAYS:-30}" "${BACKUP_MAX_COUNT:-14}"
}

# ---------------------------------------------------------------------------
# Backup-set primitives (Phase 336, BAK-03/D-05..D-09, D-18).
#
# The CronJob path above is unchanged: run_dump still owns the single
# indramesh-*.dump file and its own pg_restore --list check, retention_sweep
# still sweeps only those files, and main still calls exactly that pair. The
# functions below operate on whole backup sets — one indramesh-<UTC-TS>/
# directory per run — and are sourced by the two host scripts
# (scripts/docker/backup.sh, scripts/k8s/backup.sh) with
# BACKUP_SH_SOURCE_ONLY=1. They stay POSIX/busybox sh because they live in the
# same file the CronJob ConfigMap embeds.
#
# The core has no `local` (busybox style), so every variable a function below
# sets carries the _bs_ prefix: the host scripts source this file into their
# own namespace and must never have a variable such as tmp, final, ts or dir
# clobbered by a set primitive.
# ---------------------------------------------------------------------------

# set_name_is_valid <basename> — 0 for exactly indramesh-YYYYMMDDTHHMMSSZ.
set_name_is_valid() {
  case "${1:-}" in
    indramesh-[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z)
      return 0
      ;;
  esac
  return 1
}

# is_complete_set <dir> — valid set name plus the five required members
# (MANIFEST and the four payload files). tls/ is optional by D-07.
is_complete_set() {
  _bs_ics_dir="${1:-}"
  _bs_ics_name="${_bs_ics_dir%/}"
  _bs_ics_name="${_bs_ics_name##*/}"
  [ -d "$_bs_ics_dir" ] || return 1
  set_name_is_valid "$_bs_ics_name" || return 1
  [ -f "$_bs_ics_dir/MANIFEST" ] || return 1
  [ -f "$_bs_ics_dir/database.dump" ] || return 1
  [ -f "$_bs_ics_dir/storage.tar.gz" ] || return 1
  [ -f "$_bs_ics_dir/plugins.tar.gz" ] || return 1
  [ -f "$_bs_ics_dir/env" ] || return 1
  return 0
}

# set_manifest_value <manifest> <key> — echo one key=value line's value.
# Never evals and never sources the manifest; the key is matched literally at
# the start of the line (so plugin.<name>.head cannot match a longer key).
set_manifest_value() {
  _bs_smv_file="${1:-}"
  _bs_smv_key="${2:-}"
  [ -f "$_bs_smv_file" ] || return 1
  [ -n "$_bs_smv_key" ] || return 1
  _bs_smv_line="$(grep -F "$_bs_smv_key=" "$_bs_smv_file" 2>/dev/null | sed -n '1p')"
  case "$_bs_smv_line" in
    "$_bs_smv_key="*)
      printf '%s\n' "${_bs_smv_line#"$_bs_smv_key"=}"
      return 0
      ;;
  esac
  return 1
}

# _bs_env_value is gone: the ONE parser for an env assignment is
# env_file_find/_env_assignment_parse in scripts/k8s/lib/common.sh, sourced by
# both host scripts before this core. A fourth spelling-aware regex here is
# exactly what let the redactor accept a spelling the readers did not
# (Phase 336 CR-01/WR-03/WR-07).

# redact_env_copy <src_env> <dst_file> <marker> — line-by-line copy of the env
# file with the FERNET_KEY and FERNET_KEY_OLD values replaced by the custody
# marker (D-09/D-24). Every other byte of every other line is preserved,
# including a final line without a trailing newline; only the value part of
# the two key lines changes. Every spelling a real .env uses is covered: an
# active line, leading whitespace, whitespace before '=', an `export` prefix
# and the commented form .env.example itself documents (`# FERNET_KEY_OLD=`),
# each optionally quoted. A duplicated FERNET_KEY line is redacted too, so no
# later occurrence can leak a value.
#
# After the copy, every key VALUE is proven absent from it, whatever line
# spelling carried it (Phase 336 CR-01). A spelling the sed pass does not know
# therefore fails the run closed instead of writing a set that carries a real
# key; the partial destination is removed first. Non-zero when FERNET_KEY is
# absent or empty in the source (the set must name the key it needs), when an
# assignment cannot be read as one physical line (a quoted value that does not
# close, a backslash continuation — the shared parser's verdict, so a Compose-
# valid multi-line value can never leave its tail in the copy), or when a value
# survived the redaction.
# file_contains_literal <file> <needle> — exit 0 when some line of <file>
# contains <needle> as a literal substring, 1 otherwise. Shell builtins only, so
# the needle (a key value) never becomes an argument of a child process. The
# quoted needle inside the case pattern is matched literally, `read -r` keeps
# backslashes, `IFS=` keeps leading blanks, and the `|| [ -n ]` arm also reads
# a final line without a newline. A needle spanning lines cannot occur: the env
# parser refuses multi-line key values before this runs.
file_contains_literal() {
  _bs_fcl_found=1
  while IFS= read -r _bs_fcl_line || [ -n "$_bs_fcl_line" ]; do
    case "$_bs_fcl_line" in
      *"$2"*) _bs_fcl_found=0; break ;;
    esac
  done < "$1"
  _bs_fcl_line=""
  return "$_bs_fcl_found"
}

redact_env_copy() {
  _bs_rec_src="${1:-}"
  _bs_rec_dst="${2:-}"
  _bs_rec_marker="${3:-}"
  [ -f "$_bs_rec_src" ] || return 1
  [ -n "$_bs_rec_dst" ] || return 1
  [ -n "$_bs_rec_marker" ] || return 1

  # Presence/emptiness check on the source through the shared parser: it accepts
  # the same spellings the copy below rewrites (export, blanks before '=', one
  # layer of quotes) and reports a value that spans physical lines as
  # unparseable instead of reading only its first line.
  _bs_rec_rc=0
  env_file_find "$_bs_rec_src" FERNET_KEY || _bs_rec_rc=$?
  if [ "$_bs_rec_rc" -eq 2 ]; then
    echo "backup: ERROR: FERNET_KEY in $_bs_rec_src is not a single-line assignment: $ENV_ASSIGNMENT_REASON — refusing to write an env copy that could carry part of the key (D-09)" >&2
    return 1
  fi
  [ "$_bs_rec_rc" -eq 0 ] || return 1
  _bs_rec_value="$ENV_ASSIGNMENT_VALUE"
  [ -n "$_bs_rec_value" ] || return 1

  _bs_rec_rc=0
  env_file_find "$_bs_rec_src" FERNET_KEY_OLD || _bs_rec_rc=$?
  if [ "$_bs_rec_rc" -eq 2 ]; then
    echo "backup: ERROR: FERNET_KEY_OLD in $_bs_rec_src is not a single-line assignment: $ENV_ASSIGNMENT_REASON — refusing to write an env copy that could carry part of the key (D-09/D-24)" >&2
    return 1
  fi
  _bs_rec_old_value=""
  if [ "$_bs_rec_rc" -eq 0 ]; then
    _bs_rec_old_value="$ENV_ASSIGNMENT_VALUE"
  fi

  # One sed pass, not a while-read loop: read drops a final line without a
  # newline and mishandles backslashes, while sed keeps every untouched byte.
  # An empty value (`KEY=`) is left as it is — there is nothing to redact — and
  # the post-pass below, not this expression list, is the guarantee.
  _bs_rec_sed_marker="$(printf '%s' "$_bs_rec_marker" | sed 's/[\\&|]/\\&/g')"
  ( umask 077
    sed -e "s|^\([[:space:]]*\(#[[:space:]]*\)*\)FERNET_KEY[[:space:]]*=..*|\1FERNET_KEY=${_bs_rec_sed_marker}|" \
        -e "s|^\([[:space:]]*\(#[[:space:]]*\)*export[[:space:]][[:space:]]*\)FERNET_KEY[[:space:]]*=..*|\1FERNET_KEY=${_bs_rec_sed_marker}|" \
        -e "s|^\([[:space:]]*\(#[[:space:]]*\)*\)FERNET_KEY_OLD[[:space:]]*=..*|\1FERNET_KEY_OLD=${_bs_rec_sed_marker}|" \
        -e "s|^\([[:space:]]*\(#[[:space:]]*\)*export[[:space:]][[:space:]]*\)FERNET_KEY_OLD[[:space:]]*=..*|\1FERNET_KEY_OLD=${_bs_rec_sed_marker}|" \
        "$_bs_rec_src" > "$_bs_rec_dst"
  ) || return 1

  # The proof: every non-empty key value must be absent from the copy,
  # whatever line spelling carried it. This catches a form the expressions
  # above do not know — fail closed, with no redacted-looking copy on disk.
  # The search runs in the shell itself (file_contains_literal): a key handed
  # to grep would sit on that process's command line, readable by every local
  # user through /proc/<pid>/cmdline and logged by execve auditing.
  for _bs_rec_secret in "$_bs_rec_value" "$_bs_rec_old_value"; do
    [ -n "$_bs_rec_secret" ] || continue
    if file_contains_literal "$_bs_rec_dst" "$_bs_rec_secret"; then
      rm -f "$_bs_rec_dst"
      echo "backup: ERROR: a FERNET_KEY value survived the redaction — a line spelling outside the known forms still carries it; refusing to write a set that would carry a real key (D-09/D-24)" >&2
      return 1
    fi
  done

  chmod 600 "$_bs_rec_dst" 2>/dev/null || true
  return 0
}

# verify_set <set_dir> — recompute every sha256.<file> line of MANIFEST and fail
# on the first mismatch or missing file. sha256sum is the same command that
# produced each line, so a production hash and a recomputation cannot diverge
# by tool. tls.<name> maps to tls/<name>; every other key is the file name.
verify_set() {
  _bs_vs_dir="${1:-}"
  [ -f "$_bs_vs_dir/MANIFEST" ] || return 1
  _bs_vs_bad="$(sed -n 's/^sha256\.//p' "$_bs_vs_dir/MANIFEST" | while IFS= read -r _bs_vs_kv; do
    _bs_vs_key="${_bs_vs_kv%%=*}"
    _bs_vs_want="${_bs_vs_kv#*=}"
    case "$_bs_vs_key" in
      tls.*) _bs_vs_rel="tls/${_bs_vs_key#tls.}" ;;
      *)     _bs_vs_rel="$_bs_vs_key" ;;
    esac
    _bs_vs_file="$_bs_vs_dir/$_bs_vs_rel"
    if [ ! -f "$_bs_vs_file" ]; then
      printf '%s\n' "$_bs_vs_rel"
      continue
    fi
    _bs_vs_got="$(sha256sum "$_bs_vs_file" | awk '{print $1}')"
    if [ "$_bs_vs_got" != "$_bs_vs_want" ]; then
      printf '%s\n' "$_bs_vs_rel"
    fi
  done)"
  [ -z "$_bs_vs_bad" ] || return 1
  return 0
}

# retention_sweep_set_candidates <dir> <max_age_days> <max_count> — print, one
# path per line, exactly the complete sets a sweep would delete: the union of
# the age bound and the count bound, always keeping the newest two (D-18).
# Read-only; it removes nothing. retention_sweep_sets below deletes this list
# and --status counts it, so the arithmetic exists once and the two can never
# disagree. Candidates are depth-1 directories whose name is a valid UTC set
# name and which pass is_complete_set; incomplete indramesh-* directories,
# .tmp-indramesh-* directories and foreign entries are never candidates.
# Lexicographic order of the UTC name is chronological.
retention_sweep_set_candidates() {
  _bs_rsc_dir="${1:-}"
  _bs_rsc_age="${2:-30}"
  _bs_rsc_count="${3:-14}"
  [ -d "$_bs_rsc_dir" ] || return 0

  # Both bounds are sanitised here as the last line of defence for direct
  # callers: the host scripts validate them once and refuse a run with an
  # invalid value (WR-01), so this can only trigger for a caller that bypassed
  # them. An invalid value falls back to the documented default (30/14, D-18) —
  # never to a smaller keep count — and a leading zero is refused because shell
  # arithmetic reads 014 as octal.
  case "$_bs_rsc_age" in
    ''|*[!0-9]*|0?*) _bs_rsc_age=30 ;;
  esac
  _bs_rsc_keep="$_bs_rsc_count"
  case "$_bs_rsc_keep" in
    ''|*[!0-9]*|0?*) _bs_rsc_keep=14 ;;
  esac
  [ "$_bs_rsc_keep" -ge 2 ] || _bs_rsc_keep=2

  _bs_rsc_all=""
  for _bs_rsc_entry in "$_bs_rsc_dir"/indramesh-*; do
    [ -d "$_bs_rsc_entry" ] || continue
    is_complete_set "$_bs_rsc_entry" || continue
    _bs_rsc_all="${_bs_rsc_all}${_bs_rsc_entry}
"
  done
  _bs_rsc_total="$(printf '%s' "$_bs_rsc_all" | sed '/^$/d' | wc -l | tr -d ' ')"
  [ "$_bs_rsc_total" -gt 0 ] || return 0

  _bs_rsc_sorted="$(printf '%s' "$_bs_rsc_all" | sed '/^$/d' | sort)"
  _bs_rsc_start=$((_bs_rsc_total - _bs_rsc_keep + 1))
  [ "$_bs_rsc_start" -ge 1 ] || _bs_rsc_start=1
  _bs_rsc_keep_list="$(printf '%s\n' "$_bs_rsc_sorted" | sed -n "${_bs_rsc_start},\$p")"

  _bs_rsc_count_set=""
  if [ "$_bs_rsc_total" -gt "$_bs_rsc_keep" ]; then
    _bs_rsc_excess=$((_bs_rsc_total - _bs_rsc_keep))
    _bs_rsc_count_set="$(printf '%s\n' "$_bs_rsc_sorted" | sed -n "1,${_bs_rsc_excess}p")"
  fi

  # No 2>/dev/null here (WR-01): a find failure is a real error (unreadable
  # directory, a vanished entry) and must abort the sweep rather than silently
  # disabling the age bound.
  _bs_rsc_age_list="$(find "$_bs_rsc_dir" -maxdepth 1 -type d -name 'indramesh-*' -mtime "+$_bs_rsc_age" | sort)"
  _bs_rsc_age_set=""
  while IFS= read -r _bs_rsc_cand; do
    [ -n "$_bs_rsc_cand" ] || continue
    is_complete_set "$_bs_rsc_cand" || continue
    case "
$_bs_rsc_keep_list
" in
      *"
$_bs_rsc_cand
"*) continue ;;
    esac
    _bs_rsc_age_set="${_bs_rsc_age_set}${_bs_rsc_cand}
"
  done <<EOF
$_bs_rsc_age_list
EOF

  printf '%s\n%s\n' "$_bs_rsc_age_set" "$_bs_rsc_count_set" | sed '/^$/d' | sort -u
  return 0
}

# retention_sweep_sets <dir> <max_age_days> <max_count> — delete only complete
# sets beyond the age or count bound, and always keep at least the newest two
# (D-18). The selection is retention_sweep_set_candidates above; this function
# only deletes. The existing retention_sweep earlier in the file is untouched:
# it owns the CronJob's indramesh-*.dump files and its own floor of one (D-01).
retention_sweep_sets() {
  retention_sweep_set_candidates "${1:-}" "${2:-30}" "${3:-14}" | while IFS= read -r _bs_rss_del; do
    [ -n "$_bs_rss_del" ] || continue
    is_complete_set "$_bs_rss_del" || continue
    echo "backup: retention removing $_bs_rss_del"
    rm -rf "$_bs_rss_del"
  done
  return 0
}

# ---------------------------------------------------------------------------
# Status (BAK-07/D-17) and schedule (D-16) primitives.
#
# Both exist here rather than in a host script because the k3s shape must print
# exactly the same words (D-01). Nothing below writes a file, starts a process
# from the stack, or takes a lock: --status is a read of the filesystem and the
# manifests, --schedule is a printer. A secret value never appears here — only
# the fernet_key_sha256 fingerprint the manifest already carries (T-336-09).
# ---------------------------------------------------------------------------

# _bs_age_text <seconds> — coarse human form of an age: "3d 4h", "4h 12m",
# "12m". Deliberately coarse: --status prints the number and the monitoring owns
# the judgement, so a second-accurate age that changes between two reads would
# only add noise.
_bs_age_text() {
  _bs_at_s="${1:-0}"
  case "$_bs_at_s" in
    ''|*[!0-9]*) _bs_at_s=0 ;;
  esac
  _bs_at_d=$((_bs_at_s / 86400))
  _bs_at_h=$(( (_bs_at_s % 86400) / 3600 ))
  _bs_at_m=$(( (_bs_at_s % 3600) / 60 ))
  if [ "$_bs_at_d" -gt 0 ]; then
    printf '%dd %dh\n' "$_bs_at_d" "$_bs_at_h"
  elif [ "$_bs_at_h" -gt 0 ]; then
    printf '%dh %dm\n' "$_bs_at_h" "$_bs_at_m"
  else
    printf '%dm\n' "$_bs_at_m"
  fi
}

# _bs_age_of <path> — the path's mtime age as _bs_age_text. GNU/busybox
# `stat -c %Y` first, `date -r` as the fallback (research A5); an unreadable
# mtime prints "unknown" instead of aborting what must stay a read-only call.
_bs_age_of() {
  _bs_ao_mtime="$(stat -c %Y "${1:-}" 2>/dev/null || date -r "${1:-}" +%s 2>/dev/null || true)"
  case "$_bs_ao_mtime" in
    ''|*[!0-9]*)
      printf 'unknown\n'
      return 0
      ;;
  esac
  _bs_ao_now="$(date -u +%s)"
  _bs_ao_age=$((_bs_ao_now - _bs_ao_mtime))
  [ "$_bs_ao_age" -ge 0 ] || _bs_ao_age=0
  _bs_age_text "$_bs_ao_age"
}

# newest_complete_set <dir> — the last line of the lexicographically sorted
# list of complete sets (a full path), and nothing when none exists. Same
# candidate rule as the retention: a valid UTC name plus is_complete_set.
newest_complete_set() {
  _bs_ncs_dir="${1:-}"
  [ -d "$_bs_ncs_dir" ] || return 0
  for _bs_ncs_entry in "$_bs_ncs_dir"/indramesh-*; do
    [ -d "$_bs_ncs_entry" ] || continue
    is_complete_set "$_bs_ncs_entry" || continue
    printf '%s\n' "$_bs_ncs_entry"
  done | sort | tail -n 1
  return 0
}

# count_complete_sets <dir> — how many complete sets exist. Never counts an
# incomplete indramesh-* directory, a .tmp-* directory or a foreign entry.
count_complete_sets() {
  _bs_ccs_dir="${1:-}"
  _bs_ccs_n=0
  if [ -d "$_bs_ccs_dir" ]; then
    for _bs_ccs_entry in "$_bs_ccs_dir"/indramesh-*; do
      [ -d "$_bs_ccs_entry" ] || continue
      is_complete_set "$_bs_ccs_entry" || continue
      _bs_ccs_n=$((_bs_ccs_n + 1))
    done
  fi
  printf '%s\n' "$_bs_ccs_n"
}

# status_local <dir> <max_age_days> <max_count> — the block both shapes print:
# backup directory, the newest complete set with its age and duration_seconds
# (read from its MANIFEST via set_manifest_value), the complete-set count, the
# retention state (both bounds, the floor of two, and how many a sweep would
# keep), and every .tmp-indramesh-* leftover with its age (D-21).
#
# Sets BACKUP_STATUS_SETS (the complete-set count) and BACKUP_STATUS_NEWEST
# (the newest set's name) for the caller. Those two are the only outputs and
# every line above is reproducible from the directory: the caller needs the
# count for the exit-status rule and the name for the key line and the off-node
# comparison. Returns 0 even for a missing directory — it is a printer; the
# caller decides the exit status from the count (D-17).
status_local() {
  _bs_sl_dir="${1:-}"
  _bs_sl_age="${2:-30}"
  _bs_sl_count="${3:-14}"
  # Same documented defaults and the same leading-zero rule as the sweep
  # (WR-01): the printed bound must be the arithmetic's bound.
  case "$_bs_sl_age" in
    ''|*[!0-9]*|0?*) _bs_sl_age=30 ;;
  esac
  case "$_bs_sl_count" in
    ''|*[!0-9]*|0?*) _bs_sl_count=14 ;;
  esac

  BACKUP_STATUS_SETS=0
  BACKUP_STATUS_NEWEST=""

  printf 'backup dir: %s\n' "$_bs_sl_dir"

  _bs_sl_newest="$(newest_complete_set "$_bs_sl_dir")"
  BACKUP_STATUS_SETS="$(count_complete_sets "$_bs_sl_dir")"
  case "$BACKUP_STATUS_SETS" in
    ''|*[!0-9]*) BACKUP_STATUS_SETS=0 ;;
  esac

  if [ "$BACKUP_STATUS_SETS" -gt 0 ]; then
    BACKUP_STATUS_NEWEST="${_bs_sl_newest##*/}"
    _bs_sl_duration="$(set_manifest_value "$_bs_sl_newest/MANIFEST" duration_seconds || true)"
    [ -n "$_bs_sl_duration" ] || _bs_sl_duration=unknown
    printf 'newest complete set: %s (age %s, duration_seconds=%s)\n' \
      "$BACKUP_STATUS_NEWEST" "$(_bs_age_of "$_bs_sl_newest/MANIFEST")" "$_bs_sl_duration"
  else
    printf 'newest complete set: none\n'
  fi
  printf 'complete sets: %s\n' "$BACKUP_STATUS_SETS"

  _bs_sl_remove=0
  if [ -d "$_bs_sl_dir" ]; then
    _bs_sl_candidates="$(retention_sweep_set_candidates "$_bs_sl_dir" "$_bs_sl_age" "$_bs_sl_count" | sed '/^$/d')"
    if [ -n "$_bs_sl_candidates" ]; then
      _bs_sl_remove="$(printf '%s\n' "$_bs_sl_candidates" | wc -l | tr -d ' ')"
    fi
  fi
  printf 'retention: max_age_days=%s max_count=%s floor=2 (a sweep would keep %s of %s, removing %s)\n' \
    "$_bs_sl_age" "$_bs_sl_count" \
    "$((BACKUP_STATUS_SETS - _bs_sl_remove))" "$BACKUP_STATUS_SETS" "$_bs_sl_remove"

  _bs_sl_tmp_count=0
  _bs_sl_tmp_lines=""
  if [ -d "$_bs_sl_dir" ]; then
    for _bs_sl_tmp in "$_bs_sl_dir"/.tmp-indramesh-*; do
      [ -d "$_bs_sl_tmp" ] || continue
      _bs_sl_tmp_count=$((_bs_sl_tmp_count + 1))
      _bs_sl_tmp_lines="${_bs_sl_tmp_lines}  ${_bs_sl_tmp##*/} (age $(_bs_age_of "$_bs_sl_tmp"))
"
    done
  fi
  if [ "$_bs_sl_tmp_count" -eq 0 ]; then
    printf 'tmp leftovers: none\n'
  else
    printf 'tmp leftovers: %s\n' "$_bs_sl_tmp_count"
    printf '%s' "$_bs_sl_tmp_lines"
  fi
  return 0
}

# print_schedule <wrapper_path> <lock_path> <log_path> [<extra_service_lines>]
# Prints, always both and never one (D-16): a systemd user service plus timer
# with Persistent=true and an OnCalendar in UTC after the CronJob's 02:00, and a
# crontab line with `flock -n` and a log redirect. It installs nothing: no
# systemctl call, no unit file, no crontab write, no host detection, no lock.
#
# Every path it prints is absolute and comes from the caller, so the text names
# the operator's real checkout. <lock_path> must be a SECOND lock path — the
# script's own run lock would be held by a wrapper that took it and the
# non-blocking flock inside the script would then refuse every scheduled run.
#
# The optional fourth argument carries lines emitted verbatim inside the
# [Service] block, after ExecStart= — the k3s shape's `Environment=` line
# (plan 04). With no fourth argument the printed block is exactly the Compose
# text.
print_schedule() {
  _bs_ps_wrapper="${1:?print_schedule: wrapper path required}"
  _bs_ps_lock="${2:?print_schedule: lock path required}"
  _bs_ps_log="${3:?print_schedule: log path required}"
  _bs_ps_extra="${4:-}"
  _bs_ps_dir="${_bs_ps_wrapper%/*}"
  [ "$_bs_ps_dir" != "$_bs_ps_wrapper" ] || _bs_ps_dir="."

  printf '%s\n' '# indramesh-backup.service and indramesh-backup.timer — systemd user units.'
  printf '%s\n' '# Install by hand; --schedule prints and never installs.'
  printf '%s\n' '# Without an active login session a user timer needs: loginctl enable-linger <user>'
  printf '%s\n' '# WSL2 does not always run systemd; the cron line below is the fallback there.'
  printf '\n'
  printf '%s\n' '[Unit]'
  printf '%s\n' 'Description=IndraMesh backup set'
  printf '\n'
  printf '%s\n' '[Service]'
  printf '%s\n' 'Type=oneshot'
  printf 'WorkingDirectory=%s\n' "$_bs_ps_dir"
  printf 'ExecStart=%s\n' "$_bs_ps_wrapper"
  if [ -n "$_bs_ps_extra" ]; then
    printf '%s\n' "$_bs_ps_extra"
  fi
  printf '\n'
  printf '%s\n' '# indramesh-backup.timer'
  printf '%s\n' '[Unit]'
  printf '%s\n' 'Description=Daily IndraMesh backup set'
  printf '\n'
  printf '%s\n' '[Timer]'
  printf '%s\n' 'OnCalendar=*-*-* 02:30:00 UTC'
  printf '%s\n' 'Persistent=true'
  printf '\n'
  printf '%s\n' '[Install]'
  printf '%s\n' 'WantedBy=timers.target'
  printf '\n'
  # The wrapper creates the lock directory in acquire_lock, but cron opens the
  # log redirection and flock's own lock file BEFORE the wrapper runs: on a
  # fresh host where no backup has ever run, both fail with "No such file or
  # directory" and no log line exists to explain it. The printed command
  # therefore creates the directories first (WR-04).
  _bs_ps_lock_dir="${_bs_ps_lock%/*}"
  [ "$_bs_ps_lock_dir" != "$_bs_ps_lock" ] || _bs_ps_lock_dir="."
  _bs_ps_log_dir="${_bs_ps_log%/*}"
  [ "$_bs_ps_log_dir" != "$_bs_ps_log" ] || _bs_ps_log_dir="."
  if [ "$_bs_ps_lock_dir" = "$_bs_ps_log_dir" ]; then
    _bs_ps_mkdir="mkdir -p $_bs_ps_lock_dir"
  else
    _bs_ps_mkdir="mkdir -p $_bs_ps_lock_dir $_bs_ps_log_dir"
  fi
  printf '%s\n' '# crontab entry, for a host without systemd (e.g. WSL2). The lock below is a'
  printf '%s\n' '# SECOND lock path: it must never be the lock the script itself takes. The'
  printf '%s\n' '# mkdir is part of the line because cron opens the log and the lock before'
  printf '%s\n' '# the wrapper runs, and only its acquire_lock would create the directory.'
  printf '30 2 * * * %s && cd %s && /usr/bin/flock -n %s %s >> %s 2>&1\n' \
    "$_bs_ps_mkdir" "$_bs_ps_dir" "$_bs_ps_lock" "$_bs_ps_wrapper" "$_bs_ps_log"
  return 0
}

if [ "${BACKUP_SH_SOURCE_ONLY:-}" != "1" ]; then
  main
fi
