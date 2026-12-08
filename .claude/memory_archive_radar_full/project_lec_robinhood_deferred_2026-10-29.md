---
name: project-lec-robinhood-deferred-2026-10-29
description: "Robinhood Chain (Morpho) в lec — отложено 29.10; не конфиг как Gnosis, а адаптер Morpho + триггер по фиду + контракт; первый шаг — замер задержки Hetzner vs Ohio"
metadata:
  node_type: memory
  type: project
  originSessionId: 40e4f2ac-def6-4b52-8111-04a4931de230
  modified: 2026-10-29T10:29:21.152Z
---

29.10.2026 владелец решил сохранить план подключения Robinhood Chain к `liquidation_engine_core/` и вернуться позже.
Документ: `liquidation_engine_core/docs/ROBINHOOD_2026-10-29.md`.

Суть: не новый движок и не конфиг — в lec переиспользуется `core/`, новые — `adapters/morpho_blue/` (из le-base),
`triggers/arb_feed/` (фид из v3), деплой `MorphoLiquidatorV5` (Uniswap V4 напрямую не умеет — только V3-пулы/агрегатор).
Деньги ≈ $1–3k/мес спокойно, каскад wsNET ≈ $10–15k/мес; Atlas нет, 105 ликвидаторов.

**Why:** блок 0.104 с, FIFO без Timeboost — задержка до секвенсора решает; с Hetzner не замерена.
**How to apply:** при возврате начинать с П1 (замер задержки Hetzner/Ohio раннером, Ohio — с подтверждением), затем
оракулы wsNET/акций (П2), только потом код R1–R6. Связано: [[project-w2-g3a-robinhood-morpho-2026-10-29]], [[project-lec-core-gnosis-2026-10-15]].
