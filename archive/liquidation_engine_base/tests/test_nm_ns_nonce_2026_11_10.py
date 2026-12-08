"""NM + NS (ревью пролива 10.11 15:31): монотонный счётчик nonce цепи, «nonce too low: next nonce N» → полоса на N,
отмена держателя запрещена после settle (его nonce уже у нового раунда)."""
import threading
import time

import config
from cache import operator_pool as op
from services import validity_tx as vt
from workers import v6_batch as v6

from test_v6_vt_2026_11_05 import _Acct, _st, env  # noqa: F401  (фикстура)

LANE = "0x00000000000000000000000000000000000000aa"


class _Resp:
    def __init__(self, n):
        self.n = n

    def json(self):
        return {"result": hex(self.n)}


def _replicas(monkeypatch, answers):
    it = iter(answers)
    monkeypatch.setattr(vt._session, "post", lambda *a, **k: _Resp(next(it)))
    monkeypatch.setattr(config, "RPC_PUBLICNODE", "http://pn", raising=False)
    vt._nonce_seen.pop(LANE, None)


def test_chain_nonce_ignores_stale_replica(monkeypatch):
    # 15:35:43: «vt free … цепь 243», через миг settle прочитал 242 у отставшей реплики
    _replicas(monkeypatch, [243, 242, 242])
    assert vt.chain_nonce(LANE) == 243
    assert vt.chain_nonce(LANE) == 243
    used, free, ok = vt.settle(LANE, [242])
    assert ok and used == [242] and free == []


def test_chain_nonce_grows(monkeypatch):
    _replicas(monkeypatch, [10, 12])
    assert vt.chain_nonce(LANE) == 10
    assert vt.chain_nonce(LANE) == 12


def test_note_nonce_and_parse():
    vt._nonce_seen.pop(LANE, None)
    assert vt.nonce_too_low_next("{'code': -32000, 'message': 'nonce too low: next nonce 243, tx nonce 242'}") == 243
    assert vt.nonce_too_low_next("replacement transaction underpriced") is None
    vt.note_nonce(LANE, 7)
    vt.note_nonce(LANE, 5)
    assert vt._nonce_seen[LANE] == 7


def test_resync_moves_lane_to_chain_nonce(capsys):
    acct = _Acct(LANE)
    op.register(acct, 242)
    try:
        n = op.allocate_nonce_for(acct)
        assert n == 242
        msg = "{'code': -32000, 'message': 'nonce too low: next nonce 243, tx nonce 242'}"
        assert v6._vt_nonce_resync(acct, n, msg, "cbBTC round=15074") is True
        assert op.allocate_nonce_for(acct) == 243           # было: снова 242 → «nonce too low» до NONCE_SYNC
        assert "vt nonce resync" in capsys.readouterr().out
        assert v6._vt_nonce_resync(acct, 243, "insufficient funds", "x") is False
    finally:
        op._registry.pop(LANE, None)


def _holder(settling=False):
    st = _st()
    st["prize"] = 300.0
    tip = int(10e9)
    entries = [{"nonce": 50, "hs": ["0xh1"], "landed": False, "tip0": tip, "tip_sent": tip, "max_fee": tip * 2}]
    ctx = {"released": True, "settling": settling}
    return {"st": st, "acct": _Acct(), "entries": entries, "ctx": ctx}


def test_cancel_for_skips_settling_holder(env, monkeypatch):
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2000.0)
    monkeypatch.setattr(vt, "chain_nonce", lambda a: 50)
    v6._vt_active.clear()
    v6._vt_active[_Acct.address.lower()] = _holder(settling=True)
    _Acct.signed.clear()
    st = _st()
    st["prize"] = 28_940.0
    try:
        assert v6._vt_cancel_for(st, [_Acct()]) is False
        assert _Acct.signed == []
    finally:
        v6._vt_active.clear()


def test_cancel_send_stops_when_holder_settles(env, monkeypatch, capsys):
    # отмена выбрана раньше, а держатель успел войти в settle до отправки — ни одной пустой tx
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2000.0)
    monkeypatch.setattr(vt, "chain_nonce", lambda a: 50)
    h = _holder(settling=True)
    _Acct.signed.clear()
    st = _st()
    st["prize"] = 28_940.0
    assert v6._vt_cancel_send(st, h, 28_940.0, [0], wait=False) is False
    assert _Acct.signed == [] and "vt cancel stop" in capsys.readouterr().out


def test_finish_marks_settling_and_waits_cancel_in_flight(env, monkeypatch):
    from services import base_time as bt
    monkeypatch.setattr(bt, "t", lambda n: time.time() - 5)
    monkeypatch.setattr(v6, "_rpc", lambda url, m, p: "0x" + "f" * 10 if m == "eth_blockNumber" else None)
    reads = []

    def cn(a):
        reads.append(time.time())
        return 50 if len(reads) < 3 else 52             # пустые tx отмены ложатся не сразу
    monkeypatch.setattr(vt, "chain_nonce", cn)
    monkeypatch.setattr(vt, "settle", lambda a, ns: (sorted(x for x in ns if x < cn(a)),
                                                      sorted((x for x in ns if x >= cn(a)), reverse=True), True))
    resets = []
    monkeypatch.setattr(op, "reset_nonce_for", lambda a, n: resets.append(n))
    ctx = {"cancel_busy": True, "cancel_sent": True}
    threading.Timer(0.2, lambda: ctx.update(cancel_busy=False)).start()
    v6._vt_finish(_st(), _Acct(), [{"nonce": 50, "hs": ["0xa"], "landed": False},
                                   {"nonce": 51, "hs": ["0xb"], "landed": False}], ctx)
    assert ctx["settling"] is True
    assert resets == []                                  # отмена израсходовала 50/51 — в пул не вернули
