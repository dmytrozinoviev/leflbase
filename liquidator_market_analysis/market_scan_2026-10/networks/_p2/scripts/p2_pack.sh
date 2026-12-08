#!/usr/bin/env bash
# Фаза 2 пакетом на одну сеть (11.10): G0 дообогащение → A0 разрез → G1 перепись → G3 триггер → G4 книга → G5 выход.
# Каждый шаг — свой каталог runs/ и TG (run_probe.sh). Сети разные — узлы разные, три пакета можно параллельно:
#   setsid bash p2_pack.sh 143 > p2_143.log 2>&1 &
set -u
CID="$1"; FROM="${2:-g0}"      # второй аргумент — с какого шага продолжить (g0|a0|g1|g3|g4|g5)
cd "$HOME/research/ms/p2" || exit 1
PY=/home/ubuntu/research/venv/bin/python
export PROBE_CWD=$HOME/research/ms/p2 PYTHONPATH=$HOME/research/ms:$HOME/research/ms/hyperevm:$HOME/research/ms/avalanche
mkdir -p "out_$CID"
O=$HOME/research/ms/p2/out_$CID
EV=$O/events.fixed.json.gz
step() { case "$FROM" in g0) return 0;; a0) [ "$1" != g0 ];; g1) [[ "$1" =~ ^g[1345]$ ]];; g3) [[ "$1" =~ ^g[345]$ ]];; g4) [[ "$1" =~ ^g[45]$ ]];; g5) [ "$1" = g5 ];; esac; }
step g0 && bash ../run_probe.sh "p2_${CID}_g0" $PY g0_fix.py --chains ../chains.json --chain "$CID" --events "../out/$CID.json.gz" --out "$EV"
[ -f "$EV" ] || EV=../out/$CID.json.gz
step a0 && bash ../run_probe.sh "p2_${CID}_a0" $PY ../avalanche/a0_breakdown.py --events "$EV" --bonus ../out/bonus.json --out "$O/a0.json"
step g1 && bash ../run_probe.sh "p2_${CID}_g1" $PY g1_census.py --chains ../chains.json --chain "$CID" --events "$EV" --out "$O/g1.json"
step g3 && bash ../run_probe.sh "p2_${CID}_g3" $PY g3_trigger.py --chains ../chains.json --chain "$CID" --events "$EV" --bonus ../out/bonus.json --g1 "$O/g1.json" --out "$O/g3.json.gz" --min 100
step g4 && bash ../run_probe.sh "p2_${CID}_g4" $PY g4_book.py --chains ../chains.json --chain "$CID" --g1 "$O/g1.json" --out "$O/g4.json.gz" --users-cache "$O/g4_users.json"
step g5 && bash ../run_probe.sh "p2_${CID}_g5" $PY g5_exit.py --chain "$CID" --g1 "$O/g1.json" --events "$EV" --out "$O/g5.json"
echo "pack $CID done $(date -u +%FT%TZ)"
