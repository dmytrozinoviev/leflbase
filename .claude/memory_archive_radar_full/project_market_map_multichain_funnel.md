---
name: project-market-map-multichain-funnel
description: "market_map/ — новая папка в корне Radar, слой 0 многочейновой воронки поиска рынка (DefiLlama TVL по всем lending-протоколам/чейнам)"
metadata: 
  node_type: memory
  type: project
  originSessionId: 2b7a81f6-2c60-4154-adf0-8be21c4038e2
  modified: 2026-08-03T20:19:36.545Z
---

2026-08-03: по итогам [[project-base-precheck-2026-08-03]] решили не строить
движки под чейны/протоколы "вслепую" (как вышло с Arbitrum Aave — 96% бонуса
съедает SVR) и не разбираться с каждым чейном по отдельности вручную
(`strategy_expansion/`, `liquidator_market_analysis/` — так делали раньше,
по одному чейну за раз). Вместо этого — воронка:

- **Слой 0 (дёшево, сделано):** `market_map/` — TVL всех lending-протоколов
  на ВСЕХ чейнах разом, источник `https://api.llama.fi/protocols`
  (category=="Lending", НЕ CDP — отдельная категория DefiLlama). Скрипт
  `market_map/scripts/fetch_defillama_lending.py`, документ
  `market_map/LENDING_TVL_RAW_<date>.md`. На 2026-08-03: 632 протокола,
  1283 строки protocol×chain, топ чейнов по сумме lending TVL — Ethereum
  $23.85B, **Base $3.74B (#2)**, Tron $3.38B, Solana $2.19B, Binance $1.85B,
  Arbitrum $642.8M. Явно помечен как СЫРОЙ, без структурных фильтров.
- **Слой 1 (следующий шаг, не сделан):** структурные фильтры — отсечь
  permissioned/RWA, soft-liquidation (LlamaLem-подобные), мёртвые/взломанные,
  не-EVM/чейны без реалистичной инфры колокации (те же критерии, что уже
  вручную применялись в `strategy_expansion/README.md` для Arbitrum/Base).
- **Слой 2 (дорого, метод готов из `le-base/research/`):** census активных
  заёмщиков + детект монополиста/OEV-рекаптура — гнать ТОЛЬКО для того, что
  прошло слой 1, сверху вниз по TVL, а не по всему списку (каждый протокол
  требует ручной возни: свой subgraph/API, свои баги — см.
  [[feedback-web3py-hex-and-cloudflare-gotchas]]).

Папка `market_map/` — постоянный переиспользуемый инструмент (не одноразовый
скан), скрипт можно перезапускать для свежего снимка.
