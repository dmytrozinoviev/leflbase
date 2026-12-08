#!/usr/bin/env bash
# MW-LITE (20.11.2026): deploy MoonwellLiteLiquidator to Base mainnet. DRY by default — prints the plan, owner balance,
# nonce and the estimate; `--go` sends. Nothing here touches the engine .env: switching MVT/MCV to the lite contract is
# MOONWELL_LITE_ADDRESS=<addr> + MOONWELL_LITE_ENABLED=1 (+ restart) — liquidation_engine_core/docs/PLAN_2026-11-20_MOONWELL_LITE.md.
#
#   cd liquidation_engine_base/contracts && bash scripts/mw_lite/deploy_moonwell_lite.sh                       # dry
#   cd liquidation_engine_base/contracts && bash scripts/mw_lite/deploy_moonwell_lite.sh --go                  # deploy + operators
#   cd liquidation_engine_base/contracts && bash scripts/mw_lite/deploy_moonwell_lite.sh --configure 0x… --go  # only what is missing
#
# Owner = PRIVATE_KEY (0x567E0065…: admin + profit sink, as V6). Operators = the lanes that sign MVT/MCV conditional txs
# (addresses — their keys live on the prod box): MVT KEY_2 cbXRP + KEY_1 others; MCV floating KEY_7 + pinned KEY_8 cbBTC +
# KEY_9 USDC. Override with LITE_OPERATORS="0x… 0x…". Allowances are set lazily by the contract itself.
# Nonces explicit, one tx at a time, receipt checked (28.09 incident — deploy_v5.sh header).
set -euo pipefail
cd "$(dirname "$0")/../.."
GO=0; LITE=""
while [ $# -gt 0 ]; do
  case "$1" in
    --go) GO=1 ;;
    --configure) LITE=${2:?--configure needs the lite address}; shift ;;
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
OPS=(${LITE_OPERATORS:-0x3F41272bB1776dc9dCD10B097321eEea8366Cc0B 0x1C1370931B3e893e13e03f3A50907db7c5024a64 0xb0a907Ab3d98675a4A1eAdF72774EC58C7024745 0x5F127C0C73950Ead6FD915bF36186bF2E636FA83 0x87F90C68144f7cC3b106203DfA148D46cf57Ce9D})

PK=$(envv PRIVATE_KEY); [ -n "$PK" ] || { echo "PRIVATE_KEY missing in ../.env"; exit 1; }
OWNER=$(cast wallet address --private-key "$PK")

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

missing_ops() {
  local op
  for op in "${OPS[@]}"; do
    [ "$(cast call "$LITE" 'operators(address)(bool)' "$op" --rpc-url "$READ_RPC")" = "true" ] || echo "$op"
  done
}

GP=$(cast gas-price --rpc-url "$RPC")
echo "chain id      : $(cast chain-id --rpc-url "$RPC")   (expect 8453)"
echo "owner         : $OWNER   balance $(cast balance "$OWNER" --ether --rpc-url "$READ_RPC") ETH   nonce(max over ${#NONCE_RPCS[@]} nodes) $(chain_nonce)"
echo "gas price     : $(python3 -c "print(f'{$GP/1e9:.4f}')") gwei"
echo "operators     : ${OPS[*]}"

if [ -z "$LITE" ]; then
  forge build --silent
  SIZE=$(python3 -c 'import json;print(len(json.load(open("out_forge/MoonwellLiteLiquidator.sol/MoonwellLiteLiquidator.json"))["deployedBytecode"]["object"])//2-1)')
  echo "runtime size  : $SIZE bytes"
  python3 -c "g=1_300_000+26_000+22_000*${#OPS[@]}; print(f'estimate      : deploy ≈1.3M + setOperators ≈{g-1_300_000:,} gas ≈ {g*$GP/1e18:.7f} ETH L2 (+ L1 data fee for ≈{$SIZE} bytes of code, ≈\$0.01–0.1)')"
  [ $GO -eq 1 ] || { echo "DRY: nothing sent. Re-run with --go."; exit 0; }
  NONCE=$(chain_nonce)
  OUT=$(forge create src/MoonwellLiteLiquidator.sol:MoonwellLiteLiquidator --rpc-url "$RPC" --private-key "$PK" \
        --broadcast --nonce "$NONCE" --json --constructor-args $MORPHO $COMPTROLLER $WETH)
  echo "$OUT"
  LITE=$(echo "$OUT" | python3 -c 'import json,sys;print(json.load(sys.stdin)["deployedTo"])')
  [ -n "$LITE" ] || { echo "no address in forge output"; exit 1; }
  echo "✓ deploy  nonce $NONCE  → $LITE"
  NONCE=$((NONCE + 1))
  for _ in $(seq 1 30); do [ "$(cast code "$LITE" --rpc-url "$READ_RPC")" != "0x" ] && break; sleep 2; done
else
  [ "$(cast code "$LITE" --rpc-url "$READ_RPC")" != "0x" ] || { echo "no code at $LITE"; exit 1; }
  [ "$(cast call "$LITE" 'owner()(address)' --rpc-url "$READ_RPC")" = "$OWNER" ] || { echo "owner() of $LITE is not $OWNER"; exit 1; }
  NONCE=$(chain_nonce)
fi

TODO=$(missing_ops | tr '\n' ',' | sed 's/,$//')
if [ -z "$TODO" ]; then
  echo "operators     : complete (${#OPS[@]})"
elif [ $GO -eq 0 ]; then
  echo "missing ops   : $TODO"; echo "DRY: nothing sent. Re-run with --go (start nonce $NONCE)."; exit 0
else
  err=$(mktemp)
  if ! out=$(cast send "$LITE" "setOperators(address[],bool)" "[$TODO]" true --nonce "$NONCE" --rpc-url "$RPC" \
             --private-key "$PK" --json --timeout 180 </dev/null 2>"$err"); then
    echo "✗ setOperators (nonce $NONCE): $(cat "$err")"; echo "resume: --configure $LITE --go"; exit 1
  fi
  echo "✓ setOperators nonce $NONCE tx $(echo "$out" | python3 -c 'import json,sys;d=json.load(sys.stdin);print(d["transactionHash"], "status", d.get("status"))')"
  for _ in $(seq 1 15); do [ -z "$(missing_ops)" ] && break; sleep 2; done
  [ -z "$(missing_ops)" ] || { echo "still missing (read node lag?): $(missing_ops | tr '\n' ' ')"; exit 1; }
  echo "operators     : complete (${#OPS[@]})"
fi
echo "owner() = $(cast call "$LITE" 'owner()(address)' --rpc-url "$READ_RPC")"
echo "LITE = $LITE  → engine .env: MOONWELL_LITE_ADDRESS=$LITE + MOONWELL_LITE_ENABLED=1"
