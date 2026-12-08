"""
G4 — GMX Oracle Signal Worker.

Polls CEX vs Chainlink delta every GMX_PYTH_SIGNAL_POLL_MS (200ms).
When delta > threshold (CEX fell, Chainlink lagging), scans watchlist for
positions that will become near-liquidatable once Chainlink catches up,
then publishes a synthetic HF_BATCH with CEX price so decision_worker
pre-builds calldata and presigns TX.

Oracle gate in sniper_loop (Plan 14) ensures TX fires only after
Chainlink confirms — no premature execution risk.
"""

import threading
import time

from core.event_bus import publish
from core.event_types import HF_BATCH
from core.kill_switch import KILL_EVENT
from analysis.gmx_pyth_signal_detector import detect_signals
from cache.watchlist_cache import get_positions
import services.worker_health_monitor as _health

import config

_lock = threading.Lock()

_stats = {
    "signals_detected":       0,
    "positions_pre_positioned": 0,
    "last_signal_ts":         {},  # asset → float
    "last_signal_info":       {},  # asset → dict
}


def gmx_oracle_signal_worker():
    print("[GMX_SIGNAL] worker started")

    while not KILL_EVENT.is_set():
        time.sleep(getattr(config, "GMX_PYTH_SIGNAL_POLL_MS", 200) / 1000.0)

        # P2 #34 (2026-05-30): heartbeat at loop top (NOT inside the signal branch) so the
        # watchdog sees liveness every tick — a quiet market or a hung detect_signals() is
        # now visible instead of looking identical to a healthy idle worker.
        _health.heartbeat("gmx_oracle_signal_worker")

        if not getattr(config, "GMX_PYTH_SIGNAL_ENABLED", True):
            continue

        try:
            signals = detect_signals()
        except Exception:
            continue

        for sig in signals:
            if not sig.get("actionable"):
                continue

            asset = sig["asset"]
            now = time.time()
            cex_price = sig["cex_price"]
            oracle_price = sig["oracle_price"]
            delta_pct = sig["delta_pct"]

            # Per-asset cooldown — throttle ARB (9 events/day) and others
            cooldown = getattr(config, "GMX_PYTH_SIGNAL_COOLDOWN_SEC", 300)
            with _lock:
                last_ts = _stats["last_signal_ts"].get(asset, 0.0)
            if now - last_ts < cooldown:
                continue

            # Scan watchlist: find positions where CEX-predicted HF < PREDICTIVE_HF_THRESHOLD
            try:
                positions = get_positions(asset)
            except Exception:
                continue

            if not positions:
                continue

            predictive_threshold = getattr(config, "PREDICTIVE_HF_THRESHOLD", 1.02)
            candidates = []

            for borrower, pos in positions.items():
                if not pos or pos.liq_price <= 0:
                    continue
                # HF estimate if Chainlink catches up to CEX price
                predicted_hf = cex_price / pos.liq_price
                if predicted_hf < predictive_threshold:
                    candidates.append((predicted_hf, borrower))

            if not candidates:
                continue

            # Sort by predicted_hf ascending → most at-risk positions first
            candidates.sort()
            sorted_borrowers = [b for _, b in candidates]

            with _lock:
                _stats["signals_detected"] += 1
                _stats["positions_pre_positioned"] += len(sorted_borrowers)
                _stats["last_signal_ts"][asset] = now
                _stats["last_signal_info"][asset] = {
                    "ts":           now,
                    "cex_price":    cex_price,
                    "oracle_price": oracle_price,
                    "delta_pct":    delta_pct,
                    "candidates":   len(sorted_borrowers),
                }

            print(
                f"[GMX_SIGNAL] {asset} Δ={delta_pct:.3%} "
                f"(CEX=${cex_price:,.4f} CL=${oracle_price:,.4f}) "
                f"→ {len(sorted_borrowers)} positions pre-positioned"
            )

            # Publish synthetic HF_BATCH with CEX price.
            # decision_worker builds calldata + presigns for positions near liq_price.
            # sniper_loop oracle gate blocks TX until Chainlink confirmed (Plan 14).
            publish({
                "type":             HF_BATCH,
                "asset":            asset,
                "candidates":       sorted_borrowers,
                "detected_at":      now,
                "price":            cex_price,
                "price_event_time": now,
                "source":           "gmx_signal",
            })

            try:
                from tg.notifier import notify_gmx_signal
                notify_gmx_signal(
                    asset=asset,
                    delta_pct=delta_pct,
                    cex_price=cex_price,
                    oracle_price=oracle_price,
                    n_positions=len(sorted_borrowers),
                )
            except Exception:
                pass


def get_gmx_signal_stats() -> dict:
    with _lock:
        return {
            "signals_detected":         _stats["signals_detected"],
            "positions_pre_positioned": _stats["positions_pre_positioned"],
            "last_signal_ts":           dict(_stats["last_signal_ts"]),
            "last_signal_info":         dict(_stats["last_signal_info"]),
        }
