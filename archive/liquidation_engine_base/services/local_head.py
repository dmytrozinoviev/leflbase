"""LH (02.11): номер запечатанной головы Base из потока — вместо eth_blockNumber на 4 Гц.

Матрица RPC_BUDGET 02.11: два поллера AnswerUpdated (oracle_logs_loop, ORACLE_TX) спрашивали eth_blockNumber
каждые 0.25 с (≈8 выз/с) и oracle_logs_loop ещё getLogs на КАЖДЫЙ опрос (перескан 2 блоков) — бесплатные
blastapi/Tenderly уходили в 429, пулы уводили трафик на ключи (dRPC/Infura ≈2 выз/с). Голову уже несёт
поток newHeads (`services/denim_feed`, publicnode WS, отставание p50 ~65 мс, живёт и до активации Denim).

Свежая голова (моложе ORACLE_LOCAL_HEAD_MAX_AGE_SEC) → номер; иначе 0 — вызывающий спрашивает RPC как раньше.
Карта RPC — `.claude/RPC_MAP.md`. Откат: ORACLE_LOCAL_HEAD=0.
"""
from __future__ import annotations

import threading
import time
from collections import Counter

import config

_st: Counter = Counter()
_lock = threading.Lock()
_last_report = [time.monotonic()]

# Узел ещё не проиндексировал голову, которую уже видел поток: это «рано», а не сбой узла.
_AHEAD_MARKERS = ("beyond", "-32602", "32602", "header not found", "unknown block", "block not found",
                  "invalid block range", "after last accepted block", "greater than")


def enabled() -> bool:
    return bool(getattr(config, "ORACLE_LOCAL_HEAD", True))


def sealed_head(who: str = "") -> int:
    if not enabled():
        return 0
    n = 0
    try:
        from services import denim_feed as d
        with d._state_lock:
            h, t = int(d._state.get("head") or 0), float(d._state.get("t_head") or 0.0)
        if h > 0 and time.monotonic() - t <= float(getattr(config, "ORACLE_LOCAL_HEAD_MAX_AGE_SEC", 3.0)):
            n = h
    except Exception:
        n = 0
    note(f"{who}:local" if n else f"{who}:rpc")
    return n


def is_ahead_error(msg: str) -> bool:
    m = (msg or "").lower()
    return any(x in m for x in _AHEAD_MARKERS)


def note(kind: str) -> None:
    with _lock:
        _st[kind] += 1
        now = time.monotonic()
        if now - _last_report[0] < float(getattr(config, "ORACLE_LOCAL_HEAD_REPORT_SEC", 300.0)):
            return
        dt = now - _last_report[0]
        snap = dict(_st)
        _st.clear()
        _last_report[0] = now
    print(f"[LOCAL_HEAD] {dt:.0f}s: " + " ".join(f"{k}={v}" for k, v in sorted(snap.items())))
