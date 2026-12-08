"""MWL (13.11): свои полосы прямых выстрелов Moonwell — мимо пустого пула Morpho (OP_POOL_EXCLUDE с 09.11)."""
import pytest

import config
from workers import moonwell_shot as ms

KEY1 = "0x1c1370931b3e893e13e03f3a50907db7c5024a64"
V6 = "0x1cd78507094ed8f16221d82f3c039641f3bb9e9e"
MVT = "0x3f41272bb1776dc9dcd10b097321eeea8366cc0b"
LEFT = "0xedbd00e52545161e682f92bf1d0c81355f533c19"


class _A:
    def __init__(self, a):
        self.address = a


@pytest.fixture
def env(monkeypatch):
    from cache import operator_pool as op
    from core.adapters import registry as reg
    from services import receipt_collector as rc

    class Ad:
        _operators = [_A(KEY1), _A(V6), _A(MVT), _A(LEFT)]
        pool_operators: list = []                  # пул Morpho пуст (OP_POOL_EXCLUDE)

    regd = {}
    monkeypatch.setattr(reg, "get_adapter", lambda name: Ad())
    monkeypatch.setattr(op, "is_registered", lambda a: a.address in regd)
    monkeypatch.setattr(op, "register", lambda a, n: regd.__setitem__(a.address, n))
    monkeypatch.setattr(op, "fit_lanes", lambda pool: pool)
    monkeypatch.setattr(op, "get_balance_wei", lambda addr: 10 ** 16)
    monkeypatch.setattr(rc, "chain_pending_nonce", lambda addr: 315)
    monkeypatch.setattr(config, "V6_LANE", V6, raising=False)
    monkeypatch.setattr(config, "MW_VT_LANE", MVT, raising=False)
    monkeypatch.setattr(config, "V6_VT_LEFT_LANE", LEFT, raising=False)
    monkeypatch.setattr(config, "V6_VT_EXTRA_LANES", (), raising=False)
    monkeypatch.setattr(config, "MOONWELL_LANE_RESERVE", False, raising=False)
    ms._own_accts.clear()
    yield regd
    ms._own_accts.clear()


def test_unset_keeps_morpho_pool(env, monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_OWN_LANES", (), raising=False)
    assert ms.own_lanes() is None
    assert ms._lanes() == []                       # как было: пул пуст → no_operator


def test_own_lane_registered_and_used(env, monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_OWN_LANES", (KEY1,), raising=False)
    lanes = ms._lanes()
    assert [a.address for a in lanes] == [KEY1]
    assert env == {KEY1: 315}                      # nonce с цепи, один раз
    ms._lanes()
    assert env == {KEY1: 315}


def test_conditional_lanes_never_taken(env, monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_OWN_LANES", (V6, MVT, LEFT, KEY1), raising=False)
    assert [a.address for a in ms._lanes()] == [KEY1]
    assert set(env) == {KEY1}


def test_unknown_key_skipped(env, monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_OWN_LANES", ("0x" + "ab" * 20,), raising=False)
    assert ms._lanes() == []


def test_nonce_unread_retries_later(env, monkeypatch):
    from services import receipt_collector as rc
    monkeypatch.setattr(config, "MOONWELL_OWN_LANES", (KEY1,), raising=False)
    monkeypatch.setattr(rc, "chain_pending_nonce", lambda addr: None)
    assert ms._lanes() == [] and env == {}
    monkeypatch.setattr(rc, "chain_pending_nonce", lambda addr: 316)
    assert [a.address for a in ms._lanes()] == [KEY1] and env == {KEY1: 316}


def test_morpho_pool_still_excludes_key1(monkeypatch):
    # снайпер/SVR_SHOT берут pool_operators — KEY_1 там не появляется (OP_POOL_EXCLUDE не трогаем)
    from core.adapters.base import ProtocolAdapter

    class Fake:
        _operators = [_A(KEY1)]
        _primary_account = None

    monkeypatch.setattr(config, "OP_POOL_EXCLUDE", (KEY1,), raising=False)
    monkeypatch.setattr(config, "MOONWELL_OWN_LANES", (KEY1,), raising=False)
    assert ProtocolAdapter.pool_operators.fget(Fake()) == []
