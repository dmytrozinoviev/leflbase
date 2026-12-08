---
name: project-atlas-hold-mode-2026-11-15
description: HOLD (держать залог) для солвера Atlas — контракт V2 + форк-тесты: выигрывает раунды (газ 1.2–2.4M), но маржа = 0.19% стоимости залога медианно; прибыль ≈$4.7k/10 дн на $100k, $44k на $500k; не задеплоен — решение по капиталу/хеджу
metadata:
  type: project
---

15.11.2026, детали — `.claude/ATLAS_SOLVER_STRATEGY.md` §14.
- `contracts/src/AtlasSolverV2.sol` (mode 1: supplyCollateral → borrow first до ltvBps → свой USDC на остаток → ставка свопом USDC→WETH; `unwind` через флеш), `AtlasSolverSimV2.sol`; тест `foundry/AtlasSolverV2Hold.fork.t.sol` (forge БЕЗ `--isolate`).
- Форк: 3 из 3 раундов 14.11 выигрываем при победитель+1%; разгрузка в том же блоке — минус (худший случай).
- Ошибка прошлой оценки: издержка разгрузки — % стоимости залога, не премии. Реально ≈$1.5k/$4.7k/$18k/$44k за 10 дн при своих $50k/$100k/$250k/$500k (разгрузка 0.1%).

**Why:** владелец выбрал HOLD («надо брать в плюс»); форк показал тонкую маржу.
**How to apply:** дальше только по решению владельца о капитале и хедже; бот/разгрузчик/деплой ещё не сделаны (план `~/.claude/plans/zany-nibbling-hamming.md`). Связано: [[project-atlas-solver-first-pour-2026-11-14]], [[feedback-no-1000-capital-new-directions]].
