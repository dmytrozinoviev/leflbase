"""
Pre-signed transaction cache — Stage 17 latency optimization.

decision_worker pre-signs liquidation txs for attack-mode borrowers with a
nonce window (N, N+1) as soon as a position becomes liquidatable. At execution
time, execution_worker skips the ECDSA signing step (~20-30 ms) by sending the
pre-signed raw bytes directly.

Nonce window (2 entries per borrower) protects against the race condition where
another tx consumes nonce N before the pre-signed tx is used.

Multi-operator support (Phase 0 multi-fire, 2026-06-06):
  _cache structure: borrower → {operator_addr → [PreSignedEntry]}
  operator_addr="" is the primary operator (execution_state nonce).
  operator_addr="0x..." is an extra operator from OPERATOR_KEYS.

  ⚠️ le-base Phase 6 (2026-08-11) + review: non-primary entries currently have NO
  reader. get_all_presigned() (their only consumer, feeding the Kairos ordering-slot
  multiplier) is gone with the rest of the Kairos layer. Operator lanes themselves are
  alive — but sniper_gates.py (~L1963) signs them fresh at fire time
  (`raw_tx = None if operator is not None else _presign_cache.get(...)`) and never
  consults this cache for them. decision_worker._try_presign still WRITES per-operator
  entries; left as is deliberately, because with OPERATOR_KEYS=[] (today's Base config)
  that loop signs exactly one account and costs nothing, and deleting it would remove
  the option of presigning operator lanes. Whoever provisions OPERATOR_KEY_1..4 must
  decide then: either wire the operator lane at sniper_gates.py:1963 to read
  get(..., operator_addr=op), or stop writing these entries — not both left dangling.

Entries are invalidated when:
 - nonce doesn't match current nonce_cache
 - TTL (default 30 s) expires
 - gas price drifts more than PRESIGN_GAS_TOLERANCE (10%)
 - borrower is executed / removed from watchlist
"""

import time
import threading
from dataclasses import dataclass, field
from typing import Optional


# ── Constants ──────────────────────────────────────────────────────────────────

PRESIGN_TTL_SEC: float        = 25.0   # C-1 (2026-05-23): 60→25s — must be < TX_DEADLINE_SEC=30 (config.py)
                                       # to avoid stale-deadline "FL: EXPIRED" reverts. calldata embeds
                                       # deadline=time.time()+30 at sign moment; reusing entry in [30s, 60s]
                                       # window triggered contract revert on checkDeadline modifier.
PRESIGN_GAS_TOLERANCE: float  = 0.10   # max allowed gas price drift (10%)
PRESIGN_REFRESH_AGE_SEC: float = 15.0  # C-1: entry старше этого возраста → можно re-signing (was 20s, lowered to leave margin under new 25s TTL)


# ── Data ───────────────────────────────────────────────────────────────────────

@dataclass
class PreSignedEntry:
    borrower:      str
    nonce:         int
    raw_tx:        bytes
    gas_price_wei: int
    operator_addr: str   = ""   # "" = primary; "0x..." = extra operator
    signed_at:     float = field(default_factory=time.time)


_lock:  threading.Lock = threading.Lock()
# borrower → {operator_addr → list[PreSignedEntry]} ordered by nonce ascending
_cache: dict[str, dict[str, list[PreSignedEntry]]] = {}

# Stats for monitoring
_hits:   int = 0
_misses: int = 0


# ── Public API ─────────────────────────────────────────────────────────────────

def store(borrower: str, entries: list[PreSignedEntry], operator_addr: str = "") -> None:
    """
    Store pre-signed tx entries (nonce window) for a borrower and operator.
    Replaces any existing entry for the same borrower+operator_addr combination.
    operator_addr="" → primary operator (execution_state nonce).
    """
    with _lock:
        if borrower not in _cache:
            _cache[borrower] = {}
        _cache[borrower][operator_addr] = entries
    # Этап 0.1 (boundary_stats): presign-поток будущей границы cold→hot.
    try:
        from cache.boundary_stats import bump as _bstats_bump
        _bstats_bump("presign_store")
    except Exception:
        pass


def get(borrower: str, current_nonce: int, current_gas_wei: int,
        operator_addr: str = "") -> Optional[bytes]:
    """
    Return raw_tx bytes if a valid pre-signed entry matches the current nonce.

    Validates:
      - nonce must match exactly
      - entry must not be older than PRESIGN_TTL_SEC
      - gas price must be within PRESIGN_GAS_TOLERANCE of current gas

    Returns None (and falls back to live signing) if no valid entry found.
    operator_addr="" → primary operator.
    """
    global _hits, _misses
    with _lock:
        op_dict = _cache.get(borrower)
        entries = op_dict.get(operator_addr) if op_dict else None

    if not entries:
        _misses += 1
        return None

    now = time.time()
    for entry in entries:
        if entry.nonce != current_nonce:
            continue
        if now - entry.signed_at > PRESIGN_TTL_SEC:
            continue
        gas_drift = abs(entry.gas_price_wei - current_gas_wei) / max(current_gas_wei, 1)
        if gas_drift > PRESIGN_GAS_TOLERANCE:
            continue
        _hits += 1
        return bytes(entry.raw_tx)

    _misses += 1
    return None


# get_all_presigned() удалена (le-base Phase 6 review, 2026-08-11): её единственным
# потребителем был Kairos ordering-slot multiplier в sniper_gates.py, вырезанный этой
# же фазой. Восстановить: `git show 3b5f07f0 -- liquidation_engine_base/cache/presigned_tx_cache.py`.
# См. предупреждение в докстринге модуля о судьбе non-primary записей.


def invalidate(borrower: str) -> None:
    """Remove pre-signed entries for a borrower (e.g. after execution or removal)."""
    with _lock:
        _cache.pop(borrower, None)


def invalidate_all() -> None:
    """Clear entire cache (e.g. after nonce reset from chain)."""
    with _lock:
        _cache.clear()


def evict_stale(max_age_sec: float = PRESIGN_TTL_SEC) -> int:
    """Drop presigned entries older than max_age_sec.

    get() already rejects stale entries (age/nonce/gas) but never removes them.
    Drops a borrower key entirely when all its operator entries are stale.
    Returns the number of borrower keys removed.
    """
    now = time.time()
    removed = 0
    with _lock:
        for borrower in list(_cache.keys()):
            op_dict = _cache[borrower]
            for op_addr in list(op_dict.keys()):
                fresh = [e for e in op_dict[op_addr] if now - e.signed_at <= max_age_sec]
                if not fresh:
                    del op_dict[op_addr]
                else:
                    op_dict[op_addr] = fresh
            if not op_dict:
                del _cache[borrower]
                removed += 1
    return removed


def size() -> int:
    with _lock:
        return len(_cache)


def stats() -> dict:
    total = _hits + _misses
    with _lock:
        op_count = sum(len(d) for d in _cache.values())
    return {
        "cached_borrowers": size(),
        "cached_operator_slots": op_count,
        "hits":             _hits,
        "misses":           _misses,
        "hit_rate":         _hits / total if total > 0 else 0.0,
    }


def has_fresh(borrower: str, max_age_sec: float = PRESIGN_REFRESH_AGE_SEC) -> bool:
    """True if any operator has an entry younger than max_age_sec."""
    with _lock:
        op_dict = _cache.get(borrower)
    if not op_dict:
        return False
    now = time.time()
    for entries in op_dict.values():
        for e in entries:
            if now - e.signed_at <= max_age_sec:
                return True
    return False


def has_any(borrower: str) -> bool:
    """True if borrower has any presigned entries (any operator)."""
    with _lock:
        return bool(_cache.get(borrower))
