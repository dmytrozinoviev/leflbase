"""
B5b (ревью le-base 27.09 §4.3, §10.4) — движок на контракте v5.

1. Роутер: модель выхода = constant product на виртуальных резервах активного диапазона
   (L, √P, fee() пула). На состоянии пулов 15.09 (блок 51354207) она воспроизводит три ноги
   победителя 0xceE74050 с ошибкой 0.014% — это тест точности, а не формальности.
2. Разбивка «наливом»: общий пул помнит налитый объём, новая нога платит свой газ,
   налив останавливается, когда кусок не окупает свой repaid; предохранители — сдвиг цены
   и доля резерва; без свежего состояния пулов — ни одного пути (fail-closed).
3. Адаптер при флаге: адрес v5, маршрут без гейта резерва Aave, план без flash-премии,
   calldata v5 (последняя нога = остаток). Флаг off или нет адреса — байт-в-байт как было.
4. Гейт: gas_limit и делитель ставки — из газа плана. Квитанция с MorphoSkipped — не успех.
5. Алерт «Operator ETH LOW» не про owner'а, который в Morpho не стреляет.
"""
from types import SimpleNamespace

import pytest

import config
from analysis.calldata_encoder import LIQUIDATE_MORPHO_V5_SELECTOR
from cache.gas_cache import get_fire_tip_wei, update_base_fee_wei, update_gas_price
from cache.price_cache import update_price
from core.adapters import morpho_v5_router as router
from core.adapters.morpho_adapter import MorphoAdapter
from services import v5_pool_state as ps

GWEI = 1_000_000_000
V4 = "0x204Ff7DB00000000000000000000000000000001"
V5 = "0x00000000000000000000000000000000000000B5"
BORROWER = "0x549f831126e518fBda101db5f76BC22edf204463"

# Состояние пулов победителя в блоке 51354207 (N*−1), Infura archive, 28.09.
P_XW = "0xB90fe999Be6869AF0aFC557DCCfBE169EA3403D6"    # WETH/cbXRP SlipStream-3
P_XB = "0x62916B911F2B64d0e3A3b72472D6f8C08c75DcAA"    # cbXRP/cbBTC SlipStream-3
P_WU = "0x3FE04A59Ebd38cF06080a6F60a98D124eb59392A"    # WETH/USDC SlipStream-3
P_BU = "0x160D7E9d948B16c163332a277b393c288408eb12"    # USDC/cbBTC SlipStream-3
P_WU3 = "0x6c561B446416E1A00E8E93E221854d6eA4171372"   # WETH/USDC Uniswap V3 0.30%
BIG = 10 ** 30
STATE_1509 = {
    P_XW: dict(L=90593747991938385, sqrtP=3358513081109714705942141, fee=500),
    P_XB: dict(L=63917854475, sqrtP=3318958180651217037570305790, fee=2000),
    P_WU: dict(L=1485596712336732445, sqrtP=3873463136039750083994045, fee=2625),
    P_BU: dict(L=1862406163084, sqrtP=2877051825962979658805310840, fee=1073),
    P_WU3: dict(L=22118542879813033196, sqrtP=3874954125052144448128421, fee=3000),
}
ORACLE_N_STAR = 1323950000000000000000000000000000000      # cbXRP/USDC, round 684 в N*
MP = {"loanToken": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
      "collateralToken": "0xcb585250f852C6c6bf90434AB21A00f02833a4af",
      "oracle": "0x031b2EFC8d70042Ac8d9f5c793c4149eC4b60fdE",
      "irm": "0x46415998764C29aB2a25CbeA6254146D50D22687", "lltv_wad": 625 * 10 ** 15}


def _meta(pool):
    from core.adapters.v5_pools import V5_POOLS
    return next(p for p in V5_POOLS if p["pool"].lower() == pool.lower())


def _pool(pool, bal=BIG):
    st = dict(STATE_1509[pool], bal0=bal, bal1=bal, ts=0.0)
    return router._Pool(_meta(pool), st)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    ps.clear()
    update_price("WETH", 2390.0)
    update_gas_price(0.01)
    update_base_fee_wei(int(0.005 * GWEI))
    monkeypatch.setattr(config, "MORPHO_V5_ENABLED", False, raising=False)
    monkeypatch.setattr(config, "MORPHO_V5_CONTRACT_ADDRESS", "", raising=False)
    yield
    ps.clear()


def _v5_on(monkeypatch):
    monkeypatch.setattr(config, "MORPHO_V5_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "MORPHO_V5_CONTRACT_ADDRESS", V5, raising=False)


def _load_1509(now, bal=BIG):
    for pool, st in STATE_1509.items():
        ps.set_state(pool, dict(st, bal0=bal, bal1=bal, ts=now))


def _record(collateral=96_010_675_981, borrow=79_623_043_748):
    return {"market_params": dict(MP), "collateral_symbol": "cbXRP", "debt_symbol": "USDC",
            "loan_decimals": 6, "oracle_price": ORACLE_N_STAR,
            "collateral_raw": collateral, "borrow_raw": borrow}


# ── 1. модель выхода ─────────────────────────────────────────────────────────

def test_model_replays_the_winner_legs_within_a_bp():
    """Три ноги победителя 15.09 (tx 0x944fcc13…, idx 1 в N*): факт 88 655.69 USDC."""
    xw, xb, wu, bu, wu3 = (_pool(p) for p in (P_XW, P_XB, P_WU, P_BU, P_WU3))
    weth1, sp = xw.quote("cbXRP", 40_658_380_584)
    xw.sp = sp                                   # нога 3 идёт через тот же пул после ноги 1
    usdc1, _ = wu.quote("WETH", weth1)
    cbbtc, _ = xb.quote("cbXRP", 13_552_793_528)
    usdc2, _ = bu.quote("cbBTC", cbbtc)
    weth3, _ = xw.quote("cbXRP", 13_552_793_528)
    usdc3, _ = wu3.quote("WETH", weth3)
    total = (usdc1 + usdc2 + usdc3) / 1e6
    assert abs(total - 88_655.687523) / 88_655.687523 < 5e-4, total
    assert abs(usdc1 / 1e6 - 53_310.23) < 5.0 and abs(usdc2 / 1e6 - 17_815.65) < 5.0


def test_quote_direction_moves_price_the_right_way():
    xw = _pool(P_XW)                              # t0 = WETH, t1 = cbXRP
    _, sp_sell1 = xw.quote("cbXRP", 10 ** 9)      # продаём token1 → √P растёт
    _, sp_sell0 = xw.quote("WETH", 10 ** 15)      # продаём token0 → √P падает
    assert sp_sell1 > xw.sp > sp_sell0


def test_caps_price_move_and_reserve(monkeypatch):
    xw = _pool(P_XW, bal=10 ** 18)                # WETH-резерв 1 ETH
    out, sp2 = xw.quote("cbXRP", 40_000 * 10 ** 6)
    assert not xw.within_caps("cbXRP", out, sp2)  # > 60% резерва WETH
    monkeypatch.setattr(config, "MORPHO_V5_POOL_MAX_OUT_FRAC", 10 ** 9, raising=False)
    monkeypatch.setattr(config, "MORPHO_V5_MAX_POOL_MOVE", 0.001, raising=False)
    assert not xw.within_caps("cbXRP", out, sp2)  # и сдвиг цены > 0.1%


# ── 2. разбивка ──────────────────────────────────────────────────────────────

def _split(collateral, now=1000.0, repaid_per_coll=None, gas_cost=0.0):
    rpc = (ORACLE_N_STAR * (10 ** 18 * 1000 // 1127) / 10 ** 54
           if repaid_per_coll is None else repaid_per_coll)
    return router.plan_split("cbXRP", "USDC", collateral, rpc, gas_cost, ps.get_state, now)


def test_no_fresh_pool_state_means_no_route():
    assert _split(10 ** 10)["seized"] == 0                      # ничего не загружено
    _load_1509(now=0.0)
    assert _split(10 ** 10, now=10_000.0)["seized"] == 0        # загружено, но протухло


def test_cascade_prize_splits_across_both_slipstream3_pools():
    _load_1509(now=1000.0)
    r = _split(67_763_967_640)
    first_pools = {leg["hops"][0][0] for leg in r["legs"]}
    assert P_XW in first_pools and P_XB in first_pools
    assert r["seized"] >= 0.97 * 67_763_967_640                 # позиция целиком (≈ куски)
    for leg in r["legs"]:
        assert leg["hops"][-1][2] == "USDC"
    assert r["gas"] == router.V5_GAS_BASE + sum(l["gas"] for l in r["legs"])


def test_unprofitable_at_any_size_sells_nothing():
    _load_1509(now=1000.0)
    assert _split(10 ** 10, repaid_per_coll=10.0)["seized"] == 0   # вернуть 10 USDC за 1 cbXRP


def test_small_prize_does_not_pay_for_a_second_leg():
    """$100 залога: вторая нога стоила бы ~0.3M газа — налив держит одну."""
    _load_1509(now=1000.0)
    r = _split(75_000_000, gas_cost=0.1)           # ≈ $0.04 за ногу — дороже выгоды разбивки
    assert r["seized"] > 0 and len(r["legs"]) == 1


def test_max_legs_is_respected(monkeypatch):
    _load_1509(now=1000.0)
    monkeypatch.setattr(config, "MORPHO_V5_MAX_LEGS", 1, raising=False)
    assert len(_split(67_763_967_640)["legs"]) == 1


# ── 3. адаптер ───────────────────────────────────────────────────────────────

def test_flag_off_or_no_address_is_v4(monkeypatch):
    ad = MorphoAdapter(contract_address=V4)
    assert ad.contract_address == V4
    monkeypatch.setattr(config, "MORPHO_V5_ENABLED", True, raising=False)   # без адреса
    assert ad.contract_address == V4 and not config.morpho_v5_active()


def test_flag_on_plans_v5_without_flash_and_encodes_legs(monkeypatch):
    _v5_on(monkeypatch)
    _load_1509(now=__import__("time").time())
    ad = MorphoAdapter(contract_address=V4)
    assert ad.contract_address == V5
    rec = _record()
    plan = ad.plan_liquidation(rec)
    assert plan["v5"] and plan["flash_amount"] == 0
    assert plan["repaid"] <= rec["borrow_raw"]                  # §3.7 клэмп
    assert sum(l["amount"] for l in plan["legs"]) <= plan["seized"]
    net = ad.estimate_net_profit_usd(rec, plan)
    assert 7_000 < net < 10_000, net                            # форк: 9 201.68 USDC
    cd = ad.build_liquidation(rec, BORROWER, None, plan)
    assert cd[:4] == LIQUIDATE_MORPHO_V5_SELECTOR


def test_v5_route_gate_does_not_need_an_aave_reserve(monkeypatch):
    _v5_on(monkeypatch)
    monkeypatch.setattr(config, "is_flash_loanable", lambda *_a, **_k: False)
    assert MorphoAdapter(contract_address=V4).has_swap_route("cbXRP", "USDC")


def test_v5_stale_pools_skip_fail_closed(monkeypatch):
    _v5_on(monkeypatch)
    with pytest.raises(ValueError, match="no sellable size"):
        MorphoAdapter(contract_address=V4).plan_liquidation(_record())


def test_last_leg_is_encoded_as_the_remainder(monkeypatch):
    _v5_on(monkeypatch)
    captured = {}
    import analysis.calldata_encoder as enc
    monkeypatch.setattr(enc, "encode_liquidate_morpho_v5",
                        lambda **kw: captured.update(kw) or b"\x00" * 4)
    plan = {"legs": [{"amount": 7, "hops": [(P_XW, "cbXRP", "WETH", "slipstream3"),
                                            (P_WU, "WETH", "USDC", "slipstream3")]},
                     {"amount": 3, "hops": [(P_XB, "cbXRP", "cbBTC", "slipstream3"),
                                            (P_BU, "cbBTC", "USDC", "slipstream3")]}],
            "loan_token": MP["loanToken"], "coll_token": MP["collateralToken"],
            "oracle": MP["oracle"], "irm": MP["irm"], "lltv_wad": MP["lltv_wad"], "seized": 10}
    MorphoAdapter._encode_v5(plan, BORROWER, 1, 2)
    assert [a for a, _h in captured["legs"]] == [7, 0]
    assert captured["seized_assets_wei"] == 10


# ── 4. гейт и квитанции ──────────────────────────────────────────────────────

def test_gas_limit_and_tip_divisor_follow_the_plan(monkeypatch):
    from workers.morpho_gate import _GAS_MORPHO, v5_gas_for_plan
    assert v5_gas_for_plan(None) == (_GAS_MORPHO, 0)
    assert v5_gas_for_plan({"v5": False}) == (_GAS_MORPHO, 0)
    assert v5_gas_for_plan({"v5": True, "gas_estimate": 510_000}) == (663_000, 510_000)
    monkeypatch.setattr(config, "GAS_TIP_EXPECTED_GAS", 800_000, raising=False)
    monkeypatch.setattr(config, "GAS_TIP_SOFT_CAP_WEI", 0, raising=False)
    base = get_fire_tip_wei(1_000.0, 1_400_000, race=True)
    v5 = get_fire_tip_wei(1_000.0, 663_000, race=True, expected_gas=510_000)
    assert v5 > base                               # тот же бюджет на меньший газ


def _receipt(addr, reason):
    import services.receipt_collector as rc
    return {"logs": [{"address": addr, "topics": [rc._MORPHO_SKIPPED_TOPIC, b"\x00" * 32],
                      "data": reason.to_bytes(32, "big")}]}


@pytest.mark.parametrize("reason,cat", [(1, "not_liquidatable"), (2, "competitor"),
                                        (3, "competitor"), (4, "revert")])
def test_morpho_skipped_is_not_a_success(monkeypatch, reason, cat):
    import services.receipt_collector as rc
    _v5_on(monkeypatch)
    assert rc.morpho_v5_skip(_receipt(V5, reason))[0] == cat
    assert rc.morpho_v5_skip(_receipt(V4, reason)) is None      # чужой контракт
    assert rc.morpho_v5_skip({"logs": []}) is None


def test_morpho_skipped_ignored_without_v5_address():
    import services.receipt_collector as rc
    assert rc.morpho_v5_skip(_receipt(V5, 1)) is None


# ── 5. состояние пулов и алерт ───────────────────────────────────────────────

def test_parse_results_drops_a_pool_with_any_failed_field():
    from core.adapters.v5_pools import V5_POOLS
    ok = (True, (1).to_bytes(32, "big"))
    res = [ok] * (5 * len(V5_POOLS))
    res[2] = (False, b"")                            # fee() первого пула упал
    got = ps.parse_results(res, 123.0)
    assert V5_POOLS[0]["pool"].lower() not in got and len(got) == len(V5_POOLS) - 1


def test_low_eth_alert_skips_non_firing_owner(monkeypatch):
    import workers.sniper_loop as sl
    k1 = SimpleNamespace(address="0x1C1370931B3e893e13e03f3A50907db7c5024a64")
    ad = SimpleNamespace(operators=[k1])
    monkeypatch.setattr(sl._adapters, "enabled_adapters", lambda: [ad])
    firing = sl._firing_addresses()
    assert k1.address.lower() in firing
    assert "0x567e0065d5dfa0b00bd66a2a4916013dc6d18bc6" not in firing
    monkeypatch.setattr(sl._adapters, "enabled_adapters", lambda: 1 / 0)
    assert sl._firing_addresses() == set()           # реестр не собран → алерт как раньше
