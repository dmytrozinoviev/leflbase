"""С4d (01.11): тёплый старт карты агрегаторов Chainlink — services/chainlink_aggregators.

Без него первые ≈30 с после рестарта (≈27 последовательных eth_call) AnswerUpdated не сопоставляется с символом
ни в опросе флешблоков, ни в потоке Denim (31.10: подписка 4 → 17 → 27 адресов). Адрес из файла — до
перепроверки «тёплый»: resolve_aggregators всё равно спрашивает символ и вытесняет устаревший адрес.
"""
import json

import pytest

import config
from services import chainlink_aggregators as ca

A_OLD = "0x" + "a1" * 20
A_NEW = "0x" + "b2" * 20
A_BTC = "0x" + "c3" * 20
FEEDS = {"WETH": "0x" + "11" * 20, "cbBTC": "0x" + "22" * 20}


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    def _wipe():
        with ca._lock:
            ca._agg_to_symbol.clear()
            ca._unresolved.clear()
            ca._warm.clear()
        ca._warm_loaded = False
    _wipe()
    path = tmp_path / "cl_aggregators.json"
    monkeypatch.setattr(config, "CL_AGGR_WARM_FILE", str(path), raising=False)
    monkeypatch.setattr(config, "CHAINLINK_FEEDS", dict(FEEDS), raising=False)
    started = []
    monkeypatch.setattr(ca, "resolve_aggregators", lambda force=False: started.append(1) or {})
    yield path, started
    _wipe()


def _write(path, data):
    path.write_text(json.dumps(data))


def test_warm_map_available_immediately_and_reresolved_in_background(_clean):
    path, started = _clean
    _write(path, {A_OLD: "WETH", A_BTC: "cbBTC", "0x" + "dd" * 20: "GONE"})   # символа нет в конфиге — вон
    assert ca.get_aggregator_map() == {A_OLD: "WETH", A_BTC: "cbBTC"}
    assert ca.get_symbol(A_BTC.upper().replace("0X", "0x")) == "cbBTC"
    import time
    for _ in range(50):
        if started:
            break
        time.sleep(0.01)
    assert started == [1]                                 # фоновая перепроверка запущена один раз
    ca.get_aggregator_map()
    assert started == [1]


def test_register_confirms_and_drops_stale_then_saves(_clean):
    path, _ = _clean
    _write(path, {A_OLD: "WETH", A_BTC: "cbBTC"})
    ca.get_aggregator_map()
    ca.register_aggregators({A_NEW: "WETH"})             # агрегатор WETH сменился между рестартами
    assert ca.get_aggregator_map() == {A_NEW: "WETH", A_BTC: "cbBTC"}
    assert ca._warm == {A_BTC: "cbBTC"}                   # cbBTC ещё не подтверждён
    assert json.loads(path.read_text()) == {A_NEW: "WETH", A_BTC: "cbBTC"}


def test_resolve_treats_warm_symbols_as_unknown(monkeypatch, _clean):
    path, _ = _clean
    _write(path, {A_OLD: "WETH", A_BTC: "cbBTC"})
    monkeypatch.undo()                                    # настоящий resolve_aggregators
    monkeypatch.setattr(config, "CL_AGGR_WARM_FILE", str(path), raising=False)
    monkeypatch.setattr(config, "CHAINLINK_FEEDS", dict(FEEDS), raising=False)
    monkeypatch.setattr(ca.threading, "Thread", lambda *a, **k: type("T", (), {"start": lambda s: None})())
    monkeypatch.setattr(ca.time, "sleep", lambda s: None)
    answers = {FEEDS["WETH"]: A_NEW, FEEDS["cbBTC"]: A_BTC}

    class _Fn:
        def __init__(self, addr):
            self.addr = addr

        def aggregator(self):
            return type("C", (), {"call": lambda s: answers[self.addr.lower()]})()

    class _W3:
        def __init__(self, *_a, **_k):
            self.eth = type("E", (), {"contract": lambda s, address, abi: type(
                "K", (), {"functions": _Fn(address)})()})()

    monkeypatch.setattr(ca, "Web3", type("W", (), {"HTTPProvider": staticmethod(lambda *a, **k: None),
                                                   "to_checksum_address": staticmethod(lambda a: a),
                                                   "__new__": lambda cls, *a, **k: _W3()}))
    monkeypatch.setattr(ca, "_rpc_candidates", lambda: ["http://x"])
    ca.get_aggregator_map()
    assert ca._warm == {A_OLD: "WETH", A_BTC: "cbBTC"}
    out = ca.resolve_aggregators()
    assert out == {A_NEW: "WETH", A_BTC: "cbBTC"} and not ca._warm
    assert json.loads(path.read_text()) == {A_NEW: "WETH", A_BTC: "cbBTC"}
    assert ca.resolve_aggregators() == out                # всё подтверждено — повторно не спрашивает


def test_disabled_or_broken_file_is_cold_start(monkeypatch, _clean):
    path, started = _clean
    path.write_text("{не json")
    assert ca.get_aggregator_map() == {}
    ca._warm_loaded = False
    monkeypatch.setattr(config, "CL_AGGR_WARM_FILE", "", raising=False)
    _write(path, {A_OLD: "WETH"})
    assert ca.get_aggregator_map() == {}
    ca.register_aggregators({A_OLD: "WETH"})              # выкл. — не пишет
    assert json.loads(path.read_text()) == {A_OLD: "WETH"} and not started
