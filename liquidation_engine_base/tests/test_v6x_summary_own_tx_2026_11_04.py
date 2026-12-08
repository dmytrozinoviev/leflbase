"""V6X (04.11.2026): [V6] summary считает только tx своего раунда.

03:03 одна пачка JitoSOL 5631 (7 ликвидаций, $2.70) попала ещё в сводки cbBTC 13419 и tBTC 13420:
окно eth_getLogs ev_block..latest захватывало события соседних раундов → три строки/TG на одно взятие.
"""
import pytest
from web3 import Web3

from workers import v6_batch as v6

pytestmark = pytest.mark.unit

T_LIQ = "0x" + Web3.keccak(text=v6._T_LIQ).hex().removeprefix("0x")
T_SKIP = "0x" + Web3.keccak(text=v6._T_SKIP).hex().removeprefix("0x")


def _liq(tx, n_items, profit):
    data = (b"\x00" * 32 + n_items.to_bytes(32, "big") + b"\x00" * 64 + profit.to_bytes(32, "big")
            + b"\x00" * 32)
    return {"transactionHash": tx, "topics": [T_LIQ], "data": "0x" + data.hex()}


def _skip(tx, reason=0):
    return {"transactionHash": tx, "topics": [T_SKIP], "data": "0x" + (reason.to_bytes(32, "big") + b"\x00" * 96).hex()}


class _Resp:
    def __init__(self, logs):
        self._logs = logs

    def json(self):
        return {"result": self._logs}


def _run(monkeypatch, capsys, st, logs):
    import requests
    monkeypatch.setattr(requests, "post", lambda *a, **k: _Resp(logs))
    monkeypatch.setattr(v6, "_placement", lambda st, url: None)
    v6._summary(st)
    return capsys.readouterr().out


def _st(sent):
    return {"asset": "cbBTC", "round": 13419, "n_star": 53486016, "ev_block": 53486010,
            "sent": [(h, "race", 0.0) for h in sent], "unlocked_at": 0.0, "plans": []}


LOGS = [_liq("0xAAA1", 7, 2_704_722), _skip("0xbbb1"), _skip("0xbbb2"), _skip("0xccc1")]


def test_foreign_batch_not_counted(monkeypatch, capsys):
    out = _run(monkeypatch, capsys, _st(["0xbbb1", "0xbbb2"]), LOGS)
    assert "landed=2 batches=0 liquidated=0 profit_raw=0" in out


def test_own_batch_counted_once(monkeypatch, capsys):
    out = _run(monkeypatch, capsys, _st(["0xaaa1", "0xccc1"]), LOGS)   # регистр хэша не важен
    assert "landed=2 batches=1 liquidated=7 profit_raw=2704722" in out
