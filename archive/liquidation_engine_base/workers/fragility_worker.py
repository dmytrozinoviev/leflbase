"""
Fragility Worker — keeps Market Fragility Engine state current.

Triggers:
  - PRICE_UPDATE event → immediate compute for that asset
  - Periodic 30s loop  → full scan across all watchlist assets

On zone transition (stable→fragile, stable→critical, fragile→critical):
  - Sends Telegram alert (30-minute cooldown per asset).
  - fragile→critical: only fires if cascade_prob >= 0.95 (avoids spam when
    market oscillates near the boundary — score 0.90 is not actionable).
  - Startup: _prev_zone pre-seeded silently so restarts never trigger alerts.
  - Logs [FRAGILITY] entry.

Cascade mode integration:
  - When fragility_score > ZONE_CRITICAL (0.70) the adaptive_threshold_engine
    already lowers profit thresholds via pressure_worker's PRESSURE_ALERT path.
  - Fragility worker publishes FRAGILITY_UPDATE so downstream workers can react
    to the richer fragility context (cascade_probability, LPI, histogram).
"""

import time

import services.worker_health_monitor as _health
from core.event_bus import publish
from core.event_types import FRAGILITY_UPDATE
from core.kill_switch import KILL_EVENT

from analysis.market_fragility_engine import (
    compute_fragility,
    update_state,
    ZONE_FRAGILE,
    ZONE_CRITICAL,
)
from cache.watchlist_cache import watchlist_by_asset
from cache.price_cache import get_price
from cache.aggression_state import activate_aggression as _activate_aggression, AggressionProfile

try:
    from tg import notifier as _tg
except Exception:
    _tg = None

_PERIODIC_INTERVAL_SEC = 30.0
_ALERT_COOLDOWN_SEC    = 1800.0  # 30 min per asset (was 5 min — too spammy)

# fragile→critical fires only when cascade probability crosses this threshold.
# stable→fragile and stable→critical always fire (these are genuine escalations).
_FRAG_TO_CRIT_MIN_CASCADE = 0.95


def fragility_worker():

    _last_alert: dict[str, float] = {}
    _prev_zone:  dict[str, str]   = {}
    _prev_score: dict[str, float] = {}

    print("[FRAGILITY] worker started")

    def _run_for_asset(asset: str, price: float):
        if price <= 0:
            return

        t0     = time.monotonic()
        result = compute_fragility(asset, price)
        elapsed_ms = (time.monotonic() - t0) * 1000

        update_state(asset, result)

        score  = result["fragility_score"]
        zone   = result["zone"]
        n      = result["n_near"]
        debt   = result["near_zone_debt_usd"]
        casc_p = result["cascade_probability"]

        prev_zone  = _prev_zone.get(asset, "stable")
        prev_score = _prev_score.get(asset, 0.0)
        zone_changed  = zone != prev_zone
        score_delta   = abs(score - prev_score)

        # Log only on zone change or significant score movement (non-stable zones only)
        if zone_changed or (zone != "stable" and score_delta >= 0.05):
            print(
                f"[FRAGILITY] {asset} score={score:.3f} zone={zone} "
                f"near={n} debt=${debt:,.0f} cascade_prob={casc_p:.3f} "
                f"({elapsed_ms:.1f}ms)"
            )

        # Bug 3.2 fix: always update _prev_score, not only when logging.
        # Previously stale in stable zone → false delta on first fragile tick.
        _prev_score[asset] = score

        # Publish FRAGILITY_UPDATE for downstream workers
        publish({"type": FRAGILITY_UPDATE, "asset": asset, **result})

        # Suppress if too few positions: 1 position in near-zone mathematically
        # guarantees score=1.0 and cascade_prob=1.0 — not a real cascade signal.
        # Require at least 2 near-zone positions OR $20k near-zone debt.
        meaningful = result["n_near"] >= 2 or result["near_zone_debt_usd"] >= 20_000

        # Aggression mode (Plan 10 ШАГ 6 + Plan 11 ШАГ 4): activate when cascade
        # probability is high. Full profile: lower profit, relax drift, more tx/tick,
        # wider trigger — changes ENTIRE sniper behavior, not just min_profit.
        if casc_p > 0.7 and meaningful:
            _activate_aggression(
                duration_sec=60.0,
                profile=AggressionProfile(
                    min_profit=0.5,          # $0.50 (was $1 in Plan 10)
                    drift_max=0.05,          # 5% (was 2% default)
                    max_tx_per_tick=6,        # B-4 (2026-05-23): 5→6 — match 6 operator lanes (Ohio + KEY1..KEY4)
                    trigger_buffer_mul=1.5,   # 0.15% trigger (was 0.1%)
                    max_candidates_per_tick=20,  # B-4: cascade allows scanning more candidates (was 10 default)
                ),
            )
            print(f"[FRAGILITY] AGGRESSION(full profile) activated for {asset} cascade_prob={casc_p:.3f}")

        # Alert on zone transitions (escalation only)
        prev = prev_zone
        _prev_zone[asset] = zone

        # stable→fragile or stable→critical: always alert (genuine escalation).
        # fragile→critical: only when cascade_prob >= _FRAG_TO_CRIT_MIN_CASCADE
        # to avoid spam from oscillation near the boundary.
        if zone in ("fragile", "critical") and prev == "stable":
            escalated = True
        elif zone == "critical" and prev == "fragile":
            escalated = casc_p >= _FRAG_TO_CRIT_MIN_CASCADE
        else:
            escalated = False

        if escalated and meaningful:
            now  = time.time()
            last = _last_alert.get(asset, 0.0)
            if now - last > _ALERT_COOLDOWN_SEC:
                _last_alert[asset] = now
                if _tg:
                    zone_icon = "🔴" if zone == "critical" else "🟡"
                    _tg.send_direct(
                        f"{zone_icon} <b>Market Fragility Alert</b>\n"
                        f"Asset: <b>{asset}</b>  |  <code>{prev} → {zone}</code>\n"
                        f"Score: {score:.3f}  |  Cascade prob: {casc_p:.1%}\n"
                        f"Positions at risk: {n}  |  Near-zone debt: ${debt:,.0f}"
                    )

    def _scan_all():
        for asset in list(watchlist_by_asset.keys()):
            price = get_price(asset)
            if price and price > 0:
                try:
                    _run_for_asset(asset, price)
                except Exception as e:
                    print(f"[FRAGILITY] scan error ({asset}): {e}")

    # Wait for watchlist_cache to be populated by bootstrap_watchlist_cache()
    # and bootstrap_watchlist() before running initial fragility scan.
    # Without this delay, the pre-seed runs while watchlist is nearly empty,
    # _prev_zone gets seeded with partial state ("stable" for most assets),
    # and the first real scan fires spurious stable→critical alerts on restart.
    if KILL_EVENT.wait(timeout=15):
        return

    # Initial scan on startup — pre-seed _prev_zone silently so restarts
    # never fire spurious stable→critical alerts for already-known conditions.
    for _asset in list(watchlist_by_asset.keys()):
        _price = get_price(_asset)
        if _price and _price > 0:
            try:
                _res = compute_fragility(_asset, _price)
                update_state(_asset, _res)
                _prev_zone[_asset]  = _res["zone"]
                _prev_score[_asset] = _res["fragility_score"]
            except Exception:
                pass
    _scan_all()

    # Timer-based: scan all assets every 30s (removed PRICE_UPDATE subscription
    # to reduce event_bus Queue.put() overhead on hot path — 4 fewer subscribers)
    while not KILL_EVENT.wait(timeout=_PERIODIC_INTERVAL_SEC):
        _health.heartbeat("fragility_worker")
        try:
            _scan_all()
        except Exception as e:
            print(f"[FRAGILITY] scan error: {e}")


