---
name: feedback-price-cache-round-id-guard
description: "BUG-DUP-WBTC: price_cache monotonic guard used < instead of <=, allowing same round_id through 4x → duplicate HF_BATCH flood → decision_worker skip stale"
metadata: 
  node_type: memory
  type: feedback
  originSessionId: 15e499b0-dd22-4701-ba38-fa4363f3a3ac
---

# BUG-DUP-WBTC (2026-05-24): monotonic guard `<` → `<=` in update_oracle_price

**Rule:** In `cache/price_cache.py`, `update_oracle_price()` monotonic guard MUST use `round_id <= last`, NOT `round_id < last`.

**Why:** 4 parallel `force_fetch` calls return the same Chainlink round_id. With `<`, the first write sets `_oracle_round_id[asset] = X`, and the next 3 calls (`round_id == X`) pass the guard (`X < X` is False → allowed through). This creates 4 identical HF_BATCH events for WBTC → decision_worker queue floods → age > 1s TTL → `[DECISION] skip stale WBTC batch: age=4-17s > 1s TTL`.

**Fix** (`cache/price_cache.py` line ~68):
```python
# WRONG:
if last and round_id < last:
    return False

# CORRECT:
if last and round_id <= last:
    return False
```

**How to apply:** Any future monotonic guard that tracks "highest seen" value should use `<=` to reject both older AND equal (duplicate) values. The only exception would be if identical round_ids carry different data — which never happens in Chainlink.

**Verification:** 0 WBTC skip stale for 2+ hours after fix. pid 1243812.
