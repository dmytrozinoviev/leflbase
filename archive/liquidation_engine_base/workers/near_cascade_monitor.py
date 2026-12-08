"""
Near-Cascade Monitor — G-3 gap closure.

Runs Multicall3 HF checks every 60s for DB borrowers with last_hf in
[HF_WATCHLIST_THRESHOLD, _NCM_HF_MAX) directly via cold pool — bypassing
borrowers_queue. This provides faster cascade detection than interest_accrual_scanner
which goes through borrowers_queue → hf_batch_worker (queue may be backed up with
HOT-tier positions during a cascade).

Two tiers:
  NEAR [1.30, 1.60): all debt sizes, every 60s, max 400 borrowers
       Fills the queue-bypass gap for positions near the watchlist boundary.
  FAR  [1.60, 2.50): min debt $100k, every 120s, max 200 borrowers
       Fills the $100k–$1M gap: interest_accrual_scanner FAR tier requires $1M+.

On detection (on-chain HF < HF_WATCHLIST_THRESHOLD):
  → add_position("PENDING") into watchlist_cache
  → add_addresses() into positions_queue (triggers breakdown worker)

This is additive: interest_accrual_scanner continues as before (queue-path backup).
"""

import time

import services.worker_health_monitor as _health
from cache.watchlist_cache import add_position
from cache.position_cache import Position
from queues.positions_queue import add_addresses
from services.aave_hf_fetcher import AaveHFFetcher
from services.rpc_cold_pool import (
    get_cold_w3 as _get_cold_w3,
    on_cold_429 as _on_cold_429,
    mark_cold_ok as _mark_cold_ok,
    acquire_cold_slot as _acquire_slot,
)
from config import HF_WATCHLIST_THRESHOLD
from core.kill_switch import KILL_EVENT
import db.database as db

# ── Tier configuration ────────────────────────────────────────────────────────
_NCM_NEAR_HF_MAX       = 1.60   # top of NEAR tier
_NCM_FAR_HF_MAX        = 2.50   # top of FAR tier
_NCM_NEAR_MIN_DEBT_USD = 0.0    # include all debt sizes in NEAR (proximity matters)
# FIX-2026-06-26: снят фильтр $100k из FAR-тира. Оригинальный смысл: избежать
# лишней нагрузки на cold pool в steady state. Но он отрезал мелкие позиции
# (last_hf 1.60–2.50, debt <$100k) — ровно тот класс, который при cascade
# падает за пределы admission scan (margin=1.32) и не попадает в NEAR (limit 400).
# Реальный WBTC/USDT $1.44 пропуск в CSV 2026-06-26 — именно этот тип.
# FAR limit остаётся 200 (sorted HF ASC → самые рисковые первые) → нагрузка не растёт.
_NCM_FAR_MIN_DEBT_USD  = 0.0
_NCM_NEAR_INTERVAL_SEC = 60     # run NEAR scan every 60s
_NCM_FAR_INTERVAL_SEC  = 120    # run FAR scan every 120s
_NCM_NEAR_LIMIT        = 500    # max borrowers per NEAR scan (sorted HF ASC); было 400, увеличено для cascade
_NCM_FAR_LIMIT         = 300    # max borrowers per FAR scan; было 200
_NCM_BATCH_SIZE        = 50     # Multicall3 sub-calls per cold pool request
_NCM_LOOP_TICK_SEC     = 10     # main loop sleep tick


def near_cascade_monitor():

    print(
        f"[NCM] near cascade monitor started — "
        f"NEAR(HF {HF_WATCHLIST_THRESHOLD:.2f}–{_NCM_NEAR_HF_MAX:.2f}, "
        f"every {_NCM_NEAR_INTERVAL_SEC}s, max {_NCM_NEAR_LIMIT}) | "
        f"FAR(HF {_NCM_NEAR_HF_MAX:.2f}–{_NCM_FAR_HF_MAX:.2f}, "
        f"debt>${_NCM_FAR_MIN_DEBT_USD/1e3:.0f}k, every {_NCM_FAR_INTERVAL_SEC}s, max {_NCM_FAR_LIMIT})"
    )

    _last_near = 0.0
    _last_far  = 0.0
    _iter      = 0

    w3 = _get_cold_w3()
    hf_fetcher = AaveHFFetcher(w3)

    while not KILL_EVENT.is_set():

        _health.heartbeat("near_cascade_monitor")

        now = time.time()
        _near_due = (now - _last_near) >= _NCM_NEAR_INTERVAL_SEC
        _far_due  = (now - _last_far)  >= _NCM_FAR_INTERVAL_SEC

        if not _near_due and not _far_due:
            time.sleep(_NCM_LOOP_TICK_SEC)
            continue

        _iter += 1
        # Refresh cold pool provider periodically to pick up rotations
        if _iter % 20 == 0:
            w3_new = _get_cold_w3()
            if w3_new is not w3:
                w3 = w3_new
                hf_fetcher = AaveHFFetcher(w3)
                print(f"[NCM] provider rotated → {w3.provider.endpoint_uri}")

        if _near_due:
            _last_near = time.time()
            _run_tier(
                hf_fetcher,
                hf_min=HF_WATCHLIST_THRESHOLD,
                hf_max=_NCM_NEAR_HF_MAX,
                min_debt_usd=_NCM_NEAR_MIN_DEBT_USD,
                limit=_NCM_NEAR_LIMIT,
                label="NEAR",
            )
            # Refresh provider reference after tier (429 rotation may have occurred)
            w3 = _get_cold_w3()
            hf_fetcher = AaveHFFetcher(w3)

        if _far_due:
            _last_far = time.time()
            _run_tier(
                hf_fetcher,
                hf_min=_NCM_NEAR_HF_MAX,
                hf_max=_NCM_FAR_HF_MAX,
                min_debt_usd=_NCM_FAR_MIN_DEBT_USD,
                limit=_NCM_FAR_LIMIT,
                label="FAR",
            )
            w3 = _get_cold_w3()
            hf_fetcher = AaveHFFetcher(w3)


def _run_tier(
    hf_fetcher: AaveHFFetcher,
    hf_min: float,
    hf_max: float,
    min_debt_usd: float,
    limit: int,
    label: str,
) -> None:
    """Fetch DB candidates for tier, run Multicall3, push below-threshold to watchlist."""
    try:
        borrowers = db.get_accrual_scan_candidates(
            hf_min, hf_max, min_debt_usd=min_debt_usd, limit=limit
        )
    except Exception as e:
        print(f"[NCM] {label} db error: {e}")
        return

    if not borrowers:
        return

    promoted  = 0
    checked   = 0
    _w3_local = hf_fetcher  # alias for clarity inside loop

    for i in range(0, len(borrowers), _NCM_BATCH_SIZE):
        batch = borrowers[i:i + _NCM_BATCH_SIZE]
        try:
            _acquire_slot()
            accounts = _w3_local.fetch_batch(batch)
            if accounts:
                _mark_cold_ok()
        except Exception as e:
            if _on_cold_429(e):
                # rotate — caller refreshes provider after _run_tier returns
                print(f"[NCM] {label} 429 — provider will rotate")
            else:
                print(f"[NCM] {label} batch error: {e}")
            time.sleep(2)
            continue

        if not accounts:
            continue

        checked += len(accounts)
        watchlist_cands: list[str] = []

        for acc in accounts:
            borrower = acc["address"]
            hf       = acc["hf"]
            debt_usd = acc["debt_usd"]
            coll_usd = acc["collateral_usd"]

            db.upsert_borrower(borrower, hf=hf, debt_usd=debt_usd, coll_usd=coll_usd)

            if hf < HF_WATCHLIST_THRESHOLD:
                pos = Position(collateral_amount=coll_usd, debt_amount=debt_usd, liq_price=0.0)
                add_position("PENDING", borrower, pos)
                watchlist_cands.append(borrower)
                promoted += 1
                print(
                    f"[NCM] {label} cascade-drop: {borrower[:12]}... "
                    f"HF={hf:.3f} debt=${debt_usd:.0f} → watchlist"
                )

        if watchlist_cands:
            add_addresses(watchlist_cands)

    if checked > 0:
        print(f"[NCM] {label} done: {checked} on-chain, {promoted} promoted → watchlist")
