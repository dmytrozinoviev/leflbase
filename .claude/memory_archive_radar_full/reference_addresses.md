---
name: reference-addresses
description: "Все адреса Arbitrum One — Aave/Multicall/Uniswap, полная история FlashLiquidator v1–v19, Timeboost, кошелёк Ohio"
metadata: 
  node_type: memory
  type: reference
  originSessionId: 5be361a9-f232-4a48-8ba5-4323b207f2f8
  modified: 2026-07-20T13:34:39.517Z
---

# Ключевые адреса (Arbitrum One)

## Протоколы
- Aave Pool: `0x794a61358D6845594F94dc1DB02A252b5b4814aD`
- Aave Data Provider: `0x69FA688f1Dc47d4B5d8029D5a35FB7a548310654`
- Multicall3: `0xcA11bde05977b3631167028862bE2a173976CA11`
- Uniswap SwapRouter02: `0x68b3465833fb72A70ecDF485E0e4C7bD8665Fc45`
- Timeboost Auction: `0x5fcb496a31b7ae91e7c9078ec662bd7a55cd3079`
- Wallet (Ohio): `0x5c5bED53d78b7Cb9206684a6d396938508a5ffc0`

## FlashLiquidator (история)
- **v20 (АКТИВНЫЙ)**: `0xfec4f310b1e25592d50e22037bb0f3ae2ac96cac` (2026-06-25; источник: dashboard/collector/config.py OUR_ADDRESSES)
- v19 (deprecated): `0x4bb56F8D05fF653c630838505BCB093f06be853d` (2026-05-23→06-25: +liquidateManyBalancer OP=15 Balancer 0% FL bundle, fix amountOutMinimum per-swap→1, +weETH/tBTC profitTokenList, -OP_CAMELOT_RESIDUAL_LIQ(14). 5 операторов: Ohio+KEY1..KEY4. owner=Ohio. GATTACA_MIN_PROFIT_USD=1.0)
- **FlashLiquidatorProtocol (АКТИВНЫЙ, единый не-Aave №2)**: `0x807e357fB00114E6506B456D5edE89a506124813` (2026-07-20, SR-C): Compound OP=6,13 + Euler OP=7 + Morpho OP=8. `MORPHO` теперь `public immutable` из конструктора == живой Arbitrum core `0x6c247b1F6182318877311737BaC0844bAa518F5e` (старые версии хардкодили мёртвый `0xBBBB…` code_len=0 → OP=8 ревертил). owner=Ohio; operators=4 Compound (0x02b1/0xf24a/0x16a8/0xa328)+4 Morpho (0x1C13/0x3F41/0xEdbd/0x1cD7)+Ohio. env COMPOUND_/MORPHO_CONTRACT_ADDRESS=этот. Compound LIVE на нём с 2026-07-20; Morpho off до SR-GO. 🔺 **26.09: оба протокола выключены** (Compound 24.09, Morpho 26.09); газ всех 8 операторов сведён на owner; ETH контракта (0.005704) выводится `scripts/withdraw_contract_eth.py` перед рестартом. Скан 26.09: v1–v19 и 0x605E… пусты, v20 держит 0.01 ETH. См. [[project-morpho-phase-c-plan]]
  - deprecated `0x605E42692Bf76DEDA59d02B3132cBef07dD6eb70` (2026-05→07-20): предыдущий FlashLiquidatorProtocol, мёртвый Morpho-core; Compound работал (OP=6/13 core не нужен), Morpho — нет. Выведен 2026-07-20 (ETH→Ohio). Ещё раньше упоминался `0xc0f5EB89DAd55c7560424bDEc1Ed335423F4FFaE` (в .env не использовался)
- CrossPoolArbExecutor v2: `0x533cBBFA4151D7dE5E511BD018F539CafBed6e59` (2026-06-01, Kairos=0.001ETH, GATTACA_ENABLED=true)

### Deprecated (owner=Ohio если не указано; исторические профиты — withdraw via owner когда удобно)
- v18: `0x19F38049A0C8eC5a80880D80b1A06256FFD3719D` (2026-05-20→23: I-1 checkDeadline + I-3 try/catch batch + receiveAToken; ETH мигрирован на v19)
- v17: `0xd2d92559398c5E823d1733d58fE1b9D160842219` (OP_CAMELOT_LIQ(3)+OP_SPLIT_LIQ(4)+OP_FLUID_LIQ(5))
- v16: `0x8233d6e2Ec2B69383CaEC6986bCa53fb3fe09D8A` (Kairos EL)
- v15: `0x718F6F584Bcdff4bBF2C7CC4D86A382c10EFB0A6` (Audit#80 FIX-80-5)
- v14: `0x86870a68b7848fB0b2BfA2277877b1Ba30b91A97` (Audit#77 BUG-77-E/H/J)
- v13: `0x5ecCA3FBDC78715D40ad5A132Ee7De4F1D71adC4` (+executeCrossDeXArbReverse OP=12)
- v12: `0xc9DBAA7ab73a7A5D8da3fcB0A7E8B2e2354AF0d2` (+liquidateBalancer 0%, BUG-69; owner=NYC — историческая прибыль там)
- v11: `0x80A67FD1383e0a5E577FbE3009822FE30A7696f4` (+executeArbitrageBalancerLST)
- v9: `0xF68918cd24Fcb05Bc3849226D6Ba53E337Ccd9bD` (+executeCrossDeXArb Camelot Algebra)
- v8: `0xf4A91ce55021de75335EdF04808fcFbA44f48380` (+addOperator, NYC+Ohio)
- v6: `0x039FF00282e2eF71320A11D5C43eb8922a7ab7ff` (+liquidateCompound)
- v5: `0x093B2bfD11b1cF47e83fb908A6071eF50Fb9e211` (+liquidateV2 Radiant/AaveV2-fork)
- v4: `0x83e41eA7038C002c3bFD75556f67c6f7622a16FD` (+liquidateWithBackrun atomic)
- v3: `0xE1dE329e27baD280863184Be342297AE30f1081a` (+morphoLiquidate)
- v2: `0x04ce9bDeE75Ec058aFc4Ee7CAd601d22f3017487` (+executeArbitrage +liquidateMany)
- v1: `0x6c338Ad0E0A51bE302bcC993859767a36b7B5Df5`

## 🔎 Скан остатков 28.09 (все контракты обоих owner'ов + NYC v1–v11)
Полный список деплоев взят из Blockscout (`txlist` owner'а, `to` пустой): Base `0x567E0065` — 3 контракта (v3 `0x36650e1e`, v4 `0x204Ff7DB`, v5 `0xABCDC1df` текущий); Arbitrum `0x5c5bED53` — 12 (v12–v20, FLP `0xc0f5`/`0x605E`/`0x807e`); v1–v11 — owner NYC `0x8cb24bab`; CrossPoolArb v2 — owner `0x02b10d9f`.
Итог: **все пусты** (ETH = 0; ERC-20 по Blockscout `token-balances` + прямой `balanceOf` 13 токенов вкл. aToken'ы Aave). Единственный остаток — **v20 (активный Aave) 0.01 ETH** — резерв Kairos; Kairos выключается (E9) → вывести `withdrawETH(0)` (селектор есть в байткоде v20, в локальном .sol НЕТ — исходник отстаёт) в окне деплоя 28.09 перед рестартом (nonce owner). FLP `0x807e` пуст (0.005704 ETH выведены 26.09). Скрипт скана — один `python3` (eth_getBalance + blockscout `/api/v2/addresses/<a>/token-balances`).
