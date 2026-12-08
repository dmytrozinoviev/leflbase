import time

import services.worker_health_monitor as _health
from queues.borrowers_queue import get_batch
from queues.positions_queue import add_addresses

from cache.watchlist_cache import add_position, snapshot as _wl_snapshot
from cache.position_cache import Position
from cache.price_cache import get_price

from services.aave_hf_fetcher import AaveHFFetcher

import db.database as db

from config import HF_WATCHLIST_THRESHOLD, HF_MAINTAIN_THRESHOLD
from services.rpc_cold_pool import get_cold_w3 as _get_cold_w3, on_cold_429 as _on_cold_429, mark_cold_ok as _mark_cold_ok, acquire_cold_slot as _acquire_slot
from tg import notifier as _notifier


def hf_batch_worker():

    print("[HF_BATCH] worker started")

    # Initialize w3 and fetcher inside function — not at module level.
    # Module-level w3 was permanently stuck on the provider at import time
    # and never rotated when the priority[0] provider 429d. Now re-creates fetcher
    # on provider rotation.
    w3 = _get_cold_w3()
    hf_fetcher = AaveHFFetcher(w3)
    _iter = 0  # periodic provider refresh counter

    while True:

        _health.heartbeat("hf_batch_worker")

        # Every 30 iters (~20s at 1.5 req/s): refresh provider so FIX-C1 can
        # switch back to the priority[0] free provider once a startup cascade clears
        # any degraded-provider assignment picked up during cold-pool contention.
        _iter += 1
        if _iter % 30 == 0:
            w3_new = _get_cold_w3()
            if w3_new is not w3:
                w3 = w3_new
                hf_fetcher = AaveHFFetcher(w3)

        borrowers = get_batch(20)  # BUG-89: reduced from 50 → 20 sub-calls per aggregate3 to lower OOG risk on free RPCs

        if not borrowers:
            time.sleep(1)
            continue

        try:
            _acquire_slot()  # FIX-S4: глобальный 2 req/s слот (shared с position_breakdown и др.)
            accounts = hf_fetcher.fetch_batch(borrowers)
            if accounts:
                _mark_cold_ok()
        except Exception as e:
            # fetch_batch re-raises 429/rate-limit errors — rotate cold pool provider.
            if _on_cold_429(e):
                w3 = _get_cold_w3()
                hf_fetcher = AaveHFFetcher(w3)
                print(f"[HF_BATCH] provider rotated → {w3.provider.endpoint_uri}")
            else:
                print(f"[HF_BATCH] fetch error: {e}")
            time.sleep(1)
            continue

        if not accounts:
            continue

        watchlist_candidates = []

        # BUG-88 (2026-05-18): build a snapshot of currently watchlisted borrowers
        # once per batch for O(1) lookup below. Needed to detect stale bootstrap entries
        # whose on-chain HF has recovered above threshold but liq_price_updated_at hasn't
        # been refreshed (because hf_batch previously skipped breakdown for HF >= 1.30).
        _wl_snap = _wl_snapshot()
        _wl_borrowers: set[str] = {b for pos_dict in _wl_snap.values() for b in pos_dict}
        # Borrowers already holding a real (breakdown-computed) liq_price. OBSERVATION
        # positions (HF in [1.03, 1.30)) that are already tracked DON'T need another
        # breakdown — their cached liq_price is the projection baseline and only drifts
        # via accrual (slow) / composition (Aave events). This is what keeps the
        # breakdown queue from being saturated by the 1.03–1.30 bulk (2026-05-27 audit).
        _wl_with_liq: set[str] = {
            b for pos_dict in _wl_snap.values()
            for b, p in pos_dict.items()
            if getattr(p, "liq_price", 0.0) and p.liq_price > 0
        }

        # Resolve collateral/debt symbols for the whole batch (one query) so we can
        # stamp the price-at-measurement baseline used by admission projection.
        _syms = db.get_position_symbols([acc["address"] for acc in accounts])

        for acc in accounts:

            borrower = acc["address"]
            hf       = acc["hf"]
            debt_usd = acc["debt_usd"]
            coll_usd = acc["collateral_usd"]

            # HF-projection baseline: price of this borrower's primary collateral/debt
            # at the moment we measured `hf`. None when symbol/price unknown → upsert
            # COALESCE preserves any prior baseline rather than wiping it to 0.
            _cs, _ds = _syms.get(borrower, (None, None))
            _cp = get_price(_cs) if _cs else None
            _dp = get_price(_ds) if _ds else None

            # Persist to DB. coll_symbol feeds the asset-aware deep scan threshold
            # (2026-05-29 RPC free-pool drain fix).
            db.upsert_borrower(
                borrower, hf=hf, debt_usd=debt_usd, coll_usd=coll_usd,
                coll_price=_cp, debt_price=_dp, coll_symbol=_cs,
            )

            if hf < HF_WATCHLIST_THRESHOLD:
                # MAINTAINED (HF < 1.03): always (re)breakdown for fresh liq_price + presign.
                # OBSERVATION (1.03 ≤ HF < 1.30): breakdown ONCE to establish the liq_price
                # baseline, then skip — re-running breakdown on the 1.03–1.30 bulk is exactly
                # what overloaded the queue. Window entry is detected in-memory for free.
                _already_tracked = borrower in _wl_with_liq
                if hf < HF_MAINTAIN_THRESHOLD or not _already_tracked:
                    # Detect accrual-triggered transitions: borrower was ABOVE watchlist
                    # threshold in DB (last_hf > 1.30) but is now below — HF dropped
                    # without a price update.  Alert on two severities:
                    #   jump: prev_hf > 1.30 AND new hf < 1.0 → directly liquidatable (rare, $M-class)
                    #   promoted: prev_hf > 1.30 AND new hf in [1.0, 1.30) → entered watchlist via accrual
                    try:
                        _prev = db.get_borrower(borrower)
                        _prev_hf = float(_prev["last_hf"]) if _prev and _prev["last_hf"] else 0.0
                        if _prev_hf > HF_WATCHLIST_THRESHOLD:
                            if hf < 1.0:
                                _notifier.notify_accrual_jump(borrower, _prev_hf, hf, debt_usd)
                            else:
                                _notifier.notify_accrual_promoted(borrower, _prev_hf, hf, debt_usd)
                    except Exception:
                        pass  # never block the batch loop on notification failures

                    _tier = "MAINTAIN" if hf < HF_MAINTAIN_THRESHOLD else "OBSERVE-init"
                    print(f"[HF_BATCH] {borrower} HF={hf:.3f} debt=${debt_usd:.0f} → watchlist ({_tier})")
                    # Placeholder until position_breakdown_worker fills real data
                    pos = Position(
                        collateral_amount=coll_usd,
                        debt_amount=debt_usd,
                        liq_price=0.0,
                    )
                    add_position("PENDING", borrower, pos)
                    watchlist_candidates.append(borrower)
                # else: OBSERVATION already-tracked → keep, DB baseline refreshed, no breakdown.

            elif borrower in _wl_borrowers:
                # BUG-88 (2026-05-18): borrower was added to watchlist by bootstrap with a
                # stale liq_price (e.g. WETH/WBTC where WBTC rose after boot). On-chain HF
                # is now ≥ 1.30, but hf_batch previously skipped breakdown for this case →
                # liq_price_updated_at stayed from boot → STALE_BLOCK loop with no exit.
                # Send to breakdown so it can properly evict (wl_remove path at HF ≥ threshold).
                watchlist_candidates.append(borrower)

        if watchlist_candidates:
            add_addresses(watchlist_candidates)
            print(f"[HF_BATCH] {len(watchlist_candidates)} sent to breakdown")

        # acquire_cold_slot() выше обеспечивает глобальный 2 req/s лимит — sleep не нужен.
