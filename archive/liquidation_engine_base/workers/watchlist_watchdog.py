"""
Watchlist Watchdog — Stage 5 (Self-Healing Architecture).

Monitors the health of watchlist_cache and triggers emergency refreshes
if positions become dangerously stale (past WATCHLIST_MAX_AGE_SEC threshold).

The watchdog complements the regular refresh cycle by detecting cases where:
  1. position_refresh_worker is slow or stuck.
  2. positions were added to watchlist but never had their age tracked.
  3. Drift exceeds safe threshold for positions near HF=1.0.

Self-healing:
  - If stale positions exceed WATCHDOG_STALE_ALERT threshold → log warning.
  - Queue stale positions immediately for position_breakdown_worker.
  - Never pauses the engine — works as an additional safety layer.

Check interval: WATCHDOG_CHECK_SEC (default 120s).
"""

import time

from queues.positions_queue import add_addresses, PRIORITY_HOT, PRIORITY_WARM
from cache.watchlist_cache import snapshot, snapshot_debt_side
from cache.position_cache import safe_age
from cache.price_cache import get_price as _get_price
from analysis.watchlist_health_monitor import (
    get_stale_positions,
    get_health_stats,
    touch_position,
    touch_position_spread,
)
from core.kill_switch import KILL_EVENT
from config import WATCHDOG_CHECK_SEC, WATCHLIST_MAX_AGE_SEC

# Fraction of watchlist that is stale before logging a warning.
# HOT=0 stale (all stale are COLD/WARM) → low actual risk, don't spam logs.
# Only warn if majority is stale OR any HOT positions are stale.
_STALE_WARNING_FRACTION = 0.50  # warn if > 50% stale (was 20% — too noisy)
_LIQ_PRICE_GATE_SEC = 120.0     # mirrors sniper_loop.LIQ_PRICE_MAX_AGE_SEC


def _fmt_age_stats(ages: list[float]) -> str:
    if not ages:
        return "n=0"
    ordered = sorted(max(0.0, a) for a in ages)
    p95_idx = min(len(ordered) - 1, int(len(ordered) * 0.95))
    gate_stale = sum(1 for a in ordered if a > _LIQ_PRICE_GATE_SEC)
    return (
        f"n={len(ordered)} p95={ordered[p95_idx]:.0f}s "
        f"max={ordered[-1]:.0f}s gate_stale>{_LIQ_PRICE_GATE_SEC:.0f}s={gate_stale}"
    )


def watchlist_watchdog():
    """
    Background worker: monitors watchlist freshness, triggers emergency refreshes.
    """
    print(f"[WATCHDOG] started — check interval {WATCHDOG_CHECK_SEC}s")

    # BUG-IMPL-6: track HOT stale borrowers across cycles to detect persistent stale.
    # If a borrower is HOT stale in two consecutive cycles (>240s), breakdown is likely
    # failing silently (RPC 429, timeout) — escalate to CRITICAL log.
    _hot_stale_prev: set[str] = set()

    # F16: throttle CRITICAL re-alert. Watchdog крутится раз в WATCHDOG_CHECK_SEC (120s),
    # поэтому при многочасовом сбое breakdown CRITICAL печатался каждые 120s (~30/час) одним
    # и тем же набором. Re-alert только при смене persistent-set ИЛИ раз в _CRITICAL_REALERT_SEC.
    _last_critical_set: frozenset = frozenset()
    _last_critical_ts: float = 0.0
    _CRITICAL_REALERT_SEC = 600.0   # повторять не чаще раза в 10 мин, если set не изменился

    # Prime the health monitor with all positions already in watchlist at startup.
    # Use spread timestamps (random offset up to 75% of max age) instead of touch_position(now)
    # to avoid thundering herd: all positions becoming stale simultaneously after 900s,
    # causing WATCHDOG to queue 300+ emergency refreshes at once every 15 minutes.
    _spread = WATCHLIST_MAX_AGE_SEC * 0.75  # spread over [0, 675s] — none start stale
    for positions in snapshot().values():
        for borrower in positions:
            touch_position_spread(borrower, _spread)
    # Also prime debt-side positions (watchlist_by_debt_asset)
    for positions in snapshot_debt_side().values():
        for borrower in positions:
            touch_position_spread(borrower, _spread)

    while not KILL_EVENT.is_set():

        KILL_EVENT.wait(timeout=WATCHDOG_CHECK_SEC)
        if KILL_EVENT.is_set():
            break

        try:
            stats = get_health_stats()

            if stats["total"] == 0:
                continue

            # Take lock-safe snapshots ONCE per cycle and reuse everywhere below.
            # Raw iteration over watchlist_by_asset / watchlist_by_debt_asset can raise
            # RuntimeError ("dictionary changed size during iteration") when breakdown adds
            # a collateral key or eviction pops the last borrower in a debt-symbol bucket
            # (debt-side outer dict SHRINKS on every eviction) — aborting the whole cycle.
            # The 120s cadence makes the snapshot cost (2 copies) entirely acceptable.
            _wl_snap = snapshot()
            _wl_debt_snap = snapshot_debt_side()

            # Build current watchlist set once — reused for stale/drift/cleanup.
            # Include both collateral-side and debt-side positions.
            tracked: set[str] = set()
            for positions in _wl_snap.values():
                tracked.update(positions.keys())
            for positions in _wl_debt_snap.values():
                tracked.update(positions.keys())

            # Stale fraction relative to current watchlist only.
            # health_monitor accumulates all ever-touched borrowers (including
            # those that left the watchlist), so stats["total"] > len(tracked).
            # Using stats["total"] as denominator inflates the stale percentage.
            stale = get_stale_positions()
            stale_in_watchlist = sum(1 for b in stale if b in tracked)
            stale_frac = stale_in_watchlist / max(len(tracked), 1)

            # Log regular health status (Audit26 Fix-W3: total/stale relative to current watchlist)
            print(
                f"[WATCHDOG] health: total={len(tracked)} "
                f"stale={stale_in_watchlist} ({stale_frac:.0%}) "
                f"avg_age={stats['avg_age_sec']:.0f}s"
            )

            # Direct liq_price freshness by execution tier. This is the metric that
            # matters for sniper_loop gate 9: HOT/WARM positions with liq_price age
            # >120s can be accurate-blocked and miss a liquidation window.
            _now = time.time()
            _tier_age: dict[str, tuple[str, float]] = {}

            def _set_age(_borrower: str, _tier: str, _age: float) -> None:
                _cur = _tier_age.get(_borrower)
                if _cur is None or (_cur[0] == "warm" and _tier == "hot") or _age > _cur[1]:
                    _tier_age[_borrower] = (_tier, _age)

            for _asset, _positions in _wl_snap.items():
                _price = _get_price(_asset) or 0.0
                if _price <= 0:
                    continue
                for _b, _pos in _positions.items():
                    _liq = getattr(_pos, "liq_price", 0.0) or 0.0
                    if _liq <= 0:
                        continue
                    _hf = _price / _liq
                    _age = safe_age(getattr(_pos, "liq_price_updated_at", 0.0), now=_now, never=0.0)
                    if _hf < 1.02:
                        _set_age(_b, "hot", _age)
                    elif _hf < 1.30:
                        _set_age(_b, "warm", _age)

            for _dsym, _positions in _wl_debt_snap.items():
                _dprice = _get_price(_dsym) or 0.0
                if _dprice <= 0:
                    continue
                for _b, _pos in _positions.items():
                    _dliq = getattr(_pos, "debt_liq_price", 0.0) or 0.0
                    if _dliq <= 0:
                        continue
                    _ratio = _dprice / _dliq
                    _age = safe_age(getattr(_pos, "liq_price_updated_at", 0.0), now=_now, never=0.0)
                    if _ratio > 0.98:
                        _set_age(_b, "hot", _age)
                    elif _ratio > (1.0 / 1.30):
                        _set_age(_b, "warm", _age)

            _hot_ages = [_age for _tier, _age in _tier_age.values() if _tier == "hot"]
            _warm_ages = [_age for _tier, _age in _tier_age.values() if _tier == "warm"]
            print(
                f"[WATCHDOG] liq_age: HOT {_fmt_age_stats(_hot_ages)} | "
                f"WARM {_fmt_age_stats(_warm_ages)}"
            )

            # Emergency refresh for stale positions still in watchlist.
            # Split by urgency: HOT (HF < 1.02, genuinely near liquidation) vs WARM
            # (HF ≥ 1.02, far from threshold — stale data is low risk).
            # Queuing all stale as HOT floods the HOT queue with COLD-tier positions
            # every 120s, starving actual near-liquidation positions of breakdown slots.
            to_refresh = [b for b in stale if b in tracked]
            hot_urgent: list = []   # defined here so the WARNING check below always has it
            if to_refresh:
                hot_urgent = []
                warm_stale = []
                for b in to_refresh:
                    _is_hot = False
                    # Collateral-side: price close to liq_price
                    for _asset, _positions in _wl_snap.items():
                        _pos = _positions.get(b)
                        if _pos and _pos.liq_price > 0:
                            _price = _get_price(_asset) or 0.0
                            if _price > 0 and _price / _pos.liq_price < 1.02:
                                _is_hot = True
                                break
                    # Audit26 Fix-W4: debt-side index (debt price rising to liq threshold)
                    # debt_hf = debt_liq_price / debt_price → HOT when debt_price/debt_liq_price > 0.98
                    if not _is_hot:
                        for _dsym, _dpos_map in _wl_debt_snap.items():
                            _dpos = _dpos_map.get(b)
                            if _dpos is None:
                                continue
                            _dliq = getattr(_dpos, 'debt_liq_price', 0.0)
                            if _dliq <= 0:
                                continue
                            _dprice = _get_price(_dsym) or 0.0
                            if _dprice > 0 and _dprice / _dliq > 0.98:
                                _is_hot = True
                                break
                    if _is_hot:
                        hot_urgent.append(b)
                    else:
                        warm_stale.append(b)
                if hot_urgent:
                    add_addresses(hot_urgent, priority=PRIORITY_HOT)
                # OBSERVATION-tier (far, HF≥1.02) stale liq_price is BY DESIGN after the
                # 2026-05-27 watchlist redesign: those positions are revalidated cheaply via
                # hf_batch (position_refresh COLD tier, 30 min) and their window entry is
                # detected in-memory by hf_worker. Emergency-refreshing them through breakdown
                # re-floods the queue — the exact failure mode the redesign eliminated. Only
                # genuinely-near (hot_urgent) positions get an emergency breakdown.
                if hot_urgent or warm_stale:
                    print(
                        f"[WATCHDOG] emergency refresh: {len(hot_urgent)} near-liq positions "
                        f"queued HOT (observation-tier stale skipped: {len(warm_stale)} — by design)"
                    )

            # Alert if watchlist-relative stale fraction is high OR any HOT positions are stale.
            # HOT stale = genuinely dangerous (near liquidation, outdated liq_price).
            # WARM/COLD stale at 40-50% is normal during high-load periods — suppress noise.
            if hot_urgent:
                print(
                    f"[WATCHDOG] WARNING: {len(hot_urgent)} HOT positions stale "
                    f"(>{WATCHLIST_MAX_AGE_SEC}s, HF<1.02) — liq_price potentially stale"
                )
                # BUG-IMPL-6: log specific borrowers (up to 3) for diagnosis.
                from analysis.watchlist_health_monitor import get_position_age
                for _b in hot_urgent[:3]:
                    _pair = next(
                        (f"{sym}/{getattr(pos_map.get(_b), 'debt_symbol', '?')}"
                         for sym, pos_map in _wl_snap.items() if _b in pos_map),
                        "?"
                    )
                    print(f"[WATCHDOG] HOT stale: {_b[:12]}... {_pair} age={get_position_age(_b):.0f}s")
                # Persistent stale = same borrower HOT for 2+ consecutive cycles = breakdown failing.
                _persistent = {b for b in hot_urgent if b in _hot_stale_prev}
                if _persistent:
                    _pset = frozenset(_persistent)
                    _now_t = time.time()
                    if _pset != _last_critical_set or (_now_t - _last_critical_ts) > _CRITICAL_REALERT_SEC:
                        print(
                            f"[WATCHDOG] CRITICAL: {len(_persistent)} positions PERSISTENTLY stale "
                            f"(breakdown likely failing) — {[b[:12]+'...' for b in _persistent]}"
                        )
                        _last_critical_set = _pset
                        _last_critical_ts = _now_t
                _hot_stale_prev.clear()
                _hot_stale_prev.update(hot_urgent)
            else:
                # No near-liq (hot_urgent) stale this cycle — reset persistent tracker.
                # NOTE (2026-05-27 redesign): broad watchlist staleness is now dominated by
                # OBSERVATION-tier positions whose liq_price is intentionally NOT maintained
                # (revalidated cheaply via hf_batch, window entry detected in-memory). A high
                # stale fraction is therefore the expected steady state, not a lag signal —
                # the meaningful "position_refresh lagging" alarm is hot_urgent above (stale
                # liq_price on genuinely near-liquidation positions).
                _hot_stale_prev.clear()

        except Exception as e:
            print(f"[WATCHDOG] error: {e}")
