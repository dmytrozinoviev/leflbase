---
name: project-debt-side-price-up-2026-11-15
description: "15.11 проверка ликвидаций на росте цены (шорты) на Base — рынка нет, не кодим; Moonwell-скан не досчитан"
metadata:
  node_type: memory
  type: project
  originSessionId: 8876e171-72af-4a55-92ab-1bfa1e77530d
  modified: 2026-11-15T17:36:42.896Z
---

15.11.2026: ликвидации «на росте графика» (залог-стейбл, долг ETH/BTC; в v3 Arbitrum — debt-side) на Base.
Итог в `liquidator_market_analysis/base/debt_side_price_up_2026-11-15/README.md` (коммит 6b8dc812).
- Код le-base ловит: SVR Morpho (QUOTE_FEED ÷r), Morpho WARM по тику займа, Moonwell (HF по всем ценам). Пробел — только солвер Atlas (markets.py: долг USDC|WETH, залог волатильный).
- Книга: Morpho — кит 0x95D82191 (sUSDX/COPS → cbBTC/WETH, $2.7M, HF≈3), USDC/WETH $26k HF 1.035; Moonwell — 73 шорта, $148k.
- После Denim (05–15.11) Morpho 2328 ликвидаций, на росте — 1 на $3. Moonwell не досчитан (лимиты бесплатных RPC; проба остановлена владельцем).

**Why:** владелец решил сначала понять рынок, без кода; вывод — рынка нет.
**How to apply:** не предлагать debt-side как шаг; вернуться, если кит sUSDX подойдёт к HF<1.3 или после сильного роста ETH. Долгие сканы логов — на Hetzner, не локально (см. [[feedback-probes-run-on-prod-with-tg]]).
