#!/usr/bin/env bash
# R2 W1 — ежедневный снимок S8 по Base (сутки UTC) на Hetzner через раннер (TG по завершении).
#   cron:   40 0 * * * cd $HOME/research/bin && bash run_probe.sh w1_s8 bash $HOME/research/w1_denim/scripts/run_s8_daily.sh   # research R2 W1
#   вручную: bash run_s8_daily.sh 2026-10-27
set -euo pipefail
cd "$HOME/research/w1_denim"
DAY="${1:-}"
"$HOME/research/venv/bin/python" -u src/s8_daily.py ${DAY:+--day "$DAY"} --share 0.05 --workers 4
