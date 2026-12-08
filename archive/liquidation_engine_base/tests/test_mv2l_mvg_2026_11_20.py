"""MV2L/MVG 20.11.2026: вторая полоса MVT (всё, кроме MW_VT_LANE_ASSETS) и страж позиции у условных tx MVT."""
from __future__ import annotations

import config
from eth_account import Account
from cache import operator_pool as op_pool
from workers import mw_vt
from workers import mw_cash_vt as mcv

K2 = "0x3f41272bb1776dc9dcd10b097321eeea8366cc0b"
K1 = "0x1c1370931b3e893e13e03f3a50907db7c5024a64"


def _lanes(monkeypatch, assets=("cbXRP",), l2=K1):
    monkeypatch.setattr(config, "MW_VT_LANE", K2, raising=False)
    monkeypatch.setattr(config, "MW_VT_LANE_ASSETS", tuple(assets), raising=False)
    monkeypatch.setattr(config, "MW_VT_LANE2", l2, raising=False)
    mw_vt._EXTRA.clear()
    return mw_vt.lanes()


def test_lanes_split_main_pinned_second_takes_rest(monkeypatch):
    ls = _lanes(monkeypatch)
    assert [ln.addr for ln in ls] == [K2, K1]
    assert ls[0].only == {"cbXRP"} and ls[1].exclude == {"cbXRP"} and ls[1].only is None
    assert len(_lanes(monkeypatch, assets=())) == 1                 # без закрепления — одна полоса, как было
    assert _lanes(monkeypatch, assets=())[0].only is None
    mw_vt._EXTRA.clear()


def test_shared_scan_once_and_filters_per_lane(monkeypatch):
    calls = []
    res = {"a1": {"agg": "a1", "asset": "cbXRP", "value": 900.0, "items": []},
           "a2": {"agg": "a2", "asset": "VVV", "value": 870.0, "items": []},
           "a3": {"agg": "a3", "asset": "WETH", "value": 50.0, "items": []}}
    monkeypatch.setattr(mw_vt, "_scan_aggs", lambda only_agg=None: calls.append(only_agg) or res)
    mw_vt._scan_cache.update(t=0.0, res=None)
    assert mw_vt.scan(only={"cbXRP"})["asset"] == "cbXRP"
    assert mw_vt.scan(exclude={"cbXRP"})["asset"] == "VVV"          # 13.11 03:52: VVV $873 — у второй полосы
    assert mw_vt.scan()["asset"] == "cbXRP"
    assert calls == [None]                                          # три выбора — один скан книги
    mw_vt._scan_cache.update(t=0.0, res=None)


def test_guard_predicate_on_principal():
    preds = mw_vt.predicates("0x" + "ab" * 20, 17, 10, 123, 555, ("0x" + "cd" * 20, "0x" + "ef" * 20, 4242))
    assert len(preds) == 4
    assert len(mw_vt.predicates("0x" + "ab" * 20, 17, 10, 123, 555)) == 3


def test_place_new_skips_target_without_principal_and_guards_others(monkeypatch):
    monkeypatch.setattr(config, "SNIPER_DRY_RUN", False)
    monkeypatch.setattr(config, "MW_VT_GUARD", True, raising=False)
    acct = Account.create()
    op_pool.register(acct, 3)
    it = lambda b, v: {"borrower": "0x" + b * 20, "thr": 1, "value": v, "gas": 1_000_000, "exp_gas": 800_000,   # noqa: E731
                       "pair": "cbXRP/USDC", "usd_raw": 10 ** 6, "calldata": b"\x00", "m_loan": "0x" + "cc" * 20}
    plan = {"agg": "0xagg", "asset": "cbXRP", "value": 0.0, "items": [it("11", 300.0), it("22", 200.0)]}
    monkeypatch.setattr(mw_vt, "scan", lambda **kw: plan)
    monkeypatch.setattr(mw_vt, "layout", lambda agg: (1, 2))
    monkeypatch.setattr(mw_vt, "read_round", lambda agg, hot: 10)
    monkeypatch.setattr(mw_vt, "_rpc", lambda m, p: hex(10 ** 18))
    monkeypatch.setattr(mw_vt, "_base_wei", lambda: 6_000_000)
    monkeypatch.setattr(mw_vt, "_eth_usd", lambda: 2000.0)
    monkeypatch.setattr(mw_vt, "_day_ok", lambda: True)
    monkeypatch.setattr(mw_vt, "want_tip_gwei", lambda v, g, e: 1.0)
    monkeypatch.setattr(mw_vt, "_principals", lambda items: {"0x" + "11" * 20: 555, "0x" + "22" * 20: None})
    got = []
    monkeypatch.setattr(mw_vt, "predicates", lambda agg, p, r, thr, ub, guard=None: got.append(guard) or [])
    monkeypatch.setattr(mw_vt, "_sign_send", lambda acct, nonce, it, preds, tip, base, fee_floor=0: (True, "0xh", 10 ** 9))
    from services import base_time as _bt
    monkeypatch.setattr(_bt, "first_block_at", lambda t: 100)
    ln = mw_vt.Lane(K1, exclude={"cbXRP"}, name="прочие")
    assert mw_vt.place_new(acct, ln=ln)
    assert got == [("0x" + "cc" * 20, "0x" + "11" * 20, 555)]       # вторая цель без principal — не поставлена
    assert ln.chain["asset"] == "cbXRP" and len(ln.chain["entries"]) == 1 and ln.chain["entries"][0]["guard"]
    assert not mw_vt._chain or mw_vt._chain is not ln.chain         # цепочка второй полосы — своя


def test_lane_ok_rejects_shared_nonce(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_OWN_LANES", (K1,), raising=False)
    assert not mw_vt.lane_ok(mw_vt.Lane(K1))                        # KEY_1 ещё в своих выстрелах Moonwell — конфликт
    monkeypatch.setattr(config, "MOONWELL_OWN_LANES", (), raising=False)
    monkeypatch.setattr(config, "MW_CV_ALL_LANES", (), raising=False)
    assert mw_vt.lane_ok(mw_vt.Lane(K1))


def test_guard_rpc_prefers_base_org_then_publicnode(monkeypatch):
    from services import validity_tx as _vt
    hit = []

    class R:
        def __init__(self, j): self.j = j
        def json(self): return self.j

    def post(u, json=None, timeout=None):
        hit.append(u)
        if "mainnet.base.org" in u:
            raise TimeoutError()
        return R({"result": hex(777)})
    monkeypatch.setattr(_vt._session, "post", post)
    monkeypatch.setattr(config, "MW_VT_GUARD_RPC", "https://mainnet.base.org", raising=False)
    monkeypatch.setattr(config, "RPC_PUBLICNODE", "https://base-rpc.publicnode.com", raising=False)
    monkeypatch.setattr(config, "MW_VT_GUARD", True, raising=False)
    it = {"borrower": "0x" + "11" * 20, "m_loan": "0x" + "cc" * 20}
    assert mw_vt._principals([it]) == {it["borrower"]: 777}
    assert hit[0].startswith("https://mainnet.base.org") and "publicnode" in hit[1]
