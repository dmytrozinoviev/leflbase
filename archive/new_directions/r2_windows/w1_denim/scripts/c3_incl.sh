#!/usr/bin/env bash
# R2 W1 С3 — свои tx на Sepolia: ждёт пополнения ключа A, эксперименты E1–E3, в конце — разбор (stdout → TG раннера).
#   c3_incl.sh <DIR> <сервер> <часы> [--min-eth X] [--fund ADDR …]     ключи: $C3_KEYS (по умолч. ~/probes/c3/keys.json)
set -uo pipefail
DIR="$1"; SRV="$2"; H="$3"; shift 3
PY="${C3_PY:-$HOME/research/venv/bin/python}"
SRC="$(cd "$(dirname "$0")/../src" && pwd)"
"$PY" -u "$SRC/c3_inclusion.py" run --keys "${C3_KEYS:-$HOME/probes/c3/keys.json}" --out "$DIR" --server "$SRV" --hours "$H" "$@" || exit $?
"$PY" "$SRC/c3_report.py" "$DIR"
