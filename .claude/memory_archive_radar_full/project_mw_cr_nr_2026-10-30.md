---
name: project-mw-cr-nr-2026-10-30
description: Moonwell пролив 30.10: 37 выстрелов/пыль, чужие ≈$815 (VIRTUAL $745 — ставка, не скорость); CR (повтор при появлении кэша USDC) + NR (пулы WELL/wrsETH) LIVE 30.10 08:51 `64c56bfe`
metadata:
  type: project
---

Разбор: `liquidation_engine_base/docs/2026-10_MOONWELL/2026-10-30_MW_PROLIV_CR_NR.md`.
- VIRTUAL $745: поймали, тот же блок, место #7 при tip 0.90 gwei; гонка требовала 54 gwei (≈0.13 ETH на tx) — вопрос капитала полос.
- CR: Moonwell USDC util ≈100%, кэш мигает 0↔$; конкуренты берут позиции с залогом USDC в блоке чужого Mint (+0/+1). Флаг `MOONWELL_CASH_REFILL`.
- NR: WELL ликвиден в основном на Aerodrome v2 (v5 не свопает) — добавлены тонкие CL-пулы; wrsETH/WETH видит и Morpho. Флаг `MOONWELL_V5_POOLS_THIN`.
- Следующий шаг, если CR даст взятия: бэкран Mint по потоку флешблоков (случай 20:47 — тот же блок).

**Why:** владелец попросил решить и выкатить два пропуска из разбора.
**How to apply:** приёмка по событию (`[MW] cash refill … standing≥1` → reactive → исход); 30.10 параллельная сессия LB2 рестартила le-base в 08:52 — перед деплоем проверять `git log` на чужие коммиты. Связано: [[project-le-base-night-proliv-2026-10-30]].
