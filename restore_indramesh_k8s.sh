#!/bin/bash
# restore_indramesh_k8s.sh — root entrypoint for a k3s backup-set restore
# (Phase 337, D-01). Thin wrapper that execs the maintained host script; the
# documented standard command is
# `RESTORE_TARGET=<context>/<namespace> ./restore_indramesh_k8s.sh <set>`.
# It must stay a wrapper: all orchestration lives in scripts/k8s/restore.sh.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "$SCRIPT_DIR/scripts/k8s/restore.sh" "$@"
