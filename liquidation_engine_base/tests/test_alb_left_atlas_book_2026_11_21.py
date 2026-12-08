"""ALB (21.11, форк cbBTC 19326): бронь ёмкости роутера под продажу metacall Atlas до плана LEFT."""
import pytest

import config
from workers import v6_batch as v6

USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
CBBTC = "0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf"


def _rec(borrow_raw, mid="0x" + "ab" * 32):
    return {"market_id": mid,
            "market_params": {"loanToken": USDC, "collateralToken": CBBTC, "oracle": "0x" + "33" * 20,
                              "irm": "0x" + "44" * 20, "lltv_wad": int(0.86e18)},
            "oracle_price": 10**36, "collateral_symbol": "cbBTC", "debt_symbol": "USDC", "loan_decimals": 6,
            "borrow_raw": borrow_raw, "collateral_raw": 10**30, "borrow_shares": borrow_raw}


def _cands(n):
    # приз убывает с номером: первые CAP — Atlas, дальше — LEFT
    return [("0x%040x" % (i + 1), _rec(10**12 * (n - i)), 0.99, 0.99, float(n - i)) for i in range(n)]


def _legs(total, paths=None):
    lg = v6._Legs([(0, [])])
    lg.total = total
    lg.cap = total
    lg.paths = paths or {("p1",): total}
    return lg


@pytest.fixture
def cfg(monkeypatch):
    monkeypatch.setattr(config, "V6_ATLAS_CAP", 3, raising=False)
    monkeypatch.setattr(config, "V6_VT_LEFT_BOOK_ATLAS", True, raising=False)
    monkeypatch.setattr(config, "V6_SEIZED_CAP_FULL", 0.98, raising=False)


def test_books_atlas_seized_before_left(cfg, monkeypatch):
    seen = []

    def legs_for(rec, s, price, prior=None):
        seen.append((s, prior))
        return _legs(s), 500_000
    monkeypatch.setattr(v6, "_legs_for", legs_for)
    cands = _cands(6)
    cap_used: dict = {}
    out = v6.left_book_atlas(cands, {"cbBTC"}, 1.0, cap_used)
    atlas = v6._expected_seized([(c[0], c[1]) for c in cands[:3]], 10**36)
    assert seen == [(atlas, None)]                       # только цели ранга ≤ CAP
    k = ("cbBTC", "USDC")
    assert out[k] == (atlas, atlas, False)
    assert cap_used[k]["amt"] == atlas and not cap_used[k]["closed"]
    assert cap_used[k]["paths"] == {("p1",): atlas}


def test_router_cannot_absorb_atlas_closes_route(cfg, monkeypatch):
    monkeypatch.setattr(v6, "_legs_for", lambda rec, s, price, prior=None: (_legs(s // 2), 500_000))
    cap_used: dict = {}
    v6.left_book_atlas(_cands(6), {"cbBTC"}, 1.0, cap_used)
    assert cap_used[("cbBTC", "USDC")]["closed"]
    # LEFT-пачка на закрытом маршруте не строится
    fit = v6.fit_route([("0x%040x" % 9, _rec(10**12))], _rec(10**12), 10**36, cap_used)
    assert fit and fit.get("spent")


def test_no_route_for_atlas_closes(cfg, monkeypatch):
    monkeypatch.setattr(v6, "_legs_for", lambda rec, s, price, prior=None: ([], 0))
    cap_used: dict = {}
    v6.left_book_atlas(_cands(6), {"cbBTC"}, 1.0, cap_used)
    assert cap_used[("cbBTC", "USDC")] == {"amt": 0, "paths": {}, "closed": True}


def test_left_plan_sees_prior_from_atlas(cfg, monkeypatch):
    calls = []

    def legs_for(rec, s, price, prior=None):
        calls.append(prior)
        return _legs((prior or {}).get("amt", 0) + s), 500_000
    monkeypatch.setattr(v6, "_legs_for", legs_for)
    cap_used: dict = {}
    v6.left_book_atlas(_cands(6), {"cbBTC"}, 1.0, cap_used)
    v6.fit_route([("0x%040x" % 9, _rec(10**12))], _rec(10**12), 10**36, cap_used)
    assert calls[0] is None and calls[1]["amt"] > 0     # маршрут LEFT — приращение после продажи Atlas


def test_disabled_or_no_chain_budget(cfg, monkeypatch):
    monkeypatch.setattr(v6, "_legs_for", lambda *a, **k: pytest.fail("не должен звать роутер"))
    assert v6.left_book_atlas(_cands(6), {"cbBTC"}, 1.0, None) == {}
    monkeypatch.setattr(config, "V6_VT_LEFT_BOOK_ATLAS", False, raising=False)
    cap_used: dict = {}
    assert v6.left_book_atlas(_cands(6), {"cbBTC"}, 1.0, cap_used) == {} and cap_used == {}


def test_router_error_closes_route(cfg, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("pool state")
    monkeypatch.setattr(v6, "_legs_for", boom)
    cap_used: dict = {}
    v6.left_book_atlas(_cands(6), {"cbBTC"}, 1.0, cap_used)
    assert cap_used[("cbBTC", "USDC")]["closed"]
