#!/usr/bin/env bash
# Реплей доли (ИТОГ §6 шаг 1, 11.10): Neverland, Monad Morpho, Flare Morpho — 90 сут. Раннер + TG на каждый.
set -u
cd "$HOME/research/ms" || exit 1
PY=/home/ubuntu/research/venv/bin/python
export PROBE_CWD=$HOME/research/ms
bash run_probe.sh r1_neverland $PY ms_share_replay.py --chains chains.json --chain 143 --events p2/out_143/events.fixed.json.gz \
  --bonus out/bonus.json --emitters 0x80f00661b13cc5f6ccd3885be7b4c9c67545d585 --nodes rpc1.monad,rpc2.monad,sentio,originstake \
  --out @DIR@/replay.json.gz &
bash run_probe.sh r1_flare_morpho $PY ms_share_replay.py --chains chains.json --chain 14 --events out/14.json.gz \
  --bonus out/bonus.json --emitters 0xf4346f5132e810f80a28487a79c7559d9797e8b0 --nodes ankr,public-rpc --pace 0.3 \
  --add-nodes https://flare.public-rpc.com --threads 2 --out @DIR@/replay.json.gz &
wait
bash run_probe.sh r1_monad_morpho $PY ms_share_replay.py --chains chains.json --chain 143 --events p2/out_143/events.fixed.json.gz \
  --bonus out/bonus.json --emitters 0xd5d960e8c380b724a48ac59e2dff1b2cb4a1eaee --nodes rpc1.monad,rpc2.monad,sentio,originstake \
  --out @DIR@/replay.json.gz
echo "r1 done $(date -u +%FT%TZ)"
