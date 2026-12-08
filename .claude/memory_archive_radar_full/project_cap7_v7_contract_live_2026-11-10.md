---
name: project-cap7-v7-contract-live-2026-11-10
description: "🔴 10.11 05:46 LIVE: пачки V6 идут через контракт V7 0xB94a2a58 (maxSeized — потолок залога под ёмкость роутера, граничная цель частично) + газ ног ×1.3; V6 откатывался ProfitTooLow в каждом крупном раунде"
metadata:
  type: project
---

Форк cbXRP 2398 показал: контракт V6 ликвидировал цели целиком — 154k cbXRP при ёмкости роутера ≈11.5k → `ProfitTooLow`,
откат за наш газ, 0 ликвидаций в любом крупном раунде (провалы Atlas). GLS ×0.8 давал нехватку газа на крупном свапе.
LIVE 10.11 05:46:08 UTC, код `977ac1c9`:
- Контракт **V7 `0xB94a2a588F024eE28c4D49FA2aBc79f09C2b4E44`** (`MorphoBatchLiquidatorV7`, owner 0x567E, операторы KEY_1..4).
  `.env`: `MORPHO_V6_CONTRACT_ADDRESS`=V7 + `MORPHO_V6_CONTRACT_CAPPED=1` — **только вместе** (порознь — неверная сигнатура batch).
- `v6_batch.fit_route` (и vt2_transmit): maxSeized = ёмкость роутера; приз × cap_frac. Газ: 0.8×(база+цели) + 1.3×ноги.
- Откат: старый V6 `0x27c5fA31…` + CAPPED=0; бэкап `backups/pre_CAP7_20261110_054516/`.
- Отчёт: `liquidation_engine_base/docs/fixes/2026-11-10_CAP7_GLS2_FORK_2398.md`.

**Why:** без потолка крупный раунд = гарантированный откат за наш газ; именно крупные раунды — деньги.
**How to apply:** приёмка по событию — строка `[V6] plan … ёмкость роутера` + `BatchLiquidated`; новый деплой контракта пачки —
`V6_CONTRACT_NAME=… bash contracts/scripts/v6/deploy_v6.sh`. Путь v5 (одиночный) может иметь ту же недооценку газа ног — не проверено.
Связано: [[project-fork-2398-vts2-gas-unfinished]], [[project-review-chain-block-2026-11-09]].
