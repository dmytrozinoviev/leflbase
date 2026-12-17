#!/bin/bash
# 3б (17.12): калибровка газа ноги по площадкам — Foundry-форк свежего блока, только чтение (на цепь ничего не шлём).
# Только на сервере (pylnist), бесключевой узел малыми дозами. Запуск из корня le2 через раннер:
#   bash ~/research/bin/run_probe.sh le2_gashop bash research/gas_hop/run.sh
set -u
cd "$(dirname "$0")/../.."
export PATH="$HOME/.foundry/bin:$PATH"
URL=${FORK_URL:-https://base.gateway.tenderly.co}
cd contracts
FOUNDRY_PROFILE=fork FORK_URL="$URL" GASHOP_POOLS=../research/gas_hop/pools.json \
  forge test --match-path test/GasHop.fork.t.sol --isolate -vv --compute-units-per-second 200 --fork-retries 10 \
  > ../research/gas_hop/run.log 2>&1
rc=$?
cd ..
echo "forge rc=$rc; строк GASHOP $(grep -c 'GASHOP ' research/gas_hop/run.log), сбоев $(grep -c GASHOP_FAIL research/gas_hop/run.log)"
python3 research/gas_hop/fit.py research/gas_hop/run.log
