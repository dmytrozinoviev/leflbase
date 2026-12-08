#!/usr/bin/env bash
# EB-BSC (08.11.2026): кривая «ставка билдеру → остаток нам» для BNB Chain. Hetzner pylnist, ~/research/ms, run_probe.sh + TG.
# B1 ms_scan 90 сут → ~/research/eb/out56 (готов 09:15 UTC), B1b ms_bonus (готов 09:17)
# B2 eb_collect --chain 56: трассы только nodereal/drpc → по одной, до 6 попыток (≈ 1.5–3 ч)
# B3 eb_curve — секунды
set -u
cd ~/research/ms
PY=/home/ubuntu/research/venv/bin/python
export EB_TRACE_PAR=1 EB_TRACE_TRIES=6
bash run_probe.sh b2_collect_bsc90 $PY eb_collect.py --chains chains_u.json --chain 56 --out "$HOME/research/eb/out56" --min-prem 5 --threads 4 --save @DIR@/eb2.json.gz || exit 1
D=$(ls -d ~/research/runs/b2_collect_bsc90_* | tail -1)
bash run_probe.sh b3_curve_bsc90 $PY eb_curve.py "$D/eb2.json.gz"
