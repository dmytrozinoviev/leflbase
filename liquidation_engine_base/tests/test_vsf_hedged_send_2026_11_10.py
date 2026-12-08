"""VSF (10.11): хедж отправки validity tx — секвенсер молчит → запасные узлы.

Пролив 10.11 13:30: `[V6] vt send error cbXRP round=2449: ReadTimeout … mainnet-sequencer.base.org (3.0)` —
VTS2 $883 и SOL 2176 не ушли."""
import time

import pytest

import config
from services import validity_tx as vt

SEQ = "https://mainnet-sequencer.base.org"
FB = ["https://mainnet-preconf.base.org", "https://mainnet.base.org"]


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    monkeypatch.setattr(config, "RPC_SEQUENCER_DIRECT", SEQ, raising=False)
    monkeypatch.setattr(config, "VT_SEND_HEDGE_MS", 50.0, raising=False)
    monkeypatch.setattr(config, "VT_SEND_FALLBACK_URLS", ",".join(FB + [SEQ]), raising=False)


def _fake(monkeypatch, table):
    calls = []

    def post(url, raw_hex, preds, timeout):
        calls.append(url)
        delay, kind, res = table[url]
        time.sleep(delay)
        return kind, res
    monkeypatch.setattr(vt, "_post_one", post)
    return calls


def test_fallback_excludes_primary():
    assert vt.fallback_urls() == FB


def test_fast_sequencer_no_hedge(monkeypatch):
    calls = _fake(monkeypatch, {SEQ: (0.0, "ok", "0xaa")})
    assert vt.send(b"\x01", []) == (True, "0xaa")
    assert calls == [SEQ]


def test_sequencer_reject_is_verdict(monkeypatch):
    calls = _fake(monkeypatch, {SEQ: (0.0, "err", "replacement transaction underpriced")})
    ok, res = vt.send(b"\x01", [])
    assert not ok and "underpriced" in res and calls == [SEQ]


def test_silent_sequencer_fallback_wins(monkeypatch):
    calls = _fake(monkeypatch, {SEQ: (0.5, "net", "ReadTimeout"), FB[0]: (0.0, "ok", "0xbb"),
                                FB[1]: (0.2, "ok", "0xbb")})
    t = time.time()
    assert vt.send(b"\x01", []) == (True, "0xbb")
    assert time.time() - t < 0.3
    assert set(calls) >= {SEQ, FB[0]}


def test_known_is_success_with_local_hash(monkeypatch):
    _fake(monkeypatch, {SEQ: (0.3, "net", "ReadTimeout"), FB[0]: (0.0, "known", "already known"),
                        FB[1]: (0.3, "net", "x")})
    ok, h = vt.send(b"\x01\x02", [])
    assert ok and h == vt._tx_hash(b"\x01\x02") and h.startswith("0x") and len(h) == 66


def test_sequencer_net_error_fast_then_fallback(monkeypatch):
    _fake(monkeypatch, {SEQ: (0.0, "net", "ConnectionError"), FB[0]: (0.0, "ok", "0xcc"), FB[1]: (0.0, "ok", "0xcc")})
    assert vt.send(b"\x01", []) == (True, "0xcc")


def test_all_fail(monkeypatch):
    _fake(monkeypatch, {SEQ: (0.1, "net", "ReadTimeout"), FB[0]: (0.0, "net", "Conn"), FB[1]: (0.0, "net", "Conn")})
    ok, res = vt.send(b"\x01", [], timeout=0.3)
    assert not ok and "ReadTimeout" in res


def test_fallback_reject_reported(monkeypatch):
    _fake(monkeypatch, {SEQ: (0.2, "net", "ReadTimeout"), FB[0]: (0.0, "err", "nonce too low"),
                        FB[1]: (0.0, "err", "nonce too low")})
    ok, res = vt.send(b"\x01", [], timeout=0.3)
    assert not ok and vt.classify(res) == "nonce_low"


def test_off_is_old(monkeypatch):
    monkeypatch.setattr(config, "VT_SEND_HEDGE_MS", 0.0, raising=False)
    calls = _fake(monkeypatch, {SEQ: (0.0, "net", "ReadTimeout")})
    ok, _ = vt.send(b"\x01", [])
    assert not ok and calls == [SEQ]
