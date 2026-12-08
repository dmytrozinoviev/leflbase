"""MW-GOV-SHADOW (27.10.2026): тень пути 8 — VAA из tx очереди, код V2 под подменой, вердикт и сверка — без сети."""
from __future__ import annotations

import json
import time

import pytest
from eth_abi import decode, encode

import config
from services.moonwell_book import COMPTROLLER
from tests.test_mw_gov_2026_10_17 import (BORROWER, M_COLL, M_LOAN, QUEUE_TX, _book, _cf_call, _exec_log, _liq_log,
                                          _queue_log, sent)  # noqa: F401 — фикстура
from workers import moonwell_gov as gov
from workers import moonwell_gov_shadow as sh
from workers import moonwell_tg as mwtg
from workers import moonwell_worker as mw


def _vaa(payload: bytes, sigs: int = 2) -> bytes:
    body = (1).to_bytes(4, "big") * 2 + (30).to_bytes(2, "big") + bytes(32) + (7).to_bytes(8, "big") + b"\x01"
    return b"\x01" + (7).to_bytes(4, "big") + bytes([sigs]) + b"\x11" * (66 * sigs) + body + payload


def _queue_calldata(vaa: bytes) -> bytes:
    # как релейер: селектор + (адрес, bytes-обманка, VAA)
    return bytes.fromhex("d37ebc73") + encode(["address", "bytes", "bytes"], ["0x" + "cc" * 20, b"\x01" * 80, vaa])


def test_extract_vaa_finds_signed_blob_with_proposal_calldata():
    call = _cf_call()
    vaa = _vaa(b"\x00" * 20 + call)
    assert sh.extract_vaa(_queue_calldata(vaa), [call]) == vaa
    assert sh.extract_vaa(_queue_calldata(vaa), [_cf_call(cf=1)]) is None     # чужое предложение


def test_runtime_code_patches_every_immutable():
    art = json.load(open(sh._ABI_PATH))
    code = sh.runtime_code()
    assert len(code) == len(bytes.fromhex(art["object"][2:]))
    vals = sh._immutables(sh.PROBE_OWNER)
    for name, refs in art["immutables"].items():
        for r in refs:
            assert code[r["start"]:r["start"] + 32] == bytes(12) + bytes.fromhex(vals[name][2:])


def test_eta_block_is_first_block_at_or_after_eta():
    assert sh.eta_block(1793051417) == (53131035, 1793051417)                  # исполнение 26.10
    assert sh.eta_block(1793051418) == (53131036, 1793051419)


@pytest.fixture
def chain(monkeypatch):
    """Узел: tx очереди с VAA, геттеры V2, simulateAfterProposal → ok по первой жертве."""
    calls = []
    vaa = _vaa(b"\x00" * 20 + _cf_call())
    getters = {sh.keccak(text=f"{n}()")[:4].hex(): v for n, v in sh._immutables(sh.PROBE_OWNER).items()}

    def rpc(method, params, timeout=20.0):
        calls.append((method, params))
        if method == "eth_getTransactionByHash":
            return {"input": "0x" + _queue_calldata(vaa).hex()}
        tx = params[0]
        sel = tx["data"][2:10]
        if sel in getters:
            return "0x" + "00" * 12 + getters[sel][2:]
        assert sel == sh.S_SIM.hex() and sh.PROBE in params[2] and set(params[3]) == {"number", "time"}
        v, checks = decode(["bytes", "(address,address,address,uint256)[]"], bytes.fromhex(tx["data"][10:]))
        n = len(checks)
        res = encode(["bool", "uint8[]", "uint256[]", "uint256[]", "uint256[]"],
                     [len(v) > 0, [0] + [1] * (n - 1), [7_500 * 10 ** 6] + [0] * (n - 1), [1] * n,
                      [4 * 10 ** 18] + [0] * (n - 1)])
        return "0x" + res.hex()

    monkeypatch.setattr(sh, "_rpc", rpc)
    monkeypatch.setattr(config, "MOONWELL_GOV_SHADOW", True)
    sh._code[0] = None
    gov._armed.clear()
    yield calls
    sh._code[0] = None
    gov._armed.clear()


def test_self_check_then_run_reports_ok_and_premium(chain):
    p = {"key": QUEUE_TX, "eta": 1793051417, "call_keys": [gov._call_key(COMPTROLLER, "0x" + _cf_call().hex())]}
    v = [{"a": BORROWER, "ml": M_LOAN, "mc": M_COLL, "px_l": 10 ** 30, "px_c": 2000 * 10 ** 18},
         {"a": "0x" + "02" * 20, "ml": M_LOAN, "mc": M_COLL, "px_l": 10 ** 30, "px_c": 2000 * 10 ** 18}]
    r = sh.run(p, v)
    # 4 WETH × $2000 − $7.5k = $500
    assert r["executed"] and r["ok"] == [BORROWER] and round(r["prem"]) == 500 and r["why"] == {"healthy": 1}
    assert p["vaa"].startswith("0x01") and r["n"] == 53131035
    assert sh.line(r) == "Тень V2 (блок 53131035): исполнение ✓, к выстрелу 1/2, премия ≈ $500 (healthy×1)"
    sim = [c for c in chain if c[0] == "eth_call" and c[1][0]["data"].startswith("0x" + sh.S_SIM.hex())]
    assert sim[0][1][3] == {"number": hex(53131035), "time": hex(1793051417)}


def test_self_check_mismatch_turns_shadow_off(chain, monkeypatch):
    monkeypatch.setattr(sh, "_immutables", lambda owner: {"MORPHO": "0x" + "ee" * 20})
    assert not sh.ready() and sh._code[0] == b""
    assert sh.run({"key": QUEUE_TX, "eta": 1, "call_keys": []}, []) is None


def test_queue_push_carries_shadow_line(sent, chain):
    mwtg.on_log(_book(), mw.WorkerState(), _queue_log([(COMPTROLLER, _cf_call())]), head=100,
                head_ts=int(time.time()))
    assert "Тень V2 (блок" in sent[0] and "к выстрелу 1/1" in sent[0]
    assert gov.pending()[0]["vaa"].startswith("0x01")                        # VAA сохранён в pending


def test_would_fire_then_execution_verdict(sent, chain, monkeypatch):
    b = _book()
    now = int(time.time())
    monkeypatch.setattr(gov.threading, "Timer", lambda delay, fn, args=(): type(
        "T", (), {"start": lambda self: fn(*args), "daemon": True, "name": ""})())
    mwtg.on_log(b, mw.WorkerState(), _queue_log([(COMPTROLLER, _cf_call())], block=100),
                head=100, head_ts=now - 86400 + 60)
    gov.tick(b, 100, mwtg.liquidations)
    p = gov.pending()[0]
    assert p["shadow"]["ok"] == [BORROWER] and "t_send" in p["shadow"]
    gov.tick(b, 100, mwtg.liquidations)                                       # повторно не взводится
    assert len(gov._armed) == 1
    sent.clear()
    mwtg.on_log(b, mw.WorkerState(), _exec_log(COMPTROLLER, _cf_call()), head=200, head_ts=now)
    mwtg.on_log(b, mw.WorkerState(), _liq_log(), head=200, head_ts=now)
    sent.clear()
    gov.tick(b, 230, mwtg.liquidations)
    assert "Тень: would fire блок" in sent[0] and "победитель 200#5" in sent[0] and "совпало 1" in sent[0]


def test_shadow_node_failure_does_not_block_push(sent, chain, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("no node: x")
    monkeypatch.setattr(sh, "_rpc", boom)
    mwtg.on_log(_book(), mw.WorkerState(), _queue_log([(COMPTROLLER, _cf_call())]), head=100,
                head_ts=int(time.time()))
    assert len(sent) == 1 and "Позиций под угрозой: 1" in sent[0] and "Тень" not in sent[0]


def test_rpc_empty_answer_is_node_failure(monkeypatch):
    # 27.10 прод: eth_call → result null, getLogs → [] без ошибки; это отказ узла, идём к следующему
    answers = {"a": {"result": None}, "b": {"result": []}, "c": {"result": [{"x": 1}]}}
    monkeypatch.setattr(sh, "_urls", lambda: ["http://a", "http://b", "http://c"])
    monkeypatch.setattr(sh.requests, "post", lambda url, json, timeout: type(
        "R", (), {"json": lambda self: answers[url[7:]]})())
    assert sh._rpc("eth_getLogs", [{}], need=bool) == [{"x": 1}]
    assert sh._rpc("eth_getLogs", [{}]) == []
    answers["b"] = answers["c"] = {"result": None}
    with pytest.raises(RuntimeError, match="empty eth_call"):
        sh._rpc("eth_call", [{}])
