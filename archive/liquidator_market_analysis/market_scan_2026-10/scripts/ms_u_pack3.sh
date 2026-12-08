#!/usr/bin/env bash
# U, третий заход (11.10 ≈ 21:00): полное покрытие без ключей — Polygon 365 сут (Tenderly), Etherlink и Rootstock
# (Blockscout eth-rpc), Citrea (свой узел, окно 100). Затем ставки + сводка, K2 Polygon. Платные ключи не используются.
set -u
cd "$HOME/research/ms" || exit 1
export PROBE_CWD=$HOME/research/ms
PY=/home/ubuntu/research/venv/bin/python
OUT=$HOME/research/ms/out
$PY ms_u_fix_chains.py chains_u.json 2
for c in 137 42793 30 4114; do
  bash run_probe.sh "u1c_scan_$c" $PY ms_scan.py --chains chains_u.json --out "$OUT" --days 365 --parallel 1 --only "$c" &
done
wait
bash run_probe.sh u2c_bonus_report bash -c "$PY ms_bonus.py --chains chains_u.json --out $OUT --only 137,42793,30,4114 >&2 && $PY ms_report.py --out $OUT --min-open 300"
if [ -f "$OUT/137.json.gz" ]; then
  bash run_probe.sh u3_ordering_137 $PY ms_ordering.py --chains chains_u.json --out "$OUT" --chain 137
  bash run_probe.sh u3_bribe_137 $PY ms_u_bribe.py --chains chains_u.json --out "$OUT" --chain 137 --top 150 --rand 50 --save @DIR@/bribe.json.gz
fi
