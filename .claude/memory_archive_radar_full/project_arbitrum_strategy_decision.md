---
name: project-arbitrum-strategy-decision
description: "Решение по развитию движка на Arbitrum — пивот на DIRECT-рынки, Fluid = главная цель, архитектура адаптеров"
metadata: 
  node_type: memory
  type: project
  originSessionId: d1970070-4223-4b2e-a5c1-9287797cf6c2
---

**2026-06-17. Стратегическое решение по Arbitrum-расширению движка** (после анализа
5 рынков в `liquidator_market_analysis/arbitrum/`). Документ:
`liquidator_market_analysis/arbitrum/STRATEGY_DECISION.md`.

**Суть:** Aave (наш текущий рынок) — структурно худший: SVR ест 96%, латентность не
работает (бид-аукцион). Edge живёт на DIRECT-рынках (FIFO, латентность решает = наш моат).

**Рейтинг net/33д:** Fluid ≈$464k (0% SVR, но 73% берёт 1 оператор, нестандартная
архитектура) >> Compound $33k (52%=1 кит) > Morpho $16–17k > Aave нам $6.3k > Dolomite мёртв.

**Вывод:** на Arbitrum деньги двигает ТОЛЬКО Fluid. Compound/Morpho — единицы $k/мес
(сдача), но контракты готовы (OP=6/13, OP=8) → дешёвый полигон обкатать абстракцию + пилот Base.

**Архитектура:** один движок + слой `ProtocolAdapter` (discover/compute_hf/liq_trigger/
build_calldata), общий hot path (sniper/broadcast/wallet/Timeboost), НЕ отдельные процессы
(дрались бы за nonce). Изоляция — раздать 5 операторских ключей по протоколам.

**План:** A) рефактор Aave в адаптер → B) Compound-адаптер → C) Morpho-адаптер →
D) Fluid feasibility-спайк (go/no-go: выигрываем ли латентность у инкумбента) →
E) Fluid-адаптер (главное событие, если go).

**Развилка:** если Fluid no-go → честно вернуться к Base Morpho ($92.5M/90д), иначе
оптимизируем рынок десятков $k/мес. Связано с [[project-svr-expansion-research]],
[[project-atlas-net-economics]], [[project-v3-deploy-2026-06-03]].
