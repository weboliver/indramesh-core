#!/bin/bash
# optimization.sh — root entry point of the optional host-tuning tool (Phase 331.3, TUNE-02).
# Thin root-relative wrapper that execs the maintained tool; the documented
# command is ./optimization.sh. It must stay a wrapper: all logic lives in
# scripts/docker/optimization.sh.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "$SCRIPT_DIR/scripts/docker/optimization.sh" "$@"
