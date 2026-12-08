#!/usr/bin/env bash
# MWV6: deploy MoonwellLiquidatorV6 (MWV6 = V5 + same-market liquidation on a dry market, kept mTokens) to Base mainnet. DRY by default — prints the plan and the
# on-chain preconditions; `--go` sends. Nothing here touches the engine or its .env: switching the engine
# to V5 (MOONWELL_CONTRACT_ADDRESS=<V5> + MOONWELL_CONTRACT_V4=1 + MOONWELL_CONTRACT_V5=1, together) is a separate step
# (.claude/MOONWELL_PATHS.md § 14.11 MWV5).
#
#   cd liquidation_engine_base/contracts && bash scripts/mw_v6/deploy_moonwell_v6.sh                    # dry
#   cd liquidation_engine_base/contracts && bash scripts/mw_v6/deploy_moonwell_v6.sh --go               # deploy + operators
#   cd liquidation_engine_base/contracts && bash scripts/mw_v6/deploy_moonwell_v6.sh --configure 0x… --go  # only what is missing
#
# Owner = PRIVATE_KEY (0x567E0065…, as V1: admin + profit sink). Operators = MORPHO_OPERATOR_KEY_1..4
# (the Moonwell shot signs from the Morpho lanes). Allowances are set lazily by the contract itself.
# Gas: deploy ≈ 2.6M + 4 × setOperator ≈ 46k ≈ $0.04 at 0.005 gwei.
# Nonces explicit, one tx at a time, receipt checked (28.09 incident — deploy_v5.sh header).
set -euo pipefail
cd "$(dirname "$0")/../.."
GO=0; V3=""
while [ $# -gt 0 ]; do
  case "$1" in
    --go) GO=1 ;;
    --configure) V3=${2:?--configure needs the V3 address}; shift ;;
    *) echo "unknown arg: $1"; exit 1 ;;
  esac
  shift
done

envv() { { grep -E "^$1=" ../.env || true; } | head -1 | cut -d= -f2- | sed 's/[[:space:]]#.*$//; s/[[:space:]]*$//'; }
RPC=${DEPLOY_RPC:-https://mainnet.base.org}
READ_RPC=${DEPLOY_READ_RPC:-https://base-rpc.publicnode.com}
NONCE_RPCS=(${DEPLOY_NONCE_RPCS:-https://mainnet.base.org https://base-rpc.publicnode.com https://base-mainnet.public.blastapi.io https://mainnet-preconf.base.org})
MORPHO=0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb
COMPTROLLER=0xfBb21d0380beE3312B33c4353c8936a0F13EF26C
WETH=0x4200000000000000000000000000000000000006

PK=$(envv PRIVATE_KEY); [ -n "$PK" ] || { echo "PRIVATE_KEY missing in ../.env"; exit 1; }
OWNER=$(cast wallet address --private-key "$PK")
OPS=()
for i in 1 2 3 4; do k=$(envv MORPHO_OPERATOR_KEY_$i); [ -n "$k" ] && OPS+=("$(cast wallet address --private-key "$k")"); done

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

send_tx() {
  local desc=$1; shift
  local out st err
  err=$(mktemp)
  if ! out=$(cast send "$@" --nonce "$NONCE" --rpc-url "$RPC" --private-key "$PK" --json --timeout 180 </dev/null 2>"$err"); then
    echo "✗ $desc (nonce $NONCE): $(cat "$err") $out"; rm -f "$err"
    echo "stopped. resume: bash scripts/mw_v6/deploy_moonwell_v6.sh --configure $V3 --go"; exit 1
  fi
  st=$(echo "$out" | python3 -c 'import json,sys;print(json.load(sys.stdin).get("status"))' 2>/dev/null || echo "?")
  if [ "$st" != "0x1" ] && [ "$st" != "1" ]; then
    echo "✗ $desc (nonce $NONCE): status=$st"; echo "$out" | head -5
    echo "stopped. resume: bash scripts/mw_v6/deploy_moonwell_v6.sh --configure $V3 --go"; exit 1
  fi
  rm -f "$err"
  echo "✓ $desc  nonce $NONCE  tx $(echo "$out" | python3 -c 'import json,sys;print(json.load(sys.stdin)["transactionHash"])')"
  NONCE=$((NONCE + 1))
}

missing_setup() {
  local op
  for op in "${OPS[@]}"; do
    [ "$(cast call "$V3" 'operators(address)(bool)' "$op" --rpc-url "$READ_RPC")" = "true" ] || echo "setOperator $op"
  done
}

echo "chain id      : $(cast chain-id --rpc-url "$RPC")   (expect 8453)"
echo "owner         : $OWNER   balance $(cast balance "$OWNER" --ether --rpc-url "$READ_RPC") ETH   nonce(max over ${#NONCE_RPCS[@]} nodes) $(chain_nonce)"
echo "comptroller   : $COMPTROLLER   closeFactor $(cast call $COMPTROLLER 'closeFactorMantissa()(uint256)' --rpc-url "$READ_RPC")"
echo "operators     : ${OPS[*]:-none}"
[ ${#OPS[@]} -eq 4 ] || { echo "expected 4 MORPHO_OPERATOR_KEY_*"; exit 1; }

if [ -z "$V3" ]; then
  forge build --silent
  echo "runtime size  : $(python3 -c 'import json;print(len(json.load(open("out_forge/MoonwellLiquidatorV6.sol/MoonwellLiquidatorV6.json"))["deployedBytecode"]["object"])//2-1)') bytes"
  [ $GO -eq 1 ] || { echo "DRY: nothing sent. Re-run with --go."; exit 0; }
  NONCE=$(chain_nonce)
  OUT=$(forge create src/MoonwellLiquidatorV6.sol:MoonwellLiquidatorV6 --rpc-url "$RPC" --private-key "$PK" \
        --broadcast --nonce "$NONCE" --json --constructor-args $MORPHO $COMPTROLLER $WETH)
  echo "$OUT"
  V3=$(echo "$OUT" | python3 -c 'import json,sys;print(json.load(sys.stdin)["deployedTo"])')
  [ -n "$V3" ] || { echo "no address in forge output"; exit 1; }
  echo "✓ deploy  nonce $NONCE  → $V3"
  NONCE=$((NONCE + 1))
  for _ in $(seq 1 30); do [ "$(cast code "$V3" --rpc-url "$READ_RPC")" != "0x" ] && break; sleep 2; done
else
  [ "$(cast code "$V3" --rpc-url "$READ_RPC")" != "0x" ] || { echo "no code at $V3"; exit 1; }
  [ "$(cast call "$V3" 'owner()(address)' --rpc-url "$READ_RPC")" = "$OWNER" ] || { echo "owner() of $V3 is not $OWNER"; exit 1; }
  NONCE=$(chain_nonce)
fi

TODO=$(missing_setup)
if [ -z "$TODO" ]; then
  echo "setup         : complete (4 operators)"
elif [ $GO -eq 0 ]; then
  echo "missing       :"; echo "$TODO" | sed 's/^/  /'
  echo "DRY: nothing sent. Re-run with --go (start nonce $NONCE)."; exit 0
else
  while read -r what arg; do
    send_tx "setOperator $arg" "$V3" "setOperator(address,bool)" "$arg" true
  done <<< "$TODO"
  TODO=$(missing_setup)
  [ -z "$TODO" ] || { echo "still missing after send (read node lag?):"; echo "$TODO"; echo "rerun --configure $V3"; exit 1; }
  echo "setup         : complete (4 operators)"
fi
echo "owner() = $(cast call "$V3" 'owner()(address)' --rpc-url "$READ_RPC")"
echo "V6 = $V3  → MOONWELL_CONTRACT_ADDRESS=$V3 + MOONWELL_CONTRACT_V4=1 + MOONWELL_CONTRACT_V5=1 + MOONWELL_CONTRACT_V6=1 in the engine .env (together)"
