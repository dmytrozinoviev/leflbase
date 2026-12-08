---
name: feedback-cdn-toblock4-v218
description: "CDN soft-block guard toBlock=-4 (v2.18, 2026-06-03) — toBlock=-2 оказался недостаточным при CDN 3-4 блока впереди"
metadata: 
  node_type: memory
  type: feedback
  originSessionId: 5627877e-8df6-4c4f-9777-70a7a66c7f59
---

CDN реально опережает committed state на 3-4 блока (не 2-3 как предполагалось в v2.17). После рестарта v2.17 (19:51 UTC 2026-06-02) — 3/3 fires имели inclusion<0 (-703/-840/-148ms). oracle_tx_worker с toBlock=-2 находил oracle TX в CDN soft block N-2 (CDN=N, CDN 3 блока впереди → N-2 = uncommitted) → `_last_http_confirmed_price` обновлялся преждевременно → gate 12b pass → premature fire.

**Фикс (v2.18, 2026-06-03):**
- `oracle_tx_worker.py:346`: `safe_to_block = current_block - 4`
- `sniper_loop.py:836` (`_fetch_oracle_committed_log`): `to_block = curr - 4` + baseline `max(1, curr - 4)`

**Why:** CDN максимум 4 блока впереди → toBlock=-4 гарантирует только committed blocks даже при worst-case CDN offset. Стоимость: +500ms (2 доп. блока × 250ms). Sentinel_persist на 15ms покрывает near-liq.

**How to apply:** Если снова появляются not_liquidatable с inclusion<0 — увеличить буфер дальше (до -5/-6). Проверять через `analytics/results_pipeline/` отчёты.
