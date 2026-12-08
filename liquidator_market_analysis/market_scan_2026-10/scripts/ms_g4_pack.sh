#!/usr/bin/env bash
# G4 (README Gnosis §8): тест отправки за transmit в pending, 24 ч, Hetzner ~/research/ms, раннер + TG (14.10).
# Ключ — ~/research/ms/.env.gnosis_probe (GNOSIS_PROBE_KEY), кошелёк 0x2A6F…e2ab.
#   nohup bash ms_g4_pack.sh > ~/research/g4_pack.log 2>&1 &
set -u
cd "$HOME/research/ms" || exit 1
PY=$HOME/research/venv/bin/python
export PROBE_NICE=0
bash $HOME/research/bin/run_probe.sh g4_gnosis_send $PY $HOME/research/ms/ms_g4_gnosis_send.py \
  --keyfile "$HOME/research/ms/.env.gnosis_probe" --minutes "${MIN:-1440}" --out @DIR@/g4.json.gz
