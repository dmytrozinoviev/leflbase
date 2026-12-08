#!/usr/bin/env bash
# Пробы Gnosis G1–G3 (14.10): мемпул, кто собирает блоки, опоздание блоков к Хельсинки. Hetzner ~/research/ms, раннер + TG.
#   nohup bash ms_g_pack.sh > ~/research/g_pack.log 2>&1 &
set -u
cd "$HOME/research/ms" || exit 1
PY=$HOME/research/venv/bin/python
D=$HOME/research/ms/g; mkdir -p "$D"
RUN="bash $HOME/research/bin/run_probe.sh"
$RUN g2_gnosis_producers $PY $HOME/research/ms/ms_g2_gnosis_producers.py --days 7 --step 40 --cl-sample 400 --out $D/g2.json.gz &
$RUN g1_gnosis_mempool $PY $HOME/research/ms/ms_g1_gnosis_mempool.py --minutes 180 --poll 0.75 --out $D/g1.json.gz
wait
