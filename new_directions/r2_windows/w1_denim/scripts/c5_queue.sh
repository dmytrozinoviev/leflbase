#!/usr/bin/env bash
# С5: ждать конца пробы С3 (общий IP, drpc/Tenderly — её измеряемые провайдеры), затем скан D4 через раннер.
while pgrep -f "[c]3_heads.py" >/dev/null; do sleep 60; done
sleep 120
. "$HOME/research/.tg"
curl -s -m 20 "https://api.telegram.org/bot${TOKEN}/sendMessage" --data-urlencode "chat_id=${CHAT}" \
  --data-urlencode "text=🔬 [research] w1_c5 старт $(date -u +%H:%M) UTC: скан D4 Base (30 сут лендингов, 600 трасс за 24 ч, оракулы Morpho/Moonwell), ≈1 ч" >/dev/null
cd "$HOME/research/bin" && bash run_probe.sh w1_c5 bash "$HOME/research/w1_denim/scripts/run_c5.sh" @DIR@
