"""MSV тень (08.11): лестница по ценам до раунда, куски с порогом, попадания по цене R+1."""
import pytest

import config
from cache import morpho_asset_index as aidx
from cache import morpho_record_cache as rec_cache
from workers import msv, svr_shot

_ORC = "0x00000000000000000000000000000000000000b1"


@pytest.fixture
def _env(monkeypatch):
    monkeypatch.setattr(config, "MSV_REACH", 0.02, raising=False)
    monkeypatch.setattr(config, "MSV_LADDER_MAX", 64, raising=False)
    monkeypatch.setattr(config, "MSV_CHUNK", 2, raising=False)
    from workers import morpho_gate as mg
    monkeypatch.setattr(mg, "_engine_price_fn", lambda s: 1.0 if s == "USDC" else 80_000.0)
    added = []
    yield added
    for b in added:
        aidx.remove_borrower(b)
        rec_cache.remove(b)


def _put(added, i, hf, coll="cbBTC", debt="USDC"):
    b = f"0x{i:040x}"
    rec_cache.put(b, {"collateral_symbol": coll, "debt_symbol": debt, "lltv": 0.86,
                      "collateral_tokens": 1.0, "base_debt_tokens": 1.0, "hf_anchor": hf,
                      "anchor_p_coll": 80_000.0, "anchor_p_loan": 1.0,
                      "debt_usd": 1000.0, "liq_bonus": 0.04, "market_id": "0xm", "oracle": _ORC})
    aidx.set_borrower(b, [coll, debt], coll)
    added.append(b)
    return b


def test_ladder_sorted_reach_and_stable_debt(_env):
    from workers import morpho_gate as mg
    a = _put(_env, 1, 1.004)
    b = _put(_env, 2, 1.001)
    _put(_env, 3, 1.05)                          # дальше reach
    _put(_env, 4, 0.99)                          # уже ликвидируема — не стоящая цель
    _put(_env, 5, 1.002, debt="WETH")            # долг не стейбл
    lad = msv.build_ladder(["cbBTC"], mg._engine_price_fn)
    assert [x[0] for x in lad] == [b, a]


def test_chunks_thresholds_descending(_env):
    lad = [("a", {}, 1.001, 10.0), ("b", {}, 1.003, 5.0), ("c", {}, 1.006, 7.0)]
    cs = msv.chunks(lad)
    assert [len(c["items"]) for c in cs] == [2, 1]
    assert cs[0]["thr_ratio"] > cs[1]["thr_ratio"]
    assert abs(cs[0]["thr_ratio"] - 1 / 1.001) < 1e-12


def test_shadow_eval_hits(_env, capsys):
    for i, hf in enumerate([1.001, 1.003, 1.006, 1.012, 1.018]):
        _put(_env, 10 + i, hf)
    res = msv.shadow_eval("cbBTC", ["cbBTC"], 14506, 80_000.0 * 0.995, p_before=80_000.0)   # −0.5% (MSV2)
    assert len(res["ladder"]) == 5
    assert len(res["hit_targets"]) == 2 and res["prize"] == pytest.approx(80.0)
    out = capsys.readouterr().out
    assert "[MSV] shadow cbBTC round=14506" in out and "целей=2" in out


def test_off_and_other_asset_noop(monkeypatch):
    called = []
    monkeypatch.setattr(msv, "shadow_eval", lambda *a: called.append(a))
    monkeypatch.setattr(config, "MSV_MODE", "off", raising=False)
    msv.on_round({"asset": "cbBTC", "round": 1, "price": 1.0})
    monkeypatch.setattr(config, "MSV_MODE", "shadow", raising=False)
    msv.on_round({"asset": "WETH", "round": 1, "price": 1.0})
    assert called == []


def test_shadow_uses_price_before_round(_env, monkeypatch):
    # движок уже применил цену раунда (перебор после разлока) — лестница всё равно по цене ДО раунда
    from workers import morpho_gate as mg
    for i, hf in enumerate([1.001, 1.003]):
        _put(_env, 20 + i, hf)
    monkeypatch.setattr(mg, "_engine_price_fn", lambda s: 1.0 if s == "USDC" else 80_000.0 * 0.995)
    res = msv.shadow_eval("cbBTC", ["cbBTC"], 7, 80_000.0 * 0.995, p_before=80_000.0)
    assert len(res["hit_targets"]) == 2


def test_no_prev_round_skips(_env, capsys):
    # MSV2 (09.11): без цены прошлого раунда тень не считает (было: цена движка = цена раунда → ratio 1.00000)
    assert msv.shadow_eval("cbBTC", ["cbBTC"], 9, 80_000.0) is None
    assert "нет цены прошлого раунда" in capsys.readouterr().out


def test_prev_price_tracks_rounds():
    msv._last_price.clear()
    assert msv.prev_price("cbBTC", 100, 80_000.0) == 0.0          # первый раунд после старта
    assert msv.prev_price("cbBTC", 101, 79_600.0) == 80_000.0     # до раунда 101 — цена 100
    assert msv.prev_price("cbBTC", 101, 79_600.0) == 80_000.0     # дубль источника — та же
    assert msv.prev_price("cbBTC", 102, 79_000.0) == 79_600.0
    assert msv.prev_price("cbBTC", 101, 79_600.0) == 0.0          # запоздалый старый раунд — не считаем
