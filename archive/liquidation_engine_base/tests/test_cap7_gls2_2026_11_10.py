"""CAP7 (потолок изъятого залога пачки под ёмкость роутера, контракт V7) и GLS2 (масштаб лимита только для пачек
с одной ногой), 10.11 — форк cbXRP 2398 (scripts/fork_2398/README.md)."""
from eth_abi import decode
from web3 import Web3

import config
from workers import v6_batch as v6

USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
CBXRP = "0xcb585250f852C6c6bf90434AB21A00f02833a4af"
ORACLE = "0x" + "33" * 20
IRM = "0x" + "44" * 20
POOL = "0x" + "55" * 20
MP = (USDC, CBXRP, ORACLE, IRM, 860000000000000000)


def _rec(borrow_raw, coll_raw=10**18):
    return {"market_id": "0x" + "ab" * 32,
            "market_params": {"loanToken": USDC, "collateralToken": CBXRP, "oracle": ORACLE, "irm": IRM,
                              "lltv_wad": int(0.86e18)},
            "oracle_price": 10**36, "collateral_symbol": "cbXRP", "debt_symbol": "USDC", "loan_decimals": 6,
            "borrow_raw": borrow_raw, "collateral_raw": coll_raw, "borrow_shares": borrow_raw}


_V7 = ["(address,address,address,address,uint256)", "address[]", "uint256", "uint256", "uint256",
       "uint256", "uint256", "(uint256,(uint8,address,address,bytes)[])[]", "uint256"]


def _legs(cap):
    lg = v6._Legs([(0, [(0, POOL, USDC, b"")])])
    lg.cap = cap
    return lg


def test_v7_selector_and_layout(monkeypatch):
    legs = [(0, [(0, POOL, USDC, b"")])]
    monkeypatch.setattr(config, "MORPHO_V6_CONTRACT_CAPPED", False, raising=False)
    v6cd = v6.encode_batch(MP, ["0x" + "11" * 20], 1, 777, 3, 0, 0, legs, 12345)
    monkeypatch.setattr(config, "MORPHO_V6_CONTRACT_CAPPED", True, raising=False)
    v7cd = v6.encode_batch(MP, ["0x" + "11" * 20], 1, 777, 3, 0, 0, legs, 12345)
    assert v7cd[:4].hex() == "f9e2261f"                              # cast sig batch(…,uint256)
    assert v6cd[:4] == Web3.keccak(text=v6._BATCH_SIG)[:4]
    # minGross — на том же смещении (with_gas_floor правит его на месте)
    off = v6._MIN_GROSS_OFF
    assert int.from_bytes(v7cd[off:off + 32], "big") == 777 == int.from_bytes(v6cd[off:off + 32], "big")
    args = decode(_V7, v7cd[4:])
    assert args[-1] == 12345 and args[3] == 777


def test_gas_floor_patch_keeps_v7_cap(monkeypatch):
    monkeypatch.setattr(config, "MORPHO_V6_CONTRACT_CAPPED", True, raising=False)
    monkeypatch.setattr(config, "V6_MIN_GROSS_GAS_MULT", 1.0, raising=False)
    cd = v6.encode_batch(MP, ["0x" + "11" * 20], 1, 5, 3, 0, 0, [(0, [(0, POOL, USDC, b"")])], 999)
    plan = {"calldata": cd, "gas": 1_000_000, "usd_raw": 10**6}
    out = v6.with_gas_floor(plan, int(10e9), int(0.01e9), 2000.0)
    a = decode(_V7, out[4:])
    assert out != cd and a[-1] == 999 and a[3] > 5


def test_fit_route_v7_caps_seized(monkeypatch):
    """2398: роутер продаёт 11.5k из 154k → V7 — те же цели, maxSeized = ёмкость, приз × доля."""
    monkeypatch.setattr(config, "MORPHO_V6_CONTRACT_CAPPED", True, raising=False)
    monkeypatch.setattr(v6, "_expected_seized", lambda recs, p: 154_000 * len(recs) // 4)
    monkeypatch.setattr(v6, "_legs_for", lambda r, s, p: (_legs(11_500), 600_000))
    recs = [("0x" + f"{i:02x}" * 20, _rec(1)) for i in range(4)]
    fit = v6.fit_route(recs, recs[0][1], 10**36)
    assert fit["recs"] == recs and fit["max_seized"] == 11_500
    assert abs(fit["cap_frac"] - 11_500 / 154_000) < 1e-9


def test_fit_route_full_capacity_no_cap(monkeypatch):
    monkeypatch.setattr(config, "MORPHO_V6_CONTRACT_CAPPED", True, raising=False)
    monkeypatch.setattr(v6, "_expected_seized", lambda recs, p: 100_000)
    monkeypatch.setattr(v6, "_legs_for", lambda r, s, p: (_legs(99_000), 600_000))
    fit = v6.fit_route([("0x" + "11" * 20, _rec(1))], _rec(1), 10**36)
    assert fit["max_seized"] == 0 and fit["cap_frac"] == 1.0
    # подмена без ёмкости (простой list) — как было
    monkeypatch.setattr(v6, "_legs_for", lambda r, s, p: ([(0, [])], 600_000))
    fit = v6.fit_route([("0x" + "11" * 20, _rec(1))], _rec(1), 10**36)
    assert fit["max_seized"] == 0 and fit["cap_frac"] == 1.0


def test_fit_route_v6_keeps_whole_targets(monkeypatch):
    """V6 (без потолка в контракте): берём только цели, что влезают целиком; крупная не влезла — мелкая следом да."""
    monkeypatch.setattr(config, "MORPHO_V6_CONTRACT_CAPPED", False, raising=False)
    size = {"0x" + "aa" * 20: 60_000, "0x" + "bb" * 20: 45_000, "0x" + "cc" * 20: 10_900}
    monkeypatch.setattr(v6, "_expected_seized", lambda recs, p: sum(size[b] for b, _ in recs))
    seen = []

    def legs_for(r, s, p):
        seen.append(s)
        return _legs(11_500), 600_000
    monkeypatch.setattr(v6, "_legs_for", legs_for)
    recs = [(b, _rec(1)) for b in size]
    fit = v6.fit_route(recs, recs[0][1], 10**36)
    assert [b for b, _ in fit["recs"]] == ["0x" + "cc" * 20] and fit["max_seized"] == 0
    assert seen == [115_900, 10_900]                     # ноги пересчитаны под оставшийся залог
    size["0x" + "cc" * 20] = 20_000                        # ничего не влезает — маршрута нет
    assert v6.fit_route(recs, recs[0][1], 10**36) is None


def test_gls2_legs_mult(monkeypatch):
    """Форк 2398: минимумы исполнения 1.30M (1 нога), 1.86M (2), 2.07M (4) — новый лимит выше каждого на ≥10%."""
    monkeypatch.setattr(config, "V6_GAS_LIMIT_SCALE", 0.8, raising=False)
    monkeypatch.setattr(config, "V6_GAS_LEGS_MULT", 1.3, raising=False)
    for n, legs_gas, need in ((5, 659_000, 1_304_514), (5, 1_105_000, 1_860_588), (1, 1_604_000, 2_069_418)):
        gas, formula = v6.plan_gas(n, legs_gas)
        base = (config.V6_GAS_BASE_SINGLE or 500_000) if n == 1 else 500_000      # VSL2: своя база одиночки
        assert gas >= 1.10 * need and formula == base + n * 60_000 + legs_gas
    # ожидаемый расход — от формулы × масштаб (как до GLS2), запас на ноги его не завышает
    assert v6.eff_gas({"gas": 2_533_000, "gas_formula": 2_164_000}) == int(0.8 * 2_164_000)
    assert v6.eff_gas({"gas": 1_600_000}) == 1_600_000
    assert v6.plan_gas(5, 659_000, scaled=False)[0] == 800_000 + int(1.3 * 659_000)


def test_build_plans_v7_cap_and_gas(monkeypatch, capsys):
    monkeypatch.setattr(config, "MORPHO_V6_CONTRACT_CAPPED", True, raising=False)
    monkeypatch.setattr(config, "V6_GAS_LIMIT_SCALE", 0.8, raising=False)
    monkeypatch.setattr(config, "V6_GAS_LEGS_MULT", 1.3, raising=False)
    monkeypatch.setattr(v6, "predicted_price", lambda r, s, m: 10**36)
    monkeypatch.setattr(v6, "_expected_seized", lambda recs, p: 100_000)
    four = v6._Legs([(2500, [(0, POOL, USDC, b"")])] * 3 + [(0, [(0, POOL, USDC, b"")])])
    four.cap = 25_000
    monkeypatch.setattr(v6, "_legs_for", lambda r, s, p: (four, 1_000_000))
    monkeypatch.setattr(v6, "_usd_to_loan_raw", lambda usd, r: int(usd * 1e6))
    groups = {"m": [("0x" + "aa" * 20, _rec(1)), ("0x" + "bb" * 20, _rec(1))]}
    p = v6._build_plans("cbXRP", 1, groups, {"cbXRP"}, 1.0, 0)[0]
    assert p["gas"] == int(0.8 * (500_000 + 2 * 60_000) + 1.3 * 1_000_000)
    assert p["gas_formula"] == 500_000 + 2 * 60_000 + 1_000_000
    assert p["max_seized"] == 25_000 and p["cap_frac"] == 0.25
    assert decode(_V7, p["calldata"][4:])[-1] == 25_000
    assert "ёмкость роутера 25,000 из 100,000" in capsys.readouterr().out
