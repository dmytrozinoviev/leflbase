"""
Position Refresh Worker — tiered refresh by HF proximity.

Watchlist redesign (2026-05-27) — maintain / observe split:

HOT        (HF < 1.02):        every _REFRESH_HOT_SEC  (30 s) → breakdown (PRIORITY_HOT)
MAINTAINED (HF 1.02–1.10):     every _REFRESH_WARM_SEC (70 s) → breakdown (PRIORITY_WARM)
OBSERVATION(HF 1.10–1.30):     every OBSERVATION_REVALIDATE_SEC (30 min) → hf_batch (cheap HF)

MAINTAINED positions keep a fresh liq_price + presign via breakdown. OBSERVATION
positions are NOT re-broken-down: their cached liq_price is the in-memory window-
detection baseline (HF = price / liq_price, computed free every tick by hf_worker),
and only drifts via accrual (slow) / composition (Aave events). They are revalidated
cheaply through hf_batch (Multicall3, 20 per aggregate3) every 30 min, which promotes
them to breakdown only if HF crosses below 1.10.

Why: re-running breakdown on the whole HF<1.30 watchlist (~4400 positions) saturated
the queue (p95 liq_price age 7.3h, 2026-05-27 audit). Positions 13–27% from liquidation
can't reach the fire window inside a refresh cycle (no sudden ETH >10% drops), so a fresh
liq_price for them is wasted work. Fire precision comes from the live oracle gate, not
liq_price cadence — observation loses nothing.

Deep scan routes through hf_batch (cheap HF filter) instead of flooding breakdown.

A PriorityQueue in positions_queue ensures hot positions jump ahead of any
cold backlog — even if a cold bulk-queue is in progress.
"""

import time

from queues.positions_queue import add_addresses, PRIORITY_HOT, PRIORITY_WARM, PRIORITY_COLD
from queues.borrowers_queue import (
    add_borrowers,
    PRIORITY_COLD,
    # Explicit alias: positions_queue exports its own PRIORITY_WARM with the same value,
    # and the star-ish import above would silently supply that one to a borrowers_queue
    # call. Same int today, but they are different queues' contracts.
    PRIORITY_WARM as BORROWERS_PRIORITY_WARM,
)
from config import OBSERVATION_REVALIDATE_SEC
from cache.watchlist_cache import watchlist_by_asset, snapshot_debt_side
from cache.position_cache import safe_age
from cache.price_cache import get_price
from services.aave_hf_fetcher import AaveHFFetcher
from services.rpc_cold_pool import (
    get_cold_w3 as _get_cold_w3,
    on_cold_429 as _on_cold_429,
    mark_cold_ok as _mark_cold_ok,
)
from services.borrow_scanner import pop_new_borrowers_count
from workers.position_breakdown_worker import pop_inactive_count, clear_inactive_seen
from workers.decision_worker import pop_attack_count
from core.kill_switch import KILL_EVENT

import config
import db.database as db

# ── Tiered refresh intervals ──────────────────────────────────────────────────
_REFRESH_HOT_SEC  = 30     # HF < 1.02 — breakdown every 30 s
_REFRESH_WARM_SEC = 70     # MAINTAINED HF 1.02–1.10 — breakdown every 70 s (was 90;
                           # 90s + breakdown queue wait could exceed LIQ_PRICE_MAX_AGE_SEC=120s
                           # during cascades with large HOT overflow; 70s gives 50s margin)
_REFRESH_COLD_SEC = OBSERVATION_REVALIDATE_SEC   # OBSERVATION HF 1.10–1.30 — hf_batch every 30 min

# HF thresholds separating tiers.
# _HF_WARM lowered 1.15→1.03 (2026-05-27 watchlist redesign), raised 1.03→1.10 (2026-06-04):
# cascade analysis showed missed positions at HF 1.058-1.059 (WETH -5.5%). Raising to 1.10
# ensures presigned TX exists for positions within ~9% of liquidation → Phase 0 at T=9ms
# instead of Phase 2 at T=650ms. Load: 652/70s = 9.3 pos/s, 4 workers capacity = 12 pos/s.
_HF_HOT  = 1.02
_HF_WARM = 1.10

# Deep scan all active DB borrowers every 2 hours
_DEEP_SCAN_INTERVAL = 7200
# First deep scan this long after boot (lets prices/RPC settle), instead of waiting a
# full _DEEP_SCAN_INTERVAL — closes the post-restart broad-base coverage gap.
_DEEP_SCAN_BOOT_DELAY_SEC = 120

# FIX-COVERAGE-RESURRECT (2026-08-02): sweep interval for inactive (repaid) borrowers.
# See config.py for the measurement that motivated it. Runs on its own timer so it never
# competes with the 2h deep scan for the same tick.
_RESURRECT_INTERVAL = config.RESURRECT_SCAN_INTERVAL_SEC
# First sweep shortly after boot for the same reason as _DEEP_SCAN_BOOT_DELAY_SEC, but
# offset so a restart does not fire the deep scan and the resurrect sweep back-to-back
# into the shared 2 req/s cold slot.
_RESURRECT_BOOT_DELAY_SEC = 300

# Fast-track window: pick up recently-added DB borrowers
_FAST_TRACK_WINDOW = 700   # slightly longer than _REFRESH_COLD_SEC (600s)

# Main loop tick — checks tiers every 10 s; keeps hot latency ≤ 10s overhead
_LOOP_TICK_SEC = 10

# Max HOT positions per cycle.
# Prevents queue overflow when many positions have stale liq_price (HF < 1.02 in model
# but > 1.0 on-chain). 3 breakdown workers × ~3 pos/s = ~9 pos/s throughput.
# 100 × (1/9) ≈ 11s to drain — safely within the 30s window.
# Positions are sorted descending by HF (reverse=True) so we always refresh the FRESHEST
# liquidatable ones (HF=0.99) before deeply-underwater zombies (HF=0.5).
_HOT_MAX = 100


def _classify_watchlist() -> tuple[list, list, list, dict, int]:
    """
    Iterate all watchlist positions and split into hot/warm/cold tiers.
    Returns (hot, warm, cold, hf_map, n_zombie) where hf_map[borrower] = computed HF
    and n_zombie = positions with debt < $1 demoted to COLD for eviction.

    Takes a snapshot of each dict before iterating to avoid
    RuntimeError from concurrent modifications by position_breakdown_worker.
    """
    hot:     list[str] = []
    warm:    list[str] = []
    cold:    list[str] = []
    hf_map:  dict[str, float] = {}
    n_zombie: int = 0

    for asset in list(watchlist_by_asset):           # snapshot asset keys
        positions = watchlist_by_asset.get(asset)
        if not positions:
            continue
        price = get_price(asset) or 0.0
        for borrower, pos in list(positions.items()):  # snapshot inner dict
            try:
                if price > 0 and pos.liq_price > 0:
                    hf = price / pos.liq_price
                else:
                    hf = 2.0   # unknown → cold
            except Exception:
                hf = 2.0
            hf_map[borrower] = hf

            # P4 zombie filter: positions with dust/zero debt can't be liquidated.
            # Don't let them steal HOT/WARM refresh budget — demote to COLD so
            # position_breakdown_worker picks them up and evicts them within ~600s.
            if pos.debt_amount < 1.0:
                cold.append(borrower)
                n_zombie += 1
                continue

            if hf < _HF_HOT:
                hot.append(borrower)
            elif hf < _HF_WARM:
                warm.append(borrower)
            else:
                cold.append(borrower)

    # B1 fix: classify debt-side positions by debt_hf, not always COLD.
    # Before: all debt-side borrowers got hf_map=2.0 → COLD (600s refresh).
    # After: debt_hf = debt_liq_price / debt_price → correct tier.
    # Borrowers in both indices get a tier upgrade if debt-side urgency is higher.
    _seen = set(hot + warm + cold)
    for debt_symbol, positions in snapshot_debt_side().items():
        debt_price = get_price(debt_symbol) or 0.0
        for borrower, pos in positions.items():
            debt_liq = getattr(pos, "debt_liq_price", 0.0)
            if debt_price > 0 and debt_liq > 0:
                debt_hf = debt_liq / debt_price
            else:
                debt_hf = 2.0

            if borrower in _seen:
                # Already classified via collateral-side — upgrade tier if debt urgency is higher.
                current_hf = hf_map.get(borrower, 2.0)
                if debt_hf < current_hf:
                    hf_map[borrower] = debt_hf
                    if debt_hf < _HF_HOT and borrower not in set(hot):
                        hot.append(borrower)
                    elif debt_hf < _HF_WARM and borrower not in set(hot) and borrower not in set(warm):
                        warm.append(borrower)
                continue

            hf_map[borrower] = debt_hf
            if debt_hf < _HF_HOT:
                hot.append(borrower)
            elif debt_hf < _HF_WARM:
                warm.append(borrower)
            else:
                cold.append(borrower)
            _seen.add(borrower)

    return hot, warm, cold, hf_map, n_zombie


def _resurrect_scan() -> tuple[int, int, float, int]:
    """FIX-COVERAGE-RESURRECT (2026-08-02): probe a slice of inactive borrowers.

    Returns (probed, resurrected, resurrected_debt_usd, dust_skipped).

    Why a direct probe instead of just queueing them into hf_batch: hf_batch calls
    upsert_borrower() unconditionally, and upsert sets is_active=1. Feeding it the whole
    inactive slice would re-activate ~161k dead rows, flood the watchlist, and leave
    position_breakdown_worker to mark them inactive again next cycle — a churn loop.
    AaveHFFetcher.fetch_batch() already drops accounts with totalDebtBase == 0, so
    probing here and forwarding only the survivors means a row is re-activated exactly
    when it genuinely holds debt again.
    """
    candidates = db.get_resurrection_candidates(config.RESURRECT_SCAN_BATCH)
    if not candidates:
        return 0, 0, 0.0, 0

    w3 = _get_cold_w3()
    fetcher = AaveHFFetcher(w3)
    revived: list[str] = []
    revived_debt = 0.0
    probed: list[str] = []
    dust = 0
    chunk = max(1, int(config.RESURRECT_PROBE_CHUNK))

    for i in range(0, len(candidates), chunk):
        if KILL_EVENT.is_set():
            break
        batch = candidates[i:i + chunk]
        try:
            # fetch_batch acquires the shared 2 req/s cold slot internally.
            accounts = fetcher.fetch_batch(batch)
            _mark_cold_ok()
        except Exception as e:
            # Same rotation contract as hf_batch_worker: 429/malformed re-raise from
            # fetch_batch, so hand them to the pool and rebuild the fetcher.
            if _on_cold_429(e):
                w3 = _get_cold_w3()
                fetcher = AaveHFFetcher(w3)
                print(f"[RESURRECT] provider rotated → {w3.provider.endpoint_uri}")
            else:
                print(f"[RESURRECT] probe error: {e}")
            # Do NOT stamp this batch — an RPC failure is not evidence the row is dead,
            # and stamping would rotate it to the back for a full sweep.
            continue

        probed.extend(batch)
        for acc in accounts:
            # fetch_batch drops only EXACTLY-zero debt, so dust survives it. Re-admitting
            # dust re-opens the very evict→re-queue→evict loop the C2 fix closed — see
            # config.RESURRECT_MIN_DEBT_USD for the measurement. Dust is still stamped
            # below: we got our answer, it just is not worth resurrecting.
            _debt = float(acc.get("debt_usd") or 0.0)
            if _debt < config.RESURRECT_MIN_DEBT_USD:
                dust += 1
                continue
            revived.append(acc["address"])
            revived_debt += _debt

    # Route through hf_batch like the deep scan does: it re-measures HF, upserts
    # (flipping is_active=1) and promotes below HF_WATCHLIST_THRESHOLD to breakdown.
    #
    # PRIORITY_WARM, not COLD, deliberately. COLD is dropped wholesale above
    # _BACKPRESSURE_THRESHOLD=5000, and the 2h deep scan queues 10000 at once — observed
    # 2026-08-02 on the first live sweep: the deep scan ran at 07:55:53, the sweep at
    # 08:01:48 added 1971 revived borrowers at COLD, and the entire batch was discarded
    # while the cursor still advanced, so those rows would not be re-probed for a full
    # ~40h sweep. These are on-chain-CONFIRMED debt holders, strictly more valuable than
    # the deep scan's speculative re-measurement of rows it already has an HF for.
    accepted = add_borrowers(revived, priority=BORROWERS_PRIORITY_WARM) if revived else 0

    # Stamp only what we can account for. If the enqueue was still dropped (hard cap),
    # leave the revived rows unstamped so the next cycle retries them — recording work
    # as done when its result was thrown away is how a sweep silently accomplishes
    # nothing. Dead rows are always stamped: for them the probe IS the result.
    if revived and accepted == 0:
        _revived_set = set(revived)
        db.mark_resurrect_checked([a for a in probed if a not in _revived_set])
        print(
            f"[RESURRECT] backpressure dropped {len(revived)} revived borrowers — "
            f"left unstamped for retry next cycle"
        )
    else:
        db.mark_resurrect_checked(probed)

    return len(probed), len(revived), revived_debt, dust


def position_refresh_worker():

    print(
        f"[REFRESH] worker started — tiered: "
        f"hot(HF<{_HF_HOT})→{_REFRESH_HOT_SEC}s  "
        f"warm(HF<{_HF_WARM})→{_REFRESH_WARM_SEC}s  "
        f"cold→{_REFRESH_COLD_SEC}s  |  "
        f"deep scan every {_DEEP_SCAN_INTERVAL}s"
    )

    _last_hot  = 0.0
    _last_warm = 0.0
    _last_cold = 0.0
    # First deep scan ~_DEEP_SCAN_BOOT_DELAY_SEC after boot, NOT +_DEEP_SCAN_INTERVAL (2h).
    # FIX 2026-06-19: the old `_last_deep = time.time()` deferred the first full-base scan
    # a full 2h after every restart, on the assumption "main.py bootstrap already did it" —
    # but bootstrap_watchlist() only queues the warm-start watchlist snapshot + top-500
    # critical (last_hf<1.05) and explicitly DEFERS the broad active base to this worker
    # ("cold scan deferred to refresh_worker"). So after each restart the broad near-liq
    # tail (and the never-scanned NULL backlog) waited up to 2h to be (re)discovered.
    # A short boot delay lets prices/RPC settle, then the stalest-first deep scan runs.
    _last_deep = time.time() - _DEEP_SCAN_INTERVAL + _DEEP_SCAN_BOOT_DELAY_SEC
    # FIX-COVERAGE-RESURRECT (2026-08-02) — same boot-delay reasoning, later offset.
    _last_resurrect = time.time() - _RESURRECT_INTERVAL + _RESURRECT_BOOT_DELAY_SEC

    while not KILL_EVENT.is_set():

        KILL_EVENT.wait(timeout=_LOOP_TICK_SEC)
        if KILL_EVENT.is_set():
            break

        try:
            now = time.time()

            # ── Deep scan: re-queue ALL active DB borrowers (every 2h) ───────
            if now - _last_deep >= _DEEP_SCAN_INTERVAL:
                _last_deep = now
                try:
                    # Asset-aware deep scan (2026-05-29 RPC free-pool drain fix): skip the
                    # deeply-safe ETH/BTC over-collateralized base (HF≥2.0) — re-scanning it
                    # every 2h is wasted RPC and its burst overflows arb1 onto the free pool.
                    # Per-asset HF threshold: narrow for ETH/BTC/LST, wide for volatile alts.
                    all_active = db.get_deep_scan_borrowers(limit=10000)  # F17a: cap deep_scan
                    if all_active:
                        # Route through hf_batch (cheap Multicall3 HF) instead of flooding
                        # breakdown directly. hf_batch refreshes last_hf + price baseline for
                        # the whole universe and only promotes HF<1.03 (or new) to breakdown.
                        add_borrowers(all_active, priority=PRIORITY_COLD)
                        print(f"[REFRESH] deep scan: queued {len(all_active)} active borrowers → hf_batch (asset-aware HF gate)")
                except Exception as e:
                    print(f"[REFRESH] deep scan error: {e}")
                # BUG-64-2: clear inactive dedup guard between deep scans so
                # re-activated borrowers (new loan after repay) can be marked
                # inactive again in the next cycle.
                clear_inactive_seen()

            # ── Resurrection sweep: re-check INACTIVE borrowers (every 1h) ────
            # Without this, mark_borrower_inactive() is a one-way door: a borrower who
            # repays is dropped from get_deep_scan_borrowers() forever and is invisible
            # when they re-borrow. Cost is bounded by RESURRECT_SCAN_BATCH per cycle.
            if (config.RESURRECT_SCAN_ENABLED
                    and now - _last_resurrect >= _RESURRECT_INTERVAL):
                _last_resurrect = now
                try:
                    _probed, _revived, _debt, _dust = _resurrect_scan()
                    if _probed:
                        print(
                            f"[RESURRECT] swept {_probed} inactive borrowers → "
                            f"{_revived} re-activated (${_debt:,.0f} live debt), "
                            f"{_dust} dust skipped (<${config.RESURRECT_MIN_DEBT_USD:.0f})"
                        )
                except Exception as e:
                    print(f"[RESURRECT] sweep error: {e}")

            # ── Classify watchlist positions into tiers ───────────────────────
            hot, warm, cold, hf_map, n_zombie = _classify_watchlist()

            # ── HOT tier: every 30s — capped at _HOT_MAX, freshest first ────
            if hot and (now - _last_hot >= _REFRESH_HOT_SEC):
                _last_hot = now
                # Sort descending by HF (0.99 → 0.5): freshly-crossed positions first.
                # Deeply-underwater positions (zombie/multi-collateral) stay in warm/cold.
                top_hot = sorted(hot, key=lambda b: hf_map.get(b, 0.0), reverse=True)
                _hot_q = top_hot[:_HOT_MAX]
                add_addresses(_hot_q, priority=PRIORITY_HOT)
                # F17: overflow HOT (rank _HOT_MAX+) не должен застревать на 30s HOT-цикл.
                # WARM-приоритет: при backpressure positions_queue дропнется раньше HOT, но в
                # норме получит breakdown быстрее, чем 30-мин OBSERVATION. Cap ещё ≤100 —
                # защита от re-flood breakdown в каскаде 200+ HOT (режим редизайна 2026-05-27);
                # глубже rank 200 добирает attack_window_refresh (HF<1.30, ~10s).
                _hot_overflow = top_hot[_HOT_MAX:_HOT_MAX * 2]
                if _hot_overflow:
                    add_addresses(_hot_overflow, priority=PRIORITY_WARM)
                _cap_str = f"/{len(hot)} capped" if len(hot) > _HOT_MAX else ""
                _ov_str = f" overflow→WARM={len(_hot_overflow)}" if _hot_overflow else ""
                print(f"[REFRESH] HOT: {len(_hot_q)}{_cap_str}{_ov_str} positions queued (HF<{_HF_HOT})")

            # ── Near-liquidation accelerated refresh for HOT positions ───────
            # Positions at HF < 1.005 (deepest in attack window) need fresher
            # liq_price than the 30s HOT cycle alone can guarantee. Re-queue if
            # liq_price_updated_at > 20s — ensures breakdown data stays ≤30s stale
            # for positions closest to execution threshold.
            # NB: This is time-based, NOT price-drift detection. Position.__slots__
            # does not store breakdown_price, so true drift comparison is not possible.
            # The 30s HOT timer and oracle gate provide the primary safety net.
            # This runs every tick (independent of _last_hot timer) to cover HOT
            # overflow positions (51+) that the capped HOT timer may have skipped.
            _drift_refresh: list[str] = []
            for _asset in list(watchlist_by_asset):
                _positions = watchlist_by_asset.get(_asset)
                if not _positions:
                    continue
                for _bor, _pos in list(_positions.items()):
                    if hf_map.get(_bor, 2.0) >= _HF_HOT:
                        continue  # only HOT positions need this
                    _age = safe_age(_pos.liq_price_updated_at, now=now)
                    if _age == float('inf'):
                        continue  # no baseline yet
                    # Tight zone HF<1.005: refresh every 20s — closest to execution
                    # Wider zone HF<1.015: refresh every 60s — catches positions whose
                    # stale liq_price makes them appear just outside the 1.005 boundary
                    # when the real on-chain HF is already <1.001 (interest accrual drift).
                    if (_age > 20.0 and hf_map.get(_bor, 2.0) < 1.005) or \
                       (_age > 60.0 and hf_map.get(_bor, 2.0) < 1.015):
                        _drift_refresh.append(_bor)
            if _drift_refresh:
                add_addresses(_drift_refresh, priority=PRIORITY_HOT)
                print(f"[REFRESH] near-liq accel: {len(_drift_refresh)} HOT positions re-queued (HF<1.005, liq_price age>20s)")

            # ── WARM tier: every 120s — fast-track + stats ───────────────────
            if now - _last_warm >= _REFRESH_WARM_SEC:
                _last_warm = now

                # Fast-track: pick up borrowers recently added to DB
                try:
                    new_in_db = db.get_recently_added_borrowers(_FAST_TRACK_WINDOW)
                    if new_in_db:
                        add_addresses(new_in_db, priority=PRIORITY_WARM)
                        print(f"[REFRESH] fast-track: queued {len(new_in_db)} new borrowers from DB")
                except Exception as e:
                    print(f"[REFRESH] fast-track error: {e}")

                if warm:
                    add_addresses(warm, priority=PRIORITY_WARM)

                # HF sub-buckets for stats log
                n_liq    = sum(1 for b in hot if hf_map.get(b, 2.0) < 1.0)
                n_attack = sum(1 for b in hot if 1.0 <= hf_map.get(b, 2.0) < 1.01)
                n_window = sum(1 for b in hot if 1.01 <= hf_map.get(b, 2.0) < _HF_HOT)

                new_borrowers            = pop_new_borrowers_count()
                n_repaid, n_liquidated   = pop_inactive_count()
                inactive_total           = n_repaid + n_liquidated
                inactive_str = (
                    f"{inactive_total} (repaid={n_repaid} liq={n_liquidated})"
                    if inactive_total else "0"
                )
                attacks = pop_attack_count()
                execs   = 0

                _zombie_str = f" zombie={n_zombie}" if n_zombie else ""
                # FIX-6: ready(<1.0) computed from cached liq_price which may be stale.
                # Counter is approximate — real HF checked by sniper oracle gate.
                print(
                    f"[REFRESH] watchlist={len(hot)+len(warm)+len(cold)} "
                    f"hot={len(hot)} warm={len(warm)} cold={len(cold)}{_zombie_str} | "
                    f"window(<{_HF_HOT})={n_window} attack(<1.01)={n_attack} ready(<1.0)≈{n_liq} | "
                    f"new={new_borrowers} inactive={inactive_str} | "
                    f"attacks={attacks} exec={execs}"
                )

            # ── OBSERVATION tier (HF 1.03–1.30): every 30 min via hf_batch ───────
            # NOT breakdown. hf_batch revalidates on-chain HF cheaply (Multicall3),
            # refreshes the last_hf + price baseline, and promotes to breakdown only if
            # HF dropped below 1.03. This is the core fix: the 1.03–1.30 bulk no longer
            # re-runs full breakdown every cycle (which saturated the queue, p95 7.3h).
            # Window entry for these positions is detected in-memory for free by hf_worker.
            if cold and (now - _last_cold >= _REFRESH_COLD_SEC):
                _last_cold = now
                add_borrowers(cold, priority=PRIORITY_COLD)
                # No separate log — stats already printed on warm cycle

        except Exception as e:
            print(f"[REFRESH] tick error (worker continues): {e}")
