#!/usr/bin/env bash
# R1h (12.10): тест отправки Monad с перебором ставки приоритета 2/20/100/500 gwei — какая ставка ставит нас на индекс 0–1
# в b0+1 (R1f: в b0+1 попадаем 91–96%, но индекс p50 14 при ставке 2 gwei). Только все узлы сразу, 60 мин.
cd "$HOME/research/ms" || exit 1
export PROBE_CWD=$HOME/research/ms PROBE_NICE=0
PY=/home/ubuntu/research/venv/bin/python
bash run_probe.sh r1h_monad_prio $PY ms_r1f_monad_send.py --keyfile "$HOME/research/ms/.env.monad_probe" --minutes "${MIN:-60}" \
  --arms all --prio-list 2,20,100,500 --ctl 20,60 --out @DIR@/r1h.json.gz
