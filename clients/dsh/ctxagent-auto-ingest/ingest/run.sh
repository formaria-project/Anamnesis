#!/bin/sh
set -u
HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if [ -z "${ANAMNESIS_DSH_STATE_DIR:-}" ]; then
  XDG_STATE_HOME=${XDG_STATE_HOME:-"$HOME/.local/state"}
  ANAMNESIS_DSH_STATE_DIR="$XDG_STATE_HOME/Anamnesis/dsh-ingest"
fi
mkdir -p "$ANAMNESIS_DSH_STATE_DIR"
export ANAMNESIS_DSH_STATE_DIR
PY=${ANAMNESIS_DSH_PYTHON:-python3}
PYTHONIOENCODING=utf-8
PYTHONUTF8=1
export PYTHONIOENCODING PYTHONUTF8
LOG="$ANAMNESIS_DSH_STATE_DIR/dsh_sessions.log"
echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] start" >> "$LOG"
"$PY" "$HERE/dsh_sessions.py" "$@" >> "$LOG" 2>&1
rc=$?
echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] rc=$rc" >> "$LOG"
exit $rc
