"""
Interest-Accrual Scanner — time-triggered HF re-fetch for DB borrowers
that can become liquidatable through variableDebt accrual without a price move.

Price-triggered detection (hf_worker) misses positions whose HF drifts below 1.0
while the Chainlink oracle hasn't updated (oracle_delta=94+ blocks observed).
This scanner periodically pushes at-risk borrowers through the existing
borrowers_queue → hf_batch_worker pipeline — lightweight getUserAccountData
multicall, already rate-limited to cold pool 2 req/s.

Observed event that created this scanner (Audit#82, block 460068736):
  5 positions, tBTC/WETH, last_hf=1.0302, debt $1.78M–$29M
  → liquidatable 94 blocks (~24 sec) later through pure accrual
  → $1.7M profit, captured by competitor 0xFF1137243698 (Atlas-style bot)
  One additional NOT_DETECTED position: HF=2.18, debt=$10M → $246k profit.

Two scan tiers (configured in config.py):
  NEAR: HF [HF_WATCHLIST_THRESHOLD, ACCRUAL_NEAR_HF_MAX)
        min_debt $50k, every ACCRUAL_NEAR_INTERVAL_SEC (60s)
        — catches gradual accrual in the zone just above the watchlist threshold

  FAR:  HF [ACCRUAL_NEAR_HF_MAX, ACCRUAL_FAR_HF_MAX)
        min_debt $1M, every ACCRUAL_FAR_INTERVAL_SEC (300s)
        — catches "interest cliff" events on large positions (rate jumps,
          reserveFactor changes) that push HF from 1.5-2.5 to <1.0 suddenly

Both tiers use get_accrual_scan_candidates() (sorted by HF ASC, debt DESC)
so the most at-risk positions are processed by hf_batch_worker first.
"""

import time

from queues.borrowers_queue import add_borrowers, PRIORITY_WARM, PRIORITY_COLD
import db.database as db
from config import (
    HF_WATCHLIST_THRESHOLD,
    ACCRUAL_SCAN_ENABLED,
    ACCRUAL_NEAR_HF_MAX,
    ACCRUAL_FAR_HF_MAX,
    ACCRUAL_NEAR_MIN_DEBT_USD,
    ACCRUAL_FAR_MIN_DEBT_USD,
    ACCRUAL_NEAR_INTERVAL_SEC,
    ACCRUAL_FAR_INTERVAL_SEC,
    ACCRUAL_NEAR_LIMIT,
    ACCRUAL_FAR_LIMIT,
)
from core.kill_switch import KILL_EVENT

_LOOP_TICK_SEC = 10

# ── Module-level stats (read by /accrual bot command) ────────────────────────
import threading as _threading
_stats_lock = _threading.Lock()
_stats: dict = {
    "near_last_ts":     0.0,
    "near_last_count":  0,
    "near_total":       0,   # cumulative since start
    "near_scans":       0,
    "far_last_ts":      0.0,
    "far_last_count":   0,
    "far_total":        0,
    "far_scans":        0,
}


def get_stats() -> dict:
    with _stats_lock:
        return dict(_stats)


def interest_accrual_scanner():

    if not ACCRUAL_SCAN_ENABLED:
        print("[ACCRUAL] scanner disabled (ACCRUAL_SCAN_ENABLED=False)")
        return

    print(
        f"[ACCRUAL] scanner started — "
        f"NEAR(HF {HF_WATCHLIST_THRESHOLD:.2f}–{ACCRUAL_NEAR_HF_MAX:.2f}, "
        f"debt>${ACCRUAL_NEAR_MIN_DEBT_USD/1e3:.0f}k, every {ACCRUAL_NEAR_INTERVAL_SEC}s, "
        f"max {ACCRUAL_NEAR_LIMIT}) | "
        f"FAR(HF {ACCRUAL_NEAR_HF_MAX:.2f}–{ACCRUAL_FAR_HF_MAX:.2f}, "
        f"debt>${ACCRUAL_FAR_MIN_DEBT_USD/1e6:.1f}M, every {ACCRUAL_FAR_INTERVAL_SEC}s, "
        f"max {ACCRUAL_FAR_LIMIT})"
    )

    _last_near = 0.0
    _last_far  = 0.0

    while not KILL_EVENT.is_set():

        KILL_EVENT.wait(timeout=_LOOP_TICK_SEC)
        if KILL_EVENT.is_set():
            break

        try:
            now = time.time()

            # ── NEAR tier ─────────────────────────────────────────────────────
            # HF just above watchlist threshold — highest gradual-accrual risk.
            # Re-fetching HF via hf_batch_worker adds them to watchlist_cache if
            # accrual has pushed HF below HF_WATCHLIST_THRESHOLD since last deep scan.
            if now - _last_near >= ACCRUAL_NEAR_INTERVAL_SEC:
                _last_near = now
                try:
                    candidates = db.get_accrual_scan_candidates(
                        hf_min=HF_WATCHLIST_THRESHOLD,
                        hf_max=ACCRUAL_NEAR_HF_MAX,
                        min_debt_usd=ACCRUAL_NEAR_MIN_DEBT_USD,
                        limit=ACCRUAL_NEAR_LIMIT,
                    )
                    n = len(candidates)
                    if candidates:
                        add_borrowers(candidates, priority=PRIORITY_WARM)
                        print(
                            f"[ACCRUAL] NEAR: {n} queued "
                            f"(HF {HF_WATCHLIST_THRESHOLD:.2f}–{ACCRUAL_NEAR_HF_MAX:.2f}, "
                            f"debt>${ACCRUAL_NEAR_MIN_DEBT_USD/1e3:.0f}k)"
                        )
                    with _stats_lock:
                        _stats["near_last_ts"]    = now
                        _stats["near_last_count"] = n
                        _stats["near_total"]     += n
                        _stats["near_scans"]     += 1
                except Exception as e:
                    print(f"[ACCRUAL] NEAR scan error: {e}")

            # ── FAR tier ──────────────────────────────────────────────────────
            # Larger HF buffer but high absolute debt — "interest cliff" risk:
            # reserveFactor change or borrow rate jump can spike debt suddenly,
            # pushing HF from 1.6-2.5 directly to <1.0 on large positions.
            # Observed: HF=2.18, debt=$10M, profit=$246k (Audit#82 NOT_DETECTED).
            if now - _last_far >= ACCRUAL_FAR_INTERVAL_SEC:
                _last_far = now
                try:
                    candidates = db.get_accrual_scan_candidates(
                        hf_min=ACCRUAL_NEAR_HF_MAX,
                        hf_max=ACCRUAL_FAR_HF_MAX,
                        min_debt_usd=ACCRUAL_FAR_MIN_DEBT_USD,
                        limit=ACCRUAL_FAR_LIMIT,
                    )
                    n = len(candidates)
                    if candidates:
                        add_borrowers(candidates, priority=PRIORITY_COLD)
                        print(
                            f"[ACCRUAL] FAR: {n} queued "
                            f"(HF {ACCRUAL_NEAR_HF_MAX:.2f}–{ACCRUAL_FAR_HF_MAX:.2f}, "
                            f"debt>${ACCRUAL_FAR_MIN_DEBT_USD/1e6:.1f}M)"
                        )
                    with _stats_lock:
                        _stats["far_last_ts"]    = now
                        _stats["far_last_count"] = n
                        _stats["far_total"]     += n
                        _stats["far_scans"]     += 1
                except Exception as e:
                    print(f"[ACCRUAL] FAR scan error: {e}")

        except Exception as e:
            print(f"[ACCRUAL] tick error (worker continues): {e}")
