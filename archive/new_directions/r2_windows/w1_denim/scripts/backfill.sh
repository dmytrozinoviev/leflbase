#!/usr/bin/env bash
# R2 W1 — база «до» Denim: сутки 21.10–27.10.2026 подряд (по ≈5 мин), одно сообщение TG в конце.
#   cd ~/research/bin && nohup bash run_probe.sh w1_s8_backfill bash $HOME/research/w1_denim/scripts/backfill.sh &
set -uo pipefail
for d in 2026-10-21 2026-10-22 2026-10-23 2026-10-24 2026-10-25 2026-10-26 2026-10-27; do
  bash "$HOME/research/w1_denim/scripts/run_s8_daily.sh" "$d" > "$HOME/research/data/w1_s8/log_$d.txt" 2>&1 || echo "$d упал"
done
"$HOME/research/venv/bin/python" "$HOME/research/w1_denim/src/s8_daily.py" --day 2026-10-27 --report-only 2>/dev/null | sed -n '1,30p'
