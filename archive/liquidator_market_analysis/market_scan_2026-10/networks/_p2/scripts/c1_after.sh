#!/usr/bin/env bash
# C1 Curvance — после пакета Monad (те же узлы логов). setsid bash c1_after.sh &
cd "$HOME/research/ms/p2" || exit 1
while pgrep -f "p2_pack.sh 143" > /dev/null; do sleep 30; done
export PROBE_CWD=$HOME/research/ms/p2 PYTHONPATH=$HOME/research/ms:$HOME/research/ms/hyperevm
bash ../run_probe.sh p2_143_c1 /home/ubuntu/research/venv/bin/python c1_curvance.py --chains ../chains.json --g1 out_143/g1.json --days 365 --out @DIR@/c1.json.gz
