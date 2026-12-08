---
name: compound_v3_deployed
description: Compound v3 execution pipeline полностью реализован и задеплоен (session 57)
type: project
---

FlashLiquidator v6 задеплоен на Arbitrum One: `0x039FF00282e2eF71320A11D5C43eb8922a7ab7ff`

**Why:** Compound v3 (~$80M TVL) требовал нового контракта — механика absorb+buyCollateral несовместима с предыдущим FlashLiquidator.

**How to apply:** CONTRACT_ADDRESS в .env уже обновлён на v6. При следующих деплоях v7+ помнить порядок версий:
- V6 = 0x039FF00282e2eF71320A11D5C43eb8922a7ab7ff (Compound v3)
- V5 = 0x093B2bfD11b1cF47e83fb908A6071eF50Fb9e211 (Radiant/AaveV2-fork)
- V4 = 0x83e41eA7038C002c3bFD75556f67c6f7622a16FD (atomic backrun)
- V3 = 0xE1dE329e27baD280863184Be342297AE30f1081a (morpho)

compound_execution_worker стартовал успешно на сервере (12:42:41 UTC).
scan_historical.py (PID 171486) жив, не был повреждён рестартом radar.service.
