---
name: feedback_bug_pool20_pipeline_fixes_may26
description: "BUG-POOL-20A/B and BUG-RACE-1 — weETH LST position blocked by wrong debt amount, stale DEX cache, and add_position/precompute race"
metadata: 
  node_type: memory
  type: feedback
  originSessionId: fe2910ba-949f-49be-a4d6-598c567fc27d
---

## BUG-POOL-20A — POOL_PRE_FIRE wrong debt amount for multi-leg positions
**Why:** POOL_PRE_FIRE in sniper_loop used `pos.debt_amount` (total ALL-LEG debt, e.g. $1.73M for 0xba482CaE) to compute expected swap. Real swap uses SELECTED LEG ONLY. Also used static UniV3 TVL ($473k for weETH) instead of live Camelot+Fluid ($600k+).
**Fix:** sniper_loop.py lines 1845-1882: extended bypass condition from partial-only to ALL fresh breakdowns. `_partial_fresh = pos.pre_profit > 0 and (now - pos.pre_computed_at) < 120.0`. Deployed 2026-05-26.

## BUG-POOL-20B — pool_too_shallow resets valid pre_profit on momentary DEX cache stale
**Why:** When breakdown_worker re-runs (from ATTACK_REFRESH) and DEX caches are momentarily stale (between DEX_LIQ 60s cycles), profit_sim returns pool_too_shallow → pre_profit reset to -999,999. SKIP_PROFIT fires in sniper.
**Fix:** position_breakdown_worker.py line 342: guard before resetting pre_profit — if pool_too_shallow AND prior pre_profit > 0 AND age < 30s → preserve (return without reset). Deployed 2026-05-26.

## BUG-RACE-1 — sniper reads stale -999,999 between add_position and _precompute_position
**Why:** breakdown_worker (3 threads) previously called `add_position` THEN `_precompute_position`. Between these two calls (100-500ms RPC time), sniper_loop could read the position from cache with FIX-PC2's stale pre_profit=-999,999 → SKIP_PROFIT.
**Fix:** position_breakdown_worker.py: moved `_precompute_position` call BEFORE `add_position` call. Sniper now only sees the position AFTER precompute completes with the correct pre_profit. Deployed 2026-05-26.

**How to apply:** When debugging SKIP_PROFIT for LST positions (weETH/wstETH), check:
1. Is pre_profit=-999,999? → BUG-POOL-20B (stale DEX cache) or BUG-RACE-1 (race window)
2. Is POOL_PRE_FIRE blocking? → BUG-POOL-20A (wrong debt amount) — now bypassed for fresh breakdowns
3. Is DEX_LIQ startup window involved? First 5 minutes after restart have empty Camelot/Fluid caches → all LST positions get pool_too_shallow until populated.

**Related:** [[feedback_attack_window_refresh_worker]], [[feedback_lst_pipeline_throughput]]
