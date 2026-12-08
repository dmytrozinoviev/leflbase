"""V5E (20.11): aggregate3 без web3 map_abi_data; постоянные потоки гонки SVR; один Web3 на URL у force_fetch."""
import threading
import time

from eth_abi import encode
from web3 import Web3

from services import v5_pool_state as vps
from workers import price_worker as pw
from workers import svr_shot


class _Eth:
    def __init__(self, ret):
        self.ret, self.seen = ret, []

    def call(self, tx):
        self.seen.append(tx)
        return self.ret


class _W3:
    def __init__(self, ret):
        self.eth = _Eth(ret)


CALLS = [(Web3.to_checksum_address("0x" + "11" * 20), True, vps._SEL_SLOT0),
         (Web3.to_checksum_address("0x" + "22" * 20), False, vps._SEL_BAL + encode(["address"], ["0x" + "33" * 20]))]


def test_agg3_calldata_identical_to_web3_contract_encoding():
    ret = encode(["(bool,bytes)[]"], [[(True, b"\x01" * 32), (False, b"")]])
    w3 = _W3(ret)
    res = vps._agg3(w3, CALLS)
    ref = Web3().eth.contract(address=vps._MULTICALL3, abi=vps._AGG3_ABI).encode_abi("aggregate3", args=[CALLS])
    tx = w3.eth.seen[0]
    assert tx["to"] == vps._MULTICALL3
    assert "0x" + bytes(tx["data"]).hex() == ref
    assert res == [(True, b"\x01" * 32), (False, b"")]


def test_refresh_once_uses_fast_path(monkeypatch):
    monkeypatch.setattr(vps, "_calls", lambda: CALLS * 5)
    ret = encode(["(bool,bytes)[]"], [[(False, b"")] * 10])
    w3 = _W3(ret)
    assert vps.refresh_once(w3) == 0 and len(w3.eth.seen) == 1


def test_rpc_race_reuses_threads_and_sessions(monkeypatch):
    urls = ["https://a", "https://b"]
    monkeypatch.setattr(svr_shot, "_urls", lambda: urls)
    svr_shot._race_pools.clear()
    sessions, tids = set(), set()

    class R:
        def json(self):
            return {"result": "0x1"}

    monkeypatch.setattr(svr_shot, "_http", lambda real=svr_shot._http: (sessions.add(id(real())),
                                                                        tids.add(threading.get_ident()),
                                                                        type("P", (), {"post": lambda *a, **k: R()})())[-1])
    for _ in range(20):
        assert svr_shot._rpc_race("eth_call", []) == "0x1"
    time.sleep(0.05)
    assert len(tids) <= 4 and len(sessions) <= 4          # 2 узла × ≤2 потока, а не 40 новых


def test_rpc_race_skips_when_already_decided(monkeypatch):
    monkeypatch.setattr(svr_shot, "_urls", lambda: ["https://slow", "https://fast"])
    svr_shot._race_pools.clear()
    posts = []

    class R:
        def json(self):
            return {"result": "0x2"}

    class P:
        def post(self, url, json=None, timeout=None):
            posts.append(url)
            if "slow" in url:
                time.sleep(0.3)
            return R()
    monkeypatch.setattr(svr_shot, "_http", lambda: P())
    for _ in range(3):
        assert svr_shot._rpc_race("eth_call", []) == "0x2"
    time.sleep(1.0)
    assert posts.count("https://fast") == 3
    assert posts.count("https://slow") < 3                # запросы, застрявшие в очереди медленного узла, не шлются


def test_force_fetch_web3_cached_per_url():
    pw._ff_w3_cache.clear()
    assert pw._ff_w3("https://x") is pw._ff_w3("https://x")
    assert pw._ff_w3("https://x") is not pw._ff_w3("https://y")
