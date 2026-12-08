#!/usr/bin/env bash
# U (11.10, ночь): непроверенные сети — ИТОГ §7. Hetzner ~/research/ms, раннер run_probe.sh + TG на каждый шаг.
#   U5  хвост Base (Moonwell/Comet/Fluid/Euler) по готовому скану           — минута
#   U0  rpc_probe новых сетей → chains_u.json                                 — ≈ 5–10 мин
#   U1  скан 365 сут: Ethereum, BNB, Polygon — каждый отдельно; мелкие 11 — вместе  — часы
#   U2  ставки по протоколу (ms_bonus) + сводка (ms_report)                   — после U1
#   U3  K2 по полной: порядок в блоке (ms_ordering) + взятки билдерам (ms_u_bribe) — Ethereum, BNB, Polygon
# Только чтение RPC, ключей нет. Повторный запуск: скан пропускает готовые сети (out/<id>.json.gz).
set -u
cd "$HOME/research/ms" || exit 1
export PROBE_CWD=$HOME/research/ms
PY=/home/ubuntu/research/venv/bin/python
OUT=$HOME/research/ms/out
BIG="1 56 137"
SMALL="4114,42793,98866,130,42220,324,252,30,369,50,1030"
ALL="1,56,137,$SMALL"

bash run_probe.sh u5_base_tail $PY ms_u_tail.py --out "$OUT" --chain 8453 --protocols compound_v2,comet,fluid,euler_v2,aave,morpho

[ -s chains_u.json ] || bash run_probe.sh u0_rpc_probe $PY rpc_probe.py --chainlist chainlist_rpcs.json --out chains_u.json --set u
[ -s chains_u.json ] || { echo "нет chains_u.json — стоп"; exit 1; }

for c in $BIG; do
  bash run_probe.sh "u1_scan_$c" $PY ms_scan.py --chains chains_u.json --out "$OUT" --days 365 --parallel 1 --only "$c" &
done
bash run_probe.sh u1_scan_small $PY ms_scan.py --chains chains_u.json --out "$OUT" --days 365 --parallel 6 --only "$SMALL" &
wait

bash run_probe.sh u2_bonus_report bash -c "$PY ms_bonus.py --chains chains_u.json --out $OUT --only $ALL >&2 && $PY ms_report.py --out $OUT --min-open 300"

for c in $BIG; do
  [ -f "$OUT/$c.json.gz" ] || continue
  ( bash run_probe.sh "u3_ordering_$c" $PY ms_ordering.py --chains chains_u.json --out "$OUT" --chain "$c"
    bash run_probe.sh "u3_bribe_$c" $PY ms_u_bribe.py --chains chains_u.json --out "$OUT" --chain "$c" --top 150 --rand 50 --save @DIR@/bribe.json.gz ) &
done
wait
