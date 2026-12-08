"""CID (02.11): кэш eth_chainId по URL узла.

web3 7.x `ValidationMiddleware` перед КАЖДЫМ eth_call / eth_estimateGas / eth_sendTransaction /
eth_createAccessList зовёт `w3.eth.chain_id` без кэша → лишний eth_chainId на каждый вызов.
Первый отчёт [RPC_BUDGET] 02.11 08:13: eth_chainId — 804 из 7 011 вызовов Chainstack #2 (≈20%) и 727 из
1 172 у Infura #1 (≈60%; morpho_refresh, moonwell) — квота ключей уходит на вопрос, ответ на который не меняется.

Подмена свойства `Eth.chain_id` / `AsyncEth.chain_id`: первый ответ по URL провайдера запоминается
(URL, а не объект — пулы могут строить Web3 на каждый вызов). Ошибка не кэшируется. Другая сеть на другом
URL — свой ответ. Откат — WEB3_CHAINID_CACHE=0.
"""
from __future__ import annotations

import threading

import config

_cache: dict[str, int] = {}
_lock = threading.Lock()
_st = {"hits": 0, "misses": 0}
_installed = [False]


def _key(w3) -> str | None:
    p = getattr(w3, "provider", None)
    if p is None:
        return None
    uri = getattr(p, "endpoint_uri", None)
    return str(uri) if uri else f"id:{id(p)}"


def stats() -> dict:
    return {"urls": len(_cache), **_st}


def install() -> bool:
    if _installed[0]:
        return True
    if not getattr(config, "WEB3_CHAINID_CACHE", True):
        print("[CID] off (WEB3_CHAINID_CACHE=0)")
        return False
    from web3.eth.eth import Eth
    from web3.eth.async_eth import AsyncEth

    def _sync(self) -> int:
        k = _key(self.w3)
        if k is not None:
            v = _cache.get(k)
            if v is not None:
                _st["hits"] += 1
                return v
        v = self._chain_id()
        _st["misses"] += 1
        if k is not None:
            with _lock:
                _cache[k] = v
        return v

    async def _async_impl(self) -> int:
        k = _key(self.w3)
        if k is not None:
            v = _cache.get(k)
            if v is not None:
                _st["hits"] += 1
                return v
        v = await self._chain_id()
        _st["misses"] += 1
        if k is not None:
            with _lock:
                _cache[k] = v
        return v

    Eth.chain_id = property(_sync)
    AsyncEth.chain_id = property(_async_impl)      # как в web3: свойство отдаёт корутину
    _installed[0] = True
    print("[CID] eth_chainId кэшируется по URL узла (Eth/AsyncEth.chain_id)")
    return True
