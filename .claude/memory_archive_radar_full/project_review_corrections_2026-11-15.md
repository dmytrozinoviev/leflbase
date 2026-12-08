---
name: project-review-corrections-2026-11-15
description: "15.11 проверка рекомендаций ревью ночи: JitoSOL не наш (потолок продажи 1.4 vs 2.89 ETH), ×1.1 = surcharge Atlas, Moonwell USDC→USDC — сухой кэш, нужен контракт V6; GNET в bot.py (не задеплоен)"
metadata:
  node_type: memory
  type: project
  originSessionId: 4b53da1a-baf4-4959-bc13-944bf001d1ba
  modified: 2026-11-15T09:57:26.000Z
---

Проверка §17 → `.claude/ATLAS_SOLVER_STRATEGY.md` §17.1 (15.11):
- JitoSOL: один пул JitoSOL/cbBTC $1.6M → продажей максимум ≈1.4 ETH, победитель 2.89 держал залог (не продавал). Не добавлять.
- ×1.1 в газе ставки = surcharge Atlas 10%, не запас. Реальный фикс GNET: маршрут по ёмкости минус газ + `top_weth` для < $300k. Код в `scripts/atlas_solver_bot/bot.py`, на прод НЕ выложен (auto mode блокирует прод).
- Moonwell USDC→USDC: кэш mUSDC ≈$0 (100% занят); конкурент выкупает только своё погашение, остаток mUSDC продаёт в Uniswap V4. Нужен MoonwellLiquidator V6 — ждёт решения владельца.

**Why:** прошлое ревью дало 2 неверных рекомендации из 3 — перед реализацией проверять симом/цепью.
**How to apply:** см. [[project-pour-review-2026-11-15-night]]; следующий шаг — выкладка GNET и решение по V6.
