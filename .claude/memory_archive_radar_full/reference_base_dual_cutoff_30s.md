---
name: reference-base-dual-cutoff-30s
description: Base Chainlink DualAggregator cutoff поднят 10→30 с ≈04.11.2026 19–20 UTC без видимого CutoffTimeSet; le-base CUT30 .env 05.11
metadata:
  node_type: memory
  type: reference
  originSessionId: d5498e3f-cc52-491b-b1ae-cca78705c912
  modified: 2026-11-05T15:47:21.575Z
---

≈04.11.2026 19–20 UTC cutoff Dual-фидов Base (WETH, cbBTC/tBTC, cbHYPE, cbDOGE, cbADA, cbLTC, cbXRP, SOL) стал 30 с: apply = T+16 блоков, не T+6. Движок не увидел `CutoffTimeSet` (рестарт читал 10 с) — 05.11 пролив: гейт будился в старый N\*, не-Atlas цели брали другие в N\*+10. Фикс CUT30 05.11 15:40: `.env` `SVR_DEFAULT_CUTOFF_SEC=30`, `MORPHO_ARMED_TTL_SEC=34`. cbZEC тоже (запись 1 с в коде была устаревшей: до 04.11 T+6, после T+16) — CUT30b `260bc79e` LIVE 15:58, дефолты кода 30/34. Moonwell Comptroller не затронут (≤T+5).

**How to apply:** если verify `price_changed_at_N*` резко падает — сначала мерить apply по цепи (`latestRoundData` на T+k), а не искать баг в коде; cutoff может меняться без события. Связано: [[reference-base-native-token-and-feed-params]], [[project-base-denim-2026-11-05]].
