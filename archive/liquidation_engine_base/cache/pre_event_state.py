"""
Per-borrower PRE_EVENT backoff state (BUG-83-C, 2026-05-16).

PRE_EVENT_FIRE is triggered when the pre-confirmation feed sees a Chainlink oracle
update before it is final (is_oracle_pending=True) — on Arbitrum that was a keeper TX
in the raw sequencer feed, on Base it is an AnswerUpdated inside a flashblock
(services/flashblocks_feed.py, 2026-08-11). When Chainlink updates oracle in rapid
succession during a fast price drop, each keeper TX retriggers PRE_EVENT_FIRE.
If our broadcast lands BEFORE the keeper TX is included (inclusion < 0), the
oracle on-chain is still stale and Aave reverts not_liquidatable.

Without backoff this becomes a chain loop: fire → revert → cooldown ends just
as next keeper TX arrives → fire again. Observed 2026-05-16 07:13–07:15:
6 consecutive PRE_EVENT reverts on one borrower over 77s, all with inclusion
in the [-176ms, -681ms] range — 7 wasted TX, 0 successful liquidations.

This module tracks per-borrower consecutive bad-inclusion reverts and trips a
backoff when threshold is reached. While in backoff, sniper_loop blocks
PRE_EVENT_FIRE for that borrower but still allows normal FIRE (when oracle
catches up and the regular gate passes).

FIX-PROLIV-4 (2026-05-22): tightened thresholds. Original _BAD_INCL_MS=-200ms
was too strict: shots with inclusion=-77ms/-68ms didn't count, backoff never
triggered. _N_BAD=2 meant the first revert had zero protection. _BACKOFF_SEC=30s
expired before the next oracle round. New values: any inclusion<0 counts (0.0),
first bad revert trips immediately (N=1), 120s covers multiple rapid oracle rounds.

FIX-2.4 (2026-06-10, аудит пролива 06-05): _N_BAD 1→3. PRE_EVENT — лучший путь
(hit rate 6.7% против 0.9% общих, 2 из 5 успехов за сутки), а N=1 выключал его
на 120s после ПЕРВОГО же раннего реверта (кейс 7 аудита: 18:53:10, 04:34:03,
04:34:07). Контекст изменений после FIX-PROLIV-4: (а) FIX-1.10 закрыл broadcast
чёрную дыру (gattaca-победитель отменял sequencer-путь — TX вообще не доезжали),
(б) FIX-2.3 убрал NOT_LIQ_BLOCK при подтверждённом HF<1 — цена раннего реверта
теперь ~$0.01 газа, а не потерянная позиция. Один промах больше не повод гасить
единственный работающий режим; 3 подряд — уже системный ранний инклюжен.
"""

import threading
import time

_N_BAD = 3                # bad-inclusion reverts before tripping backoff (FIX-2.4: 1→3)
_BAD_INCL_MS = 0.0        # inclusion below this = "we landed before keeper TX"
_BACKOFF_SEC = 120.0      # PRE_EVENT block duration after trip
_CLEANUP_INTERVAL = 300.0 # purge expired entries every 5 min

_lock = threading.Lock()
_bad_count: dict[str, int] = {}
_backoff_until: dict[str, float] = {}
_last_cleanup = 0.0


def record_revert(borrower: str, inclusion_ms: float | None) -> None:
    """Called by receipt_collector when a PRE_EVENT-marked TX reverts.

    inclusion_ms < _BAD_INCL_MS (0.0) → increment bad counter; trip backoff at _N_BAD.
    inclusion_ms >= 0 or None → reset counter (revert wasn't caused by
    landing-too-early; some other revert cause is at play).
    """
    if inclusion_ms is None:
        return
    now = time.time()
    with _lock:
        if inclusion_ms < _BAD_INCL_MS:
            n = _bad_count.get(borrower, 0) + 1
            _bad_count[borrower] = n
            if n >= _N_BAD:
                _backoff_until[borrower] = now + _BACKOFF_SEC
                print(
                    f"[SNIPER] PRE_EVENT_BACKOFF {borrower[:10]}... "
                    f"{n} consecutive reverts with inclusion<{_BAD_INCL_MS:.0f}ms "
                    f"→ block PRE_EVENT_FIRE for {_BACKOFF_SEC:.0f}s"
                )
        else:
            _bad_count.pop(borrower, None)


def record_success(borrower: str) -> None:
    """Reset PRE_EVENT state on successful liquidation."""
    with _lock:
        _bad_count.pop(borrower, None)
        _backoff_until.pop(borrower, None)


def is_blocked(borrower: str) -> bool:
    """True if borrower is in PRE_EVENT backoff window."""
    global _last_cleanup
    now = time.time()
    with _lock:
        # Periodic lazy cleanup of expired entries (covers borrowers whose backoff
        # ran out but were never re-queried). Runs regardless of whether the
        # specific queried borrower is blocked.
        if now - _last_cleanup > _CLEANUP_INTERVAL:
            _last_cleanup = now
            _expired = [b for b, t in _backoff_until.items() if t <= now]
            for b in _expired:
                _backoff_until.pop(b, None)
                _bad_count.pop(b, None)
        ts = _backoff_until.get(borrower, 0.0)
        if ts > 0 and now < ts:
            return True
        if ts > 0:
            _backoff_until.pop(borrower, None)
            _bad_count.pop(borrower, None)
    return False
