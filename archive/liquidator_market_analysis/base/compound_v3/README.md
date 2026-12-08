# Base Compound v3 — SVR/OEV-трейс (Фаза 6)

Слой C: измерить долю OEV-рекаптура и реальный catchable take.

- **Вход (tx-лист + gross):** `../../../strategy_expansion/base/compound/compound_base_absorb.json`
- **Модель:** Comet `absorb` + `buyCollateral` (как Arb Compound, Фаза 3).
- **strategy_expansion gross:** $387k/90д ($9.3M/год, эпизодич.).
- **Метод:** порт скрипта Фазы 3 (Arb Compound), сменить chain/EntryPoint/RPC на Base.

> **Статус: 🟡 частично.** Census активных заёмщиков сделан (2026-08-03) —
> **1,572** (рынок WETH не досчитан, индексаторы community-субграфа не
> ответили; остальные 4 рынка — USDC/USDbC/USDS/AERO — полные). Layer C
> OEV/bid-scan (тема этого README) **ещё не делали** — Compound самый мелкий
> из трёх Base-протоколов и по gross, и по census, не решающий для go/no-go.
> Census-скрипт: `../../../le-base/research/census/compound_base_census.py`,
> сводка — `../../../le-base/docs/PRECHECK_BASE_2026-08-03.md`. План —
> `../../SVR_EXPANSION_PLAN.md`.
