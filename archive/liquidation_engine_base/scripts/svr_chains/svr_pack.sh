#!/usr/bin/env bash
# SVR other chains, 10 days: every Atlas chain + Ethereum (MEV-Share) in parallel, then one summary on stdout.
#   bash svr_pack.sh DAYS OUT_DIR      (run via ~/research/bin/run_probe.sh → TG)
set -u
D=$(cd "$(dirname "$0")" && pwd); PY=${PY:-python3}; DAYS=$1; OUT=$2; mkdir -p "$OUT"
for c in arbitrum bsc hyperevm monad ink unichain base; do
  $PY "$D/svr_chains.py" "$c" "$DAYS" "$OUT" 2> "$OUT/$c.log" &
done
$PY "$D/svr_eth.py" "$DAYS" "$OUT" > "$OUT/ethereum.out" 2> "$OUT/ethereum.log" &
wait
cat "$OUT/ethereum.out"
$PY "$D/svr_chains.py" summary "$OUT"
