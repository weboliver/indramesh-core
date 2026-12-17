#!/bin/bash
# backup_indramesh_k8s.sh — root entrypoint for a k3s backup set
# (Phase 336, D-23). Thin wrapper that execs the maintained host script; the
# documented standard command is ./backup_indramesh_k8s.sh [--status|--schedule].
# It must stay a wrapper: all orchestration lives in scripts/k8s/backup.sh.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "$SCRIPT_DIR/scripts/k8s/backup.sh" "$@"
