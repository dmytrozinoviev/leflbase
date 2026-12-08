---
name: project-arbitrum-night-proliv-2026-10-30
description: "R1 LIVE 30.10 06:56; Arbitrum пролив 29→30.10: Atlas $4.88k / открыто $268, из них $261 — первая боевая попытка TS с tx (00:31:12), проиграли в блоке ts=T idx 6 против 0x5ac9bc14 idx 1"
metadata:
  node_type: memory
  type: project
  originSessionId: d908e264-348d-47ac-913f-f4b7d0d5ee06
  modified: 2026-10-30T05:45:28.365Z
---

Разбор: `liquidator_market_analysis/arbitrum/2026-10-30_NIGHT_PROLIV/README.md` (+ ARBITRUM_PATHS.md §«Первая попытка TS с tx»).
- Цепь (Aave, 29.10 12:00–30.10 05:45): 61 ликв., Atlas 25/$4,882, открыто 36/$268; $260.66 — одна позиция 0x12BB24D5 WETH/USD₮0.
- Мы: TIMED_SHOT plan за 0.64 с, FIRE T+20 мс, enter→send 4.3 мс, 1.0 gwei → блок 519517764 (первый ts=T) idx 6, реверт, газ $0.76.
  Победитель 0xd9fffdf0→0x5ac9bc14 idx 1 (0.62 gwei) + запасная tx idx 7 после нас.
- Ответ arb1-секвенсера 162 мс ≈ ожидание нарезки блока; ts блока = момент нарезки → tx чуть до T может получить ts=T.
- Timeboost: событий аукциона 0x5fcb496a… нет ~6 сут (Tenderly и arb1) — EL не объясняет idx 1 (не доказано).

**Why:** это попытка, ради которой держим Ohio до 30.11 ([[project-arbitrum-probation-until-2026-11-30]]).
**How to apply:** ✅ Р1 LIVE 30.10 06:56 (a1e41be3, prod-2026-10-30-R1, .env ARB_SVR_TIMED_SHOT_EARLY_MS=60 + GAS_FLOOR=true; откат 0/false + restart). Приёмка — по следующей цели TS: `FIRE early`/`FIRE backup` и idx нашей tx в блоке ts=T. Списывается ПОДПИСАННЫЙ gasPrice (343k×1.0 gwei подтверждено балансом).
