---
name: project-arbitrum-recheck-2026-10-22
description: Arbitrum повторная проверка 22.10 ЗАКРЫТА — монитор полон (grep врал по регистру), дыра ноги-триггера мультизалога → TRIGGER_LEG LIVE 19:25; все лендинги 30 дн открытый $1.4k/мес → НЕ ИДЁМ, Compound v3/Morpho не включать
metadata:
  type: project
---

22.10.2026 разбор Arbitrum (документ `liquidator_market_analysis/arbitrum/aave_recheck_2026-10-22/README.md` §6).
- v3 боевой: 13 успешных из 384; 22.10 16:47 взял WETH/DAI $0.25. Не писать «Ohio ≈0».
- H1 ❌: `missed_liquidations` содержит 243/245 чужих событий 30 дн. Grep по логам врёт без `-i` (адреса checksummed). Метка `not_discovered` ненадёжна (BURN_SCAN снимает с вотчлиста до аналитики).
- Дыра: best-залог по USD = стейбл → ценовой триггер мёртв (0x5723 ARB/USD₮0 $465 16.10). Фикс `ARB_TRIGGER_LEG_VOLATILE=true` (5ccae5c1) + порог `ARB_TRIGGER_LEG_MAX_DROP=0.30` (f1e198fa, тег prod-2026-10-22-TRIGGER-LEG2), LIVE 19:25; метка `[TRIGGER_LEG]`. Откат — флаг false в /opt/radar/.env (бэкап backups/2026-10-22_trigger_leg/env.pre).
- LUSD-долг: маршрут только Solidly sAMM-LUSD/USDC.e ≈$740 — не делать.
- H6 все лендинги 30 дн: открытый $1 405/мес (Aave $707, Compound-v2-форки $451, Fluid $131, Morpho $59, comet $0) → НЕ ИДЁМ.

**Why:** владелец спросил, осталось ли что-то на Arbitrum; ответ — по Aave только этот фикс (шанс в краш, не поток), остальные лендинги денег не дают.
**How to apply:** не возвращаться к Arbitrum-латентности/Compound/Morpho без нового события рынка; приёмка TRIGGER_LEG — по событию (выстрел по переключённой ноге), не по таймеру. Связано: [[project-v3-aave-arb-market-closed-2026-10-07]].
