#!/usr/bin/env bash
# R1a (мемпул Flare, 60 мин) и R1d (transmit Monad, 120 мин) параллельно, раннер + TG на каждый (11.10).
cd "$HOME/research/ms" || exit 1
export PROBE_CWD=$HOME/research/ms PROBE_NICE=0
PY=/home/ubuntu/research/venv/bin/python
bash run_probe.sh r1a_flare_mempool $PY ms_r1a_flare_mempool.py --minutes 60 --liq r1_flare_morpho.json.gz --out @DIR@/r1a.json.gz &
bash run_probe.sh r1d_monad_transmit $PY ms_r1d_monad_transmit.py --minutes 120 --out @DIR@/r1d.json.gz &
wait
