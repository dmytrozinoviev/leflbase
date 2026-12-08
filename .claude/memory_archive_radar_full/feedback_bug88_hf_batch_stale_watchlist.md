---
name: feedback-bug88-hf-batch-stale-watchlist
description: BUG-88 — hf_batch_worker skipped breakdown for on-chain HF ≥ 1.30 even if borrower already in watchlist — caused STALE_BLOCK loop lasting hours for cross-asset pairs (WETH/WBTC) where debt rose after boot
metadata: 
  node_type: memory
  type: feedback
  originSessionId: caf4bdcd-5518-418a-9a4a-6ed6b2e85355
---

When investigating STALE_BLOCK errors with age=N*boot_time (not 1.78B seconds), check this pattern:

**Root cause:** Bootstrap adds position to watchlist with `liq_price_updated_at=T0`. If on-chain HF is ≥ 1.30 at that time (or later due to WBTC/debt rise), `hf_batch_worker` skips breakdown for that borrower (`if hf < HF_WATCHLIST_THRESHOLD` was the only path to breakdown). Position stays in watchlist with stale cached `liq_price` from boot → `stale_hf = WETH_price / stale_liq_price` appears < 1.0 → STALE_BLOCK loop with no exit.

**Why:** For WETH/WBTC positions — WBTC rising increases true `liq_price`. Our cached `liq_price` (from old WBTC) is too low → system sees position as "liquidatable" → STALE_BLOCK fires every tick. But hf_batch sees real on-chain HF ≥ 1.30 → skips breakdown → `liq_price_updated_at` stays from boot.

**Distinguish from BUG-84/87:** BUG-84/87 had `liq_price_updated_at=0` (1.78B seconds). BUG-88 has `liq_price_updated_at=T_boot` (hours, matching uptime).

**Fix (deployed `90130a70`, 2026-05-18):** In `hf_batch_worker.py` — take `snapshot()` of watchlist once per batch; if on-chain HF ≥ 1.30 BUT borrower is in `_wl_borrowers` → still append to `watchlist_candidates` so breakdown can properly evict (breakdown's `else: wl_remove` path at HF ≥ threshold).

**Why:** Breakdown's HF ≥ 1.30 path already calls `wl_remove(collateral_symbol, borrower)` — we just needed to route the request there. hf_batch previously blocked this path.

**How to apply:** Any STALE_BLOCK loop that survives multiple restarts despite bootstrap timestamp fixes → suspect this pattern. Check on-chain HF vs stale `liq_price` discrepancy.
