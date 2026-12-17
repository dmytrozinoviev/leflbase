#!/bin/bash
# 3б (17.12 вечер): одна половина калибровки GasHop (pools_all$1.json) на узле $2 после окончания прогона-предшественника
# (ждём его файл DONE). Только на сервере (pylnist):
#   bash ~/research/bin/run_probe.sh le2_gashop_h1 bash research/gas_hop/run_half.sh 1 https://rpc.baseazul.dev <DONE>
set -u
cd "$(dirname "$0")/../.."
[ -n "${3:-}" ] && while [ ! -f "$3" ]; do sleep 60; done
export PATH="$HOME/.foundry/bin:$PATH"
cd contracts
FOUNDRY_PROFILE=fork FORK_URL="$2" GASHOP_POOLS=../research/gas_hop/pools_all$1.json \
  forge test --match-path test/GasHop.fork.t.sol --isolate -vv --compute-units-per-second 200 --fork-retries 10 \
  > ../research/gas_hop/run_all$1.log 2>&1
echo "половина $1 ($2): forge rc=$?"
cd ..
cat research/gas_hop/run_all0.log research/gas_hop/run_all1.log > research/gas_hop/run_all.log
echo "строк GASHOP $(grep -c 'GASHOP ' research/gas_hop/run_all.log), сбоев $(grep -c GASHOP_FAIL research/gas_hop/run_all.log)"
python3 research/gas_hop/fit.py research/gas_hop/run_all.log
