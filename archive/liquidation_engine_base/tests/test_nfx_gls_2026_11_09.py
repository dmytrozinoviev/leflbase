"""NFX (VTN в N*: порог приза, страж, баланс после цепочки) и GLS (масштаб лимита газа пачки V6), 09.11."""
import config
from services import validity_tx as vt
from workers import v6_batch as v6

from test_v6_vt_2026_11_05 import _Acct, env  # noqa: F401  (фикстура)
from test_vtm2_vtn_2026_11_08 import _c, _nstar_env


def test_gls_scale_keeps_expected_gas(monkeypatch):
    """Ужатый лимит не меняет ожидаемый расход: «хочу»/потолок/окупаемость считаются от того же газа."""
    monkeypatch.setattr(config, "V6_VT_TIP_GAS_FRAC", 0.5, raising=False)
    monkeypatch.setattr(config, "V6_GAS_LIMIT_SCALE", 1.0, raising=False)
    full = v6._tip_gas(2_000_000)
    monkeypatch.setattr(config, "V6_GAS_LIMIT_SCALE", 0.8, raising=False)
    assert abs(v6._tip_gas(1_600_000) - full) <= 1
    assert v6.gas_frac("V6_VT_SPEND_GAS_FRAC", 0.6) == 0.6 / 0.8
    monkeypatch.setattr(config, "V6_VT_SPEND_GAS_FRAC", 0.9, raising=False)
    assert v6.gas_frac("V6_VT_SPEND_GAS_FRAC", 0.6) == 1.0          # не больше лимита
    monkeypatch.setattr(config, "V6_GAS_LIMIT_SCALE", 0.1, raising=False)
    assert v6.gas_scale() == 0.3                                     # нижняя граница


def test_gls_scales_plan_gas(monkeypatch):
    rec = {"market_params": {"loanToken": "0x" + "11" * 20, "collateralToken": "0x" + "22" * 20,
                             "oracle": "0x" + "33" * 20, "irm": "0x" + "44" * 20, "lltv_wad": int(0.86e18)},
           "oracle_price": 10**36, "collateral_symbol": "cbXRP", "debt_symbol": "USDC"}
    monkeypatch.setattr(v6, "predicted_price", lambda r, s, m: 10**36)
    monkeypatch.setattr(v6, "_expected_seized", lambda recs, p: 10**18)
    monkeypatch.setattr(v6, "_legs_for", lambda r, s, p: ([("leg",)], 1_000_000))
    monkeypatch.setattr(v6, "encode_batch", lambda *a: b"\x00")
    monkeypatch.setattr(v6, "_usd_to_loan_raw", lambda usd, r: int(usd * 1e6))
    groups = {"m": [("0x" + "aa" * 20, rec), ("0x" + "bb" * 20, rec)]}
    monkeypatch.setattr(config, "V6_GAS_LIMIT_SCALE", 1.0, raising=False)
    g1 = v6._build_plans("cbXRP", 1, groups, {"cbXRP"}, 1.0, 0)[0]["gas"]
    monkeypatch.setattr(config, "V6_GAS_LIMIT_SCALE", 0.8, raising=False)
    g08 = v6._build_plans("cbXRP", 1, groups, {"cbXRP"}, 1.0, 0)[0]["gas"]
    # GLS2 (10.11): масштаб — только база и цели, ноги × V6_GAS_LEGS_MULT (форк 2398)
    legs = int(getattr(config, "V6_GAS_LEGS_MULT", 1.3) * 1_000_000)
    assert g1 == 500_000 + 2 * 60_000 + legs and g08 == int(0.8 * (500_000 + 2 * 60_000)) + legs


def test_nfx_zero_prize_not_sent(env, monkeypatch, capsys):
    """08:00 WETH 12691: VTN поставила пачку на цель $0 — теперь ниже порога не ставим."""
    st, cands, built = _nstar_env(monkeypatch)
    st["cands"] = [_c(i, p) for i, p in enumerate([10.0, 3.0])]
    entries = []
    _Acct.signed.clear()
    v6._vt_nstar_full(st, _Acct(), entries, {"bal": int(0.2e18), "use": 0.9}, 1150, 1160)
    assert entries == [] and not _Acct.signed and "не ставлю" in capsys.readouterr().out


def test_nfx_guard_pred_on_largest(env, monkeypatch):
    monkeypatch.setattr(config, "V6_VT_NSTAR_NO_GUARD", False, raising=False)      # как до P1 (флаг отката)
    st, cands, built = _nstar_env(monkeypatch)
    entries = []
    env["nonces"]["next"] = 60
    env["sent"].clear()
    v6._vt_nstar_full(st, _Acct(), entries, {"bal": int(0.2e18), "use": 0.9}, 1150, 1160)
    assert entries and entries[0]["plan"]["guard"] == cands[0][0]
    assert env["sent"][0][2] == v6.vts2_predicate(cands[0][1]["market_id"], cands[0][0],
                                                  cands[0][1]["borrow_shares"])
    assert env["sent"][0][:2] == [vt.pred_block(">=", 1150), vt.pred_block("<=", 1160)]


def test_nfx_balance_after_chain_legacy(env, monkeypatch, capsys):
    """V6_VT_NSTAR_NO_GUARD=0 (как до P1): стоящая цепочка держит почти весь баланс — новая пачка не ставится."""
    monkeypatch.setattr(config, "V6_VT_NSTAR_NO_GUARD", False, raising=False)
    st, cands, built = _nstar_env(monkeypatch, bal=int(0.02e18))
    heavy = {"nonce": 50, "plan": {"borrowers": [], "gas": 2_000_000}, "hs": ["0xt"], "landed": False,
             "tip0": int(8e9), "kind": "tail", "max_fee": int(8.9e9)}           # 2M × 8.9 gwei = 0.0178 ETH
    entries = [heavy]
    _Acct.signed.clear()
    v6._vt_nstar_full(st, _Acct(), entries, {"bal": int(0.02e18), "use": 0.9}, 1150, 1160)
    assert len(entries) == 1 and "после цепочки" in capsys.readouterr().out


def test_nfx_split_by_prize(env, monkeypatch):
    """V6_VT_NSTAR_NO_GUARD=0: две пачки — свободный баланс делится по призу, крупнейшая — с большей ставкой."""
    monkeypatch.setattr(config, "V6_VT_NSTAR_NO_GUARD", False, raising=False)
    st, cands, built = _nstar_env(monkeypatch, bal=int(0.05e18))
    entries = []
    env["nonces"]["next"] = 70
    _Acct.signed.clear()
    v6._vt_nstar_full(st, _Acct(), entries, {"bal": int(0.05e18), "use": 0.9}, 1150, 1160)
    tips = [s["maxPriorityFeePerGas"] for s in _Acct.signed]
    assert len(entries) == 2 and tips[0] > tips[1] > 0
    gas_fee = sum(s["gas"] * s["maxFeePerGas"] for s in _Acct.signed)
    assert gas_fee <= int(0.05e18 * 0.9) + 10**12


# ── P1 (ревью 10.11, Н1): в N* без стражей; баланс — на каждую tx отдельно ─────────────────────────────

def test_p1_balance_per_tx_not_after_chain(env, monkeypatch):
    """Проба 06.11: секвенсер проверяет баланс каждой условной tx отдельно — стоящая цепочка не отнимает баланс."""
    st, cands, built = _nstar_env(monkeypatch, bal=int(0.02e18))
    heavy = {"nonce": 50, "plan": {"borrowers": [], "gas": 2_000_000}, "hs": ["0xt"], "landed": False,
             "tip0": int(8e9), "kind": "tail", "max_fee": int(8.9e9)}           # 2M × 8.9 gwei = 0.0178 ETH
    entries = [heavy]
    env["nonces"]["next"] = 51
    _Acct.signed.clear()
    v6._vt_nstar_full(st, _Acct(), entries, {"bal": int(0.02e18), "use": 0.9}, 1150, 1160)
    assert len(entries) == 3
    for tx in _Acct.signed:                                                      # каждая — в свой лимит баланса
        assert tx["gas"] * tx["maxFeePerGas"] <= int(0.02e18 * 0.9) + 10**12


def test_p1_nstar_full_no_guard(env, monkeypatch):
    st, cands, built = _nstar_env(monkeypatch)
    entries = []
    env["nonces"]["next"] = 60
    env["sent"].clear()
    v6._vt_nstar_full(st, _Acct(), entries, {"bal": int(0.2e18), "use": 0.9}, 1150, 1160)
    assert entries and all(e["no_guard"] and "guard" not in e["plan"] for e in entries)
    assert all(p == [vt.pred_block(">=", 1150), vt.pred_block("<=", 1160)] for p in env["sent"])
