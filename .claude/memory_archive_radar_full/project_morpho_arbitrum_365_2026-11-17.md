---
name: project-morpho-arbitrum-365-2026-11-17
description: "MORPHO365 17.11 — Morpho Arbitrum за год $88.8k (99% в 7 крахах), ликвидный $53k, но рынок сжался: 07–11.2026 ≈$3.9k; M1 ≈$150–800/мес даже с Ohio"
metadata:
  node_type: memory
  type: project
  originSessionId: 0ab5971b-20d3-48c0-a9c0-b741a7e9cdc7
  modified: 2026-11-17T10:21:34.748Z
---

Проба MORPHO365 (17.11.2026, `liquidation_engine_core/docs/ARBITRUM_LIGHT_2026-11-16.md` §7.1, данные `liquidator_market_analysis/arbitrum/2026-11-16_OPEN_WEEK/data/morpho365_2026-11-17/`):
- 365 дн: 2 528 Liquidate, $88.8k; 7 кризисных недель = $88.2k, остальные ≈$13/нед.
- Ликвидный залог (WBTC/wstETH/weETH/WETH) $53.2k — в том же блоке, что апдейт ETH/USD или BTC/USD, или ≤2 с; 50 победителей, топ-1 20%, медиана idx 30.
- Экзотика (GLV, thBILL, sUSDai, RLP) $35.6k — атомарно не продать, нужен капитал → не наше ([[user-no-large-capital-no-cex-hedge]]).
- Рынок сжался: 07–11.2026 всего ≈$3.9k; волатильная книга сейчас ≈$4.2M, стресс −10% → ≈$1.3k.
- Оценка M1 при хосте Ohio ([[project-arbitrum-light-host-ohio-2026-11-17]]): ≈$150–800/мес, только в крахи — один не окупает, лишь довесок к открытому Aave.

**Why:** закрывает вопрос «есть ли деньги в Morpho Arbitrum».
**How to apply:** не предлагать M1 отдельным проектом; решение по лёгкому Arbitrum — по сумме путей (открытый Aave + M1 + P6).
