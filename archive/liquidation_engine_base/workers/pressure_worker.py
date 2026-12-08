"""
Pressure Worker — cascade liquidation risk monitor.

Timer-based (30s interval). Scans all watchlist assets (collateral + debt side)
for cascade pressure.
  1. Runs compute_pressure() / compute_debt_pressure() on the watchlist for each asset.
  2. If total_debt_usd >= CASCADE_PRESSURE_THRESHOLD:
     - Warms liq_price cache for top positions (PRIORITY_HOT).
     - Sends a Telegram alert (30-minute cooldown per asset).
     - Updates adaptive_threshold_engine with current pressure reading.
"""

import time

from analysis.liquidation_pressure_engine import (
    compute_pressure,
    compute_debt_pressure,
    CASCADE_PRESSURE_THRESHOLD,
    PRESSURE_DEPTH_PCT,
)
from analysis.adaptive_threshold_engine import set_pressure as _set_pressure
from queues.positions_queue import add_addresses as _push_positions_queue, PRIORITY_HOT
from cache.watchlist_cache import snapshot as wl_snapshot, snapshot_debt_side as wl_debt_snapshot
from cache.price_cache import get_price

try:
    from tg import notifier as _tg
except Exception:
    _tg = None

# Cooldown between alerts per asset (seconds)
_ALERT_COOLDOWN = 1800   # 30 min (was 300 — reset on restart caused spam)

# No alerts for this many seconds after engine startup (avoids post-restart spam)
_STARTUP_GRACE = 180

_SCAN_INTERVAL_SEC = 30.0


def pressure_worker():

    # asset → last alert timestamp  (collateral keys plain, debt keys "debt:{asset}")
    _last_alert: dict[str, float] = {}
    _startup_time = time.time()

    print("[PRESSURE] worker started (timer-based, 30s interval, collateral+debt)")

    while True:

        time.sleep(_SCAN_INTERVAL_SEC)

        # ── Collateral-side scan ──────────────────────────────────────────────
        for asset in list(wl_snapshot().keys()):
            price = get_price(asset)
            if not price or price <= 0:
                continue
            _scan_asset(asset, price, debt_side=False,
                        startup_time=_startup_time, last_alert=_last_alert)

        # ── Debt-side scan ────────────────────────────────────────────────────
        for debt_asset in list(wl_debt_snapshot().keys()):
            price = get_price(debt_asset)
            if not price or price <= 0:
                continue
            _scan_asset(debt_asset, price, debt_side=True,
                        startup_time=_startup_time, last_alert=_last_alert)


def _scan_asset(
    asset: str,
    price: float,
    debt_side: bool,
    startup_time: float,
    last_alert: dict,
) -> None:
    try:
        result = compute_debt_pressure(asset, price) if debt_side else compute_pressure(asset, price)
    except Exception as e:
        prefix = "debt:" if debt_side else ""
        print(f"[PRESSURE] compute error ({prefix}{asset}): {e}")
        return

    total_debt = result["total_debt_usd"]

    # Always update adaptive threshold engine
    # (even below alert threshold — decay tracking needs all data points)
    if total_debt > 0:
        pressure_key = f"debt:{asset}" if debt_side else asset
        _set_pressure(pressure_key, total_debt)

    if total_debt < CASCADE_PRESSURE_THRESHOLD:
        return

    # ── Alert with cooldown ───────────────────────────────────────────────────

    if time.time() - startup_time < _STARTUP_GRACE:
        return

    alert_key = f"debt:{asset}" if debt_side else asset
    last = last_alert.get(alert_key, 0.0)
    if time.time() - last <= _ALERT_COOLDOWN:
        return

    last_alert[alert_key] = time.time()

    n     = result["n_positions"]
    depth = PRESSURE_DEPTH_PCT * 100
    side  = "DEBT⬆" if debt_side else "COLL⬇"

    print(
        f"[PRESSURE] [{side}] {asset} cascade risk: "
        f"${total_debt:,.0f} debt in next {depth:.0f}% window "
        f"({n} positions, price=${price:,.2f})"
    )

    # CASCADE PRESSURE TG notification disabled — too frequent during active markets (spam).
    # Signal is still logged to console ([PRESSURE] prefix) for server log monitoring.

    # Pre-fetch top positions to warm liq_price data before cascade arrives
    if result["top_borrowers"]:
        try:
            _push_positions_queue(result["top_borrowers"], PRIORITY_HOT)
            print(
                f"[PRESSURE] {asset} pre-fetching "
                f"{len(result['top_borrowers'])} top positions (HOT priority)"
            )
        except Exception:
            pass
