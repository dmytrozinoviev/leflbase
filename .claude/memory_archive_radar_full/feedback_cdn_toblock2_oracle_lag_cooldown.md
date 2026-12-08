---
name: feedback-cdn-toblock2-oracle-lag-cooldown
description: CDN toBlock=-2 fix (oracle_tx_worker + Phase2) + oracle_lag/cache_drift cooldown 30s — closes 100% revert rate 2026-06-02
metadata: 
  node_type: memory
  type: feedback
  originSessionId: e50c9329-9292-4fca-a4a8-2ff2ac75c446
---

`toBlock = current_block - 1` → `current_block - 2` (oracle_tx_worker + sniper_loop _fetch_oracle_committed_log).

**Why:** CDN can be 2-3 soft blocks ahead of committed state. With `-1`, CDN 2-blocks-ahead → toBlock includes uncommitted block → oracle "found" before it commits → our TX lands before oracle inclusion → inclusion=-750ms (observed 2026-06-02: ws_lead=0ms[ORACLE_TX] WETH round=150180 yet inclusion=-750ms). `-2` means max +250ms extra lag (1 scan cycle) — sentinel_persist covers near-liq at 15ms. Also: Alchemy HTTP = 🔴 SOFTBLOCK (delta=0ms on all assets, confirmed by check_alchemy_poll.py test 2026-06-02) — no safe alt-provider, getLogs-only approach is correct.

**How to apply:** Files: `workers/oracle_tx_worker.py` line ~346 (`safe_to_block = current_block - 2`), `workers/sniper_loop.py` `_fetch_oracle_committed_log` function (`to_block = curr - 2`). Never go back to `-1` even if it seems to work — CDN offset is variable and can be 2+ blocks.

---

`oracle_lag`/`cache_drift` receipt_collector cooldown 10s → 30s.

**Why:** After oracle_lag revert, HOT requeue triggers breakdown to refresh `corr_ratio_liq`. But 10s cooldown was too short — breakdown rarely completed before sniper refired with stale `corr_ratio_liq` (liq_age=36s) → on-chain HF=1.0006 → cache_drift revert (WETH/wstETH 0xB1e1/0x6e94 2026-06-02). 30s gives breakdown_worker time to recompute corr_ratio_liq with fresh wstETH oracle.

**How to apply:** `services/receipt_collector.py` not_liquidatable branch: `_is_corr_lag = trigger_reason in ("oracle_lag","cache_drift")` → `cooldown_sec = 30.0 if _is_corr_lag else 10.0`.
