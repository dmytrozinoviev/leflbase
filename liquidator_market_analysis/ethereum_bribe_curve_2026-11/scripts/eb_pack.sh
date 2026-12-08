#!/usr/bin/env bash
# EB (08.11.2026): Ethereum — кривая «ставка билдеру → остаток нам». Hetzner pylnist, ~/research/ms, раннер run_probe.sh + TG.
#   E1  ms_scan.py 90 сут (≈ 2 ч)  → ~/research/eb/out/1.json.gz      — запущен отдельно 07:25 UTC
#   E1b ms_bonus.py (премия по протоколу) → ~/research/eb/out/bonus.json
#   E2  eb_collect.py — факты по каждой tx (≈ 30–60 мин)
#   E3  eb_curve.py   — кривая и сводка (секунды)
# Только чтение публичных узлов Ethereum (chains_u.json + drpc). Платные ключи le-base (Infura/Chainstack) не трогаем.
set -u
cd "$HOME/research/ms" || exit 1
export PROBE_CWD=$HOME/research/ms
PY=/home/ubuntu/research/venv/bin/python
OUT=$HOME/research/eb/out
until ls -d "$HOME"/research/runs/e1b_bonus_eth90_*/DONE >/dev/null 2>&1; do
  if ls "$HOME"/research/runs/e1_scan_eth90_*/DONE >/dev/null 2>&1 && grep -qv "rc=0" "$HOME"/research/runs/e1_scan_eth90_*/DONE; then
    echo "E1 упал — стоп"; exit 1
  fi
  sleep 60
done
bash run_probe.sh e2_collect_eth90 $PY eb_collect.py --chains chains_u.json --out "$OUT" --min-prem 5 --threads 6 --save @DIR@/eb2.json.gz || exit 1
E2=$(ls -d "$HOME"/research/runs/e2_collect_eth90_* | tail -1)
bash run_probe.sh e3_curve_eth90 $PY eb_curve.py "$E2/eb2.json.gz"
