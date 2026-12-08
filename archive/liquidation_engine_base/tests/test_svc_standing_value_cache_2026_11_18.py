"""SVC (18.11): кэш оценки стоящей позиции Moonwell (фильтр пыли) — best_plan не гоняется на каждый повтор SF."""
import threading
from types import SimpleNamespace
from unittest.mock import patch

import config
from workers import moonwell_shot as shot
from workers import moonwell_worker as mw

B = "0xabc"


def _pair(repay=1_000_000, redeem=2_000_000, m_coll="0xcoll"):
    return {"coll_sym": "cbETH", "loan_sym": "USDC", "m_loan": "0xLoan", "m_coll": m_coll, "p_loan": 1,
            "gross_usd": 3.0, "quote": {"repay": repay, "redeem": redeem}}


def _cand(**kw):
    return {"borrower": B, "pair": _pair(**kw), "alts": []}


def _book():
    return SimpleNamespace(_lock=threading.Lock(), markets={})


class _Plan:
    def __init__(self, est):
        self.est, self.calls = est, 0

    def __call__(self, *a, **k):
        self.calls += 1
        return {"repay": 1, "redeem": 1, "legs": [], "out": 1.0, "gas": 1, "gas_usd": 0.0, "est_usd": self.est}


def _run(fn, ttl=300.0):
    mw._sv_clear()
    with patch.object(config, "MOONWELL_PAIR_BY_PLAN", True), \
         patch.object(config, "MOONWELL_STANDING_VALUE_TTL_SEC", ttl):
        fn()


def test_same_quote_hits_cache():
    p = _Plan(2.0)
    def f():
        with patch.object(shot, "plan", p):
            assert mw._standing_value(_book(), _cand()) == 2.0
            assert mw._standing_value(_book(), _cand()) == 2.0
            assert mw._standing_value(_book(), _cand(repay=1_010_000)) == 2.0   # +1% (проценты) — та же корзина
    _run(f)
    assert p.calls == 1


def test_quote_change_recomputes():
    # пополнение кэша / цена / долг меняют квоту → пересчёт сразу, без ожидания TTL
    p = _Plan(2.0)
    def f():
        with patch.object(shot, "plan", p):
            mw._standing_value(_book(), _cand(redeem=0))          # сухой рынок: квота 0
            mw._standing_value(_book(), _cand(redeem=2_000_000))  # кэш пришёл
            mw._standing_value(_book(), _cand(repay=2_000_000))   # долг ×2
            mw._standing_value(_book(), _cand(m_coll="0xother"))  # другая пара
    _run(f)
    assert p.calls == 4


def test_ttl_expiry_recomputes():
    p = _Plan(2.0)
    t = [1000.0]
    def f():
        with patch.object(shot, "plan", p), patch.object(mw.time, "monotonic", lambda: t[0]):
            mw._standing_value(_book(), _cand())
            t[0] += 299
            mw._standing_value(_book(), _cand())
            t[0] += 2
            mw._standing_value(_book(), _cand())
    _run(f)
    assert p.calls == 2


def test_ttl_zero_disables_cache():
    p = _Plan(2.0)
    def f():
        with patch.object(shot, "plan", p):
            mw._standing_value(_book(), _cand())
            mw._standing_value(_book(), _cand())
    _run(f, ttl=0.0)
    assert p.calls == 2


def test_pair_without_quote_not_cached():
    p = _Plan(2.0)
    cand = {"borrower": B, "pair": {"gross_usd": 1.0, "coll_sym": "x", "loan_sym": "y"}, "alts": []}
    def f():
        with patch.object(shot, "plan", p):
            mw._standing_value(_book(), cand)
            mw._standing_value(_book(), cand)
    _run(f)
    assert p.calls == 2


def test_no_route_cached_as_zero():
    calls = [0]
    def boom(*a, **k):
        calls[0] += 1
        raise shot.NoRoute("x", "no_route")
    def f():
        with patch.object(shot, "plan", boom):
            assert mw._standing_value(_book(), _cand()) == 0.0
            assert mw._standing_value(_book(), _cand()) == 0.0
    _run(f)
    assert calls[0] == 1


def test_heartbeat_tail_is_delta():
    st = SimpleNamespace(hb_prev={"_sv_hit": 0, "_sv_miss": 0})
    p = _Plan(2.0)
    def f():
        with patch.object(shot, "plan", p):
            mw._standing_value(_book(), _cand())
            mw._standing_value(_book(), _cand())
        assert "hit=1 miss=1 size=1" in mw._sv_heartbeat(st)
        st.hb_prev = {"_sv_hit": 1, "_sv_miss": 1}
        assert "hit=0 miss=0" in mw._sv_heartbeat(st)
    mw._sv_stats.update(hit=0, miss=0)
    _run(f)
