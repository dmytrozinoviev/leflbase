#!/usr/bin/env bash
# F10b: настоящий байткод MorphoLiquidatorV5 на EVM Flare (eth_call + подмена кода), событие C на конце N−1.
cd /Users/tehnoezh/Documents/Radar/liquidation_engine_base/contracts
R=https://rpc.ankr.com/flare; B=66830465
OWN=0x000000000000000000000000000000000000F10A; X=0x00000000000000000000000000000000000F1005
MORPHO=0xF4346F5132e810f80a28487a79c7559d9797E8B0
INIT=$(python3 -c "import json;print(json.load(open('out_forge/MorphoLiquidatorV5.sol/MorphoLiquidatorV5.json'))['bytecode']['object'])")$(cast abi-encode 'c(address)' $MORPHO | cut -c3-)
RT=$(cast call --rpc-url $R --block $B --from $OWN --create $INIT)
echo "деплой на EVM Flare: runtime $(( (${#RT}-2)/2 )) B"
SLOT=$(cast index address $OWN 0)
OV=(--override-code "$X:$RT" --override-state-diff "$X:$SLOT:0x0000000000000000000000000000000000000000000000000000000000000001")
MP='(0xe7cd86e13AC4309349F30B3435a9d337750fC82D,0x4C18Ff3C89632c3Dd62E796c0aFA5c07c4c1B2b3,0x82f9CFe4F07F7668bf74a882D3920d8f3d5A82d9,0xE5B5627C5973AfAE1928a6b8e5c1D6AABFEC8a7a,625000000000000000)'
BOR=0x5fF244Ac70830273D14A2a665b798214376f044F
SIG='liquidate((address,address,address,address,uint256),address,uint256,uint256,uint256,uint256,(uint256,(uint8,address,address,bytes)[])[])'
for name in enosys algebra; do
  P2=0x686f53F0950Ef193C887527eC027E6A574A4DbE1; [ $name = algebra ] && P2=0x927485d88a66253c63Af9163dca5f21c25A57393
  LEGS="[(0,[(0,0xa4cE7dAfC6fB5acEEDd0070620b72aB8f09b0770,0xAd552A648C74D49E10027AB8a618A3ad4901c5bE,0x),(0,$P2,0xe7cd86e13AC4309349F30B3435a9d337750fC82D,0x)])]"
  echo "== stXRP→FXRP(Enosys)→USD₮0($name)"
  echo "  checkLiquidatable: $(cast call --rpc-url $R --block $B "${OV[@]}" $X 'checkLiquidatable((address,address,address,address,uint256),address,uint256,uint256)(uint8)' "$MP" $BOR 3488287618 0)"
  echo "  liquidate minProfit=1: $(cast call --rpc-url $R --block $B --from $OWN "${OV[@]}" $X "$SIG" "$MP" $BOR 3488287618 0 1 0 "$LEGS" 2>&1 | tail -1) (0x = успех)"
  E=$(cast call --rpc-url $R --block $B --from $OWN "${OV[@]}" $X "$SIG" "$MP" $BOR 3488287618 0 1000000000000 0 "$LEGS" 2>&1 | grep -oE '0x[0-9a-f]{136}' | head -1)
  echo "  minProfit=1e12 → ревёрт ProfitTooLow(got, need): $E"
  [ -n "$E" ] && echo "    got USD₮0 = $(cast to-dec 0x${E:10:64}), из них прибыль = $(( $(cast to-dec 0x${E:10:64}) - 3162014608 ))"
done
