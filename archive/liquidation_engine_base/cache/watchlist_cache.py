import threading

from cache.boundary_stats import bump as _bstats_bump

# W7 fix: protect dict from RuntimeError during concurrent iteration.
# Writers: position_breakdown_worker.  Readers: hf_worker, decision_worker, etc.
_lock = threading.Lock()

watchlist_by_asset = {}

# Debt-side index: {debt_symbol → {borrower → Position}}
# Only for non-stablecoin debt (WETH, WBTC).
# Used by hf_worker to detect "debt price rises → HF < 1.0" liquidations.
watchlist_by_debt_asset: dict = {}

# Lazy reference to watchlist_health_monitor.touch_position — loaded once on first call.
# Invariant: if a position is in watchlist it was just written by breakdown → it's fresh.
# Calling touch here ensures WATCHDOG never sees watchlist positions as stale immediately.
_hm_touch = None


def _touch(borrower: str) -> None:
    global _hm_touch
    if _hm_touch is None:
        try:
            from analysis.watchlist_health_monitor import touch_position
            _hm_touch = touch_position
        except Exception:
            return
    try:
        _hm_touch(borrower)
    except Exception:
        pass


def add_position(asset: str, borrower: str, position):
    """
    Add or update borrower position in watchlist for a specific asset (collateral symbol).
    Automatically touches health monitor — WATCHDOG won't treat just-written positions as stale.
    """
    with _lock:
        if asset not in watchlist_by_asset:
            watchlist_by_asset[asset] = {}
        watchlist_by_asset[asset][borrower] = position
    _bstats_bump("wl_upsert")
    _touch(borrower)


def get_positions(asset: str) -> dict:
    """
    Return snapshot of positions for a collateral asset symbol.
    Returns a copy — safe to iterate without RuntimeError.
    """
    with _lock:
        return dict(watchlist_by_asset.get(asset, {}))


def get_borrower_position(asset: str, borrower: str):
    """
    Return the Position for a specific borrower and asset, or None.
    """
    with _lock:
        return watchlist_by_asset.get(asset, {}).get(borrower)


def remove_position(asset: str, borrower: str):
    """
    Remove a borrower from the watchlist (e.g., after liquidation or HF recovery).
    """
    with _lock:
        if asset in watchlist_by_asset:
            watchlist_by_asset[asset].pop(borrower, None)
    _bstats_bump("wl_evict")


# ── Debt-side index ────────────────────────────────────────────────────────────

def add_position_by_debt(debt_symbol: str, borrower: str, position) -> None:
    """
    Index position by debt asset symbol.
    Only used for non-stablecoin debt (WETH, WBTC) — caller must filter stablecoins.
    """
    with _lock:
        if debt_symbol not in watchlist_by_debt_asset:
            watchlist_by_debt_asset[debt_symbol] = {}
        watchlist_by_debt_asset[debt_symbol][borrower] = position
    _bstats_bump("wl_upsert_debt")
    _touch(borrower)


def get_positions_by_debt(debt_symbol: str) -> dict:
    """
    Return snapshot of positions indexed by debt asset symbol.
    Returns a copy — safe to iterate without RuntimeError.
    """
    with _lock:
        return dict(watchlist_by_debt_asset.get(debt_symbol, {}))


def remove_position_by_debt(debt_symbol: str, borrower: str) -> None:
    """Remove a borrower from the debt-side index."""
    with _lock:
        if debt_symbol in watchlist_by_debt_asset:
            watchlist_by_debt_asset[debt_symbol].pop(borrower, None)
            if not watchlist_by_debt_asset[debt_symbol]:
                watchlist_by_debt_asset.pop(debt_symbol, None)


def remove_borrower_from_all_debt_indices(borrower: str) -> None:
    """Evict borrower from every debt-side symbol bucket."""
    with _lock:
        empty_symbols = []
        for debt_symbol, positions in watchlist_by_debt_asset.items():
            positions.pop(borrower, None)
            if not positions:
                empty_symbols.append(debt_symbol)
        for debt_symbol in empty_symbols:
            watchlist_by_debt_asset.pop(debt_symbol, None)


def remove_borrower_from_other_collateral_buckets(borrower: str, keep_symbol: str) -> None:
    """Evict borrower from all collateral watchlist buckets EXCEPT keep_symbol.

    Called when primary collateral changes (e.g. ARB→WBTC) so stale entries in
    the old bucket don't persist as ghost positions triggering spurious fires.
    """
    with _lock:
        for asset in list(watchlist_by_asset.keys()):
            if asset != keep_symbol:
                watchlist_by_asset[asset].pop(borrower, None)


def get_borrower_position_by_debt(debt_symbol: str, borrower: str):
    with _lock:
        return watchlist_by_debt_asset.get(debt_symbol, {}).get(borrower)


def get_borrower_position_any(collateral_symbol: str, debt_symbol: str, borrower: str):
    """
    Resolve borrower position from either the collateral watchlist or debt-side index.
    Used by HF_CROSS debt-side events where the borrower may exist only in the
    debt index (HF 1.15–1.30 debt-side-only positions).
    """
    with _lock:
        pos = watchlist_by_asset.get(collateral_symbol, {}).get(borrower)
        if pos is not None:
            return pos
        if debt_symbol:
            return watchlist_by_debt_asset.get(debt_symbol, {}).get(borrower)
        return None


def is_in_watchlist(borrower: str) -> bool:
    """O(num_assets) membership check across collateral buckets, under lock.

    Safe replacement for `any(borrower in pos for pos in watchlist_by_asset.values())`
    — the raw iteration runs without the lock and can raise RuntimeError if breakdown
    adds a new collateral key concurrently. Costs ~15 dict-lookups under a brief lock,
    far cheaper than snapshot() (which deep-copies every inner dict) on the burn hot-path.
    """
    with _lock:
        for positions in watchlist_by_asset.values():
            if borrower in positions:
                return True
    return False


def snapshot() -> dict[str, dict]:
    """
    Return a full snapshot of watchlist_by_asset — safe to iterate.
    Returns {asset: {borrower: Position, ...}, ...} (shallow copies of inner dicts).
    """
    with _lock:
        return {asset: dict(positions) for asset, positions in watchlist_by_asset.items()}


def snapshot_debt_side() -> dict[str, dict]:
    """
    Return a full snapshot of watchlist_by_debt_asset — safe to iterate.
    Returns {debt_symbol: {borrower: Position, ...}, ...} (shallow copies of inner dicts).
    """
    with _lock:
        return {symbol: dict(positions) for symbol, positions in watchlist_by_debt_asset.items()}


def get_watchlist_summary() -> dict:
    """
    Returns total count and HF bucket breakdown for /watchlist Telegram command.
    Buckets: <1.00 (liquidatable), 1.00-1.02, 1.02-1.05, 1.05-1.08, 1.08+
    """
    from cache.price_cache import get_price

    total   = 0
    buckets = {"<1.00": 0, "1.00-1.02": 0, "1.02-1.05": 0, "1.05-1.08": 0, "1.08+": 0}

    for asset, positions in snapshot().items():
        price = get_price(asset) or 0
        for _, pos in positions.items():
            total += 1
            if price > 0 and pos.liq_price > 0:
                hf = price / pos.liq_price
                if hf < 1.0:
                    buckets["<1.00"] += 1
                elif hf < 1.02:
                    buckets["1.00-1.02"] += 1
                elif hf < 1.05:
                    buckets["1.02-1.05"] += 1
                elif hf < 1.08:
                    buckets["1.05-1.08"] += 1
                else:
                    buckets["1.08+"] += 1

    return {"total": total, "buckets": buckets}


def _empty_hf_buckets() -> dict[str, int]:
    return {"<1.00": 0, "1.00-1.02": 0, "1.02-1.05": 0, "1.05-1.08": 0, "1.08+": 0}


def _bucket_hf(buckets: dict[str, int], hf: float) -> None:
    if hf < 1.0:
        buckets["<1.00"] += 1
    elif hf < 1.02:
        buckets["1.00-1.02"] += 1
    elif hf < 1.05:
        buckets["1.02-1.05"] += 1
    elif hf < 1.08:
        buckets["1.05-1.08"] += 1
    else:
        buckets["1.08+"] += 1


def get_debt_watchlist_summary() -> dict:
    """
    Returns debt-side operational view for Telegram/operator commands.

    Buckets are based on debt_hf = debt_liq_price / current_debt_price, where:
      - HF < 1.0   → already liquidatable due to debt price rise
      - HF 1.0-1.02 → predictive / attack window
      - HF 1.02-1.05 → warm
      - HF 1.05-1.08 → watch
      - HF 1.08+ → far
    """
    from cache.price_cache import get_price
    from analysis.debt_side_utils import compute_debt_hf

    total_positions = 0
    unique_borrowers: set[str] = set()
    buckets = _empty_hf_buckets()
    by_asset: dict[str, dict] = {}
    top_positions: list[dict] = []

    for debt_symbol, positions in snapshot_debt_side().items():
        debt_price = get_price(debt_symbol) or 0.0
        asset_buckets = _empty_hf_buckets()
        asset_total = 0
        asset_debt_usd = 0.0

        for borrower, pos in positions.items():
            total_positions += 1
            unique_borrowers.add(borrower)
            asset_total += 1
            asset_debt_usd += float(getattr(pos, "debt_amount", 0.0) or 0.0)

            if debt_price > 0 and getattr(pos, "debt_liq_price", 0.0) > 0:
                hf = compute_debt_hf(pos, debt_price)
                _bucket_hf(buckets, hf)
                _bucket_hf(asset_buckets, hf)
                top_positions.append({
                    "borrower": borrower,
                    "debt_symbol": debt_symbol,
                    "collateral_symbol": getattr(pos, "collateral_symbol", ""),
                    "hf": hf,
                    "debt_usd": float(getattr(pos, "debt_amount", 0.0) or 0.0),
                })

        if asset_total > 0:
            by_asset[debt_symbol] = {
                "total": asset_total,
                "debt_usd": asset_debt_usd,
                "buckets": asset_buckets,
            }

    top_positions.sort(key=lambda item: (abs(item["hf"] - 1.0), -item["debt_usd"]))

    return {
        "total_positions": total_positions,
        "unique_borrowers": len(unique_borrowers),
        "buckets": buckets,
        "by_asset": by_asset,
        "top_positions": top_positions[:5],
    }
