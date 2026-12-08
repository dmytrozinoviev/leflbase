"""
Morpho record cache (Phase C / C7, 2026-07-20) — isolated, Aave-safe.

Mirror of cache/compound_record_cache.py. The shared Position class uses __slots__, so the
Morpho-specific data the trigger gate needs to encode liquidateMorpho calldata (market_id,
market_params, collateral_raw, borrow_raw, oracle_price, presigned calldata) cannot live on
the Position object. This tiny thread-safe cache holds that fetcher record keyed by borrower.

Landed with the gate in S3 (the gate reads it at fire time). The ISOLATED feeder
(workers/morpho_scan_worker.py) that WRITES it alongside each morpho_watchlist Position, and
evicts on recover/liquidate, lands in S4/C8 — until then the DRY_RUN harness/tests populate it
directly. Zero coupling to the Aave hot path / Compound feeder (Invariants #1/#2/#3).
"""

from __future__ import annotations

import threading
import time

_lock = threading.Lock()
_records: dict[str, dict] = {}   # checksum borrower -> fetcher record
# BR12 (BR0 §5.10, F16): последняя запись снятого заёмщика — строка `[MORPHO_MISSED]` пишется
# после Liquidate, когда эвикция уже сняла запись (07.10: hf_last=None у трёх целей cbXRP,
# которые гейт вёл секундой раньше). Только для телеметрии; ограниченный размер.
_last_removed: dict[str, tuple[dict, float]] = {}
_LAST_REMOVED_MAX = 2048


def put(borrower: str, record: dict) -> None:
    with _lock:
        _records[borrower] = record


def get(borrower: str) -> dict | None:
    with _lock:
        return _records.get(borrower)


def remove(borrower: str) -> None:
    with _lock:
        rec = _records.pop(borrower, None)
        if rec is not None:
            _last_removed[borrower] = (rec, time.time())
            if len(_last_removed) > _LAST_REMOVED_MAX:
                for k in sorted(_last_removed, key=lambda k: _last_removed[k][1])[:_LAST_REMOVED_MAX // 4]:
                    _last_removed.pop(k, None)


def last_known(borrower: str, max_age_s: float = 600.0) -> dict | None:
    """Живая запись или снятая не раньше max_age_s назад (телеметрия промахов)."""
    with _lock:
        rec = _records.get(borrower)
        if rec is not None:
            return rec
        ent = _last_removed.get(borrower)
    if ent is None or time.time() - ent[1] > max_age_s:
        return None
    return ent[0]


def count() -> int:
    with _lock:
        return len(_records)


def all_borrowers() -> list[str]:
    with _lock:
        return list(_records.keys())
