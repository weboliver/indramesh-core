#!/bin/bash
# restore_indramesh_docker.sh — root entrypoint for a Compose backup-set
# restore (Phase 337, D-01). Thin wrapper that execs the maintained host
# script; the documented standard command is
# `RESTORE_TARGET=<project> ./restore_indramesh_docker.sh <set>`.
# It must stay a wrapper: all orchestration lives in scripts/docker/restore.sh.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "$SCRIPT_DIR/scripts/docker/restore.sh" "$@"
