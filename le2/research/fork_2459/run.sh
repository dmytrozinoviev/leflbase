#!/bin/bash
# Форк 2459 для ворот le2 — только на сервере (pylnist), после сбора сессии 2: anvil у блока 55672831 через бесключевой
# архив малыми дозами (--compute-units-per-second), затем gates_fork.py. На цепь ничего не шлём.
# Запуск из корня le2:  nohup nice -n 15 research/fork_2459/run.sh > research/fork_2459/run.log 2>&1 &
set -u
cd "$(dirname "$0")/../.."
UP=${UP:-https://base-rpc.publicnode.com}
PORT=${PORT:-8547}
export PATH="$HOME/.foundry/bin:$PATH"
anvil --fork-url "$UP" --fork-block-number 55672831 --port "$PORT" --gas-limit 1000000000 \
      --compute-units-per-second 50 --retries 10 --timeout 60000 --silent > research/fork_2459/anvil.log 2>&1 &
APID=$!
trap 'kill $APID 2>/dev/null' EXIT
for _ in $(seq 1 60); do
  curl -s -X POST -H 'content-type: application/json' --data '{"jsonrpc":"2.0","id":1,"method":"eth_blockNumber","params":[]}' \
       "http://127.0.0.1:$PORT" >/dev/null && break
  sleep 1
done
.venv/bin/python -u -m research.fork_2459.gates_fork --fork "http://127.0.0.1:$PORT" --up "$UP"
