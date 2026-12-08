---
name: feedback_bug_oom1_near_scan_hf
description: BUG-OOM-1 — _NEAR_SCAN_HF=2.0 caused unbounded positions_queue growth and OOM after 9h runtime; fixed to 1.40
metadata: 
  node_type: memory
  type: feedback
  originSessionId: 5a45fb58-5b29-4468-937e-e82d4f62b42c
---

`_NEAR_SCAN_HF` in `workers/hf_worker.py` must stay ≤ 1.40. Setting it to 2.0 caused OOM.

**Why:** The near-threshold cumulative scan iterates ALL borrowers for an asset and queues those with HF < threshold. At 2.0, WETH=3614 and WBTC=3177 borrowers were queued every 180s. `hf_batch_worker` drains ~1800 positions/3min → net growth +5400/3min → `positions_queue` unbounded → OOM after ~9h runtime on t3.medium.

**How to apply:** The 0.3% cumulative trigger (`_NEAR_CUMULATIVE_DROP=0.003`) can only move a position into watchlist if HF ≤ 1.30/0.97 ≈ 1.34. Setting threshold to 1.40 adds 10% safety margin above that — enough to cover large single-day moves without flooding the queue. Never raise `_NEAR_SCAN_HF` above 1.40 without verifying that `hf_batch` drain rate exceeds queue fill rate.

Discovered during log review on 2026-05-19. Fixed: `_NEAR_SCAN_HF = 2.0` → `_NEAR_SCAN_HF = 1.40`. Verification: prox-refresh logs showed WETH 5 positions (not 3614) after restart.
