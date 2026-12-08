"""MCN (20.11): скан MCV — кэш только отрицательного исхода (нет плана / ниже MW_CV_MIN_USD) по отпечатку квот."""
import config
from workers import moonwell_shot as shot
from workers import mw_cash_vt as mcv
from tests.test_mcv_cash_vt_2026_11_17 import M_VIRTUAL, _book, _patch_scan


def _reset(monkeypatch, ttl=60.0):
    mcv._neg.clear()
    mcv._neg_stats.update(hit=0, put=0)
    mcv._scanner["alive"] = False
    mcv._scan_cache.update(t=0.0, res=None)
    monkeypatch.setattr(config, "MW_CV_NEG_TTL_SEC", ttl, raising=False)
    monkeypatch.setattr(config, "MW_CV_LEG_RACE", False, raising=False)


def _counting_plan(monkeypatch, est):
    calls = []

    def bp(pairs, markets):
        calls.append(1)
        return ({"est_usd": est, "redeem": 500 * 10**18, "repay": 415 * 10**6, "gas": 1_760_000, "legs": []},
                pairs[0], None)
    monkeypatch.setattr(shot, "best_plan", bp)
    return calls


def test_low_cached_then_skipped(monkeypatch):
    _reset(monkeypatch)
    _patch_scan(monkeypatch, _book(0), {M_VIRTUAL: 0})
    calls = _counting_plan(monkeypatch, 0.5)             # ниже MW_CV_MIN_USD
    assert mcv._scan_markets() == {} and len(calls) == 1
    assert mcv._scan_markets() == {} and len(calls) == 1   # тот же отпечаток — без best_plan
    assert mcv._last_scan["low"] == 1 and mcv._neg_stats["hit"] == 1


def test_no_plan_cached_counts_as_no_plan(monkeypatch):
    _reset(monkeypatch)
    _patch_scan(monkeypatch, _book(0), {M_VIRTUAL: 0})
    calls = []
    monkeypatch.setattr(shot, "best_plan", lambda p, m: calls.append(1) or (None, None, "нет маршрута"))
    mcv._scan_markets(); mcv._scan_markets()
    assert len(calls) == 1 and mcv._last_scan["no_plan"] == 1


def test_positive_never_cached(monkeypatch):
    _reset(monkeypatch)
    _patch_scan(monkeypatch, _book(0), {M_VIRTUAL: 0})
    calls = _counting_plan(monkeypatch, 28.85)
    assert mcv._scan_markets() and mcv._scan_markets()
    assert len(calls) == 2 and not mcv._neg


def test_ttl_expiry_and_zero_disables(monkeypatch):
    _reset(monkeypatch)
    t = [100.0]
    monkeypatch.setattr(mcv.time, "monotonic", lambda: t[0])
    _patch_scan(monkeypatch, _book(0), {M_VIRTUAL: 0})
    calls = _counting_plan(monkeypatch, 0.5)
    mcv._scan_markets(); t[0] += 59; mcv._scan_markets()
    assert len(calls) == 1
    t[0] += 2; mcv._scan_markets()
    assert len(calls) == 2
    monkeypatch.setattr(config, "MW_CV_NEG_TTL_SEC", 0.0)
    mcv._scan_markets(); mcv._scan_markets()
    assert len(calls) == 4


def test_quote_change_recomputes(monkeypatch):
    _reset(monkeypatch)
    _patch_scan(monkeypatch, _book(0), {M_VIRTUAL: 0})
    calls = _counting_plan(monkeypatch, 0.5)
    mcv._scan_markets()
    big = {"m_coll": M_VIRTUAL, "m_loan": "0xusdc", "coll_sym": "V", "loan_sym": "U", "p_loan": 1e30,
           "quote": {"redeem": 900 * 10**18, "repay": 800 * 10**6}}
    monkeypatch.setattr(shot, "rank_pairs", lambda *a, **k: [big])
    mcv._scan_markets()
    assert len(calls) == 2


def test_max_age_follows_scan_interval(monkeypatch):
    _reset(monkeypatch)
    monkeypatch.setattr(config, "MW_CV_SCAN_SEC", 6.0, raising=False)
    monkeypatch.setattr(config, "MW_CV_SCAN_MAX_AGE_SEC", 10.0, raising=False)
    monkeypatch.setattr(mcv, "_scan_markets", lambda: {"m1": {"m_coll": "m1", "sym": "cbBTC", "value": 5.0,
                                                               "items": [], "cash": 0}})
    mcv._scan_refresh()
    mcv._scanner["alive"] = True
    try:
        mcv._scan_cache["t"] -= 12                        # 12 с < 2×6+2 — не «встал»
        assert mcv.scan() is not None
        mcv._scan_cache["t"] -= 3                         # 15 с — встал
        assert mcv.scan() is None
    finally:
        mcv._scanner["alive"] = False


def test_status_line_has_neg_cache():
    assert "neg_cache hit=" in mcv.status_line()
