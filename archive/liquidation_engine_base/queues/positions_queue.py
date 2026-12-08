"""
Priority-aware positions queue with deduplication.

Three priority tiers — processed highest-priority-first:
  PRIORITY_HOT  = 0  — HF < 1.02 or emergency (watchdog, cluster hits)
  PRIORITY_WARM = 1  — HF 1.02–1.08
  PRIORITY_COLD = 2  — HF ≥ 1.08 (default for backward-compat callers)

Within the same priority, FIFO order is preserved via a monotonic counter.

Deduplication: an address already in the queue is skipped unless the new
priority is higher (lower number). This prevents the same borrower from being
processed 3-4× per watchdog cycle (watchdog + HOT tier + drift-trigger all
queue the same stale addresses simultaneously).

Priority upgrade: if addr is queued at COLD and watchdog re-queues at HOT,
the HOT entry is added and the stale COLD entry is discarded when dequeued.
"""

import itertools
import threading
import time as _time
from queue import PriorityQueue, Empty

PRIORITY_HOT  = 0
PRIORITY_WARM = 1
PRIORITY_COLD = 2

_positions_queue: PriorityQueue = PriorityQueue()
_counter = itertools.count()   # tiebreaker — guarantees FIFO within same priority
_lock = threading.Lock()
# Maps addr → best (lowest number = highest) priority currently scheduled.
# Entry removed when address is actually dequeued for processing.
_in_queue: dict[str, int] = {}

# OOM-INVESTIGATION 2026-05-24:
# Discovered via tracemalloc: 16423 LIVE entries in queue (not stale). Compaction
# sweep proved drained=16 vs survived=16423 — это dequeue bottleneck, не leak.
# breakdown_worker drainage 3 workers × 3 req/s = 180/min vs REFRESH adds ~270/min
# (WARM 280/cycle, COLD 270/cycle, HOT drift 42/min) → +120/min growth.
#
# Two-layer defence:
#  1. _COMPACT_THRESHOLD — попытаться очистить stale (works when leak exists)
#  2. _BACKPRESSURE_THRESHOLD — drop LOW-priority adds (COLD/WARM) when queue bloated
#     HOT всегда проходит (это критично для liquidations).
_COMPACT_THRESHOLD = 2000          # trigger sweep if qsize >= this
_COMPACT_COOLDOWN_SEC = 60.0       # at most one sweep per minute (heavy O(N) op)
_BACKPRESSURE_THRESHOLD = 5000     # qsize > this → drop COLD adds, WARM downgraded
_HARD_CAP = 20000                  # qsize > this → drop everything except HOT
_last_compact_ts: float = 0.0
_dropped_count: int = 0            # cumulative dropped from backpressure (for logging)


def _compact_locked() -> tuple[int, int]:
    """Drain stale entries. MUST be called with _lock held.
    Returns (drained, survived) counts."""
    survivors = []
    drained = 0
    while True:
        try:
            entry = _positions_queue.get_nowait()
        except Empty:
            break
        priority, _ctr, addr = entry
        cur = _in_queue.get(addr)
        # Entry is "live" only if _in_queue still has THIS priority for THIS addr.
        # (If _in_queue priority is LOWER = better = there's a newer HOT entry → this is stale.
        #  If _in_queue has no entry → addr was already dequeued via another stale-skip → also stale.)
        if cur is not None and cur == priority:
            survivors.append(entry)
        else:
            drained += 1
    for entry in survivors:
        _positions_queue.put(entry)
    return drained, len(survivors)


def add_addresses(addresses, priority: int = PRIORITY_COLD):
    global _last_compact_ts, _dropped_count
    with _lock:
        # Auto-compaction when queue bloats from priority-upgrade leak
        qsize = _positions_queue.qsize()
        if qsize >= _COMPACT_THRESHOLD:
            now = _time.time()
            if now - _last_compact_ts >= _COMPACT_COOLDOWN_SEC:
                _last_compact_ts = now
                drained, survived = _compact_locked()
                qsize = _positions_queue.qsize()  # refresh after compaction
                print(f"[POSITIONS_QUEUE] compact: drained={drained} survived={survived} "
                      f"(was qsize before={qsize+drained}, now={qsize})")

        # Backpressure: drop LOW priority adds if queue still bloated
        # HOT всегда проходит. WARM/COLD режутся.
        effective_priority = priority
        if qsize > _HARD_CAP and priority != PRIORITY_HOT:
            _dropped_count += len(list(addresses) if not hasattr(addresses, '__len__') else addresses)
            if _dropped_count % 1000 == 0:
                print(f"[POSITIONS_QUEUE] backpressure HARD: dropped {_dropped_count} non-HOT total (qsize={qsize})")
            return
        if qsize > _BACKPRESSURE_THRESHOLD:
            if priority == PRIORITY_COLD:
                # Drop COLD entirely
                _dropped_count += len(list(addresses) if not hasattr(addresses, '__len__') else addresses)
                if _dropped_count % 5000 == 0:
                    print(f"[POSITIONS_QUEUE] backpressure SOFT: dropped {_dropped_count} COLD total (qsize={qsize})")
                return
            if priority == PRIORITY_WARM:
                # WARM downgraded to COLD (won't impact urgent stuff)
                effective_priority = PRIORITY_COLD

        _n_seen = 0
        for addr in addresses:
            _n_seen += 1
            existing = _in_queue.get(addr)
            if existing is None or effective_priority < existing:
                # New address or priority upgrade (e.g. COLD → HOT)
                _positions_queue.put((effective_priority, next(_counter), addr))
                _in_queue[addr] = effective_priority
            # else: already queued at same or better priority — skip (dedup)

    # Этап 0.1 (boundary_stats): requeue-поток будущей границы hot→cold.
    if _n_seen:
        try:
            from cache.boundary_stats import bump as _bstats_bump
            _stream = {PRIORITY_HOT: "requeue_hot", PRIORITY_WARM: "requeue_warm"}.get(
                effective_priority, "requeue_cold")
            _bstats_bump(_stream, _n_seen)
        except Exception:
            pass


def get_queue_depth() -> int:
    return _positions_queue.qsize()


def get_batch(size: int = 20) -> list:
    batch = []
    while len(batch) < size:
        try:
            priority, _, addr = _positions_queue.get_nowait()
        except Empty:
            break
        with _lock:
            cur = _in_queue.get(addr)
            if cur is None or cur < priority:
                # Stale entry: addr already processed (cur is None) or a
                # higher-priority entry is still ahead in the queue (cur < priority).
                continue
            _in_queue.pop(addr, None)
        batch.append(addr)
    return batch


def get_batch_with_priority(size: int = 20) -> list[tuple[int, str]]:
    """Like get_batch() but returns (priority, addr) tuples.

    Allows callers to apply priority-aware fallback logic — e.g. HOT positions
    can be retried via a reliable paid RPC when the cold pool returns 429.
    """
    batch = []
    while len(batch) < size:
        try:
            priority, _, addr = _positions_queue.get_nowait()
        except Empty:
            break
        with _lock:
            cur = _in_queue.get(addr)
            if cur is None or cur < priority:
                continue
            _in_queue.pop(addr, None)
        batch.append((priority, addr))
    return batch
