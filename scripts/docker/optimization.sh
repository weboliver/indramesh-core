#!/bin/bash
# optimization.sh — optional host tuning for one Compose project (Phase 331.3, TUNE-02).
#
# The tool measures the host inside the target project's containers, computes a
# clamped proposal from those measurements (D-06: no host profiles, the three
# named hosts are fixtures and documentation examples only), and changes
# nothing unless the operator asks for it. The default is `--dry-run`.
#
# Deliberate boundaries:
#   * It invents no environment of its own. Every `docker compose` call is
#     `docker compose -p <project> <files…> <subcommand…>` and inherits the
#     caller's environment, because the base file interpolates
#     ${DB_NAME:?…}, ${BACKEND_PORT:-8000} and ${OPENSEARCH_PORT:-9200}. A
#     caller whose environment is not the target project's would re-point the
#     recreated containers at the development database and ports. Before any
#     change the tool proves the environment: the Compose-rendered DB_NAME must
#     equal the running backend's DB_NAME. (An `--env-file` is not an option:
#     the disposable projects' env file carries PLUGIN_DB_USER and
#     PLUGIN_DB_PASSWORD as deliberate empty placeholders, and `--env-file`
#     would override the real credentials from the repository `.env`.)
#   * `synchronous_commit` is excluded by an explicit hard-coded refusal, not by
#     omission: durability weakening is never a tuning side effect (D-12).
#   * It sources only scripts/docker/lib/common.sh and the pure formula library;
#     the develop-only helper libraries (release/lib, test-env) are excluded
#     from the Core mirror, so sourcing them would break the published tool.
#   * It never writes `command:`/`args:` into any service and never changes the
#     repository's Postgres image or the base Compose files (D-07, D-12).
#
# The apply/undo half and the `--host pi` path are added below in the same file;
# the header states the contract once for all modes.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

# Test seam: the hermetic suite points the record directory and the generated
# overlay at a throwaway root, so an apply never writes into the checkout.
# Production runs leave it unset and use the repository root.
if [ -n "${OPTIMIZATION_REPO_ROOT:-}" ]; then
  REPO_ROOT="$(cd "$OPTIMIZATION_REPO_ROOT" && pwd)"
fi
RECORD_ROOT="$REPO_ROOT/.release/optimization"

# The shared reporting layer and the pure formula library. Not the develop-only
# helpers: the tool ships in the Core mirror without them.
# shellcheck source=lib/common.sh
. "$SCRIPT_DIR/lib/common.sh"
# shellcheck source=scripts/docker/lib/optimization_formulas.sh
. "$SCRIPT_DIR/lib/optimization_formulas.sh"

PG_KEYS=(
  shared_buffers
  effective_cache_size
  work_mem
  maintenance_work_mem
  max_wal_size
  checkpoint_completion_target
  random_page_cost
  wal_compression
  max_connections
)
OVERLAY_BASENAME=docker-compose.optimization.yml

MODE=dry-run
PROJECT=""
PROBE_FILE="${OPTIMIZATION_PROBE_FILE:-}"
MAX_CONNECTIONS=""
JSON=false
NO_RESTART=false
HOST_MODE=local
UNDO_RECORD=""
# The workload answers that drive the worker and backend process counts. An
# empty source means "not answered yet"; resolve_workload_inputs fills it from
# the option, a prompt or the few/few default.
IMPORTS_ANSWER=""
IMPORTS_SOURCE=""
USERS_ANSWER=""
USERS_SOURCE=""
declare -a COMPOSE_FILES=()
declare -a OPT_EFFECTIVE_FILES=()
declare -a COMPOSE_FILE_NAMES=()

OPT_OVERLAY="$REPO_ROOT/$OVERLAY_BASENAME"
OPT_WITH_OVERLAY=false

# Measured host facts.
MEM_MB=""
CORES=""
ROTA=""
ROTA_DEVICE="unknown"
FREE_MB=""
HOST_FACT_SOURCE=""
CURRENT_VALUES_UNKNOWN=false

# The read-only probe --host pi runs over SSH. Every value is a key=value line
# the local formulas consume; nothing on this path reads a host file content
# into output and nothing prints the ssh target.
PI_PROBE_SCRIPT='awk "/^MemTotal:/{print \"mem_kb=\" \$2}" /proc/meminfo
echo "cores=$(nproc)"
root_dev=$(df -P / | tail -1 | cut -d" " -f1)
base=$(basename "$root_dev")
case "$base" in nvme*n*p[0-9]*) base=${base%p[0-9]*};; mmcblk*p[0-9]*) base=${base%p[0-9]*};; *[0-9]) base=${base%[0-9]*};; esac
echo "free_kb=$(df -P / | tail -1 | tr -s " " | cut -d" " -f4)"
if [ -r "/sys/block/$base/queue/rotational" ]; then echo "rota=$(cat "/sys/block/$base/queue/rotational")"; else echo "rota=unknown"; fi'

# Live inputs read from the target project.
PG_USER=""
PG_DATABASE=""
WORKER_COUNT_BEFORE=""
BACKEND_WORKERS_VALUE=""
BACKEND_WORKERS_SOURCE=""
COMPOSE_DB_NAME=""
CONTAINER_DB_NAME=""
CURRENT_ARQ=""
CURRENT_POOL=""
CURRENT_OVERFLOW=""
CURRENT_HEAP=""

# Proposed values.
PROPOSED_WORKER_COUNT=""
PROPOSED_BACKEND_WORKERS=""
PROPOSED_MAX_CONNECTIONS=""
PROPOSED_PROCESS_COUNT=""
PROPOSED_POOL=""
PROPOSED_OVERFLOW=""
PROPOSED_SHARED_BUFFERS=""

declare -A PG_SETTING=()
declare -A PG_UNIT=()
declare -A PG_SOURCE=()
declare -A PG_SOURCEFILE=()
declare -A PG_CONTEXT=()
declare -A PG_PENDING=()

declare -a WARNINGS=()

# The render rule per key comes from the formula library, never from a second
# hand-written list here.
declare -A UNIT_BY_NAME=()

# One row per opt_proposal_names entry; filled by name.
declare -A ENTRY_CURRENT=()
declare -A ENTRY_PROPOSED=()
declare -A ENTRY_UNIT=()
declare -A ENTRY_CONTEXT=()
declare -A ENTRY_ACTION=()
declare -A ENTRY_RENDER=()
declare -A ENTRY_NOTE=()

opt_err() {
  printf 'optimization: %s\n' "$*" >&2
}

opt_note() {
  printf 'optimization: %s\n' "$*" >&2
}

usage() {
  cat <<'USAGE'
Usage: ./optimization.sh [--dry-run] [--apply | --undo [<record>]] --project <project> [options]

Optional host tuning for one Compose project. The default is a dry run that
measures the host and prints every proposal; nothing is changed.

Modes:
  --dry-run                 Measure and print the proposal (default). No file,
                            no Postgres parameter, no service is changed.
  --apply                   Write the record and the generated overlay, apply
                            the Postgres settings with ALTER SYSTEM, reload,
                            restart when a postmaster setting changed, then
                            recreate the affected services.
  --undo [<record>]         Restore exactly what the newest record (or the named
                            one) of this project changed, then remove the
                            overlay and recreate the affected services.

Options:
  --project <project>       Required: the Compose project to measure and change.
                            There is no COMPOSE_PROJECT_NAME fallback.
  --compose-file <file>     Repeatable. Default: docker-compose.yml.
  --probe-file <file>       Read mem_mb, cores, rota and free_mb instead of
                            probing the containers (also OPTIMIZATION_PROBE_FILE).
  --imports many|few        Expected import volume. Many imports propose 3 ARQ
                            workers and 4 backend processes, and the users
                            question is not asked (users count as many).
  --users many|few          Expected concurrent users. With few imports, many
                            users propose 4 backend processes; few/few proposes
                            1 / 1, the installed default.
  --max-connections <n>     Dry run and apply only: hold max_connections at <n>
                            (must equal the live value) and derive the dependent
                            values from it.
  --no-restart              Apply only: leave postmaster values pending instead
                            of restarting postgres; exits 3.
  --json                    Print one JSON object instead of the table.
  --host pi                 Dry run only: probe the Pi named by the private host
                            file over SSH. No --project is needed; the value is
                            never printed.
  --help                    This text.

The workload answers drive the counts; the host caps stay on top of them. When
an answer is missing and both stdin and stdout are a terminal (and neither
--json nor --host pi is in use), the tool asks; imports are asked first and a
`many` answer skips the users question. Without a terminal it proposes 1 / 1
and names the options that would change that. --undo ignores both options.

Environment:
  RELEASE_HOSTS_CONF        The private host file for --host pi
                            (default: .release/hosts.conf).
  OPTIMIZATION_PROBE_FILE   Same as --probe-file.
  OPTIMIZATION_REPO_ROOT    Test seam: write the record and the generated
                            overlay under this directory instead of the
                            checkout. Production runs leave it unset.
USAGE
}

need_value() {  # need_value <option> <count>
  if (( $2 < 2 )); then
    opt_err "$1 needs a value"
    exit 2
  fi
}

parse_arguments() {
  while (( $# > 0 )); do
    case "$1" in
      --dry-run)
        MODE=dry-run
        shift
        ;;
      --apply)
        MODE=apply
        shift
        ;;
      --undo)
        MODE=undo
        shift
        if (( $# > 0 )) && [[ "$1" != -* ]]; then
          UNDO_RECORD="$1"
          shift
        fi
        ;;
      --project)
        need_value --project $#
        PROJECT="$2"
        shift 2
        ;;
      --compose-file)
        need_value --compose-file $#
        COMPOSE_FILES+=("$2")
        shift 2
        ;;
      --probe-file)
        need_value --probe-file $#
        PROBE_FILE="$2"
        shift 2
        ;;
      --imports)
        need_value --imports $#
        case "$2" in
          many|few) IMPORTS_ANSWER="$2"; IMPORTS_SOURCE=option ;;
          *)
            opt_err "invalid --imports value '$2' (many or few)"
            exit 2
            ;;
        esac
        shift 2
        ;;
      --users)
        need_value --users $#
        case "$2" in
          many|few) USERS_ANSWER="$2"; USERS_SOURCE=option ;;
          *)
            opt_err "invalid --users value '$2' (many or few)"
            exit 2
            ;;
        esac
        shift 2
        ;;
      --max-connections)
        need_value --max-connections $#
        MAX_CONNECTIONS="$2"
        shift 2
        ;;
      --no-restart)
        NO_RESTART=true
        shift
        ;;
      --json)
        JSON=true
        shift
        ;;
      --host)
        need_value --host $#
        case "$2" in
          pi) HOST_MODE=pi ;;
          *)
            opt_err "unknown --host value '$2' (only 'pi' is supported)"
            exit 2
            ;;
        esac
        shift 2
        ;;
      --help|-h)
        usage
        exit 0
        ;;
      *)
        opt_err "unknown argument '$1'"
        usage >&2
        exit 2
        ;;
    esac
  done
}

load_proposal_schema() {
  local -a names=() units=()
  local index
  mapfile -t names < <(opt_proposal_names)
  mapfile -t units < <(opt_proposal_units)
  if (( ${#names[@]} != ${#units[@]} )); then
    opt_err "the formula library returned ${#names[@]} names but ${#units[@]} units"
    exit 2
  fi
  for (( index = 0; index < ${#names[@]}; index++ )); do
    UNIT_BY_NAME["${names[$index]}"]="${units[$index]}"
  done
}

require_project() {
  if [ -z "$PROJECT" ]; then
    opt_err "--project is required for $MODE"
    exit 2
  fi
  if [[ ! "$PROJECT" =~ ^[a-z0-9][a-z0-9_-]*$ ]]; then
    opt_err "invalid project name '$PROJECT' — lowercase letters, digits, '_' and '-' only"
    exit 2
  fi
}

# ------------------------------------------------------------- workload ------

ask_yes_no() {  # ask_yes_no <question> — y/Y means yes; EOF and anything else no
  local answer=""
  printf '%s ' "$1" >&2
  if ! IFS= read -r answer; then answer=""; fi
  case "$answer" in
    y|Y|yes|Yes|YES) return 0 ;;
    *) return 1 ;;
  esac
}

# resolve_workload_inputs — fill the two answers and their source.
#
# The questions are only asked when an answer is missing, stdin and stdout are a
# terminal, and neither --json nor --host pi is in use: a dry run, apply or undo
# started from a script, a CI job or a here-doc must never block on stdin. The
# prompt goes to stderr so the table/JSON on stdout stays the proposal.
#
# Imports are asked first. `many` fixes users as many without asking; a stated
# --users few is then ignored and named (`users-ignored-many-imports`). Only
# after `few` imports is the users question asked.
resolve_workload_inputs() {
  local interactive=false need_imports=false need_users=false
  [ -z "$IMPORTS_SOURCE" ] && need_imports=true
  if [ "$IMPORTS_ANSWER" != many ] && [ -z "$USERS_SOURCE" ]; then need_users=true; fi
  if { [ "$need_imports" = true ] || [ "$need_users" = true ]; } \
    && [ "$JSON" != true ] && [ "$HOST_MODE" != pi ] && [ -t 0 ] && [ -t 1 ]; then
    interactive=true
  fi

  if [ -z "$IMPORTS_SOURCE" ]; then
    if [ "$interactive" = true ]; then
      if ask_yes_no "Many imports expected? [y/N]"; then
        IMPORTS_ANSWER=many
      else
        IMPORTS_ANSWER=few
      fi
      IMPORTS_SOURCE=prompt
    else
      IMPORTS_ANSWER=few
      IMPORTS_SOURCE=default
    fi
  fi

  if [ "$IMPORTS_ANSWER" = many ]; then
    if [ -n "$USERS_SOURCE" ] && [ "$USERS_ANSWER" = few ]; then
      WARNINGS+=("users-ignored-many-imports")
    fi
    USERS_ANSWER=many
    if [ -z "$USERS_SOURCE" ]; then USERS_SOURCE="$IMPORTS_SOURCE"; fi
  elif [ -z "$USERS_SOURCE" ]; then
    if [ "$interactive" = true ]; then
      if ask_yes_no "Many concurrent users? [y/N]"; then
        USERS_ANSWER=many
      else
        USERS_ANSWER=few
      fi
      USERS_SOURCE=prompt
    else
      USERS_ANSWER=few
      USERS_SOURCE=default
    fi
  fi

  if [ "$IMPORTS_SOURCE" = default ] || [ "$USERS_SOURCE" = default ]; then
    opt_note "workload not answered — propose 1 / 1; pass --imports many|few and --users many|few to change it (now: $IMPORTS_ANSWER imports, $USERS_ANSWER users)"
  fi
}

resolve_compose_files() {
  OPT_EFFECTIVE_FILES=()
  COMPOSE_FILE_NAMES=()
  local file
  if [ ${#COMPOSE_FILES[@]} -eq 0 ]; then
    OPT_EFFECTIVE_FILES=("$REPO_ROOT/docker-compose.yml")
    COMPOSE_FILE_NAMES=("docker-compose.yml")
    return 0
  fi
  for file in "${COMPOSE_FILES[@]}"; do
    case "$file" in
      /*) OPT_EFFECTIVE_FILES+=("$file") ;;
      *) OPT_EFFECTIVE_FILES+=("$REPO_ROOT/$file") ;;
    esac
    # The caller-facing name, as given: the COMPOSE_FILE line is pasted into
    # the project's .env and resolves relative to the project directory.
    COMPOSE_FILE_NAMES+=("$file")
  done
}

compose_file_line() {  # echo the COMPOSE_FILE value that keeps the overlay in the chain
  local joined="" name
  for name in ${COMPOSE_FILE_NAMES[@]+"${COMPOSE_FILE_NAMES[@]}"}; do
    if [ -n "$joined" ]; then
      joined="$joined:$name"
    else
      joined="$name"
    fi
  done
  if [ -n "$joined" ]; then
    printf '%s:%s\n' "$joined" "$OVERLAY_BASENAME"
  else
    printf '%s\n' "$OVERLAY_BASENAME"
  fi
}

compose_file_already_set() {  # 0 when the caller's COMPOSE_FILE names the overlay
  ( set -f
    local IFS=: entry
    for entry in ${COMPOSE_FILE:-}; do
      case "$entry" in
        "$OVERLAY_BASENAME"|*"/$OVERLAY_BASENAME") exit 0 ;;
      esac
    done
    exit 1 )
}

note_compose_file() {  # the dry run's "what apply would do" note
  if compose_file_already_set; then
    opt_note "COMPOSE_FILE already names $OVERLAY_BASENAME; nothing to add"
  else
    opt_note "keep the overlay in the chain — add this line to the project .env: COMPOSE_FILE=$(compose_file_line)"
  fi
}

opt_compose() {  # opt_compose <compose subcommand…> — the one Compose call site
  local -a args=(docker compose -p "$PROJECT")
  local file
  for file in "${OPT_EFFECTIVE_FILES[@]}"; do
    args+=(-f "$file")
  done
  if [ "$OPT_WITH_OVERLAY" = true ]; then
    args+=(-f "$OPT_OVERLAY")
  fi
  "${args[@]}" "$@" </dev/null
}

printenv_value() {  # printenv_value <service> <variable> — empty when unset
  opt_compose exec -T "$1" printenv "$2" 2>/dev/null || true
}

require_uint() {  # require_uint <value> <name>
  case "$1" in
    ''|*[!0-9]*)
      opt_err "unexpected non-numeric value for $2: '$1'"
      exit 2
      ;;
  esac
}

# ------------------------------------------------------------- host facts ---

read_probe_file() {
  local file="$1" line key value seen_mem=0 seen_cores=0 seen_rota=0 seen_free=0
  if [ ! -f "$file" ]; then
    opt_err "probe file not found: $file"
    exit 2
  fi
  MEM_MB=""
  CORES=""
  ROTA=""
  FREE_MB=""
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in
      ''|'#'*) continue ;;
    esac
    key="${line%%=*}"
    value="${line#*=}"
    case "$key" in
      mem_mb) MEM_MB="$value"; seen_mem=1 ;;
      cores) CORES="$value"; seen_cores=1 ;;
      rota) ROTA="$value"; seen_rota=1 ;;
      free_mb) FREE_MB="$value"; seen_free=1 ;;
    esac
  done < "$file"
  if (( seen_mem == 0 || seen_cores == 0 || seen_rota == 0 || seen_free == 0 )); then
    opt_err "probe file $file must define mem_mb, cores, rota and free_mb"
    exit 2
  fi
  require_uint "$MEM_MB" mem_mb
  require_uint "$CORES" cores
  require_uint "$FREE_MB" free_mb
  case "$ROTA" in
    0|1|unknown) ;;
    *)
      opt_err "probe file $file has an invalid rota value (0, 1 or unknown)"
      exit 2
      ;;
  esac
  ROTA_DEVICE=probe
  HOST_FACT_SOURCE="probe file"
}

read_rota_local() {
  local root dev base flag
  ROTA=unknown
  ROTA_DEVICE=unknown
  root="$(docker info --format '{{.DockerRootDir}}' </dev/null 2>/dev/null || true)"
  if [ -z "$root" ]; then
    return 0
  fi
  dev="$( { df -P "$root" 2>/dev/null || true; } | tail -n 1 | awk '{print $1}')"
  if [ -z "$dev" ]; then
    return 0
  fi
  ROTA_DEVICE="$dev"
  base="${dev##*/}"
  case "$base" in
    nvme*n*p[0-9]*) base="${base%p[0-9]*}" ;;
    mmcblk*p[0-9]*) base="${base%p[0-9]*}" ;;
    *[0-9]) base="${base%[0-9]*}" ;;
  esac
  if [ -r "/sys/block/$base/queue/rotational" ]; then
    flag="$(cat "/sys/block/$base/queue/rotational")"
    case "$flag" in
      0|1)
        ROTA="$flag"
        ROTA_DEVICE="$dev (/sys/block/$base)"
        ;;
    esac
  fi
}

read_host_facts_local() {
  local out mem_kb cores df_line free_kb
  out="$(opt_compose exec -T postgres sh -c 'awk "/MemTotal/{print \$2}" /proc/meminfo; nproc; df -P /var/lib/postgresql | tail -1')"
  mem_kb="$(printf '%s\n' "$out" | sed -n '1p')"
  cores="$(printf '%s\n' "$out" | sed -n '2p')"
  df_line="$(printf '%s\n' "$out" | sed -n '3p')"
  free_kb="$(printf '%s\n' "$df_line" | awk '{print $4}')"
  require_uint "$mem_kb" MemTotal
  require_uint "$cores" nproc
  require_uint "$free_kb" "df available space"
  MEM_MB=$(( mem_kb / 1024 ))
  CORES="$cores"
  FREE_MB=$(( free_kb / 1024 ))
  read_rota_local
  HOST_FACT_SOURCE="docker compose exec postgres (awk /proc/meminfo, nproc, df)"
}

read_host_facts() {
  if [ -n "$PROBE_FILE" ]; then
    read_probe_file "$PROBE_FILE"
  else
    read_host_facts_local
  fi
}

# ---------------------------------------------------------- live settings ---

read_pg_settings() {
  local user database list out line name setting unit source sourcefile context pending
  PG_SETTING=()
  PG_UNIT=()
  PG_SOURCE=()
  PG_SOURCEFILE=()
  PG_CONTEXT=()
  PG_PENDING=()
  user="$(printenv_value postgres POSTGRES_USER)"
  database="$(printenv_value postgres POSTGRES_DB)"
  if [ -z "$user" ] || [ -z "$database" ]; then
    opt_err "could not read POSTGRES_USER/POSTGRES_DB from the postgres container"
    exit 2
  fi
  PG_USER="$user"
  PG_DATABASE="$database"
  list="$(printf "'%s'," "${PG_KEYS[@]}")"
  list="${list%,}"
  out="$(opt_compose exec -T postgres psql -w -U "$user" -d "$database" -v ON_ERROR_STOP=1 \
    -At -F '|' \
    -c "SELECT name, setting, coalesce(unit,''), source, coalesce(sourcefile,''), context, case when pending_restart then 't' else 'f' end FROM pg_settings WHERE name = ANY (ARRAY[$list])")"
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    IFS='|' read -r name setting unit source sourcefile context pending <<< "$line"
    PG_SETTING["$name"]="$setting"
    PG_UNIT["$name"]="$unit"
    PG_SOURCE["$name"]="$source"
    PG_SOURCEFILE["$name"]="$sourcefile"
    PG_CONTEXT["$name"]="$context"
    PG_PENDING["$name"]="$pending"
  done <<< "$out"
  for name in "${PG_KEYS[@]}"; do
    if [ -z "${PG_SETTING[$name]+x}" ]; then
      opt_err "pg_settings returned no row for '$name'"
      exit 2
    fi
  done
}

read_compose_inputs() {
  local count environment_workers container_workers java_opts
  count="$(opt_compose ps -q worker | wc -l)"
  count="${count//[[:space:]]/}"
  require_uint "$count" "worker container count"
  WORKER_COUNT_BEFORE="$count"

  environment_workers="${BACKEND_WORKERS:-}"
  container_workers="$(printenv_value backend BACKEND_WORKERS)"
  if [ -n "$environment_workers" ]; then
    BACKEND_WORKERS_VALUE="$environment_workers"
    BACKEND_WORKERS_SOURCE=env
  elif [ -n "$container_workers" ]; then
    BACKEND_WORKERS_VALUE="$container_workers"
    BACKEND_WORKERS_SOURCE=container
  else
    BACKEND_WORKERS_VALUE=1
    BACKEND_WORKERS_SOURCE=default
  fi
  require_uint "$BACKEND_WORKERS_VALUE" BACKEND_WORKERS
  if [ -n "$environment_workers" ] && [ -n "$container_workers" ] \
    && [ "$environment_workers" != "$container_workers" ]; then
    WARNINGS+=("backend-workers-env: environment=$environment_workers container=$container_workers")
  fi

  COMPOSE_DB_NAME="$(opt_compose config --environment 2>/dev/null | sed -n 's/^DB_NAME=//p' | tail -n 1)"
  CONTAINER_DB_NAME="$(printenv_value backend DB_NAME)"

  CURRENT_ARQ="$(printenv_value worker ARQ_MAX_JOBS)"
  [ -n "$CURRENT_ARQ" ] || CURRENT_ARQ=10
  CURRENT_POOL="$(printenv_value backend DB_POOL_SIZE)"
  [ -n "$CURRENT_POOL" ] || CURRENT_POOL=10
  CURRENT_OVERFLOW="$(printenv_value backend DB_MAX_OVERFLOW)"
  [ -n "$CURRENT_OVERFLOW" ] || CURRENT_OVERFLOW=20
  require_uint "$CURRENT_ARQ" ARQ_MAX_JOBS
  require_uint "$CURRENT_POOL" DB_POOL_SIZE
  require_uint "$CURRENT_OVERFLOW" DB_MAX_OVERFLOW

  java_opts="$(printenv_value opensearch OPENSEARCH_JAVA_OPTS)"
  CURRENT_HEAP="$(printf '%s' "$java_opts" | sed -n 's/.*-Xmx\([0-9][0-9]*\)m.*/\1/p')"
  [ -n "$CURRENT_HEAP" ] || CURRENT_HEAP=2048
  require_uint "$CURRENT_HEAP" OPENSEARCH_JAVA_OPTS
}

# ------------------------------------------------------------- formatting ---

opt_pg_kind() {  # opt_pg_kind <name> — mb | centi | raw
  case "$1" in
    shared_buffers|effective_cache_size|work_mem|maintenance_work_mem|max_wal_size)
      printf '%s\n' mb
      ;;
    checkpoint_completion_target|random_page_cost)
      printf '%s\n' centi
      ;;
    *)
      printf '%s\n' raw
      ;;
  esac
}

opt_to_mb() {  # opt_to_mb <setting> <unit> — normalise a pg_settings value to MB
  local setting="$1" unit="$2"
  case "$unit" in
    8kB) printf '%s\n' $(( setting * 8 / 1024 )) ;;
    kB) printf '%s\n' $(( setting / 1024 )) ;;
    MB) printf '%s\n' "$setting" ;;
    GB) printf '%s\n' $(( setting * 1024 )) ;;
    TB) printf '%s\n' $(( setting * 1024 * 1024 )) ;;
    *) printf '%s\n' "$setting" ;;
  esac
}

centi_to_decimal() {  # centi_to_decimal <centi> — 90 -> 0.9, 400 -> 4.0
  local centi="$1"
  printf '%d.%d\n' $(( centi / 100 )) $(( (centi % 100) / 10 ))
}

decimal_to_centi() {  # decimal_to_centi <decimal string> — 0.9 -> 90, 4 -> 400
  local value="$1" integer fraction
  case "$value" in
    *.*)
      integer="${value%%.*}"
      fraction="${value#*.}"
      ;;
    *)
      integer="$value"
      fraction=""
      ;;
  esac
  [ -n "$integer" ] || integer=0
  fraction="${fraction}00"
  fraction="${fraction:0:2}"
  printf '%s\n' $(( 10#$integer * 100 + 10#$fraction ))
}

# PG18 turned wal_compression into an enum (`off`, `pglz`, `lz4`, `zstd`); `on` remains the
# alias for `pglz`, and the server reports `pglz` in pg_settings. The proposal is `on`/`off`, so
# the live alias must print and compare as `on`. Any other enum value (lz4, zstd) is a
# deliberate operator choice and stays visible as a difference.
wal_compression_alias() {
  case "${1:-}" in
    on | pglz) printf 'on\n' ;;
    *) printf '%s\n' "${1:-}" ;;
  esac
}

pg_current_text() {  # the live value rendered in the proposal's unit
  local name="$1"
  if [ "$CURRENT_VALUES_UNKNOWN" = true ]; then
    printf 'unknown\n'
    return 0
  fi
  case "$(opt_pg_kind "$name")" in
    mb) printf '%sMB\n' "$(opt_to_mb "${PG_SETTING[$name]}" "${PG_UNIT[$name]}")" ;;
    centi) centi_to_decimal "$(decimal_to_centi "${PG_SETTING[$name]}")" ;;
    *)
      if [ "$name" = wal_compression ]; then
        wal_compression_alias "${PG_SETTING[$name]}"
        return 0
      fi
      printf '%s\n' "${PG_SETTING[$name]}"
      ;;
  esac
}

pg_current_norm() {  # the live value in its comparison unit
  local name="$1"
  if [ "$CURRENT_VALUES_UNKNOWN" = true ]; then
    printf 'unknown\n'
    return 0
  fi
  case "$(opt_pg_kind "$name")" in
    mb) opt_to_mb "${PG_SETTING[$name]}" "${PG_UNIT[$name]}" ;;
    centi) decimal_to_centi "${PG_SETTING[$name]}" ;;
    *)
      if [ "$name" = wal_compression ]; then
        wal_compression_alias "${PG_SETTING[$name]}"
        return 0
      fi
      printf '%s\n' "${PG_SETTING[$name]}"
      ;;
  esac
}

add_warning() {  # add_warning <word> — deduplicated
  local word="$1" existing
  for existing in "${WARNINGS[@]}"; do
    [ "$existing" = "$word" ] && return 0
  done
  WARNINGS+=("$word")
}

set_entry() {  # set_entry <name> <current> <proposed> <unit> <context> <action> <render> [note]
  local name="$1"
  ENTRY_CURRENT["$name"]="$2"
  ENTRY_PROPOSED["$name"]="$3"
  ENTRY_UNIT["$name"]="$4"
  ENTRY_CONTEXT["$name"]="$5"
  ENTRY_ACTION["$name"]="$6"
  ENTRY_RENDER["$name"]="$7"
  ENTRY_NOTE["$name"]="${8:-}"
}

pg_action() {  # pg_action <name> — restart for postmaster, reload otherwise
  if [ "${PG_CONTEXT[$1]:-sighup}" = postmaster ]; then
    printf 'restart\n'
  else
    printf 'reload\n'
  fi
}

set_pg_entry() {  # set_pg_entry <name> <proposed render>
  local name="$1"
  set_entry "$name" "$(pg_current_text "$name")" "$2" "${UNIT_BY_NAME[$name]}" \
    "${PG_CONTEXT[$name]:-sighup}" "$(pg_action "$name")" "$2"
}

json_escape() {  # print <value> escaped for a JSON string body
  local value="$1"
  value="${value//\\/\\\\}"
  value="${value//\"/\\\"}"
  value="${value//$'\n'/\\n}"
  value="${value//$'\r'/\\r}"
  value="${value//$'\t'/\\t}"
  printf '%s' "$value"
}

# --------------------------------------------------------------- proposal ---

build_proposal() {
  local backend workers maxc processes pool shared heap
  local maintenance wal checkpoint random_cost compression arq work_mem_value
  local effective workload note worker_cap_note backend_cap_note

  ENTRY_CURRENT=()
  ENTRY_PROPOSED=()
  ENTRY_UNIT=()
  ENTRY_CONTEXT=()
  ENTRY_ACTION=()
  ENTRY_RENDER=()
  ENTRY_NOTE=()

  # The workload decides the counts; the host caps clamp them and name every
  # clamp. The connection arithmetic below uses the proposed backend count, not
  # the live one, because that is the process count the pool is computed for.
  workload="$(opt_workload_counts "$IMPORTS_ANSWER" "$USERS_ANSWER" "$CORES" "$MEM_MB")"
  read -r workers backend note <<< "$workload"
  worker_cap_note=""
  backend_cap_note=""
  for note in $note; do
    add_warning "$note"
    case "$note" in
      worker-count-capped:*) worker_cap_note="$note" ;;
      backend-workers-capped:*) backend_cap_note="$note" ;;
    esac
  done
  if [ "$BACKEND_WORKERS_SOURCE" = env ] && [ "$BACKEND_WORKERS_VALUE" != "$backend" ]; then
    add_warning "backend-workers-env-overridden: env=$BACKEND_WORKERS_VALUE proposed=$backend"
  fi

  if [ -n "$MAX_CONNECTIONS" ]; then
    maxc="$MAX_CONNECTIONS"
  else
    maxc="$(opt_max_connections "$workers" "$backend")"
  fi
  processes=$(( backend + workers ))
  pool="$(opt_pool_size "$maxc" "$processes")"
  shared="$(opt_shared_buffers_mb "$MEM_MB")"
  effective="$(opt_effective_cache_size_mb "$MEM_MB")"
  maintenance="$(opt_maintenance_work_mem_mb "$MEM_MB")"
  wal="$(opt_max_wal_size_mb "$MEM_MB" "$FREE_MB")"
  checkpoint="$(opt_checkpoint_completion_target_centi)"
  random_cost="$(opt_random_page_cost_centi "$ROTA")"
  compression="$(opt_wal_compression "$ROTA")"
  heap="$(opt_opensearch_heap_mb "$MEM_MB")"
  work_mem_value="$(opt_work_mem_mb "$MEM_MB" "$maxc")"
  arq="$(opt_arq_max_jobs "$workers" "$CORES")"

  PROPOSED_WORKER_COUNT="$workers"
  PROPOSED_BACKEND_WORKERS="$backend"
  PROPOSED_MAX_CONNECTIONS="$maxc"
  PROPOSED_PROCESS_COUNT="$processes"
  PROPOSED_POOL="$pool"
  PROPOSED_OVERFLOW="$pool"
  PROPOSED_SHARED_BUFFERS="$shared"

  # The nine Postgres keys: current from pg_settings, proposal from the formulas.
  set_pg_entry shared_buffers "${shared}MB"
  set_pg_entry effective_cache_size "${effective}MB"
  set_pg_entry work_mem "${work_mem_value}MB"
  set_pg_entry maintenance_work_mem "${maintenance}MB"
  set_pg_entry max_wal_size "${wal}MB"
  set_pg_entry checkpoint_completion_target "$(centi_to_decimal "$checkpoint")"
  set_pg_entry random_page_cost "$(centi_to_decimal "$random_cost")"
  set_pg_entry wal_compression "$compression"
  if [ -n "$MAX_CONNECTIONS" ]; then
    # Held at the live value: current == proposed and no restart is produced.
    set_entry max_connections "${PG_SETTING[max_connections]:-unknown}" "$maxc" \
      "${UNIT_BY_NAME[max_connections]}" \
      "${PG_CONTEXT[max_connections]:-postmaster}" none "$maxc"
  else
    set_pg_entry max_connections "$maxc"
  fi

  # The six environment entries. worker_count and backend_workers are applied
  # through the generated overlay: `deploy.replicas` for the worker count (so a
  # later plain `docker compose up -d` keeps it) and BACKEND_WORKERS for the
  # backend, whose pool was computed for exactly that count.
  set_entry worker_count "${WORKER_COUNT_BEFORE:-unknown}" "$workers" "${UNIT_BY_NAME[worker_count]}" env overlay "$workers"
  local backend_current="$BACKEND_WORKERS_VALUE"
  if [ "$CURRENT_VALUES_UNKNOWN" = true ]; then backend_current=unknown; fi
  set_entry backend_workers "$backend_current" "$backend" "${UNIT_BY_NAME[backend_workers]}" env overlay "$backend"
  set_entry arq_max_jobs "$CURRENT_ARQ" "$arq" "${UNIT_BY_NAME[arq_max_jobs]}" env env "$arq"
  set_entry db_pool_size "$CURRENT_POOL" "$pool" "${UNIT_BY_NAME[db_pool_size]}" env env "$pool"
  set_entry db_max_overflow "$CURRENT_OVERFLOW" "$pool" "${UNIT_BY_NAME[db_max_overflow]}" env env "$pool"
  local heap_current
  if [ "$CURRENT_VALUES_UNKNOWN" = true ]; then
    heap_current=unknown
  else
    heap_current="${CURRENT_HEAP}MB"
  fi
  set_entry opensearch_heap_mb "$heap_current" "${heap}MB" "${UNIT_BY_NAME[opensearch_heap_mb]}" env env "${heap}MB"
  if [ -n "$worker_cap_note" ]; then ENTRY_NOTE[worker_count]="$worker_cap_note"; fi
  if [ -n "$backend_cap_note" ]; then ENTRY_NOTE[backend_workers]="$backend_cap_note"; fi

  # Warning words for the clamped lines.
  if (( MEM_MB < 320 )); then add_warning shared-buffers-floor-wins; fi
  if (( FREE_MB / 8 < 1024 )); then add_warning wal-size-floor-wins; fi
  if (( MEM_MB < 2048 )); then add_warning heap-sub-2g; fi
  case "$ROTA" in
    1) add_warning rota-rotational ;;
    unknown) add_warning rota-unknown ;;
  esac
  if [ -n "$COMPOSE_DB_NAME" ] || [ -n "$CONTAINER_DB_NAME" ]; then
    if [ "$COMPOSE_DB_NAME" != "$CONTAINER_DB_NAME" ]; then
      add_warning "db-name-mismatch: rendered=${COMPOSE_DB_NAME:-<empty>} container=${CONTAINER_DB_NAME:-<empty>}"
    fi
  fi

  # Attach the relevant warning word to the line it explains.
  if (( MEM_MB < 320 )); then ENTRY_NOTE[shared_buffers]=shared-buffers-floor-wins; fi
  if (( FREE_MB / 8 < 1024 )); then ENTRY_NOTE[max_wal_size]=wal-size-floor-wins; fi
  if (( MEM_MB < 2048 )); then ENTRY_NOTE[opensearch_heap_mb]=heap-sub-2g; fi
  case "$ROTA" in
    1)
      ENTRY_NOTE[random_page_cost]=rota-rotational
      ENTRY_NOTE[wal_compression]=rota-rotational
      ;;
    unknown)
      ENTRY_NOTE[random_page_cost]=rota-unknown
      ENTRY_NOTE[wal_compression]=rota-unknown
      ;;
  esac
}

# ---------------------------------------------------------------- overlay ---

build_overlay() {  # the generated overlay, byte-identical for preview and apply
  local pool="$PROPOSED_POOL" shared="$PROPOSED_SHARED_BUFFERS" heap="$CURRENT_HEAP"
  local arq="${ENTRY_RENDER[arq_max_jobs]}" backend="${ENTRY_RENDER[backend_workers]}"
  local workers="${ENTRY_RENDER[worker_count]}"
  heap="${ENTRY_RENDER[opensearch_heap_mb]%MB}"
  printf '%s\n' \
    '# Generated by optimization.sh --apply for one Compose project; do not edit.' \
    '# Values are host-specific. Remove this file with: ./optimization.sh --undo --project <project>' \
    '# It carries BACKEND_WORKERS because the pool below was computed for exactly that' \
    '# process count. deploy.replicas keeps the ARQ worker count across a later plain' \
    '# `docker compose up -d`; a `--scale` flag would only last for that one command.' \
    'services:' \
    '  backend:' \
    '    environment:' \
    "      - BACKEND_WORKERS=$backend" \
    "      - DB_POOL_SIZE=$pool" \
    "      - DB_MAX_OVERFLOW=$pool" \
    "      - ARQ_MAX_JOBS=$arq" \
    '  worker:' \
    '    deploy:' \
    "      replicas: $workers" \
    '    environment:' \
    "      - DB_POOL_SIZE=$pool" \
    "      - DB_MAX_OVERFLOW=$pool" \
    "      - ARQ_MAX_JOBS=$arq" \
    '  opensearch:' \
    '    environment:' \
    "      - \"OPENSEARCH_JAVA_OPTS=-Xms${heap}m -Xmx${heap}m\""
  if (( shared >= 512 )); then
    printf '%s\n' \
      '  postgres:' \
      "    shm_size: \"$(( shared + 512 ))m\""
  fi
}

# ----------------------------------------------------------------- output ---

table_text() {  # the proposal table (also the record's proposal.txt)
  local name unit current proposed context action note
  printf 'optimization: host mem_mb=%s cores=%s rota=%s device=%s free_mb=%s\n' \
    "$MEM_MB" "$CORES" "$ROTA" "$ROTA_DEVICE" "$FREE_MB"
  printf 'optimization: inputs imports=%s (%s) users=%s (%s) backend_workers=%s (%s) worker_count_before=%s compose_db_name=%s container_db_name=%s\n' \
    "$IMPORTS_ANSWER" "$IMPORTS_SOURCE" "$USERS_ANSWER" "$USERS_SOURCE" \
    "$BACKEND_WORKERS_VALUE" "$BACKEND_WORKERS_SOURCE" "$WORKER_COUNT_BEFORE" \
    "${COMPOSE_DB_NAME:-<empty>}" "${CONTAINER_DB_NAME:-<empty>}"
  printf '%-30s %-12s %-12s %-10s %-12s %-8s %s\n' \
    parameter current proposed unit context action note
  while IFS= read -r name; do
    unit="${ENTRY_UNIT[$name]}"
    current="${ENTRY_CURRENT[$name]}"
    proposed="${ENTRY_PROPOSED[$name]}"
    context="${ENTRY_CONTEXT[$name]}"
    action="${ENTRY_ACTION[$name]}"
    note="${ENTRY_NOTE[$name]}"
    printf '%-30s %-12s %-12s %-10s %-12s %-8s %s\n' \
      "$name" "$current" "$proposed" "$unit" "$context" "$action" "$note"
  done < <(opt_proposal_names)
}

print_table() {
  table_text
  printf '\n'
  build_overlay
}

print_json() {
  local name first warning
  printf '{'
  printf '"host":{"mem_mb":%s,"cores":%s,"rota":"%s","rota_device":"%s","free_mb":%s},' \
    "$MEM_MB" "$CORES" "$ROTA" "$(json_escape "$ROTA_DEVICE")" "$FREE_MB"
  printf '"inputs":{"imports":"%s","imports_source":"%s","users":"%s","users_source":"%s","backend_workers":%s,"backend_workers_source":"%s","worker_count_before":' \
    "$IMPORTS_ANSWER" "$IMPORTS_SOURCE" "$USERS_ANSWER" "$USERS_SOURCE" \
    "$BACKEND_WORKERS_VALUE" "$BACKEND_WORKERS_SOURCE"
  if [ -z "$WORKER_COUNT_BEFORE" ]; then
    printf 'null'
  elif [[ "$WORKER_COUNT_BEFORE" =~ ^[0-9]+$ ]]; then
    printf '%s' "$WORKER_COUNT_BEFORE"
  else
    printf '"%s"' "$(json_escape "$WORKER_COUNT_BEFORE")"
  fi
  printf ','
  if [ -n "$COMPOSE_DB_NAME" ]; then
    printf '"compose_db_name":"%s",' "$(json_escape "$COMPOSE_DB_NAME")"
  else
    printf '"compose_db_name":null,'
  fi
  if [ -n "$CONTAINER_DB_NAME" ]; then
    printf '"container_db_name":"%s",' "$(json_escape "$CONTAINER_DB_NAME")"
  else
    printf '"container_db_name":null,'
  fi
  printf '"mem_mb":%s,"cores":%s,"rota":"%s","free_mb":%s},' \
    "$MEM_MB" "$CORES" "$ROTA" "$FREE_MB"
  printf '"proposal":['
  first=true
  while IFS= read -r name; do
    if [ "$first" = true ]; then first=false; else printf ','; fi
    printf '{"name":"%s","current":"%s","proposed":"%s","unit":"%s","context":"%s","action":"%s","render":"%s"' \
      "$name" "$(json_escape "${ENTRY_CURRENT[$name]}")" "$(json_escape "${ENTRY_PROPOSED[$name]}")" \
      "${ENTRY_UNIT[$name]}" "${ENTRY_CONTEXT[$name]}" "${ENTRY_ACTION[$name]}" \
      "$(json_escape "${ENTRY_RENDER[$name]}")"
    if [ -n "${ENTRY_NOTE[$name]}" ]; then
      printf ',"notes":"%s"' "$(json_escape "${ENTRY_NOTE[$name]}")"
    fi
    printf '}'
  done < <(opt_proposal_names)
  printf '],'
  printf '"budget":{"max_connections":%s,"process_count":%s,"per_process_max":%s},' \
    "$PROPOSED_MAX_CONNECTIONS" "$PROPOSED_PROCESS_COUNT" "$(( 2 * PROPOSED_POOL ))"
  printf '"manual_knobs":['
  printf '{"name":"valkey_maxmemory","reason":"the same server carries the cache, the rate limits and the ARQ queue; a maxmemory with eviction would lose queue jobs"}'
  printf ',{"name":"postgres_jit","reason":"a per-query decision that depends on the workload mix; left to the server default until a measured run says otherwise"}'
  printf '],'
  printf '"warnings":['
  first=true
  for warning in "${WARNINGS[@]}"; do
    if [ "$first" = true ]; then first=false; else printf ','; fi
    printf '"%s"' "$(json_escape "$warning")"
  done
  printf ']}'
  printf '\n'
}

# -------------------------------------------------------------------- run ---

# ---------------------------------------------------------------- pi path ---

read_pi_host() {  # read_pi_host <hosts.conf> — the pi key, never printed
  local conf="$1"
  [ -f "$conf" ] || return 1
  awk -F= '
    { name = $1; gsub(/^[ \t]+|[ \t]+$/, "", name) }
    name == "pi" { sub(/^[^=]*=/, ""); gsub(/^[ \t]+|[ \t]+$/, ""); print; exit }
  ' "$conf"
}

read_pi_facts() {
  local conf pi_host output mem_kb cores free_kb rota
  conf="${RELEASE_HOSTS_CONF:-$REPO_ROOT/.release/hosts.conf}"
  if ! pi_host="$(read_pi_host "$conf")" || [ -z "$pi_host" ]; then
    opt_err "no pi entry in the private host configuration"
    exit 2
  fi
  if ! output="$(ssh -o BatchMode=yes -o ConnectTimeout=5 "$pi_host" "$PI_PROBE_SCRIPT" 2>/dev/null)"; then
    opt_err "the pi host did not answer"
    exit 2
  fi
  mem_kb="$(printf '%s\n' "$output" | sed -n 's/^mem_kb=//p' | tail -n 1)"
  cores="$(printf '%s\n' "$output" | sed -n 's/^cores=//p' | tail -n 1)"
  free_kb="$(printf '%s\n' "$output" | sed -n 's/^free_kb=//p' | tail -n 1)"
  rota="$(printf '%s\n' "$output" | sed -n 's/^rota=//p' | tail -n 1)"
  case "$mem_kb$cores$free_kb" in
    ''|*[!0-9]*) opt_err "the pi host did not answer"; exit 2 ;;
  esac
  if [ -z "$mem_kb" ] || [ -z "$cores" ] || [ -z "$free_kb" ]; then
    opt_err "the pi host did not answer"
    exit 2
  fi
  case "$rota" in
    0|1) ;;
    *) rota=unknown ;;
  esac
  MEM_MB=$(( mem_kb / 1024 ))
  CORES="$cores"
  FREE_MB=$(( free_kb / 1024 ))
  ROTA="$rota"
  ROTA_DEVICE=pi
  HOST_FACT_SOURCE="ssh probe (--host pi)"
}

run_pi_dry_run() {
  local name
  if [ -n "$MAX_CONNECTIONS" ]; then
    opt_err "--max-connections needs the live max_connections, which --host pi does not read"
    exit 2
  fi
  if [ -n "$PROBE_FILE" ]; then
    opt_err "--probe-file cannot be combined with --host pi"
    exit 2
  fi
  load_proposal_schema
  read_pi_facts
  resolve_workload_inputs
  CURRENT_VALUES_UNKNOWN=true
  WORKER_COUNT_BEFORE=""
  if [ -n "${BACKEND_WORKERS:-}" ]; then
    BACKEND_WORKERS_VALUE="$BACKEND_WORKERS"
    BACKEND_WORKERS_SOURCE=env
  else
    BACKEND_WORKERS_VALUE=1
    BACKEND_WORKERS_SOURCE=default
  fi
  require_uint "$BACKEND_WORKERS_VALUE" BACKEND_WORKERS
  COMPOSE_DB_NAME=""
  CONTAINER_DB_NAME=""
  CURRENT_ARQ=unknown
  CURRENT_POOL=unknown
  CURRENT_OVERFLOW=unknown
  CURRENT_HEAP=unknown
  PG_SETTING=()
  PG_UNIT=()
  PG_SOURCE=()
  PG_SOURCEFILE=()
  PG_CONTEXT=([shared_buffers]=postmaster [effective_cache_size]=sighup \
    [work_mem]=user [maintenance_work_mem]=user [max_wal_size]=sighup \
    [checkpoint_completion_target]=user [random_page_cost]=user \
    [wal_compression]=user [max_connections]=postmaster)
  PG_PENDING=()
  for name in "${PG_KEYS[@]}"; do
    PG_SETTING["$name"]=unknown
    PG_UNIT["$name"]=""
    PG_SOURCE["$name"]=unknown
    PG_SOURCEFILE["$name"]=""
    PG_PENDING["$name"]=f
  done
  WARNINGS+=("pi-current-unknown")
  build_proposal
  if [ "$JSON" = true ]; then
    print_json
  else
    print_table
    local warning
    for warning in "${WARNINGS[@]}"; do
      opt_note "warning: $warning"
    done
  fi
}

run_dry_run() {
  if [ "$HOST_MODE" = pi ]; then
    run_pi_dry_run
    return 0
  fi
  require_project
  if ! command -v docker >/dev/null 2>&1; then
    opt_err "docker is required on PATH"
    exit 2
  fi
  if [ -n "$MAX_CONNECTIONS" ]; then
    require_uint "$MAX_CONNECTIONS" --max-connections
  fi
  load_proposal_schema
  resolve_workload_inputs
  resolve_compose_files
  read_host_facts
  read_pg_settings
  if [ -n "$MAX_CONNECTIONS" ] \
    && [ "$MAX_CONNECTIONS" != "${PG_SETTING[max_connections]}" ]; then
    opt_err "--max-connections $MAX_CONNECTIONS does not match the live max_connections ${PG_SETTING[max_connections]}"
    exit 2
  fi
  read_compose_inputs
  build_proposal
  if [ "$JSON" = true ]; then
    print_json
  else
    local container
    container="$(opt_compose ps -q postgres)"
    if [ -n "$container" ]; then
      opt_note "postgres container: $container"
    else
      opt_note "postgres container: not running"
    fi
    print_table
    local warning
    for warning in "${WARNINGS[@]}"; do
      opt_note "warning: $warning"
    done
  fi
  note_compose_file
}

# ------------------------------------------------- environment proof ------

prove_environment() {  # 0 when the rendered and live DB_NAME agree
  COMPOSE_DB_NAME="$(opt_compose config --environment 2>/dev/null | sed -n 's/^DB_NAME=//p' | tail -n 1)"
  CONTAINER_DB_NAME="$(printenv_value backend DB_NAME)"
  [ "$COMPOSE_DB_NAME" = "$CONTAINER_DB_NAME" ]
}

refuse_environment_mismatch() {
  opt_err "the Compose environment renders DB_NAME=${COMPOSE_DB_NAME:-<empty>}, the running backend has ${CONTAINER_DB_NAME:-<empty>}; run this as ./test-env run --project $PROJECT -- ./optimization.sh …"
  exit 2
}

# -------------------------------------------------------------- guards ------

assert_postgres_running() {
  local container
  container="$(opt_compose ps -q postgres)"
  if [ -z "$container" ]; then
    opt_err "the postgres container of project $PROJECT is not running — start it with: docker compose -p $PROJECT up -d postgres"
    exit 2
  fi
  POSTGRES_CONTAINER="$container"
}

validate_pg_name_value() {  # validate_pg_name_value <name> <value>
  local name="$1" value="$2" known=false candidate
  if [ "$name" = synchronous_commit ]; then
    opt_err "synchronous_commit is never set by this tool"
    exit 2
  fi
  for candidate in "${PG_KEYS[@]}"; do
    [ "$candidate" = "$name" ] && known=true
  done
  if [ "$known" != true ]; then
    opt_err "refusing to set non-allow-listed parameter '$name'"
    exit 2
  fi
  if [ -z "${PG_SETTING[$name]+x}" ]; then
    opt_err "refusing to set '$name': no row in the pg_settings read"
    exit 2
  fi
  if [[ ! "$value" =~ ^(on|off|[0-9]+(kB|MB|GB|TB)?|[0-9]+\.[0-9]+)$ ]]; then
    opt_err "refusing to set '$name' to an invalid value"
    exit 2
  fi
}

psql_exec() {  # psql_exec <statement> — one psql call, one statement
  opt_compose exec -T postgres psql -w -U "$PG_USER" -d "$PG_DATABASE" \
    -v ON_ERROR_STOP=1 -At -c "$1"
}

# --------------------------------------------------------------- record -----

tool_commit() {
  git -C "$REPO_ROOT" rev-parse --short HEAD 2>/dev/null || printf 'unknown\n'
}

meta_value() {  # meta_value <meta.env> <key>
  sed -n "s/^$2=//p" "$1" | tail -n 1
}

meta_values() {  # every line of <key> in <meta.env>
  sed -n "s/^$2=//p" "$1"
}

new_record_dir() {
  local stamp candidate base counter
  stamp="$(date -u +%Y%m%dT%H%M%SZ)"
  base="$RECORD_ROOT/$stamp-$PROJECT"
  candidate="$base"
  counter=1
  while [ -e "$candidate" ]; do
    counter=$((counter + 1))
    candidate="$base-$counter"
  done
  printf '%s\n' "$candidate"
}

find_record_dirs_desc() {
  if [ -d "$RECORD_ROOT" ]; then
    find "$RECORD_ROOT" -mindepth 1 -maxdepth 1 -type d -printf '%f\n' 2>/dev/null | sort -r
  fi
}

resolve_record() {
  local requested="${UNDO_RECORD:-}" candidate name
  if [ -n "$requested" ]; then
    case "$requested" in
      /*) candidate="$requested" ;;
      */*) candidate="$REPO_ROOT/$requested" ;;
      *) candidate="$RECORD_ROOT/$requested" ;;
    esac
    if [ -d "$candidate" ]; then
      printf '%s\n' "$candidate"
      return 0
    fi
    opt_err "no optimization record at '$requested'"
    exit 2
  fi
  while IFS= read -r name; do
    candidate="$RECORD_ROOT/$name"
    [ -f "$candidate/meta.env" ] || continue
    if [ "$(meta_value "$candidate/meta.env" PROJECT)" = "$PROJECT" ]; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done < <(find_record_dirs_desc)
  opt_err "no optimization record for project '$PROJECT'"
  exit 2
}

sh_single_quote() {
  local value="$1"
  value="${value//\'/\'\\\'\'}"
  printf "'%s'" "$value"
}

pg_render_to_norm() {  # pg_render_to_norm <name> <render> — the comparison value
  local name="$1" render="$2"
  case "$(opt_pg_kind "$name")" in
    mb) printf '%s\n' "${render%MB}" ;;
    centi) decimal_to_centi "$render" ;;
    *)
      if [ "$name" = wal_compression ]; then
        wal_compression_alias "$render"
        return 0
      fi
      printf '%s\n' "$render"
      ;;
  esac
}

overlay_has_shm() {
  (( PROPOSED_SHARED_BUFFERS >= 512 ))
}

check_overlay_owner() {
  local newest owner
  [ -e "$OPT_OVERLAY" ] || return 0
  newest=""
  while IFS= read -r name; do
    if [ -f "$RECORD_ROOT/$name/meta.env" ]; then
      newest="$name"
      break
    fi
  done < <(find_record_dirs_desc)
  if [ -z "$newest" ]; then
    opt_err "$OVERLAY_BASENAME exists but no optimization record owns it; remove it or undo the record that wrote it"
    exit 2
  fi
  owner="$(meta_value "$RECORD_ROOT/$newest/meta.env" PROJECT)"
  if [ "$owner" != "$PROJECT" ]; then
    opt_err "$OVERLAY_BASENAME is owned by a record of project '${owner:-<unknown>}'; undo that record first"
    exit 2
  fi
  if [ ! -f "$RECORD_ROOT/$newest/undone" ]; then
    opt_err "$OVERLAY_BASENAME is owned by the active record $newest; undo it before applying again"
    exit 2
  fi
}

write_record_scaffold() {
  local name file
  {
    printf '# optimization host facts (Phase 331.3, TUNE-02)\n'
    printf 'mem_mb=%s\n' "$MEM_MB"
    printf 'cores=%s\n' "$CORES"
    printf 'rota=%s\n' "$ROTA"
    printf 'rota_device=%s\n' "$ROTA_DEVICE"
    printf 'free_mb=%s\n' "$FREE_MB"
    printf 'source=%s\n' "$HOST_FACT_SOURCE"
  } > "$RECORD_DIR/host.txt"

  table_text > "$RECORD_DIR/proposal.txt"

  {
    printf 'name|setting|unit|source|sourcefile|context|pending_restart|previous_render|previous_normalised\n'
    for name in "${PG_KEYS[@]}"; do
      printf '%s|%s|%s|%s|%s|%s|%s|%s|%s\n' \
        "$name" "${PG_SETTING[$name]}" "${PG_UNIT[$name]}" "${PG_SOURCE[$name]}" \
        "${PG_SOURCEFILE[$name]}" "${PG_CONTEXT[$name]}" "${PG_PENDING[$name]}" \
        "$(pg_current_text "$name")" "$(pg_current_norm "$name")"
    done
  } > "$RECORD_DIR/pre.tsv"

  {
    printf 'PROJECT=%s\n' "$PROJECT"
    for file in "${OPT_EFFECTIVE_FILES[@]}"; do
      printf 'COMPOSE_FILES=%s\n' "$file"
    done
    printf 'RENDERED_DB_NAME=%s\n' "$COMPOSE_DB_NAME"
    printf 'WORKER_SCALE_BEFORE=%s\n' "$WORKER_COUNT_BEFORE"
    printf 'BACKEND_WORKERS_BEFORE=%s\n' "$BACKEND_WORKERS_VALUE"
    printf 'BACKEND_WORKERS_SOURCE_BEFORE=%s\n' "$BACKEND_WORKERS_SOURCE"
    printf 'IMPORTS=%s\n' "$IMPORTS_ANSWER"
    printf 'IMPORTS_SOURCE=%s\n' "$IMPORTS_SOURCE"
    printf 'USERS=%s\n' "$USERS_ANSWER"
    printf 'USERS_SOURCE=%s\n' "$USERS_SOURCE"
    printf 'CREATED_AT=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    printf 'TOOL_COMMIT=%s\n' "$(tool_commit)"
  } > "$RECORD_DIR/meta.env"

  {
    printf '#!/bin/sh\n'
    printf '# Generated by optimization.sh --apply; restores exactly this record.\n'
    printf 'exec %s --undo %s --project %s\n' \
      "$(sh_single_quote "$REPO_ROOT/optimization.sh")" \
      "$(sh_single_quote "$RECORD_DIR")" \
      "$(sh_single_quote "$PROJECT")"
  } > "$RECORD_DIR/undo.sh"
  chmod 700 "$RECORD_DIR/undo.sh"
}

load_record_compose_files() {
  local file
  OPT_EFFECTIVE_FILES=()
  while IFS= read -r file; do
    [ -n "$file" ] && OPT_EFFECTIVE_FILES+=("$file")
  done < <(meta_values "$RECORD_DIR/meta.env" COMPOSE_FILES)
  if [ ${#OPT_EFFECTIVE_FILES[@]} -eq 0 ]; then
    opt_err "the record carries no COMPOSE_FILES"
    exit 2
  fi
}

declare -A PRE_SOURCEFILE=()
declare -A PRE_CONTEXT=()
declare -A PRE_RENDER=()
declare -A PRE_NORM=()

load_pre_rows() {
  local name setting unit source sourcefile context pending render normalised
  PRE_SOURCEFILE=()
  PRE_CONTEXT=()
  PRE_RENDER=()
  PRE_NORM=()
  while IFS='|' read -r name setting unit source sourcefile context pending render normalised; do
    [ -n "$name" ] || continue
    [ "$name" = name ] && continue
    PRE_SOURCEFILE["$name"]="$sourcefile"
    PRE_CONTEXT["$name"]="$context"
    PRE_RENDER["$name"]="$render"
    PRE_NORM["$name"]="$normalised"
  done < "$RECORD_DIR/pre.tsv"
}

# ------------------------------------------------------------------ apply ---

verify_applied() {
  local name live expected problems=0 count value
  read_pg_settings
  for name in "${PG_KEYS[@]}"; do
    expected="$(pg_render_to_norm "$name" "${ENTRY_RENDER[$name]}")"
    live="$(pg_current_norm "$name")"
    if [ "$live" != "$expected" ]; then
      opt_err "applied verification failed for $name: live=$live proposed=$expected"
      problems=1
    fi
  done

  count="$(opt_compose ps -q worker | wc -l)"
  count="${count//[[:space:]]/}"
  if [ "$count" != "$PROPOSED_WORKER_COUNT" ]; then
    opt_err "applied verification failed for worker_count: live=$count proposed=$PROPOSED_WORKER_COUNT"
    problems=1
  fi

  value="$(printenv_value worker ARQ_MAX_JOBS)"
  if [ "$value" != "${ENTRY_RENDER[arq_max_jobs]}" ]; then
    opt_err "applied verification failed for arq_max_jobs: live=${value:-<unset>} proposed=${ENTRY_RENDER[arq_max_jobs]}"
    problems=1
  fi
  value="$(printenv_value backend DB_POOL_SIZE)"
  if [ "$value" != "${ENTRY_RENDER[db_pool_size]}" ]; then
    opt_err "applied verification failed for db_pool_size: live=${value:-<unset>} proposed=${ENTRY_RENDER[db_pool_size]}"
    problems=1
  fi
  value="$(printenv_value backend DB_MAX_OVERFLOW)"
  if [ "$value" != "${ENTRY_RENDER[db_max_overflow]}" ]; then
    opt_err "applied verification failed for db_max_overflow: live=${value:-<unset>} proposed=${ENTRY_RENDER[db_max_overflow]}"
    problems=1
  fi
  value="$(printenv_value opensearch OPENSEARCH_JAVA_OPTS | sed -n 's/.*-Xmx\([0-9][0-9]*\)m.*/\1/p')"
  if [ "$value" != "${ENTRY_RENDER[opensearch_heap_mb]%MB}" ]; then
    opt_err "applied verification failed for opensearch_heap_mb: live=${value:-<unset>} proposed=${ENTRY_RENDER[opensearch_heap_mb]}"
    problems=1
  fi

  # The recreate is the only moment BACKEND_WORKERS can go wrong, and the pool
  # was computed for exactly this (proposed) process count.
  value="$(printenv_value backend BACKEND_WORKERS)"
  [ -n "$value" ] || value=1
  if [ "$value" != "$PROPOSED_BACKEND_WORKERS" ]; then
    opt_err "applied verification failed for backend_workers: the recreated container reports $value, the pool was computed for $PROPOSED_BACKEND_WORKERS"
    problems=1
  fi

  if (( problems != 0 )); then
    exit 1
  fi
}

do_apply() {
  local name render overlay_content postmaster=false
  local -a services=()

  require_project
  if ! command -v docker >/dev/null 2>&1; then
    opt_err "docker is required on PATH"
    exit 2
  fi
  if [ -n "$MAX_CONNECTIONS" ]; then
    require_uint "$MAX_CONNECTIONS" --max-connections
  fi
  load_proposal_schema
  resolve_workload_inputs
  resolve_compose_files
  assert_postgres_running
  if ! prove_environment; then
    refuse_environment_mismatch
  fi
  read_host_facts
  read_pg_settings
  if [ -n "$MAX_CONNECTIONS" ] \
    && [ "$MAX_CONNECTIONS" != "${PG_SETTING[max_connections]}" ]; then
    opt_err "--max-connections $MAX_CONNECTIONS does not match the live max_connections ${PG_SETTING[max_connections]}"
    exit 2
  fi
  read_compose_inputs
  build_proposal
  check_overlay_owner

  umask 077
  RECORD_DIR="$(new_record_dir)"
  install -d -m 700 "$RECORD_DIR"
  write_record_scaffold

  overlay_content="$(build_overlay)"
  printf '%s\n' "$overlay_content" > "$RECORD_DIR/overlay.yml"
  printf '%s\n' "$overlay_content" > "$OPT_OVERLAY"
  chmod 600 "$OPT_OVERLAY"

  : > "$RECORD_DIR/applied.tsv"
  for name in "${PG_KEYS[@]}"; do
    if [ -n "$MAX_CONNECTIONS" ] && [ "$name" = max_connections ]; then
      continue
    fi
    render="${ENTRY_RENDER[$name]}"
    validate_pg_name_value "$name" "$render"
    psql_exec "ALTER SYSTEM SET \"$name\" = '$render'" >/dev/null
    printf '%s|%s|%s\n' "$name" "$render" "$(pg_render_to_norm "$name" "$render")" \
      >> "$RECORD_DIR/applied.tsv"
    if [ "${PG_CONTEXT[$name]}" = postmaster ]; then
      postmaster=true
    fi
  done

  psql_exec "SELECT pg_reload_conf()" >/dev/null

  # A reloadable value that is still pending after the reload did not take
  # effect; never continue to the recreate on a half-applied state.
  read_pg_settings
  for name in "${PG_KEYS[@]}"; do
    [ "${PG_CONTEXT[$name]}" = postmaster ] && continue
    if [ -n "$MAX_CONNECTIONS" ] && [ "$name" = max_connections ]; then
      continue
    fi
    if [ "${PG_PENDING[$name]}" = t ]; then
      opt_err "the reload left $name pending; refusing to continue"
      exit 1
    fi
  done

  if [ "$postmaster" = true ]; then
    if [ "$NO_RESTART" = true ]; then
      for name in "${PG_KEYS[@]}"; do
        [ "${PG_CONTEXT[$name]}" = postmaster ] || continue
        if [ -n "$MAX_CONNECTIONS" ] && [ "$name" = max_connections ]; then
          continue
        fi
        opt_note "restart pending $name"
      done
      exit 3
    fi
    opt_compose restart postgres
  fi

  services=(backend worker opensearch)
  if overlay_has_shm; then
    services+=(postgres)
  fi
  OPT_WITH_OVERLAY=true
  # No --scale: the overlay's deploy.replicas carries the worker count, and a
  # --scale flag would be forgotten by the next plain `docker compose up -d`.
  opt_compose up -d "${services[@]}"
  OPT_WITH_OVERLAY=false

  verify_applied
  opt_note "applied; record $(basename "$RECORD_DIR")"
  opt_note "day to day use ./start and ./stop (./start --compose and ./stop --compose on a host that also runs k3s): they only start/stop the existing containers and keep this shape"
  # Ends with the exact line for the operator's .env. The tool never writes that
  # file; without the line the next `docker compose up -d` recreates the services
  # from the base file alone while the ALTER SYSTEM values stay.
  if compose_file_already_set; then
    opt_note "COMPOSE_FILE already names $OVERLAY_BASENAME; no line to add"
  else
    printf 'COMPOSE_FILE=%s\n' "$(compose_file_line)"
  fi
}

# ------------------------------------------------------------------- undo ---

do_undo() {
  local name setting unit source sourcefile context pending render normalised
  local live any_reload=false postmaster=false recorded_project
  local recorded_backend live_backend
  local total=0 verified=0
  local -a services=()

  require_project
  if ! command -v docker >/dev/null 2>&1; then
    opt_err "docker is required on PATH"
    exit 2
  fi
  resolve_compose_files
  assert_postgres_running
  if ! prove_environment; then
    refuse_environment_mismatch
  fi
  RECORD_DIR="$(resolve_record)"
  if [ -f "$RECORD_DIR/undone" ]; then
    opt_note "undo already done for record $(basename "$RECORD_DIR")"
    exit 0
  fi
  recorded_project="$(meta_value "$RECORD_DIR/meta.env" PROJECT)"
  if [ "$recorded_project" != "$PROJECT" ]; then
    opt_err "record $(basename "$RECORD_DIR") belongs to project '${recorded_project:-<unknown>}', not '$PROJECT'"
    exit 2
  fi
  load_record_compose_files
  read_pg_settings

  # All-or-nothing pre-validation against the recorded post-apply values.
  while IFS='|' read -r name render normalised; do
    [ -n "$name" ] || continue
    if [ -z "${PG_SETTING[$name]+x}" ]; then
      opt_err "the record names '$name', pg_settings returned no row; nothing changed"
      exit 2
    fi
    live="$(pg_current_norm "$name")"
    if [ "$live" != "$normalised" ]; then
      opt_err "undo pre-check failed for $name: live=$live recorded=$normalised; nothing changed"
      exit 2
    fi
  done < "$RECORD_DIR/applied.tsv"

  load_pre_rows
  while IFS='|' read -r name render normalised; do
    [ -n "$name" ] || continue
    case "${PRE_SOURCEFILE[$name]}" in
      *postgresql.auto.conf)
        psql_exec "ALTER SYSTEM SET \"$name\" = '${PRE_RENDER[$name]}'" >/dev/null
        ;;
      *)
        psql_exec "ALTER SYSTEM RESET \"$name\"" >/dev/null
        ;;
    esac
    if [ "${PRE_CONTEXT[$name]}" = postmaster ]; then
      postmaster=true
    else
      any_reload=true
    fi
  done < "$RECORD_DIR/applied.tsv"

  if [ "$any_reload" = true ]; then
    psql_exec "SELECT pg_reload_conf()" >/dev/null
  fi
  if [ "$postmaster" = true ]; then
    if [ "$NO_RESTART" = true ]; then
      opt_note "restart pending (undo)"
      exit 3
    fi
    opt_compose restart postgres
  fi

  if [ -e "$OPT_OVERLAY" ]; then
    if cmp -s "$OPT_OVERLAY" "$RECORD_DIR/overlay.yml"; then
      rm -f "$OPT_OVERLAY"
    else
      opt_err "$OVERLAY_BASENAME differs from the recorded overlay; refusing to delete it — restore or remove it by hand"
      exit 2
    fi
  fi

  services=(backend worker opensearch)
  if grep -q '^    shm_size:' "$RECORD_DIR/overlay.yml"; then
    services+=(postgres)
  fi
  # No --scale: the overlay is gone, so the base file's single worker replica
  # applies again by itself (plan 331.3-12, user decision 2026-11-22).
  opt_compose up -d "${services[@]}"

  read_pg_settings
  while IFS='|' read -r name setting unit source sourcefile context pending render normalised; do
    [ -n "$name" ] || continue
    [ "$name" = name ] && continue
    total=$((total + 1))
    live="$(pg_current_norm "$name")"
    if [ "$live" = "$normalised" ] && [ "${PG_SOURCE[$name]}" = "$source" ]; then
      verified=$((verified + 1))
      printf 'optimization: undo %s live=%s previous=%s\n' \
        "$name" "$(pg_current_text "$name")" "$render"
    else
      opt_err "undo verification failed for $name: live=$live previous=$normalised (source ${PG_SOURCE[$name]} vs $source)"
      exit 1
    fi
  done < "$RECORD_DIR/pre.tsv"
  printf 'optimization: undo verified %s/%s keys\n' "$verified" "$total"

  # BACKEND_WORKERS comes from the base file and the caller's environment once
  # the overlay is gone; the record holds the value the apply started from. Run
  # the undo with the same environment as the apply, or the base default (1)
  # wins and this check fails loudly instead of leaving a silent mismatch.
  recorded_backend="$(meta_value "$RECORD_DIR/meta.env" BACKEND_WORKERS_BEFORE)"
  if [ -n "$recorded_backend" ]; then
    live_backend="$(printenv_value backend BACKEND_WORKERS)"
    [ -n "$live_backend" ] || live_backend=1
    if [ "$live_backend" != "$recorded_backend" ]; then
      opt_err "undo verification failed for backend_workers: live=$live_backend previous=$recorded_backend"
      exit 1
    fi
    printf 'optimization: undo backend_workers live=%s previous=%s\n' \
      "$live_backend" "$recorded_backend"
  fi
  : > "$RECORD_DIR/undone"
  opt_note "reminder: remove the overlay from COMPOSE_FILE in the project .env (or the whole COMPOSE_FILE line when optimization.sh added it)"
}

main() {
  parse_arguments "$@"
  if [ "$HOST_MODE" = pi ] && [ "$MODE" != dry-run ]; then
    opt_err "remote apply is not supported"
    exit 2
  fi
  if [ -n "$PROJECT" ] && [[ ! "$PROJECT" =~ ^[a-z0-9][a-z0-9_-]*$ ]]; then
    opt_err "invalid project name '$PROJECT' — lowercase letters, digits, '_' and '-' only"
    exit 2
  fi
  if [ "$MODE" = undo ] && [ -n "$MAX_CONNECTIONS" ]; then
    opt_err "--max-connections is not accepted by --undo"
    exit 2
  fi
  case "$MODE" in
    dry-run) run_dry_run ;;
    apply) do_apply ;;
    undo) do_undo ;;
  esac
}

main "$@"
