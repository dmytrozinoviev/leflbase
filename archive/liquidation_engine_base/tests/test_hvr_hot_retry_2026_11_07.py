"""HVR (07.11): упавшее чтение hotVars повторяется через V6_HOT_RETRY_SEC (только упавшие), лог — смена/восстановление."""
import pytest

import config
from services import validity_tx as vt
from workers import v6_batch as v6

A1 = "0x1111111111111111111111111111111111111111"
A2 = "0x2222222222222222222222222222222222222222"


class _Acct:
    address = "0x00000000000000000000000000000000000000aa"


class Stop(Exception):
    pass


def test_hot_retry_only_failed_then_recovers(monkeypatch, capsys):
    v6._bal_cache.clear()
    v6._hot_cache.clear()
    monkeypatch.setattr(v6, "enabled", lambda: True)
    monkeypatch.setattr(v6, "vt_enabled", lambda: True)
    monkeypatch.setattr(v6, "_vt_lanes", lambda: [_Acct()])
    monkeypatch.setattr(v6, "_fetch_balance_wei", lambda a: 1)
    monkeypatch.setattr(config, "V6_HOT_REFRESH_SEC", 300.0, raising=False)
    monkeypatch.setattr(config, "V6_HOT_RETRY_SEC", 15.0, raising=False)
    from services import chainlink_aggregators as ca
    monkeypatch.setattr(ca, "get_aggregator_map", lambda: {A1: "X", A2: "Y"})
    calls = []
    clock = {"t": 1000.0}

    def read(agg, url=None):
        calls.append((clock["t"], agg))
        if agg == A2 and clock["t"] < 1020:
            raise TimeoutError("publicnode")
        return (100, 99)
    monkeypatch.setattr(vt, "read_dual_hot", read)
    monkeypatch.setattr(v6.time, "time", lambda: clock["t"])
    steps = iter([5.0, 10.0, 5.0, 5.0])        # t: 1000 → 1005 → 1015 → 1020 → 1025

    def sleep(_):
        try:
            clock["t"] += next(steps)
        except StopIteration:
            raise Stop()
    monkeypatch.setattr(v6.time, "sleep", sleep)
    with pytest.raises(Stop):
        v6.lane_keeper()
    # t=1000 полное (A1 ok, A2 упал); 1005 — рано; 1015 — повтор только A2 (снова упал, лог не повторяется);
    # 1020/1025 — рано (15 с от 1015 не прошло)
    assert calls[:2] == [(1000.0, A1), (1000.0, A2)]
    assert calls[2:] == [(1015.0, A2)]
    out = capsys.readouterr().out
    assert out.count("hotVars refresh: упало 1/2") == 1
    assert "0x22222222:TimeoutError" in out


def test_hot_retry_recovery_logged(monkeypatch, capsys):
    v6._hot_cache.clear()
    monkeypatch.setattr(v6, "enabled", lambda: True)
    monkeypatch.setattr(v6, "vt_enabled", lambda: True)
    monkeypatch.setattr(v6, "_vt_lanes", lambda: [_Acct()])
    monkeypatch.setattr(v6, "_fetch_balance_wei", lambda a: 1)
    monkeypatch.setattr(config, "V6_HOT_REFRESH_SEC", 300.0, raising=False)
    monkeypatch.setattr(config, "V6_HOT_RETRY_SEC", 15.0, raising=False)
    from services import chainlink_aggregators as ca
    monkeypatch.setattr(ca, "get_aggregator_map", lambda: {A1: "X", A2: "Y"})
    clock = {"t": 1000.0}
    calls = []

    def read(agg, url=None):
        calls.append((clock["t"], agg))
        if clock["t"] < 1010:
            raise TimeoutError("publicnode")
        return (100, 99)
    monkeypatch.setattr(vt, "read_dual_hot", read)
    monkeypatch.setattr(v6.time, "time", lambda: clock["t"])
    steps = iter([15.0, 15.0])

    def sleep(_):
        try:
            clock["t"] += next(steps)
        except StopIteration:
            raise Stop()
    monkeypatch.setattr(v6.time, "sleep", sleep)
    with pytest.raises(Stop):
        v6.lane_keeper()
    assert [c for c in calls if c[0] == 1015.0] == [(1015.0, A1), (1015.0, A2)]
    assert not [c for c in calls if c[0] == 1030.0]          # восстановлено — до 300 с не читаем
    out = capsys.readouterr().out
    assert "упало 2/2" in out and "✅ восстановлено, кэш 2/2" in out
    assert v6._hot_vars(A1, 100)[:2] == (100, 99)
