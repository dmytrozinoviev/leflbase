"""
Protocol-agnostic circuit breaker (Safety Gate Floor, 2026-06-17).

Mirrors Aave's Gate 0② (is_contract_revert_blocked) for NON-Aave protocols, which run the
thin per-adapter gate and otherwise have ONLY a per-borrower cooldown — so a systemic fault
sprays fires with no global brake. The Compound cold-start incident (2026-06-17) hit 25
DISTINCT borrowers (1–3 reverts each): a per-borrower breaker alone never trips on that, so
this module also keeps a PROTOCOL-GLOBAL rule that pauses the whole protocol on a burst.

State is in-memory / thread-safe / self-contained (unit-testable, no engine deps). Fed by
the revert path (services.receipt_collector, a compound-guarded hook that never touches the
Aave branch); queried by SafetyGateFloor. record_revert ignores protocol=="aave".

Rules (window_sec, count_threshold, block_sec), all config-overridable:
  per-borrower not_liquidatable : ≥4/60s → 5min ;  ≥6/6h → 1h (persistent/zombie)
  per-borrower not_liq early(incl<0): ≥2/90s → 60s   (landing-too-early)
  per-borrower contract_revert  : ≥3/30min → 30min
  per-borrower swap_oog         : 1 → 24h
  per-borrower revert (generic) : ≥6/120s → 120s
  PROTOCOL-GLOBAL any revert     : ≥10/60s → 5min      (cross-borrower systemic burst)
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque

import config

# category -> list[(window_sec, threshold, block_sec)]
_RULES: dict[str, list] = {
    "not_liquidatable":       getattr(config, "CB_NOT_LIQ_RULES", [(60.0, 4, 300.0), (21600.0, 6, 3600.0)]),
    "not_liquidatable_early": getattr(config, "CB_NOT_LIQ_EARLY_RULES", [(90.0, 2, 60.0)]),
    "contract_revert":        getattr(config, "CB_CONTRACT_REVERT_RULES", [(1800.0, 3, 1800.0)]),
    "swap_oog":               getattr(config, "CB_SWAP_OOG_RULES", [(1.0, 1, 86400.0)]),
    "revert":                 getattr(config, "CB_REVERT_RULES", [(120.0, 6, 120.0)]),
}
# protocol-global (across ALL borrowers of a protocol) — counts every revert category
_GLOBAL_RULES: list = getattr(config, "CB_GLOBAL_RULES", [(60.0, 10, 300.0)])
# CBN (30.10): not_liquidatable — свой, мягкий глобальный счётчик (см. record_revert)
_GLOBAL_NOT_LIQ_RULES: list = getattr(config, "CB_GLOBAL_NOT_LIQ_RULES", [(60.0, 25, 60.0), (600.0, 100, 600.0)])
_GLOBAL_KEY = "*"
_MAXLEN = 256

_lock = threading.Lock()
_ev: dict[tuple, deque] = defaultdict(lambda: deque(maxlen=_MAXLEN))   # (proto,borrower,cat) -> ts
_gev: dict[str, deque] = defaultdict(lambda: deque(maxlen=_MAXLEN))    # proto -> ts (global)
_gev_nl: dict[str, deque] = defaultdict(lambda: deque(maxlen=_MAXLEN)) # proto -> ts (global, not_liquidatable)
_blocks: dict[tuple, tuple] = {}                                       # (proto,borrower|*) -> (until,reason)


def _prune(dq: deque, window: float, now: float) -> None:
    while dq and (now - dq[0]) > window:
        dq.popleft()


def _trip(dq: deque, rules: list, now: float, proto: str, who: str, reason: str) -> None:
    if not rules:
        return
    _prune(dq, max(r[0] for r in rules), now)
    for window, threshold, block_sec in rules:
        if sum(1 for ts in dq if (now - ts) <= window) >= threshold:
            until = now + block_sec
            prev = _blocks.get((proto, who))
            if prev is None or until > prev[0]:
                _blocks[(proto, who)] = (until, reason)


def record_revert(protocol: str, borrower: str, category: str,
                  inclusion_ms: float | None = None, now: float | None = None) -> None:
    """Record one revert and apply blocks if any rule trips. Best-effort, never raises.
    Aave is ignored (compound-guarded at the call site AND here)."""
    if not protocol or protocol == "aave" or not borrower:
        return
    now = now if now is not None else time.time()
    cats = [category]
    if category == "not_liquidatable" and inclusion_ms is not None and inclusion_ms < 0:
        cats.append("not_liquidatable_early")
    with _lock:
        for cat in cats:
            rules = _RULES.get(cat)
            if rules:
                dq = _ev[(protocol, borrower, cat)]
                dq.append(now)
                _trip(dq, rules, now, protocol, borrower, cat)
        # protocol-global burst (any category). RC (15.10): проигранная гонка (competitor) —
        # не сбой системы: раунд transmit = до 6–8 выстрелов, два проигранных раунда за минуту
        # остановили бы весь протокол на 5 мин посреди пролива. CB_GLOBAL_COUNT_COMPETITOR=1 — откат.
        if category == "competitor" and not bool(getattr(config, "CB_GLOBAL_COUNT_COMPETITOR", False)):
            return
        # CBN (30.10): «на посадке уже здорова» (MorphoSkipped ~40–90k газа) — не сбой системы, а цель,
        # которую взял Atlas/бэкранер или цена ещё не применена. 30.10 00:19:05 ~10 таких за минуту
        # остановили Morpho на 5 мин ровно на пике пролива (не-Atlas $16.5k в окне). Свой порог —
        # CB_GLOBAL_NOT_LIQ_RULES (деф. 25/60 с → 60 с, 100/10 мин → 10 мин). CB_GLOBAL_COUNT_NOT_LIQ=1 — откат.
        if category == "not_liquidatable" and not bool(getattr(config, "CB_GLOBAL_COUNT_NOT_LIQ", False)):
            g = _gev_nl[protocol]
            g.append(now)
            _trip(g, _GLOBAL_NOT_LIQ_RULES, now, protocol, _GLOBAL_KEY, "protocol_burst_not_liq")
            return
        g = _gev[protocol]
        g.append(now)
        _trip(g, _GLOBAL_RULES, now, protocol, _GLOBAL_KEY, "protocol_burst")


def is_blocked(protocol: str, borrower: str, now: float | None = None) -> tuple[bool, str]:
    """(blocked, reason). Blocked if EITHER the per-borrower OR the protocol-global brake
    is active. reason = tripping category (or "protocol_burst"); "" when clear."""
    if not protocol or protocol == "aave":
        return False, ""
    now = now if now is not None else time.time()
    with _lock:
        for who in (borrower, _GLOBAL_KEY):
            rec = _blocks.get((protocol, who))
            if rec is None:
                continue
            until, reason = rec
            if now >= until:
                _blocks.pop((protocol, who), None)
                continue
            return True, reason
    return False, ""


def blocked_count(now: float | None = None) -> int:
    now = now if now is not None else time.time()
    with _lock:
        return sum(1 for (until, _r) in _blocks.values() if until > now)


def reset(protocol: str | None = None, borrower: str | None = None) -> None:
    """Clear state. No args = everything (tests). protocol only = that protocol."""
    with _lock:
        if protocol is None:
            _ev.clear(); _gev.clear(); _gev_nl.clear(); _blocks.clear()
            return
        for key in [k for k in _ev if k[0] == protocol and (borrower is None or k[1] == borrower)]:
            _ev.pop(key, None)
        if borrower is None:
            _gev.pop(protocol, None)
            _gev_nl.pop(protocol, None)
        for key in [k for k in _blocks if k[0] == protocol and (borrower is None or k[1] in (borrower, _GLOBAL_KEY))]:
            _blocks.pop(key, None)
