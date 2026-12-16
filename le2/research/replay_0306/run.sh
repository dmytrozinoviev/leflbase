#!/bin/bash
# Реплей пролива 03–06.12 для M1 (сессия 5) — только на сервере (pylnist), после сбора сессии 2 и форков §4
# «Сессия 15.12 вечер». anvil через бесключевой архив малыми дозами; на цепь ничего не шлём.
# Запуск из корня le2:  DATA=research/pour_0306_s2/data N=30 nohup nice -n 15 research/replay_0306/run.sh > research/replay_0306/run.log 2>&1 &
set -u
cd "$(dirname "$0")/../.."
UP=${UP:-https://mainnet.base.org}       # 16.12: публичный Tenderly с pylnist — 429 на всё (квота)      # бесключевой архив; publicnode общий по IP с lec (429) и сырые tx старых блоков не отдаёт
PORT=${PORT:-8548}
DATA=${DATA:-research/pour_0306_s2/data}
N=${N:-30}
# 15.12: 50 CU/с + пачки разом — таймаут на первом победителе; пачки теперь по одной, лимит выше (Tenderly 429 — на залпах)
export PATH="$HOME/.foundry/bin:$PATH"
# урок 30.09 (feedback_anvil_fork_fills_disk): потолок снимков anvil; блок форка меняет anvil_reset
df -h "$HOME" | tail -1; du -sh "$HOME/.foundry/anvil/tmp" 2>/dev/null
test -f contracts/out/MorphoLiteLiquidatorV3.sol/MorphoLiteLiquidatorV3.json || (cd contracts && forge build) || exit 1
anvil --fork-url "$UP" --port "$PORT" --gas-limit 1000000000 --compute-units-per-second ${CUPS:-300} --max-persisted-states 5 \
      --retries 10 --timeout 60000 --silent > research/replay_0306/anvil.log 2>&1 &
APID=$!
trap 'kill $APID 2>/dev/null' EXIT
for _ in $(seq 1 60); do
  curl -s -X POST -H 'content-type: application/json' --data '{"jsonrpc":"2.0","id":1,"method":"eth_blockNumber","params":[]}' \
       "http://127.0.0.1:$PORT" >/dev/null && break
  sleep 1
done
.venv/bin/python -u -m research.replay_0306.replay --data "$DATA" --fork "http://127.0.0.1:$PORT" --up "$UP" --n "$N" ${ONLY:+--only "$ONLY"} ${GASM:+--gas-mult "$GASM"}
df -h "$HOME" | tail -1
