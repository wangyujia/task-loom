#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORKER="$1"
ENVELOPE="$2"
RESULT="$3"
cd "$ROOT"
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"
exec python3 -m task_loom.adapter_main "$WORKER" "$ENVELOPE" "$RESULT"
