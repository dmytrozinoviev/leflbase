---
name: project-s32-rpc-failure-not-verdict-2026-09-25
description: "S32 на проде 25.09 20:20 (флаги false, включать после приёмки S31); две из трёх причин в постановке оказались неверны (Dwellir есть и мёртв; warm-пул = атрибуция, не квота)"
metadata:
  node_type: memory
  type: project
  originSessionId: 16da8b9f-b34f-4769-bf0d-693085f5e8a9
  modified: 2026-09-25T18:51:09.219Z
---

S32 (v3, «сбой RPC ≠ приговор») — код на проде с 25.09 20:20:15 (тег prod-2026-09-25-S32-S33-morpho, вместе с S33 и фиксом Morpho S34 — seed 474 вместо 0); флаги
`ARB_FWD_DISCOVERY_RETRY`, `ARB_SCANNER_WS_FIX`, `ARB_WARM_POOL_G7` = false. Подробно —
`liquidation_engine_v4/docs/07_SESSION_PLAN.md` §3.7.

Что опровергнуто по факту:
- 22 §4.5 «WSS_DWELLIR нет, publicnode не умеет logs» — неверно: Dwellir в прод-.env есть,
  он первый кандидат и падает на connect за ~22 с; отказ >10 с код считал «стабильным»,
  молчал и возвращался на Dwellir. publicnode logs умеет. Плюс курсор догона не двигался вообще.
- «Квота Nodereal классифицируется как 60 с» — неполно: 429 Nodereal голый, без маркера.
  Корень — `_warm_last_url` общий на 4 потока breakdown: 401 Ankr остужал arb1/Tenderly
  на 1800 с, HOT-трафик стекал на мёртвый Nodereal (4–5 тыс. отказов/ч).
- Догон сканера через `upsert_borrower(hf=None…)` обнуляет last_hf/debt/coll ~87 заёмщикам
  каждые ~40 с (гипотеза о цене — проверить после выкатки).

**Why:** G7-атрибуцию чинили в трёх пулах (S26/S28), а самодельный warm-пул в воркере не нашли;
причину отказа WS в документе замера записали догадкой.
**How to apply:** при поиске «штраф не тому» — grep всех `_last_url`/`cooldown` в воркерах, не только
services/rpc_*_pool; гипотезы «почему не подключается» проверять пробой методом пути
(`scripts/s32_ws_path_probe.py`) до правки. Выкатка S32 — после приёмки S31 (флаг warm-пула
меняет ту же метрику свежести HOT). См. [[feedback_probe_the_path_not_the_chain_id]],
[[feedback_transient_rpc_error_must_not_be_a_verdict]].
