#!/usr/bin/env bash
# Реплей доли за год (11.10): Gnosis Aave V3 и Monad Morpho — раннер + TG на каждый.
cd "$HOME/research/ms" || exit 1
export PROBE_CWD=$HOME/research/ms
PY=/home/ubuntu/research/venv/bin/python
bash run_probe.sh r1y_gnosis_aave $PY ms_share_replay.py --chains chains.json --chain 100 --events p2/out_100/events.fixed.json.gz \
  --bonus out/bonus.json --emitters 0xb50201558b00496a145fe76f7424749556e326d8 --nodes rpc.gnosischain.com,rpc.gnosis.gateway.fm \
  --days 365 --min 5 --threads 3 --out @DIR@/replay.json.gz &
bash run_probe.sh r1y_monad_morpho $PY ms_share_replay.py --chains chains.json --chain 143 --events p2/out_143/events.fixed.json.gz \
  --bonus out/bonus.json --emitters 0xd5d960e8c380b724a48ac59e2dff1b2cb4a1eaee --nodes rpc1.monad,rpc2.monad,sentio,originstake \
  --days 365 --min 5 --out @DIR@/replay.json.gz &
wait
