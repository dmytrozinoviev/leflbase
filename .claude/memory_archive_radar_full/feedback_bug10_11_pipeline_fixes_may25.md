---
name: feedback-bug10-11-pipeline-fixes-may25
description: BUG-10 attack_refresh cold fallback contention + BUG-11 breakdown throughput deficit — fixes deployed 2026-05-25
metadata: 
  node_type: memory
  type: feedback
  originSessionId: 54f936a7-6a20-4118-bfba-1b9877c38536
---

## BUG-10: attack_refresh cold fallback → acquire_cold_slot() contention → 30-36s cycles

**Root cause:** `_get_cold_w3()` calls `acquire_cold_slot()` (shared 3 req/s). Under load (breakdown × 3 + WATCHDOG 398 items/120s competing for slots), wait = 10-20s. With Alchemy timeout=12s: 12+20=32s total cycle (spec 5-9s).

**Fix (2026-05-25, workers/attack_window_refresh_worker.py):**
1. Alchemy timeout: 12s → 18s (reduces fallback frequency ~95% of cases)
2. New `_get_fallback_w3()` — direct `Web3(HTTPProvider("publicnode"))` WITHOUT `acquire_cold_slot()`
3. Except block: replaced `_get_cold_w3()` → `_get_fallback_w3()`
4. Removed `from services.rpc_cold_pool import get_cold_w3` import

**Result:** cycles 10-12s vs old 30-36s (3× improvement). stale=0%.

**Why:** attack_refresh must NEVER compete for shared cold pool slots — it runs on every price event and needs low-latency access independent of cold pool load.

## BUG-11: breakdown throughput < input rate → 47% watchlist stale

**Root cause:** Input to positions_queue (~11.1/s) > capacity (9/s from 3 workers):
- ACCRUAL NEAR: 231/60s = 3.85/s
- WATCHDOG emergency: 398/120s = 3.3/s  
- WARM/COLD refresh: 3.96/s
Queue grew → COLD tier (HF 1.15-1.30) waited >900s → WATCHDOG added again → infinite stale cycle.

**Fix (2026-05-25):**
1. `main.py`: added `breakdown4` worker (+3/s → capacity 12/s > 11.1/s input)
2. `config.py`: `ACCRUAL_NEAR_INTERVAL_SEC: 60→120`, `ACCRUAL_NEAR_LIMIT: 400→200` (-1.9/s input)

**Result:** stale=0% (was 47%), CACHE_INTEGRITY stale_positions=0.

**How to apply:** If watchlist stale % creeps up again, check: (1) number of breakdown workers vs input rate, (2) ACCRUAL_NEAR frequency vs breakdown capacity.
