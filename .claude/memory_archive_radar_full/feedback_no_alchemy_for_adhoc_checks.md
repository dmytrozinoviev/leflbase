---
name: feedback-no-alchemy-for-adhoc-checks
description: "Never use the paid Alchemy RPC key for ad-hoc/investigative on-chain checks (binary search, one-off eth_getCode, etc.) — use the free RPC pool instead"
metadata: 
  node_type: memory
  type: feedback
  originSessionId: 0fd8ead1-13da-4a51-8b0f-5525b6d308a8
  modified: 2026-08-14T21:03:45.937Z
---

Для любых разовых/исследовательских ончейн-проверок (binary search на deploy-блок, разовый `eth_getCode`/`eth_call`, любой скрипт не из продового движка) — **никогда не использовать платный Alchemy-ключ** из `.env` (Ohio или le-base). У обоих проектов есть широкий пул бесплатных RPC-провайдеров (publicnode, base.org, Tenderly, dRPC, blastapi и т.д. — см. `RPC_MAP_BASE.md`/`docs/RPC_MAP.md`) — использовать его.

**Why:** пользователь явно попросил остановиться, когда увидел использование Alchemy для разовой проверки (2026-08-14/15, поиск deploy-блока Morpho Blue на Base) — это платный сервис, трогать его ради диагностики/любопытства не нужно, даже если сумма тривиальна.

**How to apply:**
- Для binary-search/разовых ончейн-запросов — брать публичный бесплатный RPC (`https://mainnet.base.org`, `https://base-rpc.publicnode.com`, `https://arb1.arbitrum.io/rpc` и т.п.), не ключи из `.env` с пометкой "paid"/Alchemy.
- Если бесплатный RPC отдаёт 403/429 на исторический `eth_getCode` (архивные данные могут быть недоступны на free-tier) — пробовать другого бесплатного провайдера из пула, а не переключаться на Alchemy.
- Если нужен готовый ответ без RPC вообще (даты деплоя, verified-код и т.п.) — сначала проверить, есть ли он на публичном эксплорере (Basescan/Arbiscan) через обычный WebFetch — это не расходует ничей RPC-бюджет вообще.
- Публичные API протокола (blue-api.morpho.org, subgraph'ы) — это НЕ RPC и не Alchemy, их использовать можно свободно, ограничение касается именно платного RPC-ключа.
