---
name: feedback-lst-pipeline-throughput
description: "decision_worker FIFO starvation: duplicate LST events + oversized candidate lists blocked WBTC. Fixed via Option B, per-batch detected_at, TTL bump, cap-20 on both inline LST loop AND main batch."
metadata: 
  node_type: memory
  type: feedback
  originSessionId: 15e499b0-dd22-4701-ba38-fa4363f3a3ac
---

# LST Pipeline Throughput Fixes (2026-05-24): BUG-DUP-LST + OPTION-B + CAP-20

## Root causes and fixes (in order applied)

### 1. BUG-DUP-LST — duplicate PRICE_UPDATE on every WETH tick
`update_oracle_price(asset, price, round_id=None)` (used for wstETH/rETH/weETH which have no own Chainlink round) always returned True → `notify_update` fired on every call even if price was unchanged.

**Fix (`cache/price_cache.py`, round_id=None path):**
```python
# Added early dedup before writing:
if oracle_price_cache.get(asset, 0.0) == price:
    return False
```
Also: `_compute_wsteth/reth/weeth_usd` now only call `notify_update` if `update_oracle_price` returned True.

### 2. OPTION-B — separate PRICE_UPDATE events from WETH path replaced with inline processing
WETH price tick triggered `_compute_wsteth/reth/weeth_usd` which each published independent PRICE_UPDATE events. hf_worker received 4 separate events (WETH + 3 LSTs) with different `detected_at` values. decision_worker processed WETH first (~5-8s for large watchlist), then LSTs were already stale.

**Fix:**
- `price_worker.py`: WETH-triggered path calls `_compute_*_usd(silent=True)` — updates price caches but suppresses `notify_update` and `publish(PRICE_UPDATE)`. Ratio-triggered path (wstETH_ETH WS/HTTP) unchanged — keeps independent events.
- `hf_worker.py`: After processing WETH candidates, inline loop `for _lst_sym in ("rETH", "weETH", "wstETH")` scans and publishes LST batches directly.

### 3. Per-batch `detected_at = time.time()` (not shared `_batch_ts`)
Initial Option B used a shared `_batch_ts` for all 4 inline batches. decision_worker still blocked by WETH before reaching rETH/weETH → same timing issue.

**Fix (`hf_worker.py`, inline LST publish):**
```python
"detected_at": time.time(),  # NOT _batch_ts — freshness clock per-batch
```
Each LST batch's age starts from when it was published, not from when the WETH tick was detected.

### 4. LST-TTL bump: 5.0s → 10.0s (`config.py`)
`DECISION_BATCH_LST_TTL_SEC: 5.0 → 10.0`. weETH is published after rETH in inline loop; decision_worker processes WETH + rETH before it (~5.1s total). The 5s TTL was exactly at the edge. Bump to 10s provides comfortable margin.

### 5. CAP-20 — wstETH had 83 candidates blocking decision_worker for 12-15s
wstETH with 83 window candidates took ~12-15s in decision_worker (serial, FIFO queue). During this window, WBTC batches entered the queue and aged past the 1s TTL → missed WBTC liquidations.

**Fix (`hf_worker.py`, inline LST loop, after sort):**
```python
_l_cands = _l_cands[:20]  # cap top-20 by proximity
```
Sorting is by `abs(hf - 1.0)` (closest to liquidation first), so top-20 covers all realistically liquidatable positions. wstETH processing: ~12-15s → ~2-3s. Result: 0 skip stale (WBTC + all LSTs) in steady state. pid 1248610.

### 6. CAP-20-MAIN — main batch (WETH/WBTC/etc.) also had no cap
CAP-20 was only on inline LST loop. The main HF_BATCH for any asset (especially WETH with 100+ candidates during flash crash) had no cap → same starvation pattern during volatility.

**Fix (`hf_worker.py`, main batch publish, line ~353):**
```python
candidates.sort(key=lambda b: abs(_cand_hf.get(b, 2.0) - 1.0))
candidates = candidates[:20]  # cap top-20 by proximity — prevents decision_worker starvation
```
Now **both paths** are capped: main batch AND inline LST loop. Any asset sends ≤20 candidates to decision_worker. Max blocking time ~2-3s regardless of market conditions. pid 1249773.

## How to apply
- **Both** hf_worker publish paths need cap-20: the main `candidates` list AND the inline `_l_cands` list.
- Always sort by `abs(hf - 1.0)` before capping — top-20 by proximity covers all realistically liquidatable positions; positions ranked 21+ are far from threshold and will be handled in subsequent ticks.
- LST inline batches need per-batch `detected_at = time.time()` at publish time, not a shared timestamp.
- `update_oracle_price(round_id=None)` path must include price-equality dedup.
- WETH-triggered LST recomputes should use `silent=True`.

**Verification:** 0 skip stale in steady state after all 6 fixes. pid 1249773.
