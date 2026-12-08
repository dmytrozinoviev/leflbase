---
name: project-agg-leg-v3-live-2026-11-16
description: "16.11 08:25 AGG-LEG LIVE (+08:57 AGG-SAFE: ставка не выше пулов, без риска отката): солвер на AtlasSolverV3 0x4B90E129 + нога Kyber gasInclude (pmm-19, ≈0.3M газа, +0.09…0.16% к пулам) на cbBTC, откат ноги на свои пулы; выкл ATLAS_AGG_ENABLED=0; проба 2 agg_watch2_kyg до 18.11 15:41"
metadata:
  node_type: memory
  type: project
  originSessionId: 483f48da-9c56-4e55-99bd-5a9d7bfe3350
  modified: 2026-11-16T08:34:58.641Z
---

- Контракт `AtlasSolverV3` `0x4B90E129F2Aaa7138abA68840f93Acb4f5805d37` (owner 0x567E nonce 276–279, всё 0.000019 ETH); V1 `0xE4b63443` в `.env` `ATLAS_SOLVER_V1_ADDR` для отката (`deploy_live.py v3 off`).
- Код `fc3983bc` + `94ca7a2b`: `agg.py` (фон сборки calldata Kyber gasInclude, $150k/$400k/$900k, раз в 6 с, ≤9 с), варианты `+kyb…k` на каждом opt-маршруте волны; страж: откат заявки с ногой → нога ВЫКЛ до рестарта.
- Прод DRY −6% BTC: ёмкость +2.4% на $1–2M, +1.3% на $500k.
- 🔴 AGG-SAFE 08:57 (`c90e68b4`, владелец «минусить нельзя никак»): ставка ≤ ставки своих пулов (+газ неудачной ноги 450k), нога только если худший исход (min-return, слиппедж 0.1%) не хуже пулов → отката по вине ноги нет; нога = прибыль сверху в выигранных раундах, НЕ новые победы. `ATLAS_AGG_BID_MODE=full` (риск R1 ≈0.06 ETH) — не включать без явного согласия.
- Нога хуже пулов на малых планах (излишек USDC не платит ставку в ETH) → след. шаг: Kyber в WETH.
- ⚠️ `pmm-19` у Kyber приходит не всегда (иногда 12 путей/7M газа — отсекает `ATLAS_AGG_MAX_GAS`). Velora-MM не годится по газу.
- Проба 2 Hetzner `~/research/runs/agg_watch2_kyg_20261116_0818/` (код `~/research/agg_rfq2/`, узлы mainnet.base.org+publicnode, 5 RPS) до 18.11 15:41.
- forge fork-тесты Atlas — БЕЗ `--isolate` (forge 1.5.1: деление на 0 в getCalldataGas).

**Why:** владелец 16.11: «сейчас ноль как солвер, а так шанс на 1–2 тыс» — делать, но с выключателем в env (не уверен в пути).
⏳ **РЕШЕНИЕ НЕ ПРИНЯТО до пробы 18.11 15:41 UTC** (договорились 16.11): в safe нога новых побед не даёт (побед 0/153) — почти бесполезна; Kyber в WETH отложен (имеет смысл только с full). Развилка 18.11: проба в pour хорошая (+8 с ≈100%, one-path часто) И владелец согласен на один возможный минус ≈$110 → full + вечный стоп после 1-го провала + Kyber в WETH; иначе ATLAS_AGG_ENABLED=0. Пока — safe, full не включать.
**How to apply:** 18.11 — сводка обеих проб (режим pour, one-path частота) → развилка выше, решает владелец (стратегия §21.2); приёмка по событию: первая ставка `+kyb`, победа с `AggLegResult(ok)`. Детали — ATLAS_SOLVER_STRATEGY §21. См. [[project-mwv6-agg-watch-2026-11-15]], [[project-pending-returns-2026-11-15]].
