"""CSK (30.10): второй ключ Chainstack — подхватывается, когда у первого кончилась месячная квота.

Первый ключ вшит в ~15 пулов (cold/protocol/broadcast/oracle/receipt/…) строкой из config при
импорте модулей, и с 29.10 20:39 каждый вызов по нему — 403 `-32005 You've reached your monthly
quota of Request Units` (163 строки за сутки, WEB3_RETRY err ≈14%).

Два слоя:
  • старт — config.py проверяет первый ключ одним eth_blockNumber ДО импорта пулов; квота кончилась →
    RPC_CHAINSTACK / WSS_CHAINSTACK = второй ключ (HTTP и WS всех пулов сразу на втором);
  • на ходу — сторож раз в CHAINSTACK_FAILOVER_PROBE_SEC проверяет активный ключ; квота кончилась →
    активный = другой (если тот отвечает), и HTTP-запросы (requests — web3 HTTPProvider, лента;
    aiohttp — AsyncHTTPProvider, рассылка) на неактивный ключ переписываются на активный. Пока активен
    второй, первый проверяется раз в CHAINSTACK_FAILOVER_PRIMARY_RECHECK_SEC: ожил (новый месяц) —
    обратно на первый. Уже открытые WS на выжженном ключе рвутся, пулы WS уходят на соседей; к
    Chainstack WS вернёт рестарт (решение на старте).

Строка `[CHAINSTACK_KEY]` — при каждом переключении и раз в CHAINSTACK_FAILOVER_REPORT_SEC (активный ключ,
переписано запросов, ошибки проверок) — в обоих состояниях. Ключи в журнал не пишутся: только «#1/#2».
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request

import config

_QUOTA_MARKERS = ("-32005", "monthly quota", "request units", "quota")

_lock = threading.Lock()
_keys: list = []                     # [https #1, https #2] без хвостового «/»
_st = {"active": 0, "rewrites": 0, "switches": 0, "probe_err": 0, "since": time.time()}
_installed = [False]
_started = [False]


def classify(url: str, timeout: float = 4.0) -> str:
    """eth_blockNumber по ключу → "ok" / "quota" / "error"."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            text = r.read(4096).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        try:
            text = e.read(4096).decode("utf-8", "replace")
        except Exception:
            text = str(e)
        return "quota" if any(m in text.lower() for m in _QUOTA_MARKERS) else "error"
    except Exception:
        return "error"
    try:
        j = json.loads(text)
    except Exception:
        return "error"
    if "result" in j:
        return "ok"
    msg = json.dumps(j.get("error") or {}).lower()
    return "quota" if any(m in msg for m in _QUOTA_MARKERS) else "error"


def rewrite(url: str) -> str:
    """URL на неактивный ключ → на активный. Иначе — как есть (горячий путь: два startswith)."""
    if len(_keys) < 2:
        return url
    a = _st["active"]
    other = _keys[1 - a]
    if url.startswith(other):
        _st["rewrites"] += 1
        return _keys[a] + url[len(other):]
    return url


def _install_hooks() -> None:
    if _installed[0]:
        return
    _installed[0] = True
    import requests
    _orig_req = requests.Session.request

    def _req(self, method, url, *a, **kw):
        if isinstance(url, str):
            url = rewrite(url)
        return _orig_req(self, method, url, *a, **kw)

    requests.Session.request = _req
    try:
        import aiohttp
        _orig_aio = aiohttp.ClientSession._request

        def _aio(self, method, str_or_url, *a, **kw):
            s = str(str_or_url)
            r = rewrite(s)
            return _orig_aio(self, method, r if r is not s else str_or_url, *a, **kw)

        aiohttp.ClientSession._request = _aio
    except Exception as e:
        print(f"[CHAINSTACK_KEY] aiohttp hook failed: {type(e).__name__}: {e}")


def _line(why: str) -> str:
    return (f"[CHAINSTACK_KEY] {why}: active=#{_st['active'] + 1} switches={_st['switches']} "
            f"rewrites={_st['rewrites']} probe_err={_st['probe_err']} "
            f"start=#{2 if getattr(config, 'CHAINSTACK_STARTED_ON_2', False) else 1}")


def _switch(to: int, why: str) -> None:
    with _lock:
        if _st["active"] == to:
            return
        _st["active"] = to
        _st["switches"] += 1
        _st["since"] = time.time()
    line = _line(f"switch → #{to + 1} ({why})")
    print(line)
    try:
        from tg import notifier
        notifier.send_direct(f"🔑 Chainstack: ключ #{to + 1} ({why})")
    except Exception:
        pass


def _loop() -> None:
    probe = float(getattr(config, "CHAINSTACK_FAILOVER_PROBE_SEC", 60.0))
    recheck = float(getattr(config, "CHAINSTACK_FAILOVER_PRIMARY_RECHECK_SEC", 1800.0))
    report = float(getattr(config, "CHAINSTACK_FAILOVER_REPORT_SEC", 3600.0))
    last_primary = last_report = time.time()
    while True:
        time.sleep(probe)
        try:
            a = _st["active"]
            v = classify(_keys[a])
            if v == "error":
                _st["probe_err"] += 1
            elif v == "quota" and classify(_keys[1 - a]) == "ok":
                _switch(1 - a, f"квота #{a + 1}")
            now = time.time()
            if _st["active"] == 1 and now - last_primary >= recheck:
                last_primary = now
                if classify(_keys[0]) == "ok":
                    _switch(0, "#1 снова отвечает")
            if now - last_report >= report:
                last_report = now
                print(_line("report"))
        except Exception as e:
            print(f"[CHAINSTACK_KEY] loop error: {type(e).__name__}: {e}")


def start() -> None:
    """Из main.py, один раз. Без второго ключа или с выключенным флагом — ничего не делает."""
    if _started[0]:
        return
    k1 = (getattr(config, "RPC_CHAINSTACK_1", "") or "").rstrip("/")
    k2 = (getattr(config, "RPC_CHAINSTACK_2", "") or "").rstrip("/")
    if not (getattr(config, "CHAINSTACK_FAILOVER", True) and k1 and k2 and k1 != k2):
        print("[CHAINSTACK_KEY] off (нет второго ключа или CHAINSTACK_FAILOVER=0)")
        return
    _started[0] = True
    _keys[:] = [k1, k2]
    _st["active"] = 1 if getattr(config, "CHAINSTACK_STARTED_ON_2", False) else 0
    _install_hooks()
    threading.Thread(target=_loop, daemon=True, name="chainstack_failover").start()
    print(_line("start"))
