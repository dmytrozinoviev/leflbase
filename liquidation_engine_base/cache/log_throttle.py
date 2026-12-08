"""
Log throttle — per-key TTL gate для дедупликации повторных лог-сообщений.

FIX-PROLIV-DIAG-9 (2026-05-23): в проливе price_worker может проснуться 3+ раз/сек
(WETH+WBTC+wstETH обновились в одном burst'е) → sniper_loop main loop проходит по
candidates 3 раза → одинаковый `[SNIPER] SKIP_PROFIT 0xba482CaE...` 3 раза подряд.
Это не баг логики (каждая итерация проверяет реально по-новой), а только log spam
который затрудняет диагностику. Логика scan-цикла остаётся как есть.

Использование:
    from cache.log_throttle import should_log
    if should_log("SKIP_PROFIT", borrower, ttl=5.0):
        print(f"[SNIPER] SKIP_PROFIT ...")

`tag` — категория события ("SKIP_PROFIT", "SKIP_SIZE", "DECISION_SHALLOW", ...).
`key` — обычно borrower address; может быть любой строкой.
`ttl` — секунд: лог пропускается если ту же пару (tag, key) уже логировали < ttl назад.
"""
import threading
import time

_lock = threading.Lock()
_last_ts: dict[tuple[str, str], float] = {}
_DEFAULT_TTL_SEC: float = 5.0
_PRUNE_AT_SIZE: int = 2000   # после превышения чистим устаревшие
_PRUNE_AGE_SEC: float = 300.0


def should_log(tag: str, key: str, ttl: float = _DEFAULT_TTL_SEC) -> bool:
    """Return True если (tag, key) не логировали в последние `ttl` секунд.

    Атомарно обновляет timestamp при возврате True. False → пропустить лог,
    оригинальная логика skip/continue в caller остаётся без изменений.
    """
    composite = (tag, key)
    now = time.time()
    with _lock:
        last = _last_ts.get(composite, 0.0)
        if now - last < ttl:
            return False
        _last_ts[composite] = now
        # Защита от утечки памяти: периодически чистим entries старше _PRUNE_AGE_SEC.
        if len(_last_ts) > _PRUNE_AT_SIZE:
            cutoff = now - _PRUNE_AGE_SEC
            stale = [k for k, ts in _last_ts.items() if ts < cutoff]
            for k in stale:
                _last_ts.pop(k, None)
        return True


def reset(tag: str | None = None, key: str | None = None) -> None:
    """Сбросить throttle.

    - reset() — полностью очистить
    - reset(tag="...") — очистить все entries с этим tag
    - reset(key="...") — очистить все entries с этим key
    - reset(tag, key) — очистить конкретный entry
    """
    with _lock:
        if tag is None and key is None:
            _last_ts.clear()
            return
        if tag is not None and key is not None:
            _last_ts.pop((tag, key), None)
            return
        to_del = [
            k for k in _last_ts.keys()
            if (tag is None or k[0] == tag) and (key is None or k[1] == key)
        ]
        for k in to_del:
            _last_ts.pop(k, None)


def stats() -> dict:
    """Diagnostic: размер таблицы и tags-breakdown."""
    with _lock:
        n = len(_last_ts)
        by_tag: dict[str, int] = {}
        for tag, _key in _last_ts.keys():
            by_tag[tag] = by_tag.get(tag, 0) + 1
        return {"total": n, "by_tag": by_tag}
