"""BR3 (2026-10-05, BR0 §5.4 F4; порт E2d / N2 / N2b Arbitrum): свежесть и подтверждение вердикта confirm Morpho.

Голова цепи: `note_head()` — SVR-планировщик (block_number раз в 0.5 с) и сами ответы confirm (номер блока
приходит в том же Multicall3). Ответ с блоком ниже головы − MORPHO_CONFIRM_STALE_TOLERANCE_BLOCKS — устаревший.
Голова старше MORPHO_CONFIRM_HEAD_MAX_AGE_SEC — судить нечем, ответ считается свежим (как было).

Счётчики (строка `[CONFIRM_VERDICT] 60s` — в обоих состояниях флагов):
  answers       — решённых ответов узлов с номером блока;
  stale         — флаг FRESH_GUARD on: ответ ниже головы отброшен (как сбой узла);
  would_stale   — флаг off: тот же ответ, принятый как вердикт;
  all_stale     — on: все опрошенные узлы ниже головы;
  recheck_ok / recheck_stale — N2b: исход переспроса после all_stale;
  neg           — отказ «здорова» у границы (HF в [1; NEG_HF_MAX)), к которому спрошен второй узел;
  confirmed / overruled / unconfirmed           — NEG_CONFIRM on;
  would_confirm / would_overrule / would_unconfirmed — off (тень в фоне, вердикт уже отдан).
  overruled_by — у какого узла отказ снят (вторым узлом).
"""
from __future__ import annotations

import threading
import time

import config

_KEYS = ("answers", "stale", "would_stale", "all_stale", "recheck_ok", "recheck_stale",
         "neg", "confirmed", "overruled", "unconfirmed",
         "would_confirm", "would_overrule", "would_unconfirmed")

_lock = threading.Lock()
_counts: dict[str, int] = dict.fromkeys(_KEYS, 0)
_overruled_by: dict[str, int] = {}
_lag: list[int] = []            # head − block у устаревших ответов (оба состояния)
_since = [time.time()]

_head_block = 0
_head_ts = 0.0


def fresh_guard() -> bool:
    return bool(getattr(config, "MORPHO_CONFIRM_FRESH_GUARD", False))


def neg_confirm() -> bool:
    return bool(getattr(config, "MORPHO_CONFIRM_NEG_CONFIRM", False))


def recheck_s() -> float:
    return max(0.0, float(getattr(config, "MORPHO_CONFIRM_RECHECK_MS", 0) or 0)) / 1000.0


def neg_hf_max() -> float:
    return float(getattr(config, "MORPHO_CONFIRM_NEG_HF_MAX", 1.02))


def note_head(block) -> None:
    """Источник головы. Гонка потоков безвредна: худший случай — голова на 1 блок ниже."""
    global _head_block, _head_ts
    try:
        b = int(block or 0)
    except (TypeError, ValueError):
        return
    if b <= 0:
        return
    if b >= _head_block:
        _head_block = b
        _head_ts = time.time()


def head_block() -> int:
    """0 — головы нет или она старше HEAD_MAX_AGE_SEC (источник молчит)."""
    if not _head_block:
        return 0
    if time.time() - _head_ts > float(getattr(config, "MORPHO_CONFIRM_HEAD_MAX_AGE_SEC", 3.0)):
        return 0
    return _head_block


def is_stale(block) -> bool:
    """Ответ с блоком ниже головы − допуска. Блок неизвестен (0/None) или головы нет — не устаревший."""
    try:
        b = int(block or 0)
    except (TypeError, ValueError):
        return False
    h = head_block()
    if not b or not h:
        return False
    tol = int(getattr(config, "MORPHO_CONFIRM_STALE_TOLERANCE_BLOCKS", 0))
    if b < h - tol:
        with _lock:
            _lag.append(h - b)
        return True
    return False


def note(outcome: str, host: str = "") -> None:
    with _lock:
        _counts[outcome] = _counts.get(outcome, 0) + 1
        if outcome in ("overruled", "would_overrule") and host:
            _overruled_by[host] = _overruled_by.get(host, 0) + 1


def snapshot() -> dict:
    with _lock:
        return {"counts": dict(_counts), "overruled_by": dict(_overruled_by), "lag": list(_lag)}


def drain_line() -> str | None:
    """Строка за окно и сброс; None — ответов не было. Печатается при любых флагах."""
    now = time.time()
    with _lock:
        if not any(_counts.values()):
            _since[0] = now
            return None
        c = dict(_counts)
        by = ",".join(f"{h}:{n}" for h, n in sorted(_overruled_by.items())) or "-"
        lag = sorted(_lag)
        lag_s = f"{lag[len(lag) // 2]}/{lag[-1]}" if lag else "-"
        win = now - _since[0]
        for k in _counts:
            _counts[k] = 0
        _overruled_by.clear()
        _lag.clear()
        _since[0] = now
    body = " ".join(f"{k}={c.get(k, 0)}" for k in _KEYS)
    return (f"[CONFIRM_VERDICT] {win:.0f}s: {body} overruled_by={by} lag_p50/max={lag_s} "
            f"head={head_block() or '-'} fresh_guard={'on' if fresh_guard() else 'off'} "
            f"neg_confirm={'on' if neg_confirm() else 'off'} recheck_ms={recheck_s() * 1000:g}")


def reset_for_tests() -> None:
    global _head_block, _head_ts
    with _lock:
        for k in _counts:
            _counts[k] = 0
        _overruled_by.clear()
        _lag.clear()
    _head_block = 0
    _head_ts = 0.0
