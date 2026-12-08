"""Одна строка `[RPC]` на все HTTP-пулы (R7 RPC-ревизии 2026-09-27).

До R7 здоровье было видно только у протокольного пула (`pool=` в [MORPHO_REFRESH]).
Cold/logs-пулы и oracle-луп молчали — поэтому 10 мёртвых из 20 провайдеров и выжженная
лупом квота AllThatNode всплыли только ручной ревизией.

    [RPC] 300s: cold 6/7 · logs 8/9 · protocol 9/10 · oracle_logs 6/6 | quarantined=14 |
          top_err: protocol/dRPC=12 logs/Tenderly=5 oracle_logs/blastapi=1

`alive` — узлы вне кулдауна сейчас; `top_err` — прирост ошибок за окно (с прошлого вызова),
а не накопленное с рестарта: «сколько ошибок сейчас», а не «сколько было за 9 суток».
"""

import threading
import time

import config
from services.url_mask import host_of

_lock = threading.Lock()
_last_errors: dict[str, int] = {}
_last_at: float = 0.0


def _pool_rows() -> list[tuple[str, list[tuple[str, bool, int]]]]:
    """[(pool, [(provider, alive, total_errors)])]. Отсутствующий модуль — пропускаем."""
    rows = []
    for pool, mod_name in (("cold", "services.rpc_cold_pool"),
                           ("logs", "services.rpc_logs_pool"),
                           ("protocol", "services.rpc_protocol_pool")):
        try:
            mod = __import__(mod_name, fromlist=["_providers"])
            rows.append((pool, [(p.name, bool(p.is_available), int(p.total_errors))
                                for p in mod._providers]))
        except Exception:
            continue
    try:
        import workers.sniper_oracle as so
        now = time.time()
        errs = getattr(so, "_logs_url_err_count", {})
        rows.append(("oracle_logs", [
            (host_of(u).split(".")[-2] if host_of(u).count(".") else host_of(u),
             so._logs_url_cool_until.get(u, 0.0) <= now, int(errs.get(u, 0)))
            for u in so._ORACLE_LOGS_URL_POOL]))
    except Exception:
        pass
    return rows


def summary(top_n: int = 3) -> str:
    """Строка для heartbeat; окно = время с прошлого вызова."""
    global _last_at
    rows = _pool_rows()
    now = time.time()
    with _lock:
        window = now - _last_at if _last_at else 0.0
        deltas = []
        for pool, provs in rows:
            for name, _alive, total in provs:
                key = f"{pool}/{name}"
                d = total - _last_errors.get(key, 0)
                _last_errors[key] = total
                if d > 0:
                    deltas.append((d, key))
        _last_at = now
    alive = " · ".join(f"{pool} {sum(1 for _n, a, _e in provs if a)}/{len(provs)}"
                       for pool, provs in rows)
    top = " ".join(f"{k}={d}" for d, k in sorted(deltas, reverse=True)[:top_n]) or "—"
    quarantined = len(getattr(config, "_QUARANTINED", []) or [])
    return (f"[RPC] {window:.0f}s: {alive} | quarantined={quarantined} | top_err: {top}")


# Защита от частого вызова: окно ошибок меньше полуминуты ничего не говорит, а строка
# в каждом проходе цикла — шум (первый деплой R7: 108 строк за 10 мин).
MIN_INTERVAL_SEC = 30.0


def maybe_summary(min_interval: float = MIN_INTERVAL_SEC) -> str | None:
    """summary(), но не чаще min_interval; раньше срока — None (окно не сбрасывается)."""
    with _lock:
        if _last_at and time.time() - _last_at < min_interval:
            return None
    return summary()
