---
name: feedback-compound-fire-loop
description: "BUG-C24/C26: compound_watchlist must be cleared on isLiquidatable=False and bad-debt (hf≈0) positions to prevent perpetual fire loop"
metadata: 
  node_type: memory
  type: feedback
  originSessionId: e19ed670-46ce-487d-ad2b-d0ca4e9233dd
---

After fixing compound event-driven pipeline, a perpetual fire loop emerged:
1. Competitor absorbs position → borrow=0 on-chain
2. Our compound_watchlist still has stale entry (hf=0.77)
3. compound_hf_worker fires every 5s (cooldown)
4. execution_worker calls isLiquidatable() → False → `continue` (no cleanup)
5. Repeat → 135 rejected calls in 30 min

**Why:** `compound_watchlist` is in-memory, populated by scan_positions(). scan happens every 60s+. Between scan cycles, absorbed positions stay in watchlist.

**Fix applied (BUG-C24):** After `isLiquidatable=False` in `compound_execution_worker.py` → `_cw.remove(borrower)`. scan_positions() will re-add if still liquidatable.

**Fix applied (BUG-C26):** In `compound_adapter.scan_positions()` when `_get_best_collateral()=None` (no collateral) → `_cw.remove(addr)`. Prevents hf≈0 positions (liq_price=∞) from staying in watchlist forever.

**Why:** The key diagnostic signal is `isLiquidatable=False` + `borrowBalanceOf=0` on-chain. The fire loop creates massive RPC quota waste.

**How to apply:** Any time compound watchlist / execution pattern is modified, ensure cleanup paths exist for: (1) absorbed positions, (2) bad debt (hf≈0, no collateral). Don't let stale watchlist entries trigger indefinite retry loops.
