#!/usr/bin/env bash
# Фаза 1c: Robinhood Chain с генезиса отдельно → ставки → сводка.
# 10.10: перезапуск после зависания 09.10 (globalstake не тянет окно 200k → дробление с ретраями часами);
# логи — официальный узел, окно 30k, темп 0.4 с (chains.json pace_s), общий дедлайн ответа в ms_scan._post.
set -u
cd "$HOME/research/ms"
PY="$HOME/research/venv/bin/python"; OUT="$HOME/research/ms/out"
"$PY" ms_scan.py --chains chains.json --out "$OUT" --days 365 --parallel 1 --only 4663 || exit 1
"$PY" ms_bonus.py --chains chains.json --out "$OUT" --only 4663
"$PY" ms_report.py --out "$OUT" --min-open 300 | sed -n '/=== По протоколу/,$p'
