#!/usr/bin/env bash
cd "$HOME/research/ms" || exit 1
export PROBE_CWD=$HOME/research/ms
bash run_probe.sh r1_flare_morpho2 /home/ubuntu/research/venv/bin/python ms_share_replay.py --chains chains.json --chain 14 --events out/14.json.gz \
  --bonus out/bonus.json --emitters 0xf4346f5132e810f80a28487a79c7559d9797e8b0 --nodes ankr,public-rpc --pace 0.3 \
  --add-nodes https://flare.public-rpc.com --threads 2 --out @DIR@/replay.json.gz
