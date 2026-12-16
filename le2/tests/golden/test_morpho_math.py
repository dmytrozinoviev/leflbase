"""Золотые векторы математики Morpho Blue (v1 test_morpho_interest_accrual, test_vts2; формулы контракта)."""
import random

from eth_utils import keccak

from protocols.morpho import math as M
from protocols.morpho.book import market_id
from protocols.morpho.encode import LOW128, encode_lite, guard_predicate, pack_route, position_slot

WAD = 10 ** 18
MID = "0x9103c3b4e834476c9a62ea009ba2c884ee42e94e6e314a26f04d312434191836"      # cbBTC/USDC 86% (Base)
LOAN, COLL = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", "0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf"
ORACLE, IRM = "0x663BeCd10daE6C4A3Dcd89F1d76c1174199639B9", "0x46415998764C29aB2a25CbeA6254146D50D22687"
LLTV = 86 * 10 ** 16
PARAMS = (LOAN, COLL, ORACLE, IRM, LLTV)


def test_market_id_is_keccak_of_params():
    assert market_id(*PARAMS) == MID


def test_lif_vectors():
    assert abs(M.lif(LLTV) / WAD - 1.043841336) < 1e-9          # v1: lltv 0.86 → LIF ≈ 1.0438
    assert abs(M.lif(945 * 10 ** 15) / WAD - 1.016776817) < 1e-9
    assert M.lif(10 ** 17) == M.MAX_LIF                         # потолок 1.15 на низких lltv


def test_taylor_three_terms_and_cap():
    total, rate, elapsed = 1_000_000 * 10 ** 6, 10 ** 10, 3600
    first = rate * elapsed
    second = first * first // (2 * WAD)
    third = second * first // (3 * WAD)
    assert M.accrue(total, rate, elapsed) == total + total * (first + second + third) // WAD
    assert M.accrue(total, 0, 10) == M.accrue(total, rate, 0) == total
    assert M.accrue(total, 1_478_436_502, 10 ** 9) == M.accrue(total, 1_478_436_502, M.MAX_ELAPSED)


def test_health_boundary_and_liq_price():
    rnd = random.Random(7)
    for _ in range(300):
        tbs = rnd.randrange(10 ** 12, 10 ** 20)
        tba = tbs // 10 ** 6 * rnd.randrange(100, 130) // 100 + 1
        shares, coll = rnd.randrange(10 ** 9, tbs), rnd.randrange(10 ** 4, 10 ** 10)
        lltv = rnd.choice([77, 86, 915, 945]) * 10 ** (16 if rnd.random() < .5 else 15)
        lltv = min(lltv, 98 * 10 ** 16)
        px = M.liq_price(coll, shares, tba, tbs, lltv)
        assert M.healthy(coll, shares, tba, tbs, px, lltv)                       # на пороге — здорова
        assert not M.healthy(coll, shares, tba, tbs, px - px // 10 ** 6 - 2, lltv)   # чуть ниже — нет
    assert M.liq_price(5, 0, 10, 10, LLTV) == 0 and M.liq_price(0, 5, 10, 10, LLTV) == 1 << 255


def test_quote_matches_contract_rounding():
    tba, tbs = 5_000_000 * 10 ** 6, 4_900_000 * 10 ** 12
    price = 60_000 * 10 ** 36 * 10 ** 6 // 10 ** 8                # cbBTC (8) → USDC (6): $60k
    shares = M.to_shares_up(50_000 * 10 ** 6, tba, tbs)           # долг $50k
    q = M.quote(10 ** 8, shares, tba, tbs, price, LLTV)           # залог 1 BTC: хватает на весь долг
    assert q["repaid_shares"] == shares and q["seized"] < 10 ** 8
    want = M.to_assets_down(shares, tba, tbs) * M.lif(LLTV) // WAD * 10 ** 36 // price
    assert q["seized"] == want                                    # формула контракта «по долям»
    assert abs(q["bonus"] / q["repaid_assets"] - (M.lif(LLTV) / WAD - 1)) < 1e-4
    q2 = M.quote(8 * 10 ** 7, shares, tba, tbs, price, LLTV)      # залога 0.8 BTC мало: берём весь, долг — частично
    assert q2["seized"] == 8 * 10 ** 7 and q2["repaid_shares"] < shares and q2["bonus"] > 0
    # обратная проверка контракта: погашенные доли покрывают изъятый залог
    back = M.to_assets_down(q2["repaid_shares"], tba, tbs) * M.lif(LLTV) // WAD * 10 ** 36 // price
    assert q2["seized"] - 2 <= back <= q2["seized"] + 10 ** 3
    assert M.quote(0, shares, tba, tbs, price, LLTV)["seized"] == 0


def test_position_slot_and_guard():
    bor = "0xe7D4dd17176771501A30016173430070d1E3267d"
    inner = keccak(bytes.fromhex(MID[2:]) + (2).to_bytes(32, "big"))
    want = int.from_bytes(keccak(bytes(12) + bytes.fromhex(bor[2:]) + inner), "big") + 1
    assert position_slot(MID, bor) == position_slot(MID, bor.lower()) == want
    p = guard_predicate("0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb", MID, bor, 1000)["params"]
    assert int(p["slot"], 16) == want and p["op"] == ">=" and int(p["value"], 16) == 500
    assert int(p["mask"], 16) == LOW128                           # только borrowShares, без collateral


def test_lite_calldata_and_route():
    pool, tok = "0x" + "ab" * 20, "0x" + "cd" * 20
    route = pack_route([(6000, [(pool, tok)]), (0, [(pool, tok), (pool, tok)])])
    assert route == bytes.fromhex("1770" "01" + "ab" * 20 + "cd" * 20 + "0000" "02" + ("ab" * 20 + "cd" * 20) * 2)
    data = encode_lite(tuple(a.lower() for a in PARAMS[:4]) + (LLTV,), "0x" + "11" * 20, 123, [(0, [(pool, tok)])])
    assert data[:4] == keccak(text="liquidate((address,address,address,address,uint256),address,uint256,bytes)")[:4]
    from eth_abi import decode
    mp, bor, mn, rt = decode(["(address,address,address,address,uint256)", "address", "uint256", "bytes"], data[4:])
    assert mp[4] == LLTV and bor == "0x" + "11" * 20 and mn == 123 and rt[:3] == b"\0\0\x01"
    for bad in ([], [(0, [(pool, tok)]), (0, [(pool, tok)])], [(5000, [(pool, tok)])], [(0, [])]):
        try:
            pack_route(bad)
            raise AssertionError("маршрут должен быть отвергнут")
        except ValueError:
            pass


def test_lite_v3_calldata_matches_contract_abi():
    """Селектор Lite V3 — по артефакту forge (methodIdentifiers), аргументы — по порядку контракта; ноги роутера."""
    import json
    from pathlib import Path
    from eth_abi import decode
    from protocols.morpho.encode import SEL_LITE3, encode_lite_v3, route_legs
    art = Path(__file__).resolve().parents[2] / "contracts/out/MorphoLiteLiquidatorV3.sol/MorphoLiteLiquidatorV3.json"
    if not art.exists():                                          # out/ вне git: на чистой копии — после forge build
        import pytest
        pytest.skip("нет артефакта forge (contracts/out) — forge build")
    ids = json.loads(art.read_text())["methodIdentifiers"]
    assert SEL_LITE3.hex() == ids["liquidate((address,address,address,address,uint256),address,uint256,uint256,bytes)"]
    pool, tok = "0x" + "ab" * 20, "0x" + "cd" * 20
    legs = route_legs([{"bps": 7000, "hops": [(pool, tok)]}, {"bps": 0, "hops": [(pool, tok), (pool, tok)]}])
    data = encode_lite_v3(tuple(a.lower() for a in PARAMS[:4]) + (LLTV,), "0x" + "11" * 20, 5 * 10 ** 7, 9, legs)
    mp, bor, ms, mn, rt = decode(["(address,address,address,address,uint256)", "address", "uint256", "uint256", "bytes"],
                                 data[4:])
    assert (mp[4], bor, ms, mn) == (LLTV, "0x" + "11" * 20, 5 * 10 ** 7, 9) and rt == pack_route(legs)


def test_shot_seized_never_over_shares_or_collateral():
    """16.12, размер от ядра: seizedAssets = min(кусок, (полное, залог) × (1 − 0.2%)). При цене исполнения ниже цены
    размера и при процентах Morpho списывает долей не больше, чем есть: repaidShares ≤ borrowShares."""
    from protocols.morpho import math as M
    tba, tbs, lltv = 10 ** 12, 10 ** 18, 86 * 10 ** 16
    shares, coll, price = 50_000 * 10 ** 12, 10 ** 8, 55_000 * 10 ** 34
    q = M.quote(coll, shares, tba, tbs, price, lltv)
    s = M.shot_seized(q["seized"], 10 ** 9, coll)                  # кусок больше позиции → полное × 0.998
    assert s == q["seized"] * 998 // 1000 and s < coll
    f = M.lif(lltv)
    for px in (price, price * 98 // 100, price // 2):               # цена исполнения ≤ цены размера
        for tba_x in (tba, tba * 1002 // 1000):                    # + проценты
            need = M.to_shares_up(M.mul_div_up(M.mul_div_up(s, px, M.ORACLE_SCALE), M.WAD, f), tba_x, tbs)
            assert need <= shares
    assert M.shot_seized(q["seized"], 10 ** 6, coll) == 10 ** 6       # кусок меньше — как есть
    assert M.shot_seized(10 ** 9, 10 ** 9, coll) == coll * 998 // 1000   # упор в залог
