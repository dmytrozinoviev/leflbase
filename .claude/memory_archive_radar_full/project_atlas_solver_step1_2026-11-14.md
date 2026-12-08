---
name: project-atlas-solver-step1-2026-11-14
description: Шаг 1 солвера Atlas — форки 16195 (выигрыш $15k) и 57196211 (проигрыш инвентарному); потолок пересчитан $58k/10 дн; бот-наблюдатель через eth_call за 0.4 с
metadata:
  type: project
---

14.11.2026 (итоги — `.claude/ATLAS_SOLVER_STRATEGY.md` §7–§8). Деньги не переводились, контракт НЕ задеплоен.

- `contracts/src/AtlasSolverV1.sol` (+ `AtlasSolverSim.sol`, `AggregatorStub.sol` для eth_call); форки `foundry/AtlasSolverV1Round16195|57196211.fork.t.sol` (база `AtlasSolverRoundForkBase`), запуск БЕЗ `--isolate`.
- 16195: выигрываем у продающего 0xD12810B1, $15.1k. 57196211: инвентарный 0x91D68269 сильнее (28.52 vs 28.70 ETH).
- `scripts/atlas_solver_step0/cf2.py` (откуп USDC, предельная оценка) совпал с форками до 0.01% → потолок **$58.2k/10 дн**, 34 раунда, медиана $49, $45k — 2 раунда cbBTC.
- `scripts/atlas_solver_bot/` — наблюдатель (WS → eth_call sim с подменой агрегатора → подпись одноразовым ключом, НИЧЕГО не шлёт), `report.py` сверяет с цепью.

**Why:** владелец 14.11: «входим в игру с любыми профитами, потом увеличиваем»; деньги — только после проверок.
**How to apply:** следующее — лог наблюдателя на пролив → report.py; оптимизатор сплита; пулы cbETH/wstETH; деплой/бонд — только по решению владельца. Связано: [[project-atlas-solver-step0-2026-11-14]], [[project-atlas-solver-strategy]].
