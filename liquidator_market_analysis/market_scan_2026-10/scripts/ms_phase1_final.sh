#!/usr/bin/env bash
# Итог фазы 1 (09.10): ждёт Avalanche (ms_phase1c), ставки Avalanche (ms_bonus.py), итоговая сводка v2 → stdout/TG.
# Robinhood не ждёт (отдельная проба ms_robinhood шлёт свою сводку).
set -u
cd "$HOME/research/ms"
PY="$HOME/research/venv/bin/python"; OUT="$HOME/research/ms/out"
until [ -f "$OUT/43114.json.gz" ]; do sleep 60; done
"$PY" ms_bonus.py --chains chains.json --out "$OUT" --only 43114
"$PY" ms_report.py --out "$OUT" --min-open 300 | sed -n '/=== По протоколу/,$p'
