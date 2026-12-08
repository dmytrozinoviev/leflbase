"""VTD (06.11, сутки по цепи, 19 раундов Atlas): пыль вне Atlas $1–10 берут пачками по 0.4–6 gwei; в общем хвосте по
25–35 gwei взятая пылинка стоит ≈$7 газа. Пыль — отдельной пачкой со своей ставкой, последним nonce."""
import time

import pytest

import config
from workers import v6_batch as v6

from test_v6_vt_2026_11_05 import _Acct, _st, env  # noqa: F401  (фикстура)


def _c(i, prize):
    return (f"0x{i:040x}", {}, 0.99, 0.99, prize)


@pytest.fixture
def dust_cfg(monkeypatch):
    monkeypatch.setattr(config, "V6_VT_DUST_MAX_USD", 10.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_DUST_MIN_USD", 1.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_DUST_MAX_ITEMS", 3, raising=False)
    monkeypatch.setattr(config, "V6_VT_DUST_TIP_GWEI", 7.0, raising=False)


def test_split_tail_and_dust(dust_cfg):
    cands = [_c(1, 5000.0), _c(2, 95.0), _c(3, 12.0), _c(4, 9.9), _c(5, 4.0), _c(6, 2.0), _c(7, 1.5), _c(8, 0.4)]
    left, dust = v6.vt_split_dust(cands, 100.0, 16)
    assert [c[4] for c in left] == [95.0, 12.0]            # хвост — только ≥ $10, < $100
    assert [c[4] for c in dust] == [9.9, 4.0, 2.0]          # пыль крупнейшие, ≤ 3, без < $1


def test_split_off_keeps_old_leftover(monkeypatch):
    monkeypatch.setattr(config, "V6_VT_DUST_MAX_USD", 0.0, raising=False)
    cands = [_c(1, 95.0), _c(2, 4.0)]
    left, dust = v6.vt_split_dust(cands, 100.0, 16)
    assert [c[4] for c in left] == [95.0, 4.0] and dust == []
    assert v6.vt_split_dust(cands, 0.0, 16) == (None, [])


def test_dust_batch_last_nonce_own_tip(env, dust_cfg, monkeypatch):
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2222.0)
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(0.10e18))
    monkeypatch.setattr(config, "V6_VT_TIP_PCT", 0.35, raising=False)
    monkeypatch.setattr(config, "V6_VT_TIP_GWEI", 25.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_TIP_GAS_FRAC", 0.5, raising=False)
    monkeypatch.setattr(config, "V6_VT_MIN_TIP_FRAC", 0.5, raising=False)
    _Acct.signed.clear()
    st = _st(plans=0)
    st["prize"] = 25_000.0
    st["vt_singles"] = []
    st["vt_plans"] = [{"calldata": b"\x09", "gas": 2_220_000, "pair": "tBTC", "prize": 362.0, "n": 12}]
    st["vt_dust"] = [{"calldata": b"\x0d", "gas": 3_400_000, "pair": "tBTC", "prize": 90.0, "n": 21}]
    st["vt_prize"] = 452.0
    assert v6._vt_start(st) == "sent"
    sent = [(tx["data"], tx["maxPriorityFeePerGas"] / 1e9, tx["nonce"]) for tx in _Acct.signed]
    assert [x[0] for x in sent] == [b"\x09", b"\x0d"]       # хвост, затем пыль
    assert sent[0][1] == pytest.approx(25.0)
    assert sent[1][1] == pytest.approx(7.0)                 # пыль — своя ставка, не от хвоста
    assert sent[0][2] < sent[1][2]


def test_only_dust_round_still_places(env, dust_cfg, monkeypatch):
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2000.0)   # VTF2: потолок газа от приза — цена ETH явно
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(0.10e18))
    monkeypatch.setattr(config, "V6_VT_MIN_LEFTOVER_USD", 2.0, raising=False)
    _Acct.signed.clear()
    st = _st(plans=0)
    st["prize"] = 300.0
    st["vt_singles"] = []
    st["vt_plans"] = []
    st["vt_dust"] = [{"calldata": b"\x0d", "gas": 1_000_000, "pair": "x", "prize": 20.0, "n": 5}]
    st["vt_prize"] = 20.0
    assert v6._vt_start(st) == "sent"
    assert _Acct.signed[0]["maxPriorityFeePerGas"] == pytest.approx(7e9)


def test_on_round_builds_dust_plan_apart(dust_cfg, monkeypatch):
    monkeypatch.setattr(config, "MORPHO_V6_CONTRACT_ADDRESS", "0x27c5fA31" + "00" * 16, raising=False)
    monkeypatch.setattr(config, "V6_SIBLING_DEDUP", False, raising=False)
    monkeypatch.setattr(config, "V6_VT_LEFTOVER_MAX_USD", 100.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_SINGLE_MAX", 0, raising=False)
    monkeypatch.setattr(v6, "enabled", lambda: True)
    monkeypatch.setattr(v6, "vt_enabled", lambda: True)
    monkeypatch.setattr(v6, "standing_enabled", lambda: False)
    monkeypatch.setattr(v6, "_skip_top", lambda: 0)

    def build(asset, round_, groups, syms, mult, deadline, **kw):
        bs = [b for recs in groups.values() for b, _ in recs]
        return [{"calldata": b"\x01", "gas": 500_000, "pair": "X/USDC", "mid": "m" * 10, "n": len(bs),
                 "gate": False, "legs": 1, "borrowers": bs}]
    monkeypatch.setattr(v6, "_build_plans", build)
    seen = {}
    monkeypatch.setattr(v6, "_vt_start", lambda st: seen.update(st) or "sent")
    monkeypatch.setattr(v6, "_arm_summary", lambda st: None)
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_applied_oracle_price", lambda a, max_age_s=0: 1.0)
    recs = [(f"0x{i:040x}", {"market_id": "m", "market_params": {"lltv_wad": 1}}, 0.99, 0.99, p)
            for i, p in enumerate([5000.0, 64.8, 20.0, 9.0, 3.0, 0.5])]
    v6._on_round({"asset": "cbXRP", "round": 2303, "n_star": 100, "t_star": time.time() + 30, "price": 1.0,
                  "ev_block": 0}, recs)
    assert seen["vt_plans"][0]["borrowers"] == [recs[1][0], recs[2][0]]
    assert seen["vt_dust"][0]["borrowers"] == [recs[3][0], recs[4][0]]       # $0.5 — ниже минимума
    assert seen["vt_dust"][0]["prize"] == pytest.approx(12.0)
    assert seen["vt_prize"] == pytest.approx(96.8)


# VTP (07.11): tx ставится, только если приз ≥ M × ожидаемого газа взятой tx по своей ставке
def test_payback_2322_dust_cut_2323_dust_kept(monkeypatch):
    monkeypatch.setattr(config, "V6_VT_PAYBACK_MULT", 2.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_PAYBACK_GAS_FRAC", 0.5, raising=False)
    base = int(0.005e9)
    ok, cost = v6.vt_payback(24.1, 2_480_000, int(7e9), base, 2240.0)        # 2322 пыль: факт −$14.25
    assert not ok and cost == pytest.approx(19.5, abs=0.3)
    assert v6.vt_payback(74.0, 3_239_000, int(7e9), base, 2240.0)[0]         # 2323 пыль: факт +$41
    assert v6.vt_payback(138.0, 2_386_000, int(18.13e9), base, 2240.0)[0]    # 2322 хвост
    assert not v6.vt_payback(3.0, 2_300_000, int(7e9), base, 2240.0)[0]      # 2328 пыль


def test_payback_off_or_no_price(monkeypatch):
    monkeypatch.setattr(config, "V6_VT_PAYBACK_MULT", 0.0, raising=False)
    assert v6.vt_payback(1.0, 2_480_000, int(7e9), 0, 2240.0)[0]
    monkeypatch.setattr(config, "V6_VT_PAYBACK_MULT", 2.0, raising=False)
    assert v6.vt_payback(1.0, 2_480_000, int(7e9), 0, 0.0)[0]                # нет цены ETH — не режем вслепую


def test_payback_drops_dust_keeps_tail(env, dust_cfg, monkeypatch, capsys):
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2240.0)
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(0.10e18))
    monkeypatch.setattr(config, "V6_VT_TIP_PCT", 0.35, raising=False)
    monkeypatch.setattr(config, "V6_VT_TIP_GWEI", 25.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_TIP_GAS_FRAC", 0.5, raising=False)
    monkeypatch.setattr(config, "V6_VT_MIN_TIP_FRAC", 0.5, raising=False)
    monkeypatch.setattr(config, "V6_VT_PAYBACK_MULT", 2.0, raising=False)
    _Acct.signed.clear()
    st = _st(plans=0)
    st["prize"] = 373.0
    st["vt_singles"] = []
    st["vt_plans"] = [{"calldata": b"\x09", "gas": 2_386_000, "pair": "cbXRP", "prize": 138.0, "n": 2}]
    st["vt_dust"] = [{"calldata": b"\x0d", "gas": 2_480_000, "pair": "cbXRP", "prize": 24.1, "n": 4}]
    st["vt_prize"] = 162.1
    assert v6._vt_start(st) == "sent"
    assert [tx["data"] for tx in _Acct.signed] == [b"\x09"]                  # пыль 2322 не ставится
    assert "vt payback skip" in capsys.readouterr().out


def test_payback_all_cut_skips_round(env, dust_cfg, monkeypatch, capsys):
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2240.0)
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(0.10e18))
    monkeypatch.setattr(config, "V6_VT_PAYBACK_MULT", 2.0, raising=False)
    _Acct.signed.clear()
    st = _st(plans=0)
    st["prize"] = 300.0
    st["vt_singles"] = []
    st["vt_plans"] = []
    st["vt_dust"] = [{"calldata": b"\x0d", "gas": 2_300_000, "pair": "x", "prize": 3.0, "n": 1}]
    st["vt_prize"] = 3.0
    assert v6._vt_start(st) == "skip"
    assert _Acct.signed == [] and "VTP" in capsys.readouterr().out


def test_vdc_dust_tip_capped_by_prize_share():
    """VDC (20.11): ставка пыли не выше доли приза на ожидаемый газ; 0 — фикс как было."""
    from workers import v6_batch as vb
    # $17 приза, 1.2M газа, ETH $3000, 50% → ≈2.36 gwei < фикса 7
    w = vb.value_tip_gwei(17.0, 1_200_000, 3000.0, 0.5, 0.0, 7.0)
    assert 2.3 < w < 2.4
    # крупная пыль — упор в фикс
    assert vb.value_tip_gwei(500.0, 1_200_000, 3000.0, 0.5, 0.0, 7.0) == 7.0
