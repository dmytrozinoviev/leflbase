#!/usr/bin/env bash
# 12.10: R1-реплей Moonwell (comp2) на Base + K2 хвоста Base (u5c) — на архивных узлах без 429 (Tenderly режет).
cd "$HOME/research/ms" || exit 1
export PROBE_CWD=$HOME/research/ms
PY=/home/ubuntu/research/venv/bin/python
EM=$(cat base_tail_emitters.txt)
N=https://mainnet.base.org,https://base.drpc.org,https://base-mainnet.public.blastapi.io
bash run_probe.sh r1_base_moonwell $PY ms_share_replay.py --chains chains.json --chain 8453 --events out/8453.json.gz \
  --bonus out/bonus.json --emitters $EM --nodes mainnet.base.org,drpc,blastapi --add-nodes https://base.drpc.org \
  --days 90 --threads 3 --out @DIR@/replay.json.gz &
bash run_probe.sh u5c_ordering_8453 $PY ms_ordering.py --chains chains.json --out out --chain 8453 --nodes $N &
wait
