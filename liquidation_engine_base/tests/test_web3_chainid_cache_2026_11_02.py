"""CID (02.11): eth_chainId спрашивается один раз на URL, а не перед каждым eth_call."""
import asyncio
import json

from web3 import AsyncWeb3, Web3
from web3.providers.base import BaseProvider
from web3.providers.async_base import AsyncBaseProvider

from services import web3_chainid_cache as cid


class _P(BaseProvider):
    def __init__(self, uri, chain=8453):
        super().__init__()
        self.endpoint_uri, self.chain, self.calls = uri, chain, []

    def make_request(self, method, params):
        self.calls.append(method)
        if method == "eth_chainId":
            return {"jsonrpc": "2.0", "id": 1, "result": hex(self.chain)}
        return {"jsonrpc": "2.0", "id": 1, "result": "0x"}

    def is_connected(self, show_traceback=False):
        return True


class _AP(AsyncBaseProvider):
    def __init__(self, uri):
        super().__init__()
        self.endpoint_uri, self.calls = uri, []

    async def make_request(self, method, params):
        self.calls.append(method)
        if method == "eth_chainId":
            return {"jsonrpc": "2.0", "id": 1, "result": hex(8453)}
        return {"jsonrpc": "2.0", "id": 1, "result": "0x"}

    async def is_connected(self, show_traceback=False):
        return True


TX = {"to": "0x" + "11" * 20, "data": "0x"}


def test_sync_one_chainid_per_url_even_across_web3_objects():
    cid._cache.clear()
    assert cid.install()
    p1 = _P("https://a.example/1")
    w = Web3(p1)
    for _ in range(5):
        w.eth.call(TX)
    assert p1.calls.count("eth_chainId") == 1 and p1.calls.count("eth_call") == 5
    p2 = _P("https://a.example/1")             # новый объект, тот же URL — из кэша
    Web3(p2).eth.call(TX)
    assert p2.calls.count("eth_chainId") == 0
    p3 = _P("https://other.example/", chain=1)  # другой URL — своя сеть
    assert Web3(p3).eth.chain_id == 1


def test_chainid_mismatch_still_rejected():
    cid._cache.clear()
    cid.install()
    w = Web3(_P("https://b.example/"))
    try:
        w.eth.call({**TX, "chainId": 1})
        assert False, "должен отклонить чужой chainId"
    except Exception as e:
        assert "chain ID" in str(e) or "chainId" in str(e) or "8453" in str(e)


def test_async_cached():
    cid._cache.clear()
    cid.install()
    p = _AP("https://c.example/")
    w = AsyncWeb3(p)

    async def go():
        for _ in range(4):
            await w.eth.call(TX)
        return await w.eth.chain_id

    assert asyncio.run(go()) == 8453
    assert p.calls.count("eth_chainId") == 1 and p.calls.count("eth_call") == 4
