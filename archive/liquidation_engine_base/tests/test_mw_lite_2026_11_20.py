"""MW-LITE + MW-RL 20.11.2026: MoonwellLiteLiquidator для условных tx MVT/MCV и ноги по ставке гонки.

План: liquidation_engine_core/docs/PLAN_2026-11-20_MOONWELL_LITE.md. Форк-проверка контракта —
contracts/foundry/MoonwellLite.fork.t.sol (calldata для E2E пишет scripts/mw_lite_calldata.py).
"""
from __future__ import annotations

from types import SimpleNamespace

from eth_abi import decode
from eth_utils import keccak

import config
from workers import moonwell_shot as shot

USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
WETH = "0x4200000000000000000000000000000000000006"
CBBTC = "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf"
CBXRP = "0xcb585250f852c6c6bf90434ab21a00f02833a4af"
M_USDC = "0xedc817a28e8b93b03976fbd4a3ddbc9f7d176c22"
M_CBXRP = "0xb4fb8fed5b3aaa8434f0b19b1b623d977e07e86d"
W_CBXRP = "0xb6af8c9a9d1e847494bc7c8f845ba4c0355251e9"
P1 = "0xf0844016f0e92099d3d56ee13c6a50df59e08781"
P2 = "0xd0b53d9277642d899df5c87a3966a349a798f224"
P3 = "0x63e2f44e2aaefd747ff32bec73035e7c35090099"
P4 = "0x4e962bb3889bf030368f56810a9c96b83cb3e778"


def _markets():
    mk = lambda u, s: SimpleNamespace(underlying=u, symbol=s)
    return {"m1": mk(USDC, "USDC"), "m2": mk(WETH, "WETH"), "m3": mk(CBBTC, "cbBTC"), "m4": mk(CBXRP, "cbXRP")}


LEGS = [{"amount": 21849805607, "hops": [(P1, "cbXRP", "WETH", "slipstream"), (P2, "WETH", "USDC", "slipstream")]},
        {"amount": 1409664877, "hops": [(P3, "cbXRP", "cbBTC", "slipstream"), (P4, "cbBTC", "USDC", "uniswap")]}]


def test_selectors_match_contract_abi():
    assert shot.LITE_LIQUIDATE_SELECTOR == keccak(
        text="liquidate(address,address,address,uint256,uint256,uint256,bytes)")[:4]
    assert shot.LITE_PAID_SELECTOR == keccak(
        text="liquidatePaid(address,address,address,uint256,uint256,uint256,address,bytes)")[:4]
    assert shot.LITE_PAID_SELECTOR != shot.LIQUIDATE_PAID_SELECTOR


def test_encode_route_packed_layout():
    r = shot.encode_route(LEGS, _markets())
    assert r[0] == 2
    # нога 1: amountIn uint128, nHops, (pool, tokenOut) × 2
    assert int.from_bytes(r[1:17], "big") == 21849805607 and r[17] == 2
    assert r[18:38].hex() == P1[2:] and r[38:58].hex() == WETH[2:]
    assert r[58:78].hex() == P2[2:] and r[78:98].hex() == USDC[2:]
    # последняя нога — amountIn 0 (всё непроданное), как encode_legs у V6
    assert int.from_bytes(r[98:114], "big") == 0 and r[114] == 2
    assert r[115:135].hex() == P3[2:] and r[135:155].hex() == CBBTC[2:]
    assert len(r) == 1 + 2 * (17 + 2 * 40)


def test_encode_route_same_token_is_empty():
    assert shot.encode_route([], _markets()) == b""


def test_encode_lite_paid_roundtrip_and_floors(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_CONTRACT_V4", True, raising=False)
    monkeypatch.setattr(config, "MOONWELL_CONTRACT_V5", True, raising=False)
    cd = shot.encode_lite_paid(M_USDC, M_CBXRP, "0x" + "11" * 20, 25437188658, 500000, 0, W_CBXRP, LEGS[:1],
                               _markets(), min_redeem=10**9, min_debt=3 * 10**10)
    assert cd[:4] == shot.LITE_PAID_SELECTOR
    a = decode(["address", "address", "address", "uint256", "uint256", "uint256", "address", "bytes"], cd[4:])
    assert a[0] == M_USDC and a[1] == M_CBXRP and a[3] == 25437188658 and a[6] == W_CBXRP
    assert a[5] >> 128 == 10**9                                    # V4 граница redeem
    f = (a[5] >> 64) & ((1 << 64) - 1)
    assert (f >> 8) << (f & 0xff) <= 3 * 10**10                    # V5 граница долга (вниз)
    assert a[7] == shot.encode_route(LEGS[:1], _markets())
    # calldata лайта короче ABI-ног V6 (байты calldata на Base — L1-часть платы)
    v6 = shot.encode_liquidate_paid(M_USDC, M_CBXRP, "0x" + "11" * 20, 25437188658, 500000, 0, W_CBXRP, LEGS,
                                    _markets())
    lite = shot.encode_lite_paid(M_USDC, M_CBXRP, "0x" + "11" * 20, 25437188658, 500000, 0, W_CBXRP, LEGS,
                                 _markets())
    assert len(lite) < len(v6) * 0.5


def test_lite_address_needs_flag_and_address(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_LITE_ADDRESS", "0x" + "ab" * 20, raising=False)
    monkeypatch.setattr(config, "MOONWELL_LITE_ENABLED", False, raising=False)
    assert shot.lite_address() == ""
    monkeypatch.setattr(config, "MOONWELL_LITE_ENABLED", True, raising=False)
    assert shot.lite_address() == "0x" + "ab" * 20
    monkeypatch.setattr(config, "MOONWELL_LITE_ADDRESS", "", raising=False)
    assert shot.lite_address() == ""


def _pl(est, gas, n):
    return {"est_usd": est, "gas": gas, "legs": [{"amount": 1, "hops": []}] * n, "repay": 1, "redeem": 1}


def test_race_legs_takes_lighter_plan_when_tip_higher(monkeypatch):
    """P1 14.11: 4 ноги $366 / 2.78M → 1 нога $325 / 1.86M — ставка на газ ×1.33, потеря 11% ≤ 15%."""
    monkeypatch.setattr(shot, "_eth_usd", lambda m: 3000.0)
    seen = {}

    def fake_plan(pair, markets, leg_gwei=0.0, **kw):
        seen["gwei"] = leg_gwei
        return _pl(325.0, 1_860_000 - 140_000, 1)
    monkeypatch.setattr(shot, "plan", fake_plan)
    pl = shot.race_legs(_pl(366.0, 2_780_000 - 140_000, 4), {"coll_sym": "cbXRP", "loan_sym": "USDC"}, {},
                        pct=0.35, extra=140_000, max_loss=0.15, borrower="0xc00d6c06")
    assert len(pl["legs"]) == 1 and pl["est_usd"] == 325.0
    # ставка гонки = 0.35 × $366 / $3000 / 2.78M газа
    assert abs(seen["gwei"] - 0.35 * 366 / 3000 * 1e18 / 2_780_000 / 1e9) < 1e-9


def test_race_legs_keeps_plan_when_loss_too_big(monkeypatch):
    monkeypatch.setattr(shot, "_eth_usd", lambda m: 3000.0)
    monkeypatch.setattr(shot, "plan", lambda *a, **k: _pl(300.0, 1_700_000, 1))
    pl0 = _pl(366.0, 2_640_000, 4)
    assert shot.race_legs(pl0, {}, {}, pct=0.35, max_loss=0.15) is pl0      # −18% > 15%


def test_race_legs_keeps_plan_without_legs_or_on_error(monkeypatch):
    monkeypatch.setattr(shot, "_eth_usd", lambda m: 3000.0)
    pl0 = _pl(50.0, 900_000, 0)
    assert shot.race_legs(pl0, {}, {}, pct=0.35) is pl0                     # залог = долг, ног нет

    def boom(*a, **k):
        raise shot.NoRoute("x", "no_route")
    monkeypatch.setattr(shot, "plan", boom)
    pl1 = _pl(50.0, 900_000, 2)
    assert shot.race_legs(pl1, {}, {}, pct=0.35) is pl1


def test_moonwell_skip_counts_lite_contract(monkeypatch):
    from services import receipt_collector as rc
    lite = "0x" + "cd" * 20
    monkeypatch.setattr(config, "MOONWELL_CONTRACT_ADDRESS", "0x" + "ef" * 20, raising=False)
    monkeypatch.setattr(config, "MOONWELL_LITE_ADDRESS", lite, raising=False)
    receipt = {"logs": [{"address": lite, "topics": [rc._MW_SKIPPED_TOPIC], "data": (10).to_bytes(32, "big")}]}
    assert rc.moonwell_skip(receipt)[0] == "competitor"


# ── MCV: лайт-адрес, газ без сайзинга на цепи, calldata лайта ────────────────────────────────────────────────

def test_mcv_scan_uses_lite_and_cuts_gas(monkeypatch):
    import tests.test_mcv_cash_vt_2026_11_17 as t
    from workers import mw_cash_vt as mcv
    mcv._scan_cache.update(t=0.0, res=None)
    lite = "0x" + "cd" * 20
    monkeypatch.setattr(config, "MOONWELL_LITE_ADDRESS", lite, raising=False)
    monkeypatch.setattr(config, "MOONWELL_LITE_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "MOONWELL_LITE_GAS_SAVE_DIRECT", 200_000, raising=False)
    monkeypatch.setattr(config, "MW_CV_LITE", True, raising=False)
    book = t._book(0)
    t._patch_scan(monkeypatch, book, {t.M_VIRTUAL: 0})
    plan = mcv.scan()
    it = plan["items"][0]
    assert it["to"] == lite and it["lite"] is True
    assert it["exp_gas"] == 1_560_000 and it["gas"] == int(1_560_000 * 1.3)
    cd = mcv._calldata(it, 123)
    assert cd[:4] == shot.LITE_LIQUIDATE_SELECTOR
    mcv._scan_cache.update(t=0.0, res=None)


def test_mcv_scan_v6_when_lite_off(monkeypatch):
    import tests.test_mcv_cash_vt_2026_11_17 as t
    from workers import mw_cash_vt as mcv
    mcv._scan_cache.update(t=0.0, res=None)
    monkeypatch.setattr(config, "MOONWELL_LITE_ENABLED", False, raising=False)
    book = t._book(0)
    t._patch_scan(monkeypatch, book, {t.M_VIRTUAL: 0})
    it = mcv.scan()["items"][0]
    assert it["lite"] is False and it["to"] == str(config.MOONWELL_CONTRACT_ADDRESS)
    assert it["exp_gas"] == 1_760_000
    mcv._scan_cache.update(t=0.0, res=None)


def test_mcv_stays_on_v6_unless_mw_cv_lite(monkeypatch):
    import tests.test_mcv_cash_vt_2026_11_17 as t
    from workers import mw_cash_vt as mcv
    mcv._scan_cache.update(t=0.0, res=None)
    monkeypatch.setattr(config, "MOONWELL_LITE_ADDRESS", "0x" + "cd" * 20, raising=False)
    monkeypatch.setattr(config, "MOONWELL_LITE_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "MW_CV_LITE", False, raising=False)
    book = t._book(0)
    t._patch_scan(monkeypatch, book, {t.M_VIRTUAL: 0})
    it = mcv.scan()["items"][0]
    assert it["lite"] is False and it["exp_gas"] == 1_760_000
    mcv._scan_cache.update(t=0.0, res=None)
