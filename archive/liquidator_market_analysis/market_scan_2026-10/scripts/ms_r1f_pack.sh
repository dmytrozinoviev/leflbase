#!/usr/bin/env bash
# R1f (R1 §6.8 п. 2): тест отправки на Monad, 120 мин, раннер + TG (11.10).
# Ключ — ~/research/ms/.env.monad_probe (создать: $PY ms_r1f_monad_send.py --genkey ~/research/ms/.env.monad_probe).
cd "$HOME/research/ms" || exit 1
export PROBE_CWD=$HOME/research/ms PROBE_NICE=0
PY=/home/ubuntu/research/venv/bin/python
bash run_probe.sh r1f_monad_send $PY ms_r1f_monad_send.py --keyfile "$HOME/research/ms/.env.monad_probe" --minutes "${MIN:-120}" --out @DIR@/r1f.json.gz
