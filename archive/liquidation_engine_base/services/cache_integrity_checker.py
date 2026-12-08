"""
Cache Integrity Checker — Stage 13E.

Periodically checks for stale / mismatched caches:
- Watchlist positions older than CACHE_MAX_AGE_SEC (collateral + debt side)
- oracle_price_cache vs price_cache divergence > 2% (Plan 14 oracle gate safety)
- Position count vs DB active borrowers (drift indicator)
- Zombie/orphaned entries: in liquidation_index but absent from watchlist_cache → evict

Runs every CACHE_MAX_AGE_SEC seconds. When drift detected,
triggers immediate position refresh via position_refresh_worker's queue.

This module provides a standalone daemon function that main.py can launch.
"""
import time
import threading

import config

_lock = threading.Lock()
_stats = {
    "last_run": 0.0,
    "stale_positions": 0,
    "stale_prices": 0,
    "refreshes_triggered": 0,
    "orphaned_evicted": 0,
    "runs": 0,
}


def _check_once() -> dict:
    stale_positions = 0
    stale_prices = 0
    refreshes_triggered = 0

    # ── A: Stale collateral-side + debt-side positions ────────────────────────
    try:
        from cache.watchlist_cache import snapshot as wl_snapshot, snapshot_debt_side
        from cache.position_cache import safe_age
        from queues.positions_queue import add_addresses, PRIORITY_WARM
        import time as _time

        now = _time.time()
        stale_addrs = []
        stale_threshold = config.CACHE_MAX_AGE_SEC * 5

        # Collateral-side index
        for asset, positions in wl_snapshot().items():
            for borrower, pos in positions.items():
                # FIX B1: was "last_updated" (non-existent field) → liq_price_updated_at
                age = safe_age(getattr(pos, "liq_price_updated_at", 0.0), now=now)
                if age != float('inf') and age > stale_threshold:
                    stale_positions += 1
                    stale_addrs.append(borrower)

        # FIX B2: debt-side index was not checked at all
        for debt_sym, positions in snapshot_debt_side().items():
            for borrower, pos in positions.items():
                age = safe_age(getattr(pos, "liq_price_updated_at", 0.0), now=now)
                if age != float('inf') and age > stale_threshold:
                    stale_positions += 1
                    if borrower not in stale_addrs:
                        stale_addrs.append(borrower)

        if stale_addrs:
            # FIX B6: was PRIORITY_COLD (default) + cap 20 — stale positions need WARM + larger cap
            add_addresses(stale_addrs[:50], priority=PRIORITY_WARM)
            refreshes_triggered = len(stale_addrs[:50])

    except Exception as e:
        print(f"[CACHE_INTEGRITY] position check error: {e}")

    # ── B: oracle_price_cache vs price_cache divergence (Plan 14 safety) ─────
    # FIX B5: was "val == 0.0" which only detects never-received prices, not staleness.
    # FIX B8: was direct price_cache.items() without lock — now uses get_price() API.
    try:
        from cache.price_cache import get_price, get_oracle_price
        for sym in config.CHAINLINK_FEEDS:
            if sym.endswith("_ETH"):
                continue
            cex = get_price(sym)
            oracle = get_oracle_price(sym)
            if cex and oracle and cex > 0 and oracle > 0:
                if abs(cex - oracle) / oracle > 0.02:  # >2% CEX vs oracle divergence
                    stale_prices += 1
    except Exception:
        pass

    # ── C: DB / watchlist count drift ─────────────────────────────────────────
    # FIX B3: was not implemented at all (stated in docstring)
    try:
        from db.database import count_active_borrowers
        from cache.watchlist_cache import snapshot as wl_snapshot
        db_count = count_active_borrowers()
        wl_count = sum(len(v) for v in wl_snapshot().values())
        drift = abs(db_count - wl_count)
        if drift > 100:
            print(f"[CACHE_INTEGRITY] DB/watchlist drift: db={db_count} wl={wl_count} diff={drift}")
    except Exception:
        pass

    # ── D: Zombie detection — orphaned liquidation_index entries ─────────────
    # FIX B4: was not implemented. Uses get_orphaned_borrowers() — a new public
    # function added to liquidation_index.py that avoids exposing _lock directly.
    orphaned_evicted = 0
    try:
        from cache.liquidation_index import get_orphaned_borrowers, remove_position as idx_remove
        from cache.watchlist_cache import snapshot as wl_snapshot
        wl_snap = wl_snapshot()
        orphaned = get_orphaned_borrowers(wl_snap)
        total_orphaned = sum(len(v) for v in orphaned.values())
        if total_orphaned > 0:
            print(
                f"[CACHE_INTEGRITY] zombie entries: {total_orphaned} "
                f"across {len(orphaned)} assets — evicting"
            )
            for asset, borrowers in orphaned.items():
                for borrower in borrowers:
                    idx_remove(asset, borrower)
            orphaned_evicted = total_orphaned
    except Exception as e:
        print(f"[CACHE_INTEGRITY] zombie check error: {e}")

    return {
        "stale_positions": stale_positions,
        "stale_prices": stale_prices,
        "refreshes_triggered": refreshes_triggered,
        "orphaned_evicted": orphaned_evicted,
    }


def cache_integrity_checker() -> None:
    """Daemon thread. Checks cache integrity every CACHE_MAX_AGE_SEC seconds."""
    print("[CACHE_INTEGRITY] started")
    # FIX B7: was sleep-first (time.sleep before first check) — now check-first
    while True:
        try:
            result = _check_once()
            with _lock:
                _stats["last_run"] = time.time()
                _stats["stale_positions"] = result["stale_positions"]
                _stats["stale_prices"] = result["stale_prices"]
                _stats["refreshes_triggered"] += result["refreshes_triggered"]
                _stats["orphaned_evicted"] += result["orphaned_evicted"]
                _stats["runs"] += 1
            if result["stale_positions"] > 0 or result["refreshes_triggered"] > 0 or result["orphaned_evicted"] > 0:
                print(
                    f"[CACHE_INTEGRITY] stale_positions={result['stale_positions']} "
                    f"stale_prices={result['stale_prices']} "
                    f"refreshes_triggered={result['refreshes_triggered']} "
                    f"orphaned_evicted={result['orphaned_evicted']}"
                )
        except Exception as e:
            print(f"[CACHE_INTEGRITY] error: {e}")
        time.sleep(config.CACHE_MAX_AGE_SEC)


def get_stats() -> dict:
    with _lock:
        return dict(_stats)
