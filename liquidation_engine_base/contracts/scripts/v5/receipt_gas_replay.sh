#!/usr/bin/env bash
# B5: gasUsed from REAL receipts (refunds included) for MorphoLiquidatorV5 on an anvil fork of
# the 15.09 cbXRP cascade. Forge's frame gas misses the end-of-tx refund; this does not.
#   FORK_URL=<archive Base RPC> bash scripts/v5/receipt_gas_replay.sh
set -euo pipefail
[ -n "${TRACE:-}" ] && set -x
cd "$(dirname "$0")/../.."
: "${FORK_URL:?archive Base RPC}"
export ETH_RPC_TIMEOUT=${ETH_RPC_TIMEOUT:-600}
PORT=${PORT:-8547}; RPC=http://127.0.0.1:$PORT
PK=0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80   # anvil #0 (owner+operator)
MORPHO=0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb
USDC=0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913; CBXRP=0xcb585250f852C6c6bf90434AB21A00f02833a4af
WETH=0x4200000000000000000000000000000000000006; CBBTC=0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf
MP="($USDC,$CBXRP,0x031b2EFC8d70042Ac8d9f5c793c4149eC4b60fdE,0x46415998764C29aB2a25CbeA6254146D50D22687,625000000000000000)"
BORROWER=0x549f831126e518fBda101db5f76BC22edf204463
SS3_XRP_WETH=0xB90fe999Be6869AF0aFC557DCCfBE169EA3403D6; SS3_XRP_CBBTC=0x62916B911F2B64d0e3A3b72472D6f8C08c75DcAA
SS3_WETH_USDC=0x3FE04A59Ebd38cF06080a6F60a98D124eb59392A; SS3_CBBTC_USDC=0x160D7E9d948B16c163332a277b393c288408eb12
UNI_WETH_USDC_30=0x6c561B446416E1A00E8E93E221854d6eA4171372; UNI_WETH_USDC_05=0xd0b53D9277642d899DF5C87A3966A349A798F224
SIG="liquidate((address,address,address,address,uint256),address,uint256,uint256,uint256,uint256,(uint256,(uint8,address,address,bytes)[])[])"
SPLIT="[(40658380584,[(0,$SS3_XRP_WETH,$WETH,0x),(0,$SS3_WETH_USDC,$USDC,0x)]),(13552793528,[(0,$SS3_XRP_CBBTC,$CBBTC,0x),(0,$SS3_CBBTC_USDC,$USDC,0x)]),(0,[(0,$SS3_XRP_WETH,$WETH,0x),(0,$UNI_WETH_USDC_30,$USDC,0x)])]"
SINGLE="[(0,[(0,$SS3_XRP_WETH,$WETH,0x),(0,$UNI_WETH_USDC_05,$USDC,0x)])]"

start() {  # $1 fork block
  anvil --fork-url "$FORK_URL" --fork-block-number "$1" --port $PORT --silent --no-mining & APID=$!
  for _ in $(seq 60); do cast chain-id --rpc-url $RPC >/dev/null 2>&1 && break; sleep 0.5; done
}
stop() { kill $APID 2>/dev/null; wait $APID 2>/dev/null || true; }
mine_at() { cast rpc evm_mine "$1" --rpc-url $RPC >/dev/null; }   # mine pending txs in a block with ts=$1
send() {  # $1 ts, rest = cast send args; prints gasUsed + status
  local h; h=$(cast send --async --private-key $PK --rpc-url $RPC --gas-limit 3000000 "${@:2}")
  mine_at "$1"
  cast receipt "$h" --rpc-url $RPC --json | python3 -c 'import json,sys; r=json.load(sys.stdin); print(int(r["gasUsed"],16), "status", int(r["status"],16), "logs", len(r["logs"]))'
}
setup() {  # $1 ts for the deploy block
  local code args h
  code=$(python3 -c 'import json;print(json.load(open("out_forge/MorphoLiquidatorV5.sol/MorphoLiquidatorV5.json"))["bytecode"]["object"])')
  args=$(cast abi-encode "constructor(address)" $MORPHO)
  h=$(cast send --async --private-key $PK --rpc-url $RPC --gas-limit 5000000 --create "${code}${args:2}")
  mine_at "$1"
  LIQ=$(cast receipt "$h" contractAddress --rpc-url $RPC)
  [ "$(cast code $LIQ --rpc-url $RPC | wc -c)" -gt 10 ] || { echo "deploy failed"; exit 1; }
}

echo "── A. early landing: fork 51354205, shot mined at ts(N*-1)=1789497761"
start 51354205; setup 1789497758
echo -n "approveMorpho gas: "; send 1789497759 $LIQ "approveMorpho(address,bool)" $USDC true
echo -n "early shot (split legs): "; send 1789497761 $LIQ "$SIG" "$MP" $BORROWER 67763967640 0 0 0 "$SPLIT"
stop

echo "── B. prize at N*: fork 51354207, shot mined at ts(N*)=1789497763"
start 51354207; setup 1789497762
send 1789497762 $LIQ "approveMorpho(address,bool)" $USDC true >/dev/null
echo -n "winner split, 3 legs x 2 hops: "; send 1789497763 $LIQ "$SIG" "$MP" $BORROWER 67763967640 0 1000000000 0 "$SPLIT"
echo -n "same shot again (lost race): "; send 1789497765 $LIQ "$SIG" "$MP" $BORROWER 67763967640 0 0 0 "$SPLIT"
stop

echo "── C. single route 5 000 cbXRP at N*: SS3 cbXRP/WETH -> Uni 0.05% WETH/USDC"
start 51354207; setup 1789497762
send 1789497762 $LIQ "approveMorpho(address,bool)" $USDC true >/dev/null
echo -n "single route: "; send 1789497763 $LIQ "$SIG" "$MP" $BORROWER 5000000000 0 1 0 "$SINGLE"
stop
