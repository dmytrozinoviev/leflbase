#!/usr/bin/env bash
# U, второй заход (11.10 ≈ 20:45): BNB и Polygon — U0 не нашёл бесплатных узлов с историей getLogs по topics.
# BNB — NodeReal 10k, 365 сут; Polygon — drpc 100 блоков, 90 сут (ms_u_fix_chains.py). Потом ставки, сводка, K2.
set -u
cd "$HOME/research/ms" || exit 1
export PROBE_CWD=$HOME/research/ms
PY=/home/ubuntu/research/venv/bin/python
OUT=$HOME/research/ms/out
$PY ms_u_fix_chains.py chains_u.json
bash run_probe.sh u1b_scan_56 $PY ms_scan.py --chains chains_u.json --out "$OUT" --days 365 --parallel 1 --only 56 &
bash run_probe.sh u1b_scan_137_90d $PY ms_scan.py --chains chains_u.json --out "$OUT" --days 90 --parallel 1 --only 137 &
wait
bash run_probe.sh u2b_bonus_report bash -c "$PY ms_bonus.py --chains chains_u.json --out $OUT --only 56,137 >&2 && $PY ms_report.py --out $OUT --min-open 300"
for c in 56 137; do
  [ -f "$OUT/$c.json.gz" ] || continue
  ( bash run_probe.sh "u3_ordering_$c" $PY ms_ordering.py --chains chains_u.json --out "$OUT" --chain "$c"
    bash run_probe.sh "u3_bribe_$c" $PY ms_u_bribe.py --chains chains_u.json --out "$OUT" --chain "$c" --top 150 --rand 50 --save @DIR@/bribe.json.gz ) &
done
wait
