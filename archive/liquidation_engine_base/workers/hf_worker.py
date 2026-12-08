import time

import config

import services.worker_health_monitor as _health
from core.event_bus import subscribe, publish
from core.event_types import PRICE_UPDATE, HF_BATCH, HF_CROSS

from cache.price_cache import get_price, get_oracle_price as _get_oracle_price
from cache.watchlist_cache import get_positions, get_positions_by_debt
from cache.position_cache import safe_age, apply_update as _pos_apply
from cache.liquidation_index import get_nearest
from cache import sniper_targets as _sniper_cache
from cache.trigger_cache import detect_cross
from cache import hf_cross_cache
from queues.positions_queue import add_addresses as _queue_refresh, PRIORITY_HOT as _PRIO_HOT

from config import HF_ATTACK_WINDOW, HF_CROSS_ENABLED, MIN_DEBT_USD, COLLATERAL_WHITELIST, STABLECOINS, STABLE_DEBT_TOUCH_MAX_AGE_SEC
from analysis.debt_side_utils import compute_debt_hf, get_debt_trigger_price, is_correlated_debt_pair
import db.database as db
from queues.borrowers_queue import add_borrowers as _add_borrowers_queue, PRIORITY_HOT
from workers.crash_promotion_worker import record_price as _crash_record_price

# Trigger an immediate hf_batch_worker re-scan of non-watchlist DB borrowers when
# a significant price drop is detected. These borrowers sit at HF > 1.30 and are
# invisible to hf_worker (which only processes the watchlist). A sharp drop can
# push them from HF 1.3–2.0 to < 1.0 before the 7200s deep scan fires.
_NEAR_SCAN_DROP = 0.015   # trigger collateral-side scan on ≥1.5% price drop (single update)
_NEAR_SCAN_RISE = 0.015   # trigger debt-side scan on ≥1.5% price rise (single update)
# FIX-2026-05-14-P2: tighten cumulative trigger 0.5% → 0.3% and cut cooldown 600s → 180s.
# 4× in_db_not_watchlisted misses on May 13-14 ($59 total) happened during moves that never
# tripped the 0.5% / 10-min combo. With sorted candidates (lowest last_hf first), a tighter
# trigger doesn't flood hf_batch_worker — it just covers the slow-grind moves that previously
# slid under the radar.
_NEAR_CUMULATIVE_DROP = 0.003  # trigger collateral-side scan on ≥0.3% cumulative drop
_NEAR_CUMULATIVE_RISE = 0.003  # trigger debt-side scan on ≥0.3% cumulative rise
_NEAR_SCAN_HF   = 1.40    # C-2 (2026-05-23): 2.0→1.40 restored per BUG-OOM-1 fix.
                          # 2.0 queued WETH=3614/WBTC=3177 positions every 180s → hf_batch
                          # drained ~1800/3min → OOM after 9h. G-3 near_cascade_monitor now
                          # covers HF 1.30-2.50 every 60-120s so 2.0 was also redundant.
_NEAR_SCAN_COOL = 180     # seconds between scans per asset (was 600 — too coarse for trend days)
# BUG-83-B (2026-05-16): on a hard single-update flash crash (≥1.5%), borrowers
# with last_hf 1.3–2.0 will not enter the attack window inside the next tick,
# but they still flood hf_batch + position_breakdown queues — squeezing HOT
# positions out and causing stale liq_price. Use a tighter HF cap for the
# single-update path; cumulative drift still uses the wider 2.0 net (slow moves
# give breakdown enough headroom). 2026-05-16 09:18 incident: 46 positions sent
# to breakdown, HF<1.0 position 0xb6f250A9 went stale 7421s.
_NEAR_SCAN_HF_FLASH = 1.30  # HF cap for single-update flash scans

try:
    from tg import notifier as _notifier
except Exception:
    _notifier = None

try:
    import analysis.hf_transition_detector as _hf_det
except Exception:
    _hf_det = None


def hf_worker():

    queue = subscribe(PRICE_UPDATE)

    # Track borrowers in attack window: (asset, borrower) → last logged HF.
    # Keyed by (asset, borrower) so that a borrower with positions in multiple
    # collateral assets (e.g. WETH and WBTC) doesn't cross-contaminate HF values.
    # Log only on first entry or when HF changes by ≥ 0.005 for the same asset.
    # Exit tracking only when HF recovers above HF_ATTACK_WINDOW + 0.05.
    # (+0.05 instead of +0.02 to avoid oscillation noise from WS price spikes
    # briefly clearing entries and causing "entered window" spam.)
    _in_window: dict[tuple, float] = {}
    # CI-2: O(1) per-asset window counter — replaces O(N) sum(k[0]==asset) per price tick.
    # Incremented when (asset,borrower) key first enters _in_window; decremented on removal.
    _window_count: dict[str, int] = {}
    # Track when each key last logged "entered window" for time-based dedup.
    # Prevents re-spamming "entered window" after rapid process restarts.
    _entry_logged_at: dict[tuple, float] = {}
    _ENTRY_LOG_COOLDOWN = 300  # min seconds between "entered window" logs per key

    # Near-threshold scan state: track prev price and last scan time per asset
    _near_scan_prev:  dict[str, float] = {}  # asset → last seen price
    _near_scan_last:  dict[str, float] = {}  # asset → timestamp of last near-threshold scan
    _near_scan_base:  dict[str, float] = {}  # asset → price baseline for cumulative move tracking

    # Proximity refresh: per-borrower last-queued tracking.
    # Keyed by borrower address — each position manages its own refresh cadence
    # independently of other positions or asset-level state.
    # Using our own enqueue timestamp (not liq_price_updated_at from breakdown)
    # because breakdown may take 200ms, causing multiple ticks to see stale age
    # and flood the queue before the update lands.
    _prox_queued_at: dict[str, float] = {}  # borrower → when we last queued for prox-refresh
    _PROX_COOL_NORMAL  = 30.0               # seconds between refreshes in calm market
    _PROX_COOL_FLASH   = 5.0                # seconds on fast drop (>0.3%/tick): tighter window

    while True:

        event = queue.get()
        _health.heartbeat("hf_worker")

        asset            = event["asset"]
        price            = event["price"]
        price_event_time = event.get("t", time.time())  # Stage 6B: when price_worker received event
        source           = event.get("source", "unknown")  # P1: oracle vs cex

        # ── Near-threshold scan on significant price move ────────────────────
        # Non-watchlist borrowers (last_hf > 1.30) are invisible to hf_worker.
        # A sharp move can push them from HF 1.3–2.0 to < 1.0 before the 7200s
        # deep scan fires. Immediately queue via hf_batch_worker (Multicall3,
        # rpc_cold_pool — free) so newly-at-risk borrowers enter the watchlist.
        #
        # DROP  → collateral loses value → collateral-side HF falls
        # RISE  → debt becomes more expensive → debt-side HF falls (non-stablecoin debt only)
        _prev_p = _near_scan_prev.get(asset, price)
        _near_scan_prev[asset] = price
        _now = time.time()
        # FIX-3.1: crash-mode bulk promotion — in-memory окно 60s, триггер ≥2%/мин.
        # Сам bulk-проход (DB + Multicall3) выполняет crash_promotion_worker в своём
        # треде; здесь только учёт цены (без RPC/DB в hot path).
        try:
            _crash_record_price(asset, price)
        except Exception:
            pass
        # Velocity for proximity + velocity refresh trigger below
        _pct_drop = (_prev_p - price) / _prev_p if _prev_p > price > 0 else 0.0

        # Initialize cumulative baseline on first sight of this asset
        if asset not in _near_scan_base:
            _near_scan_base[asset] = price
        _base_p = _near_scan_base[asset]

        # ── Single-update scan (flash crash ≥1.5%) ───────────────────────────
        # BUG-83-B: use tighter HF cap (1.30) to avoid flooding breakdown queue
        # with positions that won't reach attack window in the next tick anyway.
        if _prev_p > price > 0 and (_prev_p - price) / _prev_p >= _NEAR_SCAN_DROP:
            _key = f"{asset}:coll"
            if _now - _near_scan_last.get(_key, 0) >= _NEAR_SCAN_COOL:
                _near_scan_last[_key] = _now
                _near_scan_base[asset] = price  # reset cumulative baseline after scan
                try:
                    _cands = db.get_admission_candidates_by_collateral(asset, price)
                    if _cands:
                        _add_borrowers_queue(_cands, priority=PRIORITY_HOT)
                        print(
                            f"[HF] admission scan coll: {asset} "
                            f"−{(_prev_p - price) / _prev_p:.1%} "
                            f"queued {len(_cands)} borrowers (HF projected <1.32)"
                        )
                except Exception as _e:
                    print(f"[HF] admission scan error: {_e}")

        elif price > _prev_p > 0 and (price - _prev_p) / _prev_p >= _NEAR_SCAN_RISE and asset not in STABLECOINS:
            _key = f"{asset}:debt"
            if _now - _near_scan_last.get(_key, 0) >= _NEAR_SCAN_COOL:
                _near_scan_last[_key] = _now
                _near_scan_base[asset] = price  # reset cumulative baseline after scan
                try:
                    _cands = db.get_admission_candidates_by_debt(asset, price)
                    if _cands:
                        _add_borrowers_queue(_cands, priority=PRIORITY_HOT)
                        print(
                            f"[HF] admission scan debt: {asset} "
                            f"+{(price - _prev_p) / _prev_p:.1%} "
                            f"queued {len(_cands)} borrowers (HF projected <1.32)"
                        )
                except Exception as _e:
                    print(f"[HF] admission scan error: {_e}")

        # ── Cumulative drift scan (slow grind ≥0.5% from last scan baseline) ─
        # Catches gradual price moves that never trigger the single-update threshold.
        if _base_p > 0 and price > 0:
            _cumul = (_base_p - price) / _base_p  # positive = collateral dropped
            if _cumul >= _NEAR_CUMULATIVE_DROP:
                _key = f"{asset}:coll:cumul"
                if _now - _near_scan_last.get(_key, 0) >= _NEAR_SCAN_COOL:
                    _near_scan_last[_key] = _now
                    _near_scan_base[asset] = price  # reset baseline
                    try:
                        _cands = db.get_admission_candidates_by_collateral(asset, price)
                        if _cands:
                            _add_borrowers_queue(_cands, priority=PRIORITY_HOT)
                            print(
                                f"[HF] admission scan coll (cumul −{_cumul:.1%}): {asset} "
                                f"queued {len(_cands)} borrowers (HF projected <1.32)"
                            )
                    except Exception as _e:
                        print(f"[HF] admission scan error: {_e}")
            elif -_cumul >= _NEAR_CUMULATIVE_RISE and asset not in STABLECOINS:
                _key = f"{asset}:debt:cumul"
                if _now - _near_scan_last.get(_key, 0) >= _NEAR_SCAN_COOL:
                    _near_scan_last[_key] = _now
                    _near_scan_base[asset] = price  # reset baseline
                    try:
                        _cands = db.get_admission_candidates_by_debt(asset, price)
                        if _cands:
                            _add_borrowers_queue(_cands, priority=PRIORITY_HOT)
                            print(
                                f"[HF] admission scan debt (cumul +{-_cumul:.1%}): {asset} "
                                f"queued {len(_cands)} borrowers (HF projected <1.32)"
                            )
                    except Exception as _e:
                        print(f"[HF] admission scan error: {_e}")

        # Get ALL borrowers in or near the attack window.
        # Previously capped at 20 — this only returned the 20 positions with the
        # HIGHEST liq_price (stale deep-underwater zombies), missing the freshly
        # liquidatable positions (liq_price just above current price) which are
        # lower in the sorted list.  Setting a high limit ensures every position
        # that has entered the attack window is processed on each price tick.
        borrowers = get_nearest(asset, 5000)

        if not borrowers:
            continue

        positions = get_positions(asset)

        # Cleanup zombie _in_window keys: borrowers removed from liquidation_index
        # (liquidated/evicted) are never returned by get_nearest(), so fast-exit
        # cleanup never fires. This keeps _window_count accurate. (Audit30 FIX-HF1)
        for _key in [k for k in _in_window if k[0] == asset]:
            if _key[1] not in positions:
                _window_count[asset] = max(0, _window_count.get(asset, 0) - 1)
                _in_window.pop(_key)
                # WARM P1 #12: liquidated/evicted borrower never returns — clear
                # hf_cross_cache so _hf_prev/_last_cross_ts don't leak unboundedly.
                hf_cross_cache.clear_borrower(_key[1])
                if _sniper_cache.is_target(_key[1]):
                    _sniper_cache.remove_target(_key[1])

        candidates = []
        _cand_hf: dict[str, float] = {}  # borrower → hf, used for sorting below
        _prox_refresh: list[str] = []    # positions needing proactive breakdown refresh

        for borrower in borrowers:

            pos = positions.get(borrower)

            if not pos or pos.liq_price <= 0:
                continue

            # Skip dust positions — not worth gas cost
            if pos.debt_amount < 1.0:
                continue

            # HF = current_price / liquidation_price
            # When HF < 1.0: already liquidatable
            # Attack window: HF < HF_ATTACK_WINDOW (1.02)
            hf  = price / pos.liq_price
            key = (asset, borrower)

            # For stable-debt positions liq_price = debt_usd / (coll_tokens × LT) is
            # oracle-independent — it only changes if the borrower repays/borrows or adds/
            # removes collateral. Touching liq_price_updated_at here (no RPC, O(1)) keeps
            # gate 9 (STALE_BLOCK 120s) permanently clear for these positions so attack_refresh
            # never needs to make an Alchemy round-trip just to reset the timestamp.
            if (hf < 1.05 and pos.debt_symbol in STABLECOINS
                    and safe_age(pos.liq_price_breakdown_at, now=_now) < STABLE_DEBT_TOUCH_MAX_AGE_SEC):
                _pos_apply(pos, _stream="pos_touch", liq_price_updated_at=_now)

            # ── CEX proximity + velocity refresh trigger ──────────────────────
            # Goal: ensure liq_price_updated_at is fresh BEFORE oracle confirms,
            # so sniper's STALE_BLOCK (> 120s) never fires on a real opportunity.
            #
            # Per-borrower cooldown via _prox_queued_at: we track when WE enqueued
            # each position, not when breakdown completed. This prevents the flood
            # loop where breakdown takes 200ms but ticks arrive every 50ms — all
            # ticks would see the same stale liq_price_updated_at and re-flood.
            #
            # Velocity bypass: on fast drops (>0.3%/tick) the cooldown tightens to
            # 5s so all positions in the 1.10 zone get refreshed quickly enough to
            # have fresh calldata when the oracle confirms the new price.
            _is_flash = _pct_drop >= 0.003
            _cool = _PROX_COOL_FLASH if _is_flash else _PROX_COOL_NORMAL
            _queued_age = _now - _prox_queued_at.get(borrower, 0.0)
            if _queued_age > _cool:
                if hf < 1.03 or (_is_flash and hf < 1.10):
                    _prox_refresh.append(borrower)
                    _prox_queued_at[borrower] = _now

            # Fast-exit: ~90% of watchlist positions have HF > 1.07 on any given tick.
            # detect_cross (1 lock), hf_cross_cache.get/update (2 locks), hf_det.record_hf
            # are all provably irrelevant when hf >= 1.07:
            #   detect_cross fires only when price <= liq_price (hf <= 1.0) — impossible here.
            #   HF_CROSS fires only on 1.0 crossing — impossible here.
            #   hf_det velocity tracking useful only near attack zone.
            # Recovery cleanup is still performed so tracking stays consistent.
            if hf >= HF_ATTACK_WINDOW + 0.05:
                was_in_window = key in _in_window
                if was_in_window:
                    _window_count[asset] = max(0, _window_count.get(asset, 0) - 1)
                    _in_window.pop(key)
                    # WARM P1 #12: recovery above attack-window is the dominant
                    # orphan source — clear hf_cross_cache here (under was_in_window
                    # guard, preserving FIX-HF2) so _hf_prev/_last_cross_ts stay bounded.
                    hf_cross_cache.clear_borrower(borrower)
                # Sniper targets always have prior window entry; guard eliminates
                # ~N_watchlist lock-acquisitions per tick for non-target borrowers. (Audit30 FIX-HF2)
                if was_in_window and _sniper_cache.is_target(borrower):
                    _sniper_cache.remove_target(borrower)
                    print(f"[HF] sniper target removed: {borrower} HF={hf:.4f} recovered")
                continue  # skip detect_cross, hf_cross_cache (×2 locks), hf_det.record_hf

            # Stage 6C: detect CROSS_DOWN even if price recovered before processing
            crossed = detect_cross(asset, borrower, price, pos.liq_price)

            # Stage 9: HF Cross detection — fires on BOTH price directions
            if HF_CROSS_ENABLED and pos.debt_amount >= MIN_DEBT_USD:
                prev_hf = hf_cross_cache.get_prev_hf(borrower)
                if prev_hf is not None and prev_hf >= 1.0 and hf < 1.0:
                    if not hf_cross_cache.is_cooldown_active(borrower):
                        hf_cross_cache.record_crossing(
                            borrower, asset, hf, prev_hf, pos.liq_price, price,
                        )
                        print(
                            f"[HF_CROSS] borrower={borrower[:10]}... "
                            f"hf={hf:.4f} prev={prev_hf:.4f} asset={asset}"
                        )
                        publish({
                            "type":      HF_CROSS,
                            "borrower":  borrower,
                            "asset":     asset,
                            "hf":        hf,
                            "prev_hf":   prev_hf,
                            "liq_price": pos.liq_price,
                            "price":     price,
                            "timestamp": time.time(),
                        })
                hf_cross_cache.update_hf(borrower, hf)

            # Stage 14: record HF reading for velocity tracking
            if _hf_det is not None:
                try:
                    _hf_det.record_hf(borrower, hf)
                except Exception:
                    pass

            # ПРОБЛЕМА-3 FIX (2026-06-04): ratio check for correlated pairs.
            # USD proxy (hf = price / liq_price) misses cases where the RATIO between
            # collateral and debt changes while USD prices move in parallel — specifically
            # reverse corr pairs (WETH/wstETH, WBTC/tBTC) where wstETH debt appreciation
            # makes the position liquidatable while WETH USD is still above liq_price_usd.
            # Inlined from sniper_gates._corr_ratio_hf to avoid cross-module import.
            if not crossed and hf >= HF_ATTACK_WINDOW and is_correlated_debt_pair(asset, pos.debt_symbol):
                _corr_liq = float(getattr(pos, "corr_ratio_liq", 0.0) or 0.0)
                if _corr_liq > 0:
                    _coll_op = _get_oracle_price(asset) or 0.0
                    _anchor_op = _get_oracle_price(pos.debt_symbol) or 0.0
                    if _coll_op > 0 and _anchor_op > 0:
                        _ratio_hf = (_coll_op / _anchor_op) / _corr_liq
                        if _ratio_hf < HF_ATTACK_WINDOW:
                            crossed = True   # reuse crossed flag to enter candidates block
                            hf = _ratio_hf   # report ratio_hf so sort/log is consistent

            if hf < HF_ATTACK_WINDOW or crossed:
                candidates.append(borrower)
                _cand_hf[borrower] = hf
                last_hf = _in_window.get(key)
                if last_hf is None or abs(hf - last_hf) >= 0.005:
                    if last_hf is None:  # CI-2: new entry → increment per-asset counter
                        _window_count[asset] = _window_count.get(asset, 0) + 1
                    _in_window[key] = hf
                    now = time.time()
                    last_entry_log = _entry_logged_at.get(key, 0.0)
                    is_first_entry = last_hf is None and (now - last_entry_log > _ENTRY_LOG_COOLDOWN)
                    action   = "entered window" if is_first_entry else "window"
                    if is_first_entry:
                        _entry_logged_at[key] = now
                    dist_pct = (1 - hf) * 100
                    in_window_count = _window_count.get(asset, 0)  # CI-2: O(1) lookup
                    print(f"[HF] {asset} {borrower} {action} HF={hf:.4f} ({dist_pct:+.1f}%) @ ${price:,.4f} ({in_window_count} in window)")

        # Flush proximity refresh — no per-asset gate, per-borrower cooldown handles dedup.
        if _prox_refresh:
            _to_prox = _prox_refresh[:20]
            _queue_refresh(_to_prox, priority=_PRIO_HOT)
            print(
                f"[HF] prox-refresh: {asset} {len(_to_prox)} positions "
                f"({'flash' if _pct_drop >= 0.003 else 'proximity'} drop={_pct_drop:.2%} price={price:.2f})"
            )

        # Capture timestamp once — shared for main asset batch AND inline LST batches
        # (Option B: all LST batches in the same WETH tick share this detected_at,
        # so decision_worker sees them as concurrent with WETH, not stale).
        _batch_ts = time.time()

        if candidates:

            # Sort by closeness to the liquidation threshold (|HF - 1.0| ascending).
            # Positions with HF just below 1.0 are freshly liquidatable — full debt,
            # not yet taken by competitors, highest expected profit.
            # Positions with HF just above 1.0 are most at-risk for monitoring.
            # Deeply-underwater positions (HF=0.5) come last — likely stale zombies.
            candidates.sort(key=lambda b: abs(_cand_hf.get(b, 2.0) - 1.0))
            candidates = candidates[:20]  # cap top-20 by proximity — prevents decision_worker starvation

            publish({
                "type":             HF_BATCH,
                "asset":            asset,
                "candidates":       candidates,
                "detected_at":      _batch_ts,
                "price":            price,   # capture detection-time price
                "price_event_time": price_event_time,  # Stage 6B: when price_worker received it
                "source":           source,  # P1: oracle vs cex — used by decision/execution workers
            })

        # ── Option B: process correlated LST positions inline when WETH updates ──
        # price_worker calls _compute_*_usd(silent=True) so no separate PRICE_UPDATE
        # events are published for wstETH/rETH/weETH from the WETH path. Instead we
        # scan them here with the same _batch_ts detected_at — so all 4 batches arrive
        # in decision_worker queue simultaneously and age is measured from the same
        # WETH event moment rather than from sequential hf_worker queue processing.
        # Order: rETH (1 pos) → weETH (6 pos) → wstETH (18 pos) — cheaper first so
        # wstETH's larger scan doesn't push rETH/weETH past TTL in decision_worker.
        if asset == "WETH":
            for _lst_sym in ("rETH", "weETH", "wstETH"):
                _lp = get_price(_lst_sym)
                if not _lp or _lp <= 0:
                    continue

                # Near-scan for LST — reuses per-asset state dicts (keyed by asset)
                _l_prev = _near_scan_prev.get(_lst_sym, _lp)
                _near_scan_prev[_lst_sym] = _lp
                # FIX-3.1: LST не получают собственных PRICE_UPDATE (Option B inline) —
                # crash-окно для них ведём здесь, на каждом WETH-тике.
                try:
                    _crash_record_price(_lst_sym, _lp)
                except Exception:
                    pass
                _l_pct_drop = (_l_prev - _lp) / _l_prev if _l_prev > _lp > 0 else 0.0
                if _lst_sym not in _near_scan_base:
                    _near_scan_base[_lst_sym] = _lp
                _l_base = _near_scan_base[_lst_sym]

                if _l_prev > _lp > 0 and (_l_prev - _lp) / _l_prev >= _NEAR_SCAN_DROP:
                    _lk = f"{_lst_sym}:coll"
                    if _now - _near_scan_last.get(_lk, 0) >= _NEAR_SCAN_COOL:
                        _near_scan_last[_lk] = _now
                        _near_scan_base[_lst_sym] = _lp
                        try:
                            _lc = db.get_admission_candidates_by_collateral(_lst_sym, _lp)
                            if _lc:
                                _add_borrowers_queue(_lc, priority=PRIORITY_HOT)
                                print(f"[HF] admission scan coll: {_lst_sym} (inline WETH) queued {len(_lc)}")
                        except Exception:
                            pass

                if _l_base > 0 and _lp > 0:
                    _l_cumul = (_l_base - _lp) / _l_base
                    if _l_cumul >= _NEAR_CUMULATIVE_DROP:
                        _lk = f"{_lst_sym}:coll:cumul"
                        if _now - _near_scan_last.get(_lk, 0) >= _NEAR_SCAN_COOL:
                            _near_scan_last[_lk] = _now
                            _near_scan_base[_lst_sym] = _lp
                            try:
                                _lc = db.get_admission_candidates_by_collateral(_lst_sym, _lp)
                                if _lc:
                                    _add_borrowers_queue(_lc, priority=PRIORITY_HOT)
                            except Exception:
                                pass

                _l_borrowers = get_nearest(_lst_sym, 5000)
                if not _l_borrowers:
                    continue
                _l_positions = get_positions(_lst_sym)

                # Cleanup zombie _in_window entries for this LST
                for _lkey in [k for k in _in_window if k[0] == _lst_sym]:
                    if _lkey[1] not in _l_positions:
                        _window_count[_lst_sym] = max(0, _window_count.get(_lst_sym, 0) - 1)
                        _in_window.pop(_lkey)
                        if _sniper_cache.is_target(_lkey[1]):
                            _sniper_cache.remove_target(_lkey[1])

                _l_cands: list[str] = []
                _l_cand_hf: dict[str, float] = {}
                _l_prox: list[str] = []
                _l_is_flash = _l_pct_drop >= 0.003
                _l_cool = _PROX_COOL_FLASH if _l_is_flash else _PROX_COOL_NORMAL

                for _lb in _l_borrowers:
                    _lpos = _l_positions.get(_lb)
                    if not _lpos or _lpos.liq_price <= 0 or _lpos.debt_amount < 1.0:
                        continue
                    _lhf = _lp / _lpos.liq_price
                    _lkey = (_lst_sym, _lb)

                    if (_lhf < 1.05 and _lpos.debt_symbol in STABLECOINS
                            and safe_age(_lpos.liq_price_breakdown_at, now=_now) < STABLE_DEBT_TOUCH_MAX_AGE_SEC):
                        _pos_apply(_lpos, _stream="pos_touch", liq_price_updated_at=_now)

                    # Prox-refresh
                    if _now - _prox_queued_at.get(_lb, 0.0) > _l_cool:
                        if _lhf < 1.03 or (_l_is_flash and _lhf < 1.10):
                            _l_prox.append(_lb)
                            _prox_queued_at[_lb] = _now

                    if _lhf >= HF_ATTACK_WINDOW + 0.05:
                        if _lkey in _in_window:
                            _window_count[_lst_sym] = max(0, _window_count.get(_lst_sym, 0) - 1)
                            _in_window.pop(_lkey)
                            if _sniper_cache.is_target(_lb):
                                _sniper_cache.remove_target(_lb)
                        continue

                    _l_cands.append(_lb)
                    _l_cand_hf[_lb] = _lhf
                    _l_last_hf = _in_window.get(_lkey)
                    if _l_last_hf is None or abs(_lhf - _l_last_hf) >= 0.005:
                        if _l_last_hf is None:
                            _window_count[_lst_sym] = _window_count.get(_lst_sym, 0) + 1
                        _in_window[_lkey] = _lhf
                        _l_dist = (1 - _lhf) * 100
                        _l_cnt = _window_count.get(_lst_sym, 0)
                        print(f"[HF] {_lst_sym} {_lb} window HF={_lhf:.4f} ({_l_dist:+.1f}%) @ ${_lp:,.4f} ({_l_cnt} in window)")

                if _l_prox:
                    _queue_refresh(_l_prox[:20], priority=_PRIO_HOT)

                if _l_cands:
                    _l_cands.sort(key=lambda b: abs(_l_cand_hf.get(b, 2.0) - 1.0))
                    _l_cands = _l_cands[:20]  # cap top-20 by proximity — limits decision_worker blocking
                    publish({
                        "type":             HF_BATCH,
                        "asset":            _lst_sym,
                        "candidates":       _l_cands,
                        "detected_at":      _batch_ts,   # P2 #26: shared WETH-tick ts (matches comment :386), not a fresh time.time()
                        "price":            _lp,
                        "price_event_time": price_event_time,
                        "source":           source,
                    })

        # ── Debt-side upside liquidation detection ────────────────────────────
        # Fires when this asset is the DEBT (not collateral) and its price is rising.
        # Example: WBTC collateral + WETH debt — when WETH price rises, HF falls.
        # Detects by comparing current debt price against cached debt_liq_price.
        # Only for non-stablecoin debt (WETH, WBTC) — stablecoins never trigger.
        if asset not in STABLECOINS:
            debt_positions = get_positions_by_debt(asset)

            if debt_positions:
                _to_refresh: list[str] = []

                for borrower, pos in debt_positions.items():
                    if not pos or pos.debt_liq_price <= 0:
                        continue
                    if pos.debt_amount < 1.0:
                        continue

                    _coll_sym = getattr(pos, "collateral_symbol", "") or COLLATERAL_WHITELIST.get(
                        pos.collateral_asset, {}
                    ).get("symbol")
                    if _coll_sym and is_correlated_debt_pair(_coll_sym, asset):
                        continue

                    # debt_hf = debt_liq_price / current_debt_price
                    # < 1.0  → already liquidatable (debt price exceeded threshold)
                    # < HF_ATTACK_WINDOW → approaching liquidation from debt side
                    debt_hf = compute_debt_hf(pos, price)

                    if debt_hf >= HF_ATTACK_WINDOW + 0.05:
                        continue  # safe — skip

                    # Queue for immediate position refresh to update stale liq_price.
                    # position_breakdown_worker will fetch fresh on-chain HF that
                    # correctly reflects the new debt price.
                    _to_refresh.append(borrower)

                    # FIX-DEBT-PHANTOM (2026-07-04): свежий getUserAccountData говорит
                    # HF>=1.02, а debt_hf по кэшированному debt_liq_price — <1.0?
                    # Противоречие >=2% означает протухший порог (0x2C48A579: 38 фантомных
                    # CROSS_UP_DEBT за день по debt_liq с мёртвого breakdown'а). Aave —
                    # ground truth: скипаем crossing, refresh выше уже поставлен в HOT.
                    _oc_hf_ds = getattr(pos, "onchain_hf", 0.0) or 0.0
                    _oc_at_ds = getattr(pos, "onchain_hf_at", 0.0) or 0.0
                    if (debt_hf < 1.0 and _oc_hf_ds >= 1.02
                            and (time.time() - _oc_at_ds) < 30.0):
                        continue

                    # If already liquidatable (debt_hf < 1.0): fire HF_CROSS to trigger
                    # immediate execution via hf_cross_worker — same path as collateral-
                    # side crossings, no changes to decision/execution workers needed.
                    crossed_up = detect_cross(
                        asset,
                        borrower,
                        price,
                        pos.debt_liq_price,
                        direction="up",
                        trigger="CROSS_UP_DEBT",
                        metadata={
                            "collateral_symbol": _coll_sym,
                            "debt_symbol": asset,
                        },
                    )

                    predictive_threshold = getattr(config, "PREDICTIVE_HF_THRESHOLD", 1.02)
                    if (
                        1.0 <= debt_hf < predictive_threshold
                        and pos.pre_calldata
                        and pos.pre_dtc_wei > 0
                    ):
                        try:
                            _predictive_add(PredictiveOpportunity(
                                borrower=borrower,
                                asset=asset,
                                collateral_asset=pos.collateral_asset,
                                debt_asset=pos.debt_asset,
                                collateral_symbol=_coll_sym or pos.collateral_symbol,
                                debt_symbol=pos.debt_symbol,
                                expected_profit=pos.pre_profit,
                                score=80,
                                debt_to_cover_wei=pos.pre_dtc_wei,
                                debt_to_cover_usd=pos.debt_amount,
                                swap_path=pos.pre_swap_path or b"",
                                prepared_calldata=pos.pre_calldata,
                                trigger_price=get_debt_trigger_price(pos),
                                liq_price=pos.debt_liq_price,
                                liq_bonus=pos.liq_bonus,
                                min_profit_wei=pos.pre_mp_wei,
                                attack_mode=True,
                                direction="up",
                            ))
                        except Exception:
                            pass

                    if HF_CROSS_ENABLED and debt_hf < 1.0 and pos.debt_amount >= MIN_DEBT_USD:
                        if _coll_sym:
                            _coll_price = get_price(_coll_sym) or 0.0
                            if _coll_price > 0 and not hf_cross_cache.is_cooldown_active(borrower):
                                # Audit41 BUG-C10: read actual prev_hf before overwriting (was hardcoded 1.01)
                                _d_prev = hf_cross_cache.get_prev_hf(borrower)
                                _d_prev_hf = _d_prev if (_d_prev is not None and _d_prev >= 1.0) else 1.01
                                hf_cross_cache.record_crossing(
                                    borrower, _coll_sym, debt_hf, _d_prev_hf,
                                    pos.liq_price, _coll_price,
                                    trigger="debt_side",
                                    debt_symbol=asset,
                                    debt_liq_price=pos.debt_liq_price,
                                    debt_price=price,
                                )
                                hf_cross_cache.update_hf(borrower, debt_hf)
                                publish({
                                    "type":      HF_CROSS,
                                    "borrower":  borrower,
                                    "asset":     _coll_sym,   # collateral symbol: hf_cross_worker looks up position by this
                                    "hf":        debt_hf,
                                    "prev_hf":   _d_prev_hf,
                                    "liq_price": pos.liq_price,
                                    "price":     _coll_price,
                                    "timestamp": time.time(),
                                    "trigger":   "debt_side",  # audit trail
                                    "debt_symbol": asset,
                                    "debt_price": price,
                                    "debt_liq_price": pos.debt_liq_price,
                                    "crossed_up": crossed_up,
                                })
                                print(
                                    f"[HF_DEBT] {asset}↑ {borrower[:10]}... "
                                    f"collateral={_coll_sym} debt_hf={debt_hf:.4f} "
                                    f"debt_liq=${pos.debt_liq_price:,.2f} current=${price:,.2f}"
                                )
                                if _notifier:
                                    try:
                                        _notifier.notify_hf_debt_cross(
                                            borrower, asset, _coll_sym,
                                            debt_hf, pos.debt_liq_price, price,
                                        )
                                    except Exception:
                                        pass

                if _to_refresh:
                    _queue_refresh(_to_refresh, priority=_PRIO_HOT)
