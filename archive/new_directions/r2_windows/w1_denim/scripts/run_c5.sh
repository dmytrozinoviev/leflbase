#!/usr/bin/env bash
# R2 W1 С5 — скан D4 «что сломается 05.11» на Hetzner через раннер (TG по завершении).
#   bash $HOME/research/bin/run_probe.sh w1_c5 bash $HOME/research/w1_denim/scripts/run_c5.sh @DIR@
set -euo pipefail
cd "$HOME/research/w1_denim"
"$HOME/research/venv/bin/python" -u src/c5_d4_scan.py --out "$1" --days "${C5_DAYS:-30}" --hours "${C5_HOURS:-24}" --blocks "${C5_BLOCKS:-600}"
