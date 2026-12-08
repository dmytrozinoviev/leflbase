#!/usr/bin/env bash
# V6 (30.10): deploy MorphoBatchLiquidatorV6 to Base mainnet. DRY by default — prints the plan and the
# on-chain preconditions; `--go` sends. Nothing here touches the engine or its .env: switching
# the engine to v6 is a separate step (engine wiring: batch planner + standing shots, 30.10).
#
#   cd liquidation_engine_base/contracts && bash scripts/v6/deploy_v6.sh                    # dry
#   cd liquidation_engine_base/contracts && bash scripts/v6/deploy_v6.sh --go               # deploy + configure
#   cd liquidation_engine_base/contracts && bash scripts/v6/deploy_v6.sh --configure 0x…    # dry: what is missing
#   cd liquidation_engine_base/contracts && bash scripts/v6/deploy_v6.sh --configure 0x… --go  # send only what is missing
#
# Owner = PRIVATE_KEY (0x567E0065…, same as v4: admin + profit sink). Operators = the four
# MORPHO_OPERATOR_KEY_1..4 wallets (config.PROTOCOL_OPERATOR_KEYS["morpho"]). Loan tokens get a
# standing Morpho allowance (approveMorpho) so no shot pays a zero→nonzero allowance write.
# Gas: deploy ≈ 2.0M + 4 × setOperator ≈ 46k + 4 × approveMorpho ≈ 59k → ~2.4M ≈ $0.03 at 0.005 gwei.
#
# 🔴 Nonces are explicit (28.09 incident, review §10 B5). mainnet.base.org is a load balancer over
# nodes with different views of the account nonce: letting cast pick the nonce per tx gave
# `nonce too low` / `replacement transaction underpriced` on 3 of 8 setup txs. Now: start nonce =
# max over several nodes (latest and pending), then a local counter, `--nonce` on every tx, one tx
# at a time, receipt status checked. Any failure stops the script — rerun with `--configure <addr>`,
# which re-reads chain state and sends only what is still missing (idempotent).
#
# V7 (10.11, CAP7): same flow for MorphoBatchLiquidatorV7 — `V6_CONTRACT_NAME=MorphoBatchLiquidatorV7 bash scripts/v6/deploy_v6.sh`
# (owner, 4 operators, 4 allowances — as V6); engine: MORPHO_V6_CONTRACT_ADDRESS=<V7> + MORPHO_V6_CONTRACT_CAPPED=1.
set -euo pipefail
cd "$(dirname "$0")/../.."
CN=${V6_CONTRACT_NAME:-MorphoBatchLiquidatorV6}
GO=0; V6=""
while [ $# -gt 0 ]; do
  case "$1" in
    --go) GO=1 ;;
    --configure) V6=${2:?--configure needs the v6 address}; shift ;;
    *) echo "unknown arg: $1"; exit 1 ;;
  esac
  shift
done

envv() { { grep -E "^$1=" ../.env || true; } | head -1 | cut -d= -f2- | sed 's/[[:space:]]#.*$//; s/[[:space:]]*$//'; }
RPC=${DEPLOY_RPC:-https://mainnet.base.org}                           # send
READ_RPC=${DEPLOY_READ_RPC:-https://base-rpc.publicnode.com}          # state checks (not the balancer)
NONCE_RPCS=(${DEPLOY_NONCE_RPCS:-https://mainnet.base.org https://base-rpc.publicnode.com https://base-mainnet.public.blastapi.io https://mainnet-preconf.base.org})
MORPHO=0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb
MAXU=115792089237316195423570985008687907853269984665640564039457584007913129639935
LOAN_TOKENS=(
  0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913  # USDC
  0x4200000000000000000000000000000000000006  # WETH
  0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf  # cbBTC
  0x60a3E35Cc302bFA44Cb288Bc5a4F316Fdb1adb42  # EURC
)

PK=$(envv PRIVATE_KEY); [ -n "$PK" ] || { echo "PRIVATE_KEY missing in ../.env"; exit 1; }
OWNER=$(cast wallet address --private-key "$PK")
OPS=()
for i in 1 2 3 4; do k=$(envv MORPHO_OPERATOR_KEY_$i); [ -n "$k" ] && OPS+=("$(cast wallet address --private-key "$k")"); done

# Highest nonce any node reports for OWNER (latest and pending). A lagging node can only report
# LESS than the truth, so the max is the safe start; a node that fails is skipped, all failing = stop.
chain_nonce() {
  local best=-1 n u tag
  for u in "${NONCE_RPCS[@]}"; do
    for tag in latest pending; do
      n=$(cast nonce "$OWNER" --block $tag --rpc-url "$u" 2>/dev/null) || continue
      [ "$n" -gt "$best" ] && best=$n
    done
  done
  [ "$best" -ge 0 ] || { echo "no node answered eth_getTransactionCount" >&2; return 1; }
  echo "$best"
}

# One tx, explicit nonce, wait for the receipt, require status 1. On any failure: stop with the
# exact resume command (the tx may still land — --configure re-reads the chain before sending).
send_tx() {
  local desc=$1; shift
  local out st err
  err=$(mktemp)
  if ! out=$(cast send "$@" --nonce "$NONCE" --rpc-url "$RPC" --private-key "$PK" --json --timeout 180 </dev/null 2>"$err"); then
    echo "✗ $desc (nonce $NONCE): $(cat "$err") $out"; rm -f "$err"
    echo "stopped. resume: bash scripts/v6/deploy_v6.sh --configure $V6 --go"; exit 1
  fi
  st=$(echo "$out" | python3 -c 'import json,sys;print(json.load(sys.stdin).get("status"))' 2>/dev/null || echo "?")
  if [ "$st" != "0x1" ] && [ "$st" != "1" ]; then
    echo "✗ $desc (nonce $NONCE): status=$st"; echo "$out" | head -5
    echo "stopped. resume: bash scripts/v6/deploy_v6.sh --configure $V6 --go"; exit 1
  fi
  rm -f "$err"
  echo "✓ $desc  nonce $NONCE  tx $(echo "$out" | python3 -c 'import json,sys;print(json.load(sys.stdin)["transactionHash"])')"
  NONCE=$((NONCE + 1))
}

# What the contract still lacks: "setOperator <addr>" / "approveMorpho <token>" lines.
missing_setup() {
  local op t
  for op in "${OPS[@]}"; do
    [ "$(cast call "$V6" 'operators(address)(bool)' "$op" --rpc-url "$READ_RPC")" = "true" ] || echo "setOperator $op"
  done
  for t in "${LOAN_TOKENS[@]}"; do
    [ "$(cast call "$t" 'allowance(address,address)(uint256)' "$V6" "$MORPHO" --rpc-url "$READ_RPC" | awk '{print $1}')" = "$MAXU" ] \
      || echo "approveMorpho $t"
  done
}

echo "chain id      : $(cast chain-id --rpc-url "$RPC")   (expect 8453)"
echo "owner         : $OWNER   balance $(cast balance "$OWNER" --ether --rpc-url "$READ_RPC") ETH   nonce(max over ${#NONCE_RPCS[@]} nodes) $(chain_nonce)"
echo "Morpho core   : $MORPHO   code $(cast code $MORPHO --rpc-url "$READ_RPC" | wc -c | tr -d ' ') chars"
echo "operators     : ${OPS[*]:-none}"
echo "approveMorpho : ${LOAN_TOKENS[*]}"
[ ${#OPS[@]} -eq 4 ] || { echo "expected 4 MORPHO_OPERATOR_KEY_*"; exit 1; }

if [ -z "$V6" ]; then
  forge build --silent
  echo "runtime size  : $(python3 -c "import json;print(len(json.load(open('out_forge/$CN.sol/$CN.json'))['deployedBytecode']['object'])//2-1)") bytes"
  [ $GO -eq 1 ] || { echo "DRY: nothing sent. Re-run with --go."; exit 0; }
  NONCE=$(chain_nonce)
  OUT=$(forge create src/$CN.sol:$CN --rpc-url "$RPC" --private-key "$PK" \
        --broadcast --nonce "$NONCE" --json --constructor-args $MORPHO)
  echo "$OUT"
  V6=$(echo "$OUT" | python3 -c 'import json,sys;print(json.load(sys.stdin)["deployedTo"])')
  [ -n "$V6" ] || { echo "no address in forge output"; exit 1; }
  echo "✓ deploy  nonce $NONCE  → $V6"
  NONCE=$((NONCE + 1))
  # The read node may lag the one that took the tx: wait for the code before reading setup state.
  for _ in $(seq 1 30); do [ "$(cast code "$V6" --rpc-url "$READ_RPC")" != "0x" ] && break; sleep 2; done
else
  [ "$(cast code "$V6" --rpc-url "$READ_RPC")" != "0x" ] || { echo "no code at $V6"; exit 1; }
  [ "$(cast call "$V6" 'owner()(address)' --rpc-url "$READ_RPC")" = "$OWNER" ] || { echo "owner() of $V6 is not $OWNER"; exit 1; }
  NONCE=$(chain_nonce)
fi

TODO=$(missing_setup)
if [ -z "$TODO" ]; then
  echo "setup         : complete (4 operators, 4 allowances)"
elif [ $GO -eq 0 ]; then
  echo "missing       :"; echo "$TODO" | sed 's/^/  /'
  echo "DRY: nothing sent. Re-run with --go (start nonce $NONCE)."; exit 0
else
  while read -r what arg; do
    case "$what" in
      setOperator)   send_tx "setOperator $arg"   "$V6" "setOperator(address,bool)"   "$arg" true ;;
      approveMorpho) send_tx "approveMorpho $arg" "$V6" "approveMorpho(address,bool)" "$arg" true ;;
    esac
  done <<< "$TODO"
  TODO=$(missing_setup)
  [ -z "$TODO" ] || { echo "still missing after send (read node lag?):"; echo "$TODO"; echo "rerun --configure $V6"; exit 1; }
  echo "setup         : complete (4 operators, 4 allowances)"
fi
echo "owner() = $(cast call "$V6" 'owner()(address)' --rpc-url "$READ_RPC")"

KEY=$(envv ETHERSCAN_API_KEY); [ -n "$KEY" ] || KEY=$(envv ARBISCAN_API_KEY)
if [ -n "$KEY" ] && [ $GO -eq 1 ]; then
  forge verify-contract "$V6" src/$CN.sol:$CN --chain base \
    --etherscan-api-key "$KEY" --constructor-args "$(cast abi-encode 'constructor(address)' $MORPHO)" --watch
fi
echo "$CN = $V6  → MORPHO_V6_CONTRACT_ADDRESS in .env" ; [ "$CN" = MorphoBatchLiquidatorV7 ] && echo "  + MORPHO_V6_CONTRACT_CAPPED=1"; true
