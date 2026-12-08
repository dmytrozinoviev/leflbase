#!/usr/bin/env bash
# П. 1.4 (09.10): K2 по сетям-кандидатам — упорядочивание блока и цена проигрыша (ms_ordering.py, по 4 сети
# параллельно — у каждой свои узлы), затем сводка ms_report.py v2 (по протоколу + полная комиссия).
set -u
cd "$HOME/research/ms"
PY="$HOME/research/venv/bin/python"; OUT="$HOME/research/ms/out"; LOGS="$OUT/k2_logs"; mkdir -p "$LOGS"
log() { echo "[$(date -u +%H:%M:%SZ)] [k2] $*" >&2; }
while pgrep -f "ms_bonus.py" >/dev/null; do sleep 30; done
log "бонусы готовы, K2 по сетям: ${K2_CHAINS:-10 146 57073 14 747474 59144 143 9745 80094 480 100 5000}"
echo ${K2_CHAINS:-10 146 57073 14 747474 59144 143 9745 80094 480 100 5000} | tr ' ' '\n' | \
  xargs -P 4 -I{} sh -c "timeout 3600 $PY ms_ordering.py --chains chains.json --out $OUT --chain {} --top 50 --rand 50 --crash 15 > $LOGS/{}.txt 2> $LOGS/{}.log; echo \"[\$(date -u +%H:%M:%SZ)] [k2] сеть {} rc=\$?\" >&2"
log "сводка"
for c in ${K2_CHAINS:-10 146 57073 14 747474 59144 143 9745 80094 480 100 5000}; do cat "$LOGS/$c.txt"; done
"$PY" ms_report.py --out "$OUT" --min-open 300 | sed -n '/=== По протоколу/,$p'
