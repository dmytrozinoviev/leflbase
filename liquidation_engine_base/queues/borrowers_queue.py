"""Priority-aware borrowers queue with backpressure.

Producers (10 callsites) push borrower addresses; hf_batch_worker is the sole consumer.

Priority tiers:
  PRIORITY_HOT  = 0  — Borrow event, liquidation_call_monitor, hf_worker near-scan
  PRIORITY_WARM = 1  — interest_accrual NEAR, borrow_scanner catch-up
  PRIORITY_COLD = 2  — subgraph_sync, bootstrap_borrowers, deep_scan, OBSERVATION refresh

Backpressure (symmetric with positions_queue):
  qsize > _BACKPRESSURE_THRESHOLD=5000  → drop PRIORITY_COLD adds
  qsize > _HARD_CAP=30000               → drop all non-HOT adds

Dedup: address already in queue at same-or-better priority is skipped. Lower priority
number = higher priority. Priority upgrade replaces existing entry.

History:
  2026-05-28: introduced after deep audit (P0 #1) — old impl was a plain FIFO Queue()
  with no priority + no bounds. subgraph_sync (v2.12) dump of 63k addresses + Borrow
  event for HF=0.95 borrower would block HOT processing for ~3h (drain rate 6-20/s).
"""

import itertools
import threading
from queue import PriorityQueue, Empty

PRIORITY_HOT  = 0
PRIORITY_WARM = 1
PRIORITY_COLD = 2

_q: PriorityQueue = PriorityQueue()
_counter = itertools.count()
_lock = threading.Lock()
_in_queue: dict[str, int] = {}

_BACKPRESSURE_THRESHOLD = 5000
_HARD_CAP = 30000
_dropped: int = 0


def add_borrowers(addresses, priority: int = PRIORITY_WARM) -> int:
    """Add addresses with given priority. Default WARM for backward compat.

    Returns the number of addresses actually enqueued — 0 means the whole batch hit
    backpressure and was discarded. Added 2026-08-02: backpressure drops the ENTIRE
    list, silently, and a caller that has already paid to compute its batch (e.g. the
    resurrect sweep's on-chain probe) needs to know so it can retry instead of
    recording the work as done. Previously returned None; no caller used the value.
    """
    global _dropped
    if not addresses:
        return 0
    addrs = list(addresses) if not isinstance(addresses, list) else addresses
    with _lock:
        qsize = _q.qsize()
        if qsize > _HARD_CAP and priority != PRIORITY_HOT:
            _dropped += len(addrs)
            if _dropped % 5000 == 0:
                print(f"[BORROWERS_QUEUE] HARD_CAP backpressure: dropped {_dropped} non-HOT (qsize={qsize})")
            return 0
        if qsize > _BACKPRESSURE_THRESHOLD and priority == PRIORITY_COLD:
            _dropped += len(addrs)
            if _dropped % 5000 == 0:
                print(f"[BORROWERS_QUEUE] SOFT backpressure: dropped {_dropped} COLD (qsize={qsize})")
            return 0
        added = 0
        for addr in addrs:
            existing = _in_queue.get(addr)
            if existing is None or priority < existing:
                _q.put((priority, next(_counter), addr))
                _in_queue[addr] = priority
                added += 1
        return added


def get_batch(max_size: int = 50):
    """Pull up to max_size addresses, highest priority first."""
    batch = []
    while len(batch) < max_size:
        try:
            priority, _, addr = _q.get_nowait()
        except Empty:
            break
        with _lock:
            cur = _in_queue.get(addr)
            if cur is None or cur < priority:
                continue  # stale entry (a better-priority duplicate is still in queue)
            _in_queue.pop(addr, None)
        batch.append(addr)
    return batch


def get_queue_depth() -> int:
    return _q.qsize()


def get_dropped_count() -> int:
    return _dropped


def reset_dropped_count() -> None:
    """For TG /queue command — read + reset."""
    global _dropped
    _dropped = 0
