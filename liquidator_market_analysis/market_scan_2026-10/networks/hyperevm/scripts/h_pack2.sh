#!/usr/bin/env bash
# HyperEVM фаза 2, пакет 2 (README §8): H10 триггер цены, H11 выход победителей — параллельно, каждая с TG.
#   nohup bash ~/research/ms/hyperevm/h_pack2.sh </dev/null >~/research/ms/hyperevm/h_pack2.log 2>&1 &
set -u
cd "$HOME/research/ms" || exit 1
PY=$HOME/research/venv/bin/python; RUN="bash run_probe.sh"
H1=$(ls -dt $HOME/research/runs/hyperevm_h1_*/h1_census.json | head -1)
H3=$(ls -dt $HOME/research/runs/hyperevm_h3_*/h3_ordering.json.gz | head -1)
echo "pack2 start $(date -u +%FT%TZ) h1=$H1 h3=$H3"
$RUN hyperevm_h10 $PY hyperevm/h10_trigger.py --chains chains.json --events out/999.json.gz --h1 "$H1" --h3 "$H3" --out @DIR@/h10.json.gz & A=$!
$RUN hyperevm_h11 $PY hyperevm/h11_exit_winners.py --chains chains.json --events out/999.json.gz --h1 "$H1" --h3 "$H3" --out @DIR@/h11.json.gz & B=$!
wait $A $B
echo "pack2 end $(date -u +%FT%TZ)"
