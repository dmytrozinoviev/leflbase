---
name: feedback-audit-p0p1-fixes-may24
description: "P0/P1 фиксы из аудита 2026-05-24 — raw Thread → pool, eviction gaps, Kairos alert"
metadata: 
  node_type: memory
  type: feedback
  originSessionId: 15e499b0-dd22-4701-ba38-fa4363f3a3ac
---

FIX-OOM-E (2026-05-24) в sequencer_feed.py закрыл raw Thread для oracle FF feed, но НЕ закрыл
`force_fetch()` в `workers/price_worker.py:589`. Аналогично FIX-OOM-D добавил eviction для
`_borderline_hf_cache`/`_stale_requeue_last` но пропустил `_stale_first_seen`/`_stale_emergency_fired`.

Фиксы задеплоены 2026-05-24 (сессия ~81), pid 1226231:

**P0-1:** `price_worker.py` — добавлен `_force_fetch_pool = ThreadPoolExecutor(10)`, `force_fetch()` теперь использует `_force_fetch_pool.submit()` вместо `Thread.start()`

**P0-2:** `sniper_loop.py` — добавлен eviction `_stale_first_seen`/`_stale_emergency_fired` в FIX-OOM-D periodic sweep (TTL=600s)

**P1-1:** `sniper_loop.py:2063` — `_emergency_liq_refresh` переведён с raw Thread на `_borderline_pool.submit()`

**P1-4:** `sniper_loop.py` — hourly Kairos ETH balance check через `w3.eth.get_balance(contract_addr)`; TG alert при <0.005 ETH; проверка только при `config.GATTACA_ENABLED`

**P2-2:** `cache/execution_state.py` — добавлена `periodic_evict_revert_state()` для очистки `_not_liq_long_history`, `_contract_revert_blocked_until`, `_contract_revert_count`; вызывается hourly из sniper_loop

**P1-5:** `.env` — comment исправлен: `FlashLiquidator v18` → `FlashLiquidator v19 (2026-05-23)`

**Why:** при полных аудитах всегда проверять все raw Thread.start() в проекте — FIX-OOM серия часто закрывает часть но пропускает другие.
**How to apply:** при следующем OOM расследовании — сначала `grep -rn "Thread(" workers/ --include="*.py"` и убедиться что все переведены на пулы.
