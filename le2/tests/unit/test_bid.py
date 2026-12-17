"""Ставка по классу (G5): доля маржи на газ, потолок класса, потолок баланса, пол G10 не поднимает ставку."""
from exec.bid import Bid, BidClass, bid, classes
from ops import config

GW, ETH = 10 ** 9, 10 ** 18
B0, TAIL = BidClass(0.6, 860.0), BidClass(0.6, 180.0)
KW = dict(floor_wei=10 * GW, balance_wei=ETH, base_wei=0, l1_fee_wei=0, basefee_mult=4.0, reserve_pct=5.0)


def test_share_of_edge_per_gas():
    b = bid(ETH // 100, 400_000, B0, **KW)                    # маржа 0.01 ETH: 0.6 × 0.01 / 400k = 15 gwei
    assert b == Bid(15 * GW, 15 * GW, "", "")
    s = bid(ETH // 100, 400_000, B0, gas_spend=300_000, **KW)  # доля — на модель расхода
    assert s.tip_wei == 20 * GW and bid(ETH // 100, 400_000, B0, gas_spend=500_000, **KW).tip_wei == 15 * GW


def test_class_cap_and_balance_cap():
    big = ETH                                                  # маржа 1 ETH: хочу 1500 gwei
    assert bid(big, 400_000, B0, **KW) == Bid(860 * GW, 1500 * GW, "", "класс")
    assert bid(big, 400_000, TAIL, **KW).tip_wei == 180 * GW
    # §6 плана: 0.35 ETH на EOA, 400k газа, резерв 5% → потолок ≈ 830 gwei — ниже потолка b0
    r = bid(big, 400_000, B0, **{**KW, "balance_wei": 35 * ETH // 100})
    assert r.capped == "баланс" and 830 * GW < r.tip_wei < 832 * GW
    h = bid(big, 400_000, B0, **{**KW, "balance_wei": 35 * ETH // 100}, headroom=1.2)
    assert h.tip_wei < r.tip_wei                               # запас под замену ×1.2 сужает потолок


def test_floor_never_raises_tip():
    low = bid(ETH // 1000, 400_000, B0, **KW)                  # хочу 1.5 gwei < пола 10
    assert low == Bid(0, int(1.5 * GW), "ниже пола", "")
    poor = bid(ETH, 400_000, B0, **{**KW, "balance_wei": 3 * 10 ** 15})   # баланс 0.003 ETH: потолок ≈ 7 gwei
    assert poor.tip_wei == 0 and poor.why == "баланс" and poor.capped == "баланс"
    assert bid(0, 400_000, B0, **KW).why == "нет маржи" and bid(ETH, 0, B0, **KW).why == "нет маржи"


def test_classes_from_config():
    c = classes(config.load().bid)
    assert c == {"b0": BidClass(0.6, 0.0), "tail": BidClass(0.6, 0.0)}           # 17.12: потолки сняты (слои 1–3)


def test_zero_cap_means_balance_only():
    big = bid(10 ** 19, 400_000, BidClass(0.6, 0.0), **KW)                   # маржа 10 ETH: потолка класса нет
    assert big.capped == "баланс" and big.tip_wei > 860 * GW
