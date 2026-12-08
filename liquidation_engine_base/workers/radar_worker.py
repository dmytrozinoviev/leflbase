"""
Radar Worker — Liquidation Radar cluster detection.

Subscribes to PRICE_UPDATE events. On each price tick:
  1. Detects cluster HITS: positions whose liq_price was above prev_price
     and is now below current_price (just became liquidatable in batch).
     Logs cluster size, triggers position re-fetch for large clusters.
  2. Detects APPROACHING clusters: positions within 2% of liq_price.
     Logs once per cluster per 5 min, pre-fetches position data.

The radar does NOT duplicate work done by hf_worker. hf_worker processes
every watchlist position individually on each tick. The radar handles
the cluster-level view: logging cascade events and warming the data pipeline
before a wave of liquidations arrives.
"""

import time

import services.worker_health_monitor as _health
from core.event_bus import subscribe
from core.event_types import PRICE_UPDATE

from analysis.liquidation_radar import get_cluster_hits, get_approaching_clusters
from analysis.cascade_predictor import predict_cascade
from queues.positions_queue import add_addresses as _push_positions_queue, PRIORITY_HOT, PRIORITY_WARM

try:
    from tg import notifier as _tg
except Exception:
    _tg = None

# Telegram alert for large clusters (≥ this many positions)
_TG_ALERT_CLUSTER_SIZE = 5

# Cooldown for approaching-cluster log + Telegram: 30 min per asset+bucket key
_APPROACH_COOLDOWN = 1800   # was 300 — reset on restart caused spam

# No alerts for this many seconds after engine startup (avoids post-restart spam)
_STARTUP_GRACE = 180


def radar_worker():

    queue = subscribe(PRICE_UPDATE)

    _prev_price:     dict[str, float] = {}
    _approach_warned: dict[str, float] = {}   # key = f"{asset}_{bucket}" → last warn time
    _startup_time = time.time()

    print("[RADAR] worker started")

    while True:

        event = queue.get()
        _health.heartbeat("radar_worker")
        asset = event["asset"]
        price = event["price"]

        prev              = _prev_price.get(asset, price)
        _prev_price[asset] = price

        _in_grace = time.time() - _startup_time < _STARTUP_GRACE

        # ── 1. Cluster hits — price just dropped into a cluster ───────────────
        if price < prev:

            hits = get_cluster_hits(asset, prev, price, min_cluster_size=2)

            for bucket_price, borrowers in hits:
                n        = len(borrowers)
                dist_pct = (price - bucket_price) / price * 100  # % below current price (negative for hits)

                print(
                    f"[RADAR] {asset} cluster entered ${bucket_price:,.2f}: "
                    f"{n} positions liquidatable "
                    f"(price=${price:,.4f} {dist_pct:+.2f}%)"
                )

                # Telegram alert for significant clusters
                if n >= _TG_ALERT_CLUSTER_SIZE and _tg and not _in_grace:
                    try:
                        _tg.send_direct(
                            f"⚡ <b>Cluster hit!</b> {asset} ${bucket_price:,.2f}\n"
                            f"{n} positions now liquidatable\n"
                            f"Price: ${price:,.4f} ({dist_pct:+.2f}%)"
                        )
                    except Exception:
                        pass

                # Force re-fetch for large clusters — ensures fresh liq_price
                # before the cascade continues driving price lower.
                if n >= 5:
                    try:
                        _push_positions_queue(borrowers[:20], priority=PRIORITY_HOT)
                        print(f"[RADAR] {asset} queued {min(n, 20)} cluster positions for re-fetch [HOT]")
                    except Exception:
                        pass

        # ── 2. Approaching clusters — price within 2%, pre-warm + cascade predict ─
        approaching = get_approaching_clusters(asset, price, pct=0.02, min_cluster_size=3)

        if approaching:
            # Evict stale keys from _approach_warned to prevent unbounded growth
            now = time.time()
            if len(_approach_warned) > 300:
                cutoff = now - _APPROACH_COOLDOWN * 2
                _approach_warned = {k: v for k, v in _approach_warned.items() if v > cutoff}

            # Pass pre-computed clusters to avoid double get_approaching_clusters call
            pred = predict_cascade(asset, price, clusters=approaching)

            for bucket_price, borrowers in approaching:
                key  = f"{asset}_{bucket_price:.1f}"
                last = _approach_warned.get(key, 0.0)

                if now - last > _APPROACH_COOLDOWN:
                    _approach_warned[key] = now
                    n        = len(borrowers)
                    dist_pct = (price - bucket_price) / price * 100  # % drop needed
                    risk     = pred["cascade_risk"]

                    print(
                        f"[RADAR] {asset} approaching ${bucket_price:,.2f}: "
                        f"{n} positions within {dist_pct:.1f}% "
                        f"cascade_risk={risk} score={pred['cascade_score']:.3f} "
                        f"est_profit=${pred['est_profit_usd']:,.0f} — pre-fetching"
                    )

                    # Pre-fetch: HOT priority for HIGH cascade, WARM otherwise; cap at 30
                    prio = PRIORITY_HOT if risk == "HIGH" else PRIORITY_WARM
                    try:
                        _push_positions_queue(borrowers[:30], priority=prio)
                        print(f"[RADAR] {asset} queued {min(n, 30)} approaching for pre-fetch "
                              f"[{'HOT' if prio == PRIORITY_HOT else 'WARM'}]")
                    except Exception:
                        pass
