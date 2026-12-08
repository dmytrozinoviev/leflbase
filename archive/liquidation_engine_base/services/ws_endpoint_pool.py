"""
Общий пул WSS-эндпоинтов с кулдауном (2026-09-03).

ЗАЧЕМ. До этого модуля два независимых воркера открывали WSS ПО ОДНОМУ И ТОМУ ЖЕ URL,
ничего не зная друг о друге:

  • `workers/sniper_oracle.price_feed_loop` — основной push-стрим Chainlink
    `AnswerUpdated` (то, из чего берётся `ws_lead`);
  • `services/morpho_ws_discovery` — push новых заёмщиков Morpho (`Borrow`).

Замер на Virginia 2026-09-03 (рукопожатие с самого сервера):

    WS_ORACLE (Alchemy)         FAIL InvalidStatusCode: HTTP 429
    WS_ORACLE_FALLBACK (dRPC)   OK   {"result":"0x307bf99"}

Ключ живой — по HTTP тот же Alchemy отвечает (`confirm_src=Alchemy=120` в heartbeat).
429 прилетает НА РУКОПОЖАТИИ, то есть это лимит соединений/пропускной способности. И
поддерживали мы его сами:

  • `morpho_ws_discovery` имел `urls = [WS_ORACLE]` — список из ОДНОГО элемента, при
    этом ниже стояла ветка `if fail >= 3 and len(urls) > 1: switch` — мёртвая по
    построению. Итог: реконнект каждые 3 с к мёртвому эндпоинту ЧАСАМИ (≈1.7
    рукопожатия/с с учётом 5 внутренних ретраев web3).
  • `price_feed_loop` фолбэк имел, но после успешного `subscribe` делал
    `_ws_url_idx = 0` («back to primary»), поэтому КАЖДЫЙ реконнект снова начинался с
    Alchemy: ~3 минуты экспоненциального бэкоффа вслепую, потом переход на dRPC — и так
    по кругу. В логе это видно как связка 20:24:51 → 20:27:34.

То есть 429 был не внешней бедой, а нашим собственным штормом, и «лечился» он тем, что
мы били в него ещё чаще.

ЧТО ДЕЛАЕТ ЭТОТ МОДУЛЬ. Держит ОБЩЕЕ для всех воркеров состояние по каждому URL:
отказ на рукопожатии уводит эндпоинт в кулдаун, и все воркеры его пропускают. 429/401/403
— это «мы превысили лимит / нас не пускают», а не «икота»: такой отказ ретраем не лечится
и получает ДЛИННЫЙ кулдаун (тот же принцип, что `_is_quota_or_auth_error` в
rpc_protocol_pool). Успешная подписка кулдаун снимает.

Порядок предпочтения сохраняется: как только Alchemy отходит, воркеры возвращаются на
него сами — но по истечении кулдауна, а не через 3 секунды.
"""

from __future__ import annotations

import threading
import time

import config

# Отказ рукопожатия по лимиту/авторизации ретраем не лечится — ждём долго.
_LIMIT_COOLDOWN = float(getattr(config, "WS_LIMIT_COOLDOWN_SEC", 300.0))
# Прочие обрывы (сеть, таймаут, реорг у провайдера) — короткая пауза.
_ERROR_COOLDOWN = float(getattr(config, "WS_ERROR_COOLDOWN_SEC", 30.0))

_LIMIT_MARKERS = ("429", "Too Many Requests", "401", "403", "Unauthorized",
                  "Forbidden", "rate limit", "quota")

_lock = threading.Lock()
_cooldown: dict[str, float] = {}
_stats: dict[str, dict] = {}


def candidates() -> list[str]:
    """Упорядоченный список WSS-эндпоинтов: сначала предпочтительный, дальше резервы.

    Порядок резервов — по ЗАМЕРУ С VIRGINIA 2026-09-03 (`eth_subscribe(logs)` на топик
    AnswerUpdated, время до подтверждения подписки):

        base-mainnet.g.alchemy.com         FAIL  HTTP 429 на рукопожатии
        base-mainnet.core.chainstack.com   OK      53 ms   ← быстрейший
        base.drpc.org                      OK     167 ms
        api.zan.top                        OK    1820 ms

    Chainstack раньше не был подключён НИ К ОДНОМУ пулу — в config.py у него так и
    написано: «not wired into a pool yet (WS_ORACLE_FALLBACK is a single-URL config var,
    not a rotating list)». Этот модуль и есть тот отложенный ротирующийся список.

    Alchemy остаётся первым намеренно: это санкционированная платная роль, а его 429
    в момент замера был во многом нашим собственным штормом. Кулдаун делает упорство
    безопасным — пока эндпоинт отвечает 429, все воркеры его пропускают, а как только
    отойдёт, вернутся сами. Порядок переопределяется без правки кода: `WS_ORACLE_URLS`.
    """
    raw = (getattr(config, "WS_ORACLE_URLS", "") or "").strip()
    if raw:
        seq = [u.strip() for u in raw.split(",")]
    else:
        # R4 (27.09): WS_ORACLE (Alchemy) из дефолтной последовательности убран — не
        # используем; Chainstack первым (53 мс), dRPC, Zan (1.8 с) — хвост.
        seq = [getattr(config, "WSS_CHAINSTACK", ""),
               getattr(config, "WS_ORACLE_FALLBACK", ""),
               getattr(config, "WSS_ZAN", "")]
    out: list[str] = []
    for u in seq:
        if u and u.startswith("ws") and u not in out and not config._is_dead_rpc(u):
            out.append(u)
    return out


def label(url: str) -> str:
    """Короткое РАЗЛИЧИМОЕ имя провайдера для логов.

    Наивный `host.split('.')[0]` давал `base-mainnet` и для
    `base-mainnet.g.alchemy.com`, и для `base-mainnet.core.chainstack.com` — в
    heartbeat это выглядело как два одинаковых эндпоинта. Берём регистрируемый
    домен: alchemy / chainstack / drpc / zan."""
    if not url:
        return "?"
    host = url.split("//")[-1].split("/")[0].split(":")[0]
    parts = [p for p in host.split(".") if p]
    return parts[-2] if len(parts) >= 2 else host


def _is_limit_error(exc: BaseException | str) -> bool:
    """Отказ по лимиту/авторизации — то, что ретраем не лечится.

    🔴 Смотреть только на `str(exc)` НЕДОСТАТОЧНО. `web3.WebSocketProvider` делает
    свои внутренние ретраи и наружу отдаёт обобщённое
    `Could not connect to: wss://… Retries exceeded max of 5` — реальная причина
    (`websockets.InvalidStatusCode: HTTP 429`) остаётся в цепочке `__cause__` /
    `__context__`. На живом деплое 03.09 это видно прямо в логе: Alchemy получил
    кулдаун 30 с вместо 300 с, потому что «429» в верхнем сообщении не было.
    Поэтому обходим всю цепочку и заодно читаем `status_code`/`status`, если
    исключение их несёт."""
    if isinstance(exc, str):
        return any(m in exc for m in _LIMIT_MARKERS)
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if any(m in str(cur) for m in _LIMIT_MARKERS):
            return True
        for attr in ("status_code", "status", "code"):
            val = getattr(cur, attr, None)
            if isinstance(val, int) and val in (401, 402, 403, 429):
                return True
        cur = cur.__cause__ or cur.__context__
    return False


def mark_ok(url: str) -> None:
    """Подписка состоялась — эндпоинт живой, кулдаун снимаем."""
    if not url:
        return
    with _lock:
        _cooldown.pop(url, None)
        st = _stats.setdefault(url, {"ok": 0, "fail": 0, "limit": 0})
        st["ok"] += 1


def mark_fail(url: str, exc: BaseException | str) -> float:
    """Отказ. Возвращает назначенный кулдаун в секундах (для лога вызывающего)."""
    if not url:
        return 0.0
    limit = _is_limit_error(exc)
    cd = _LIMIT_COOLDOWN if limit else _ERROR_COOLDOWN
    with _lock:
        _cooldown[url] = time.time() + cd
        st = _stats.setdefault(url, {"ok": 0, "fail": 0, "limit": 0})
        st["fail"] += 1
        if limit:
            st["limit"] += 1
    return cd


def is_available(url: str, now: float | None = None) -> bool:
    with _lock:
        return (now or time.time()) >= _cooldown.get(url, 0.0)


def pick(preferred: list[str] | None = None) -> str:
    """Первый живой эндпоинт по порядку предпочтения.

    Если в кулдауне ВСЕ — берём тот, чей кулдаун истечёт раньше: молчать совсем хуже,
    чем попробовать наименее безнадёжный (и его отказ просто продлит кулдаун)."""
    urls = preferred or candidates()
    if not urls:
        return ""
    now = time.time()
    for u in urls:
        if is_available(u, now):
            return u
    with _lock:
        return min(urls, key=lambda u: _cooldown.get(u, 0.0))


def cooldown_left(url: str) -> float:
    with _lock:
        return max(0.0, _cooldown.get(url, 0.0) - time.time())


def get_stats() -> dict:
    """{url → {ok, fail, limit, cooldown_left}} — для heartbeat.
    `limit > 0` = мы упирались в лимит провайдера, а не в сеть."""
    now = time.time()
    with _lock:
        return {u: {**s, "cooldown_left": round(max(0.0, _cooldown.get(u, 0.0) - now), 1)}
                for u, s in _stats.items()}


def reset() -> None:
    """Только для тестов."""
    with _lock:
        _cooldown.clear()
        _stats.clear()
