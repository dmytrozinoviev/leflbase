"""BR2b (2026-10-05, BR0 §5.9 F9; порт N8 Arbitrum): клиенты web3 горячих путей без внутренних повторов.

web3 7.14 по умолчанию повторяет одиночный вызов из REQUEST_RETRY_ALLOWLIST (eth_call, eth_getBalance,
eth_getTransactionCount, eth_getTransactionReceipt, eth_getLogs, eth_blockNumber, …) 5× с паузами
0.125→0.25→0.5→1 с на HTTPError (это и 403, и 429)/обрыв/таймаут: отказ узла вызывающий видит через ≥ 1.9 с
(на таймауте — 5 × timeout + 1.9 с). Confirm Morpho (бюджет 250 мс, MAX_ENDPOINTS=2) на узле в 429 ждал
так ≥ 1.9 с, прежде чем перейти ко второму. Ротация движка («ошибка → следующий узел») этого не ждёт.

WEB3_NO_RETRY=1 — клиенты фабрики без повторов (exception_retry_configuration=None, как svr_apply_scheduler
на Arbitrum, M4b). 0 (дефолт) — как было: тот же HTTPProvider со штатными повторами.

Метрика в обоих состояниях (правило 2 BR0 §6.1): провайдеры фабрики считают вызовы и время ошибочных (вместе
с повторами web3) — `[WEB3_RETRY] 60s: calls err by_host err_ms_p50/max ok_slow flag=` (печать при первом
вызове после 60 с). Батчи (make_batch_request) web3 не повторяет — они не считаются.
"""
from __future__ import annotations

import threading
import time

from web3 import AsyncWeb3, Web3
from web3.providers import AsyncHTTPProvider, HTTPProvider

import config
from services.url_mask import host_of

_LOG_EVERY_SEC = 60.0
_OK_SLOW_MS = 1000.0       # успех дольше секунды — без флага это обычно повтор после 429

_lock = threading.Lock()
_st: dict = {"calls": 0, "err": 0, "ok_slow": 0, "by_host": {}, "err_ms": [], "since": time.time()}


def _flag() -> bool:
    return bool(getattr(config, "WEB3_NO_RETRY", False))


def _note(host: str, ms: float, ok: bool) -> None:
    line = None
    with _lock:
        _st["calls"] += 1
        if ok:
            if ms > _OK_SLOW_MS:
                _st["ok_slow"] += 1
        else:
            _st["err"] += 1
            _st["by_host"][host] = _st["by_host"].get(host, 0) + 1
            _st["err_ms"].append(ms)
        now = time.time()
        if now - _st["since"] >= _LOG_EVERY_SEC:
            line = _format_locked(now)
            _st.update(calls=0, err=0, ok_slow=0, by_host={}, err_ms=[], since=now)
    if line:
        print(line)


def _format_locked(now: float) -> str:
    ms = sorted(_st["err_ms"])
    p50 = ms[len(ms) // 2] if ms else 0.0
    mx = ms[-1] if ms else 0.0
    hosts = ",".join(f"{h}:{n}" for h, n in sorted(_st["by_host"].items(), key=lambda x: -x[1])) or "-"
    return (f"[WEB3_RETRY] {now - _st['since']:.0f}s: calls={_st['calls']} err={_st['err']} by_host={hosts} "
            f"err_ms_p50={p50:.0f} err_ms_max={mx:.0f} ok_slow={_st['ok_slow']} flag={'on' if _flag() else 'off'}")


def snapshot() -> dict:
    with _lock:
        return {k: (dict(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v) for k, v in _st.items()}


def reset() -> None:
    with _lock:
        _st.update(calls=0, err=0, ok_slow=0, by_host={}, err_ms=[], since=time.time())


class _CountingHTTPProvider(HTTPProvider):
    def make_request(self, method, params):
        t0 = time.monotonic()
        try:
            r = super().make_request(method, params)
        except Exception:
            _note(host_of(self.endpoint_uri), (time.monotonic() - t0) * 1000, False)
            raise
        _note(host_of(self.endpoint_uri), (time.monotonic() - t0) * 1000, True)
        return r


class _CountingAsyncHTTPProvider(AsyncHTTPProvider):
    async def make_request(self, method, params):
        t0 = time.monotonic()
        try:
            r = await super().make_request(method, params)
        except Exception:
            _note(host_of(self.endpoint_uri), (time.monotonic() - t0) * 1000, False)
            raise
        _note(host_of(self.endpoint_uri), (time.monotonic() - t0) * 1000, True)
        return r


def _kw(timeout, request_kwargs) -> dict:
    kw: dict = {}
    rk = dict(request_kwargs or {})
    if timeout is not None:
        rk["timeout"] = timeout
    if rk:
        kw["request_kwargs"] = rk
    if _flag():
        kw["exception_retry_configuration"] = None
    return kw


def make_w3(url: str, timeout=None, request_kwargs: dict | None = None) -> Web3:
    """Web3 на HTTPProvider; при WEB3_NO_RETRY — отказ узла сразу (лечит ротация вызывающего)."""
    return Web3(_CountingHTTPProvider(url, **_kw(timeout, request_kwargs)))


_shared: dict = {}
_shared_lock = threading.Lock()


def shared_w3(url: str, timeout=None) -> Web3:
    """make_w3, но один клиент на (url, timeout, флаг) на процесс. TS (24.10): у HTTPProvider web3 7 свой кэш
    сессий — новый клиент на каждый вызов = новое TLS-рукопожатие (профиль le-base: ~10% CPU на connect при
    исчерпанных кредитах Lightsail). Сессии web3 раздаёт по потокам — один клиент на все потоки безопасен."""
    key = (url, timeout if not isinstance(timeout, list) else tuple(timeout), _flag())
    with _shared_lock:
        w3 = _shared.get(key)
        if w3 is None:
            w3 = _shared[key] = make_w3(url, timeout=timeout)
        return w3


def make_async_w3(url: str, timeout=None, request_kwargs: dict | None = None) -> AsyncWeb3:
    """AsyncWeb3 на AsyncHTTPProvider; при WEB3_NO_RETRY — без повторов."""
    return AsyncWeb3(_CountingAsyncHTTPProvider(url, **_kw(timeout, request_kwargs)))
