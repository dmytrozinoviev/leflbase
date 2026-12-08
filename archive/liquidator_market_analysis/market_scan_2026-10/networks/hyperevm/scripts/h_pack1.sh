#!/usr/bin/env bash
# HyperEVM фаза 2, пакет 1 (README §3): H4 книга, H5 выход, H8 инфраструктура — параллельно, каждая с TG.
#   nohup bash ~/research/ms/hyperevm/h_pack1.sh </dev/null >~/research/ms/hyperevm/h_pack1.log 2>&1 &
set -u
cd "$HOME/research/ms" || exit 1
PY=$HOME/research/venv/bin/python; RUN="bash run_probe.sh"
H1=$(ls -dt $HOME/research/runs/hyperevm_h1_*/h1_census.json | head -1)
echo "pack1 start $(date -u +%FT%TZ) h1=$H1"
$RUN hyperevm_h4 $PY hyperevm/h4_book.py --chains chains.json --h1 "$H1" --out @DIR@/h4_book.json.gz & A=$!
$RUN hyperevm_h5 $PY hyperevm/h5_exit.py --h1 "$H1" --events out/999.json.gz --out @DIR@/h5_exit.json & B=$!
$RUN hyperevm_h8_hetzner $PY hyperevm/h8_latency.py --secs 600 --host hetzner-hel --out @DIR@/h8_hetzner.json & C=$!
wait $A $B $C
echo "pack1 end $(date -u +%FT%TZ)"
