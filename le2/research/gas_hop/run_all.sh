#!/bin/bash
# 3б (17.12 вечер): повтор калибровки GasHop на всех 200 пулах `pools.json` с тиком до/после и шагом тиков (слова
# битовой карты, сдвиг цены). Две половины параллельно на двух бесключевых узлах; только чтение, на цепь ничего не шлём.
# Только на сервере (pylnist):  bash ~/research/bin/run_probe.sh le2_gashop_all bash research/gas_hop/run_all.sh
set -u
cd "$(dirname "$0")/../.."
export PATH="$HOME/.foundry/bin:$PATH"
cd contracts
forge build > /dev/null 2>&1 || { echo "forge build упал"; exit 1; }
run() {  # $1 — половина, $2 — узел
  FOUNDRY_PROFILE=fork FORK_URL="$2" GASHOP_POOLS=../research/gas_hop/pools_all$1.json \
    forge test --match-path test/GasHop.fork.t.sol --isolate -vv --compute-units-per-second 200 --fork-retries 10 \
    > ../research/gas_hop/run_all$1.log 2>&1
  echo "половина $1 ($2): forge rc=$?"
}
run 0 https://rpc.baseazul.dev &
run 1 https://base-public.nodies.app &
wait
cd ..
cat research/gas_hop/run_all0.log research/gas_hop/run_all1.log > research/gas_hop/run_all.log
echo "строк GASHOP $(grep -c 'GASHOP ' research/gas_hop/run_all.log), сбоев $(grep -c GASHOP_FAIL research/gas_hop/run_all.log)"
python3 research/gas_hop/fit.py research/gas_hop/run_all.log
