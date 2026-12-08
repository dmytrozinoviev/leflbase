#!/usr/bin/env bash
# R2 W1 С3 — пассивная проба Sepolia: newHeads (+ тело/порядок и logs при full) в один каталог, в конце — разбор (stdout → TG раннера).
#   c3_passive.sh <DIR> <сервер> <часы> [full]       C3_PY — интерпретатор (по умолч. ~/research/venv/bin/python)
set -uo pipefail
DIR="$1"; SRV="$2"; H="$3"; FULL="${4:-}"
PY="${C3_PY:-$HOME/research/venv/bin/python}"
SRC="$(cd "$(dirname "$0")/../src" && pwd)"
if [ "$FULL" = full ]; then
  "$PY" -u "$SRC/c3_heads.py" logs --out "$DIR" --server "$SRV" --hours "$H" --interim-min 0 2> "$DIR/logs.err" &
  "$PY" -u "$SRC/c3_heads.py" heads --out "$DIR" --server "$SRV" --hours "$H" --body
else
  "$PY" -u "$SRC/c3_heads.py" heads --out "$DIR" --server "$SRV" --hours "$H"
fi
wait
"$PY" "$SRC/c3_report.py" "$DIR"
