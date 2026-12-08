#!/usr/bin/env bash
# R2 W1 С3 §11 — E4 «прицел» (сдвиги le-base после Denim): прогон + разбор (stdout → TG раннера c3_run.sh).
#   c3_aim.sh <DIR> <сервер> <минуты> [--min-eth X]     ключи: $C3_KEYS (по умолч. ~/probes/c3/keys.json)
set -uo pipefail
DIR="$1"; SRV="$2"; M="$3"; shift 3
PY="${C3_PY:-$HOME/research/venv/bin/python}"
SRC="$(cd "$(dirname "$0")/../src" && pwd)"
"$PY" -u "$SRC/c3_aim.py" run --keys "${C3_KEYS:-$HOME/probes/c3/keys.json}" --out "$DIR" --server "$SRV" --minutes "$M" "$@" || exit $?
"$PY" "$SRC/c3_aim.py" report "$DIR"
