#!/usr/bin/env bash
# Фаза 1c (09.10 15:45): Avalanche заново — кэш курса cToken по неделе, вызовы только к api.avax.network (архив; логи в кэше) → сводка ms_report.py → stdout.
set -u
cd "$HOME/research/ms"
PY="$HOME/research/venv/bin/python"; OUT="$HOME/research/ms/out"
"$PY" ms_scan.py --chains chains.json --out "$OUT" --days 365 --parallel 1 --only 43114 --nodes api.avax.network
"$PY" ms_report.py --out "$OUT" --min-open 300
