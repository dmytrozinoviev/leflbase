#!/usr/bin/env bash
# Sei фаза 2 (11.10): g0 → a0 → g1 → g3 и g5; g4 (книга по Borrow с развёртывания) невозможен — узлы без старых логов.
cd "$HOME/research/ms/p2" || exit 1
PY=/home/ubuntu/research/venv/bin/python
export PROBE_CWD=$HOME/research/ms/p2 PYTHONPATH=$HOME/research/ms:$HOME/research/ms/hyperevm:$HOME/research/ms/avalanche
O=$HOME/research/ms/p2/out_1329; mkdir -p "$O"; EV=$O/events.fixed.json.gz
bash ../run_probe.sh p2_1329_g0 $PY g0_fix.py --chains ../chains.json --chain 1329 --events ../out/1329.json.gz --out "$EV"
[ -f "$EV" ] || EV=../out/1329.json.gz
bash ../run_probe.sh p2_1329_a0 $PY ../avalanche/a0_breakdown.py --events "$EV" --bonus ../out/bonus.json --out "$O/a0.json"
bash ../run_probe.sh p2_1329_g1 $PY g1_census.py --chains ../chains.json --chain 1329 --events "$EV" --out "$O/g1.json"
bash ../run_probe.sh p2_1329_g3 $PY g3_trigger.py --chains ../chains.json --chain 1329 --events "$EV" --bonus ../out/bonus.json --g1 "$O/g1.json" --out "$O/g3.json.gz" --min 20
bash ../run_probe.sh p2_1329_g5 $PY g5_exit.py --chain 1329 --g1 "$O/g1.json" --events "$EV" --out "$O/g5.json"
echo "sei done $(date -u +%FT%TZ)"
