#!/bin/bash
# optimization_formulas.sh — the pure arithmetic of optimization.sh (Phase 331.3, TUNE-02).
#
# Every function here is pure: integers in, one value on stdout, no Docker, no
# filesystem, no network. The tool sources this file instead of re-deriving a
# value inline, so the hermetic suite can assert the arithmetic directly.
#
# Rounding contract — stated once, here, because every function follows it:
#   * integer arithmetic everywhere;
#   * floor, except opt_max_connections and opt_arq_max_jobs, which ceil so the
#     connection budget is never too small and the per-worker batch is never
#     rounded away;
#   * `*_centi` functions return hundredths (90 means 0.9) and the caller
#     renders them with one decimal;
#   * every memory value is integer megabytes and the caller appends `MB`;
#   * opt_wal_compression is the only enum-valued formula.
#
# Memory contract (331.3 correction, 2026-11-20): the measured memory is the
# whole host, and that host also runs the backend, the workers, OpenSearch's
# off-heap memory, the page cache and possibly other services. The two fixed
# reservations — shared_buffers and the OpenSearch heap — therefore take an
# eighth of memory each, and together with three autovacuum workers at
# maintenance_work_mem they stay at or below half of memory from 4 GiB up.
# The first formulas (a quarter each, maintenance a sixteenth) put 10 GB of a
# 20 GB host into those two reservations and swapped Host A during 331.3-07.

# ---------------------------------------------------------------- Postgres ---

# opt_shared_buffers_mb <mem_mb> — an eighth of memory, within
# [128, min(floor(mem*2/5), 4096)]. The 128 MB floor wins when the 40 % ceiling
# would drop below it (mem_mb < 320); the caller records that with the warning
# word `shared-buffers-floor-wins`.
opt_shared_buffers_mb() {
  local mem="${1:?mem_mb required}" value ceiling
  value=$(( mem / 8 ))
  if (( value < 128 )); then value=128; fi
  ceiling=$(( mem * 2 / 5 ))
  if (( ceiling > 4096 )); then ceiling=4096; fi
  if (( ceiling >= 128 && value > ceiling )); then value=$ceiling; fi
  printf '%s\n' "$value"
}

# opt_effective_cache_size_mb <mem_mb> — half of memory, within
# [256, floor(mem*3/4)]. A planner hint, not an allocation: shared_buffers plus
# the page cache that remains once the OpenSearch heap, its off-heap memory and
# the application processes have taken theirs (three fifths over-estimated it).
opt_effective_cache_size_mb() {
  local mem="${1:?mem_mb required}" value ceiling
  value=$(( mem / 2 ))
  if (( value < 256 )); then value=256; fi
  ceiling=$(( mem * 3 / 4 ))
  if (( ceiling >= 256 && value > ceiling )); then value=$ceiling; fi
  printf '%s\n' "$value"
}

# opt_work_mem_mb <mem_mb> <max_connections> — an eighth of memory shared across
# the connection budget, within [4, 64]. Refuses (2) without a positive
# connection budget.
opt_work_mem_mb() {
  local mem="${1:?mem_mb required}" maxc="${2:?max_connections required}" value
  if (( maxc < 1 )); then return 2; fi
  value=$(( mem / (8 * maxc) ))
  if (( value < 4 )); then value=4; fi
  if (( value > 64 )); then value=64; fi
  printf '%s\n' "$value"
}

# opt_maintenance_work_mem_mb <mem_mb> — a thirty-second of memory, within
# [64, 512]. autovacuum_work_mem stays at its default (-1), so each of the three
# autovacuum workers may take this much at once; the 512 cap bounds that to 1.5 GB.
opt_maintenance_work_mem_mb() {
  local mem="${1:?mem_mb required}" value
  value=$(( mem / 32 ))
  if (( value < 64 )); then value=64; fi
  if (( value > 512 )); then value=512; fi
  printf '%s\n' "$value"
}

# opt_max_wal_size_mb <mem_mb> <free_mb> — an eighth of memory, within
# [1024, 8192], then never more than an eighth of the free space when that is at
# least 1024. Below that the 1024 floor is kept; the caller records
# `wal-size-floor-wins`.
opt_max_wal_size_mb() {
  local mem="${1:?mem_mb required}" free="${2:?free_mb required}" value cap
  value=$(( mem / 8 ))
  if (( value < 1024 )); then value=1024; fi
  if (( value > 8192 )); then value=8192; fi
  cap=$(( free / 8 ))
  if (( cap >= 1024 && value > cap )); then value=$cap; fi
  printf '%s\n' "$value"
}

# opt_max_connections <worker_count> <backend_workers> — the connection budget:
# 30 per application process (backend and worker pools), the leader's job-store
# engine, one lock connection per worker, 3 reserved slots and 10 for tooling,
# with a quarter of headroom, within [120, 500]. The lower bound is the floor the
# own Postgres image applies on every start (indramesh-pg-settings.sh); a lower
# proposal would be raised there on the next restart and fail the read-back.
opt_max_connections() {
  local workers="${1:?worker_count required}" backend="${2:?backend_workers required}"
  local required value
  required=$(( 30 * backend + 30 * workers + 15 + workers + 13 ))
  value=$(( (required * 5 + 3) / 4 ))
  if (( value < 120 )); then value=120; fi
  if (( value > 500 )); then value=500; fi
  printf '%s\n' "$value"
}

# opt_worker_cap <cores> <mem_mb> <backend_workers> — the host's ceiling for the
# ARQ worker count: cores (capped at four) and one worker per 5 GiB, then
# decremented while the connection budget would exceed 400, never below 1.
# The workload decides the answer (opt_workload_counts); this is the limit on it.
opt_worker_cap() {
  local cores="${1:?cores required}" mem="${2:?mem_mb required}" backend="${3:?backend_workers required}"
  local by_cores by_mem workers budget
  if (( cores < 1 )); then
    by_cores=1
  elif (( cores > 4 )); then
    by_cores=4
  else
    by_cores=$cores
  fi
  by_mem=$(( mem / 5120 ))
  if (( by_mem < 1 )); then by_mem=1; fi
  workers=$by_cores
  if (( by_mem < workers )); then workers=$by_mem; fi
  while (( workers > 1 )); do
    budget="$(opt_max_connections "$workers" "$backend")"
    if (( budget <= 400 )); then break; fi
    workers=$(( workers - 1 ))
  done
  printf '%s\n' "$workers"
}

# opt_backend_cap <cores> — the host's ceiling for the backend Uvicorn process
# count: min(4, cores), never below 1. Four is the measured ladder's top and the
# point where the fourth process still bought read latency (331.3-10).
opt_backend_cap() {
  local cores="${1:?cores required}" cap
  cap=4
  if (( cores < cap )); then cap=$cores; fi
  if (( cap < 1 )); then cap=1; fi
  printf '%s\n' "$cap"
}

# opt_workload_counts <imports> <users> <cores> <mem_mb> — the workload answer,
# clamped by the host caps. Prints `worker_count backend_workers [warning…]` on
# one line. The measured 2 x 2 (331.3-10, Host A):
#   many *    -> 3 / 4   (imports decide; a stated `users few` is ignored)
#   few many  -> 1 / 4
#   few few   -> 1 / 1
# There is deliberately no 3 / 1 outcome: 3 ARQ workers with one backend process
# slowed the readers tenfold (A: search p95 901 ms against 87 ms at R).
# The backend answer is capped first, then the worker answer against the existing
# host rules for that backend count, so the connection budget is computed for
# what will actually run. A cap below the answer adds
# `worker-count-capped:<from>-><to>` / `backend-workers-capped:<from>-><to>`.
opt_workload_counts() {
  local imports="${1:?imports required}" users="${2:?users required}"
  local cores="${3:?cores required}" mem="${4:?mem_mb required}"
  local workers backend cap note
  local -a notes=()
  case "$imports" in
    many|few) ;;
    *) return 2 ;;
  esac
  case "$users" in
    many|few) ;;
    *) return 2 ;;
  esac
  if [ "$imports" = many ]; then
    workers=3
    backend=4
    if [ "$users" = few ]; then notes+=("users-ignored-many-imports"); fi
  elif [ "$users" = many ]; then
    workers=1
    backend=4
  else
    workers=1
    backend=1
  fi

  cap="$(opt_backend_cap "$cores")"
  if (( backend > cap )); then
    notes+=("backend-workers-capped:${backend}->${cap}")
    backend=$cap
  fi
  cap="$(opt_worker_cap "$cores" "$mem" "$backend")"
  if (( workers > cap )); then
    notes+=("worker-count-capped:${workers}->${cap}")
    workers=$cap
  fi

  printf '%s %s' "$workers" "$backend"
  for note in ${notes[@]+"${notes[@]}"}; do
    printf ' %s' "$note"
  done
  printf '\n'
}

# opt_opensearch_heap_mb <mem_mb> — an eighth of memory within
# [min(2048, floor(mem/4)), 4096]: from 8 GiB up the heap never drops below the
# base file's -Xmx2048m, and below that it is at most a quarter of memory.
# Below 2 GiB the value is floor(mem/2) and the caller records `heap-sub-2g`.
opt_opensearch_heap_mb() {
  local mem="${1:?mem_mb required}" value floor
  if (( mem < 2048 )); then
    value=$(( mem / 2 ))
  else
    value=$(( mem / 8 ))
    floor=$(( mem / 4 ))
    if (( floor > 2048 )); then floor=2048; fi
    if (( value < floor )); then value=$floor; fi
    if (( value > 4096 )); then value=4096; fi
  fi
  printf '%s\n' "$value"
}

# opt_pool_size <max_connections> <process_count> — 60 % of the budget split
# evenly across the application processes (backend and worker), half pool and
# half overflow, within [4, 20]. process_count is backend_workers + worker_count.
opt_pool_size() {
  local maxc="${1:?max_connections required}" processes="${2:?process_count required}" value
  if (( processes < 1 )); then return 2; fi
  value=$(( maxc * 3 / (10 * processes) ))
  if (( value < 4 )); then value=4; fi
  if (( value > 20 )); then value=20; fi
  printf '%s\n' "$value"
}

# opt_pool_overflow <pool_size> — equal to the pool size, so one process can
# never hold more than twice its pool.
opt_pool_overflow() {
  local pool="${1:?pool_size required}"
  printf '%s\n' "$pool"
}

# opt_checkpoint_completion_target_centi — fixed at 0.9. No host input:
# Postgres' own guidance for a write-heavy workload, and a value that only pays
# off together with the larger max_wal_size this proposal already raises.
opt_checkpoint_completion_target_centi() {
  printf '%s\n' 90
}

# opt_random_page_cost_centi <rota> — 1.1 on a device that reports solid-state
# (rota=0), the server default 4.0 on a rotational or unidentifiable device
# (rota=1 or unknown), so an SSD cost model is never applied by accident.
opt_random_page_cost_centi() {
  local rota="${1:?rota required}"
  if [ "$rota" = "0" ]; then
    printf '%s\n' 110
  else
    printf '%s\n' 400
  fi
}

# opt_wal_compression <rota> — on for a rotational or unknown device, off for a
# solid-state one: compression buys WAL bytes on a slow device and costs CPU on
# a fast one at this workload's commit rate.
opt_wal_compression() {
  local rota="${1:?rota required}"
  if [ "$rota" = "0" ]; then
    printf '%s\n' off
  else
    printf '%s\n' on
  fi
}

# --------------------------------------------------------------- ARQ/queue ---

# opt_arq_max_jobs <worker_count> <cores> — ceil(cores/workers), within [1, 10],
# so the per-worker share shrinks as workers are added and never exceeds ARQ's
# own default of 10.
opt_arq_max_jobs() {
  local workers="${1:?worker_count required}" cores="${2:?cores required}" value
  if (( workers < 1 )); then return 2; fi
  value=$(( (cores + workers - 1) / workers ))
  if (( value < 1 )); then value=1; fi
  if (( value > 10 )); then value=10; fi
  printf '%s\n' "$value"
}

# -------------------------------------------------------------- the schema ---

# opt_proposal_names — the exact ordered key list the tool proposes: the nine
# Postgres names, then the six environment entries.
opt_proposal_names() {
  printf '%s\n' \
    shared_buffers \
    effective_cache_size \
    work_mem \
    maintenance_work_mem \
    max_wal_size \
    checkpoint_completion_target \
    random_page_cost \
    wal_compression \
    max_connections \
    worker_count \
    backend_workers \
    arq_max_jobs \
    db_pool_size \
    db_max_overflow \
    opensearch_heap_mb
}

# opt_proposal_units — the render rule per key, one line per opt_proposal_names
# entry, in the same order.
opt_proposal_units() {
  printf '%s\n' \
    MB \
    MB \
    MB \
    MB \
    MB \
    decimal \
    decimal \
    'on|off' \
    integer \
    processes \
    processes \
    integer \
    integer \
    integer \
    MB
}
