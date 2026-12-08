---
name: project-w2-growth-propamm-robinhood-2026-10-29
description: R2 W2 29.10 — план G0–G7 и G2 (L0 DefiLlama): prop AMM на EVM ≈$135M/сут, Robinhood Chain ≈$950M/сут DEX; G3a ✅ закрыт ❌, следующая — G3b
metadata:
  type: project
---

W2 «новые и растущие» (`new_directions/r2_windows/w2_growth/PLAN.md`) вынесен в паузы W1 29.10. Переформулирован: шире
атомарного арба (С2 показал, что арб Base зрелый, $2.3k/сут), молодость определяется по оператору (пополнитель ключей/байткод), а не по адресу контракта;
воронка L0 сверху → L1 газ → L2 PnL → L3 квитанции.

G2 (`reports/g02_2026-10-29_l0_top_down.md`, предварительный): сильнейший сигнал дают новые ПЛОЩАДКИ, а не новые адреса —
- prop AMM (Metric V1, Tessera, ElfomoFi, BaiBai, Rialto, ThogAMM): Base ≈$77M/сут, Robinhood ≈$48M, Arbitrum ≈$9M, рост;
  гипотезы E1 (атомарный арб «пул ↔ prop AMM» = CEX-DEX без инвентаря), E2 (снятие устаревшей котировки); Denim 05.11 меняет
  игру котировок (0x: спуфинг на флешблоках) → связь с [[project-base-denim-2026-11-05]]. BaiBai — только API-ордера.
- Robinhood Chain (Orbit, mainnet 01.07.2026) ≈$950M/сут DEX, мемкоины; Timeboost/время блока не подтверждены — наш стек Arbitrum.
- HL Outcomes ≈$2–3M/сут → W4 С9.

**Why:** меняет порядок W2: якорные G3a (S8 на Robinhood Chain) и G3b (тейкеры prop AMM на Base) идут раньше широкого газ-сканера.
**How to apply:** G3a ✅ закрыт 29.10 (Robinhood: Morpho ❌, арб ≈$2.1k/сут ❌ → [[project-w2-g3a-robinhood-morpho-2026-10-29]]); следующая сессия W2 — G3b; в `SWAPS` S8 нет событий prop AMM (сканер их не видит). G3b ❌ и H1 ❌ (29.10) → [[project-w2-h1-lp-managers-2026-10-29]]; W2 не закрыт — ранний выход снят владельцем. См. [[project-r2-windows-2026-10-28]].
