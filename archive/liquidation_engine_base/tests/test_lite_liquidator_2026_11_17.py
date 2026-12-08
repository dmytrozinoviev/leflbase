"""LITE (17.11): одиночные tx V6 → MorphoLiteLiquidator (liquidate с колбэком, без флеш-займа, профит в контракте).
Кодирование calldata/маршрута, выбор лайта в _build_plans, ставка/окупаемость/потолок трат по модели газа лайта,
адрес tx, minGross не трогается, VT2G несёт адрес, учёт событий по обоим контрактам."""
import pytest
from eth_abi import decode
from web3 import Web3

import config
from workers import v6_batch as v6

LITE = "0x" + "11" * 20
V7 = "0x" + "22" * 20
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
CBBTC = "0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf"
POOL1 = "0x3733cbB1402C788900A0A152e61c9aA31888FB95"
POOL2 = "0xfBB6Eed8e7aa03B138556eeDaF5D271A5E1e43ef"
MP = (USDC, "0xcb585250f852C6c6bf90434AB21A00f02833a4af", "0x031b2EFC8d70042Ac8d9f5c793c4149eC4b60fdE",
      "0x46415998764C29aB2a25CbeA6254146D50D22687", 625000000000000000)
B = "0xFA27c57Dd87c455b2610599875b730e9cEA4c3B6"


@pytest.fixture
def lite(monkeypatch):
    monkeypatch.setattr(config, "MORPHO_LITE_CONTRACT_ADDRESS", LITE, raising=False)
    monkeypatch.setattr(config, "MORPHO_V6_CONTRACT_ADDRESS", V7, raising=False)
    monkeypatch.setattr(config, "V6_LITE_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "V6_LITE_GAS_BASE", 185_000, raising=False)
    monkeypatch.setattr(config, "V6_LITE_GAS_PER_HOP", 0, raising=False)   # LG2: здесь — модель газа ног роутера
    monkeypatch.setattr(config, "V6_LITE_GAS_LIMIT_MULT", 1.35, raising=False)
    monkeypatch.setattr(config, "V6_LITE_MAX_HOPS", 4, raising=False)


def _legs1():
    return [(0, [(0, POOL1, USDC, b"")])]


def test_pack_route_layout():
    r = v6.pack_route([(2500, [(0, POOL1, CBBTC, b""), (0, POOL2, USDC, b"")]), (0, [(0, POOL1, USDC, b"")])])
    assert len(r) == (3 + 80) + (3 + 40)
    assert int.from_bytes(r[0:2], "big") == 2500 and r[2] == 2
    assert r[3:23] == bytes.fromhex(POOL1[2:].lower()) and r[23:43] == bytes.fromhex(CBBTC[2:].lower())
    assert r[83:85] == b"\x00\x00" and r[85] == 1


def test_encode_lite_selector_and_args():
    cd = v6.encode_lite(MP, B, 50_000, _legs1())
    assert cd[:4] == Web3.keccak(text="liquidate((address,address,address,address,uint256),address,uint256,bytes)")[:4]
    mp, b, mn, route = decode(["(address,address,address,address,uint256)", "address", "uint256", "bytes"], cd[4:])
    assert mp[0].lower() == USDC.lower() and mp[4] == MP[4]
    assert b.lower() == B.lower() and mn == 50_000 and route == v6.pack_route(_legs1())


def test_lite_plan_conditions(lite, monkeypatch):
    p = v6.lite_plan(MP, B, 1, _legs1(), 110_000, 0)
    assert p["to"] == LITE and p["lite_exp"] == 295_000 and p["gas"] == int(295_000 * 1.35)
    assert v6.lite_plan(MP, B, 1, _legs1(), 110_000, 123) is None                    # потолок maxSeized — только V7
    assert v6.lite_plan(MP, B, 1, [(0, [(1, POOL1, USDC, b"x")])], 1, 0) is None     # агрегатор — не V3
    assert v6.lite_plan(MP, B, 1, [(0, [(0, POOL1, USDC, b"")] * 5)], 1, 0) is None  # хопов > MAX
    assert v6.lite_plan(MP, B, 1, [(0, [(0, POOL1, USDC, b"")]), (5000, [(0, POOL2, USDC, b"")])], 1, 0) is None
    assert v6.lite_plan(MP, B, 1, [], 1, 0) is None
    monkeypatch.setattr(config, "V6_LITE_ENABLED", False, raising=False)
    assert v6.lite_plan(MP, B, 1, _legs1(), 110_000, 0) is None


def _build(monkeypatch, n):
    fit = {"recs": [(f"0x{i:040x}", {}) for i in range(1, n + 1)], "legs": _legs1(), "legs_gas": 110_000,
           "cap_frac": 1.0, "max_seized": 0, "cap": 0, "seized": 0}
    monkeypatch.setattr(v6, "predicted_price", lambda *a: 1)
    monkeypatch.setattr(v6, "gate_price", lambda *a: False)
    monkeypatch.setattr(v6, "fit_route", lambda *a, **k: fit)
    monkeypatch.setattr(v6, "_usd_to_loan_raw", lambda usd, rec: 10 ** 6)
    rec = {"market_params": {"loanToken": MP[0], "collateralToken": MP[1], "oracle": MP[2], "irm": MP[3],
                             "lltv_wad": MP[4]}, "collateral_symbol": "cbXRP", "debt_symbol": "USDC"}
    groups = {"0xmid": [(b, rec) for b, _ in fit["recs"]]}
    return v6._build_plans("cbXRP", 1, groups, set(), 1.0, 0)


def test_build_plans_single_goes_lite(lite, monkeypatch):
    p = _build(monkeypatch, 1)[0]
    assert p["lite"] and p["to"] == LITE and p["lite_exp"] == 295_000 and p["gas_formula"] == 0
    assert p["calldata"][:4] == Web3.keccak(text=v6._LITE_SIG)[:4]
    assert v6.tx_to(p) == LITE and v6.eff_gas(p) == p["gas"]


def test_build_plans_batch_stays_v7(lite, monkeypatch):
    p = _build(monkeypatch, 3)[0]
    assert not p.get("lite") and "to" not in p and v6.tx_to(p) == V7


def test_build_plans_lite_off_stays_v7(lite, monkeypatch):
    monkeypatch.setattr(config, "V6_LITE_ENABLED", False, raising=False)
    p = _build(monkeypatch, 1)[0]
    assert not p.get("lite") and v6.tx_to(p) == V7


def test_tip_gas_uses_lite_model(lite, monkeypatch):
    monkeypatch.setattr(config, "V6_VT_TIP_GAS_FRAC", 0.5, raising=False)
    monkeypatch.setattr(config, "V6_VT_SINGLE_TIP_GAS_FRAC", 0.25, raising=False)
    monkeypatch.setattr(config, "V6_GAS_LIMIT_SCALE", 1.0, raising=False)
    lp = {"gas": 400_000, "lite_exp": 295_000}
    v7p = {"gas": 600_000}
    assert v6.tip_gas_p(lp) == 295_000 and v6.tip_gas_p(lp, "V6_VT_SINGLE_TIP_GAS_FRAC") == 295_000
    assert v6.tip_gas_p(v7p) == 300_000 and v6.tip_gas_p(v7p, "V6_VT_SINGLE_TIP_GAS_FRAC") == 150_000
    assert v6.spend_gas_p(lp, 0.6) == 295_000 and v6.spend_gas_p(v7p, 0.6) == 360_000


def test_payback_cost_by_lite_model(monkeypatch):
    monkeypatch.setattr(config, "V6_VT_PAYBACK_MULT", 2.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_PAYBACK_GAS_FRAC", 0.5, raising=False)
    monkeypatch.setattr(config, "V6_GAS_LIMIT_SCALE", 1.0, raising=False)
    _ok, c7 = v6.vt_payback(100.0, 600_000, int(10e9), 0, 2000.0)
    _ok, cl = v6.vt_payback(100.0, 400_000, int(10e9), 0, 2000.0, 295_000)
    assert c7 == pytest.approx(300_000 * 10e9 / 1e18 * 2000) and cl == pytest.approx(295_000 * 10e9 / 1e18 * 2000)


def test_cb_spend_lite(monkeypatch):
    monkeypatch.setattr(config, "V6_VT_CB_SPEND_FRAC", 0.9, raising=False)
    assert v6.cb_spend_wei({"gas": 400_000, "lite_exp": 295_000}, 10, 0, True) == 295_000 * 10
    assert v6.cb_spend_wei({"gas": 400_000}, 10, 0, True) == 360_000 * 10


def test_gas_floor_does_not_touch_lite_calldata(monkeypatch):
    monkeypatch.setattr(config, "V6_MIN_GROSS_GAS_MULT", 2.0, raising=False)
    cd = v6.encode_lite(MP, B, 1, _legs1())
    p = {"calldata": cd, "gas": 400_000, "lite": True, "lite_exp": 295_000, "usd_raw": 10 ** 6}
    assert v6.with_gas_floor(p, int(50e9), int(0.01e9), 2000.0) == cd
    assert v6.gas_floor_usd(p, int(50e9), 0, 2000.0) == 0.0


def test_our_contracts_both(lite):
    assert v6.our_contracts() == [V7, LITE]


def test_vt2g_plan_carries_lite_address(lite, monkeypatch):
    import inspect
    from workers import vt2_transmit as vt2
    src = inspect.getsource(vt2)
    assert '{"to": p["to"], "lite": True' in src                       # VT2G-план несёт адрес лайта


def test_spend_cap_lite(lite, monkeypatch):
    monkeypatch.setattr(config, "V6_VT_SPEND_PCT", 0.5, raising=False)
    monkeypatch.setattr(config, "V6_VT_SPEND_GAS_FRAC", 0.6, raising=False)
    monkeypatch.setattr(config, "V6_GAS_LIMIT_SCALE", 1.0, raising=False)
    import cache.price_cache as pc
    monkeypatch.setattr(pc, "get_price", lambda s: 2000.0)
    cap_l = v6.spend_cap_wei({"prize": 30.0, "gas": 400_000, "lite_exp": 295_000})
    assert cap_l == int(0.5 * 30.0 / 2000.0 * 1e18 / 295_000)


def test_lite_stop_file_turns_off_and_back(lite, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "V6_LITE_STOP_FILE", str(tmp_path / "stop.json"), raising=False)
    assert v6.lite_on()
    v6.lite_set_stop("тест")
    assert not v6.lite_on() and v6.lite_stopped()["why"] == "тест"
    assert _build(monkeypatch, 1)[0].get("lite") is None                 # стоп → одиночка на V7
    v6.lite_set_stop(None)
    assert v6.lite_on() and v6.lite_stopped() is None


def test_tg_lite_commands(lite, tmp_path, monkeypatch):
    from tg import bot
    monkeypatch.setattr(config, "V6_LITE_STOP_FILE", str(tmp_path / "stop.json"), raising=False)
    out = []
    monkeypatch.setattr(bot, "_reply", lambda chat, text, *a, **k: out.append(text))
    monkeypatch.setattr(bot.db, "get_lite_batch_summary",
                        lambda hours=24: {"n": 2, "ok": 1, "n_liq": 1, "profit_usd": 24.2, "gas_usd": 1.1})
    monkeypatch.setattr(bot.db, "get_recent_lite_results", lambda n=5: [])
    bot._cmd_lite(1)
    assert "включён" in out[-1] and LITE in out[-1] and "$24.20" in out[-1]
    bot._cmd_lite_stop(1, "ручной")
    assert not v6.lite_on()
    bot._cmd_lite(1)
    assert "стоп: ручной" in out[-1]
    bot._cmd_lite_start(1)
    assert v6.lite_on()
    assert {"lite", "lite_stop", "lite_start"} <= bot._ENABLED_COMMANDS
    assert {"lite", "lite_stop", "lite_start"} <= {c["command"] for c in bot._BOT_COMMANDS}
