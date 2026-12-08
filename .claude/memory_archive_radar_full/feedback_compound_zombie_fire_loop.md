---
name: feedback-compound-zombie-fire-loop
description: "BUG-C28/C29 — Compound fire loop: multi-coll positions and zombies spamming TG and oracle gate via stale colls_breakdown. Root cause + fixes."
metadata: 
  node_type: memory
  type: feedback
  originSessionId: 07c03069-63bf-4797-93eb-e0bf8de00d52
---

## BUG-C28 + BUG-C29: Compound false-fire loop (2026-05-22)

**Why:** After restart, compound_hf_worker fired 30+ "liquidatable" Compound positions every 5s → massive TG spam → oracle gate rejected all → watchlist cleared → next scan re-added → repeat.

**Root causes (two distinct cases):**

### Case A — Multi-collateral positions (incomplete colls_breakdown)
Positions with WETH + ARB + GMX + wstETH collateral: `assetsIn=0x001d`.  
At startup scan, some collateral prices not yet in CEX cache → those assets skipped in `colls_breakdown`.  
`_compute_fresh_hf` only sees WETH → HF appears < 1.0 → fires.  
On-chain (`isLiquidatable()` via Alchemy exec RPC): position is HEALTHY (all collaterals sum > debt by Chainlink price).

### Case B — True zombies (cold pool stale data)
Cold pool RPC (`arb1.arbitrum.io`) cached to a specific node that returns stale borrow/collateral data for closed positions. `_batch_compute_hf` sees non-zero borrow → adds to watchlist. Alchemy exec RPC confirms borrow=0.

**Fixes applied:**

1. **BUG-C28** (`compound_execution_worker.py`): After oracle gate rejects (`isLiquidatable()=False`), call `borrowBalanceOf()` on exec RPC. If borrow=0 → `db.mark_protocol_borrower_inactive(borrower, "compound")`. Stops cold-pool zombie from being re-added by scan.

2. **BUG-C29** (`cache/compound_watchlist.py` + `compound_execution_worker.py` + `compound_hf_worker.py`):
   - Added `oracle_gate_reject(borrower)` → 120s blacklist
   - Added `is_oracle_gate_rejected(borrower)` → checked in compound_hf_worker before fire
   - compound_execution_worker calls `oracle_gate_reject()` after each oracle gate rejection
   - Prevents re-firing within 120s (covers 2 scan cycles)

3. **TG spam removed**: `notify_protocol_liquidation_found()` removed from `compound_hf_worker.py`. TG notification should only come from compound_execution_worker AFTER oracle gate passes (not yet implemented — add when first real liquidation succeeds).

**How to apply:** Whenever compound_hf_worker fires excessively → check assetsIn bitmask for those borrowers (should show multi-collateral). Check colls_breakdown completeness at scan time (prices available?). The 120s blacklist handles both cases in the steady state.

**Key observation:** `isLiquidatable()=False` but `borrowBalanceOf>0` = either (a) position is healthy by Chainlink despite CEX showing underwater, or (b) bad debt already absorbed. Neither should be in watchlist.
