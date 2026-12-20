#!/bin/bash
# backup_indramesh_docker.sh — root entrypoint for a Compose backup set
# (Phase 336, D-23). Thin wrapper that execs the maintained host script; the
# documented standard command is ./backup_indramesh_docker.sh [--status|--schedule].
# It must stay a wrapper: all orchestration lives in scripts/docker/backup.sh.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "$SCRIPT_DIR/scripts/docker/backup.sh" "$@"
