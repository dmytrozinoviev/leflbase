"""Роутер: своп по тикам, общая ёмкость раунда, бронь под чужую продажу, колпаки, состав ног."""
import math
import time

import pytest

from dex.pools import Pools, PoolState
from dex.router import Book, Params, Q96, SimPool, sqrt_at
from tests.unit.fakes import FakeChain

COLL, USDC, WETH = "0x" + "c0" * 20, "0x" + "d0" * 20, "0x" + "e0" * 20
P1, P2, P3, P4 = ("0x" + x * 20 for x in ("a1", "a2", "a3", "a4"))


def pool(addr, t0, t1, liq, tick=0, fee=500, ticks=None, lo=-4000, hi=4000, venue="uniswap", age=0.0):
    now = time.time() - age
    return PoolState(addr=addr, venue=venue, t0=t0, t1=t1, spacing=10, sqrt_p=int(sqrt_at(tick) * Q96), tick=tick,
                     liq=liq, fee=fee, bal0=10 ** 30, bal1=10 ** 30, ts=now, ticks=sorted(ticks or {}),
                     net=dict(ticks or {}), lo=lo, hi=hi, ticks_ts=now)


def pools(*ps):
    c = FakeChain()
    x = Pools(c, c.MC, [])
    for p in ps:
        x.pools[p.addr] = p
        x.by_pair.setdefault(tuple(sorted((p.t0, p.t1))), []).append(p.addr)
    return x


def test_single_range_swap_is_constant_product():
    s = SimPool(pool(P1, COLL, USDC, 10 ** 18))
    amt = 10 ** 15
    out, (sp2, L, _tc) = s.step(COLL, amt)
    a = amt * (1 - 500 / 1e6)
    assert out == pytest.approx(L * (1.0 - L / (L + a)), rel=1e-12) and sp2 < 1.0     # x·y = k на виртуальных резервах
    back, st = s.step(USDC, amt)                                                       # обратная сторона — цена растёт
    assert st[0] > 1.0 and back == pytest.approx(out, rel=1e-9)


def test_tick_crossing_changes_liquidity_and_edge_fails_closed():
    # ниже тика −100 ликвидность падает вдвое: тот же объём даёт меньше, чем в пуле с ровной L
    flat = SimPool(pool(P1, COLL, USDC, 10 ** 18))
    thin = SimPool(pool(P2, COLL, USDC, 10 ** 18, ticks={-100: 5 * 10 ** 17}))
    amt = 3 * 10 ** 16
    o_flat, _ = flat.step(COLL, amt)
    o_thin, (sp, L, tc) = thin.step(COLL, amt)
    assert o_thin < o_flat and L == 5 * 10 ** 17 and tc < -100 and sp < sqrt_at(-100)
    small, (_sp, L2, tc2) = thin.step(COLL, 10 ** 15)                                  # до тика не дошли
    assert L2 == 10 ** 18 and tc2 == 0 and small == pytest.approx(flat.step(COLL, 10 ** 15)[0])
    huge = 10 ** 19                                                                    # за край окна −4000
    assert thin.step(COLL, huge)[0] == 0.0 and thin.step(COLL, huge, partial=True)[0] > 0


def test_plan_splits_and_capacity_is_shared_across_plans():
    ps = pools(pool(P1, COLL, USDC, 10 ** 18), pool(P2, COLL, USDC, 6 * 10 ** 17, venue="slipstream"))
    params = Params(max_legs=2, chunks=40, min_edge=0.0, max_move=0.5)
    amount = 2 * 10 ** 16
    one = Book(ps, params)
    a = one.plan(COLL, USDC, amount, repaid_per_coll=0.90)
    assert a["seized"] == amount and len(a["legs"]) == 2 and a["legs"][-1]["bps"] == 0
    assert sum(l["amount"] for l in a["legs"]) == amount and 0 < a["legs"][0]["bps"] < 10_000
    assert a["legs"][0]["hops"] == [(P1, USDC)] and a["gas"] == (20_000 + 101_000) + (20_000 + 203_000)   # G18: uniswap; GasHop 17.12: slipstream
    b = one.plan(COLL, USDC, amount, repaid_per_coll=0.90)        # вторая цель того же раунда — пулы уже сдвинуты
    assert 0 < b["out"] < a["out"]
    fresh = Book(ps, params).plan(COLL, USDC, amount, repaid_per_coll=0.90)
    assert fresh["out"] == pytest.approx(a["out"])                # новая книга раунда — нетронутые пулы


def test_tick_gas_counts_own_plan_only_by_venue():
    """G18: газ за тик — по площадке и только за тики своего плана; тики брони Atlas (consume) не наши."""
    ticks = {-100: 5 * 10 ** 17}
    params = Params(chunks=10, min_edge=0.0, max_move=0.9)
    own = Book(pools(pool(P1, COLL, USDC, 10 ** 18, ticks=ticks)), params).plan(COLL, USDC, 3 * 10 ** 16, 0.5)
    assert own["gas"] == 20_000 + 101_000 + 50_000 + 24_000                         # пересёк −100 сам
    slip = Book(pools(pool(P1, COLL, USDC, 10 ** 18, ticks=ticks, venue="slipstreamN")), params)
    assert slip.plan(COLL, USDC, 3 * 10 ** 16, 0.5)["gas"] == 20_000 + 306_000 + 191_000 + 63_000
    after = Book(pools(pool(P1, COLL, USDC, 10 ** 18, ticks=ticks)), params)
    after.consume(COLL, USDC, 3 * 10 ** 16)                                        # Atlas уже пересёк −100
    assert after.plan(COLL, USDC, 10 ** 15, 0.3)["gas"] == 20_000 + 101_000


def test_pool_gas_k_scales_hop_and_tick_gas():
    """18.12: множитель `gas_k` пула (pools.json, калибровка GasHop) — и к вызову пула, и к тикам; в Pools — из таблицы."""
    ticks = {-100: 5 * 10 ** 17}
    params = Params(chunks=10, min_edge=0.0, max_move=0.9)
    ps = pools(pool(P1, COLL, USDC, 10 ** 18, ticks=ticks))
    ps.pools[P1].gas_k = 1.25
    assert Book(ps, params).plan(COLL, USDC, 3 * 10 ** 16, 0.5)["gas"] == 20_000 + int(101_000 * 1.25) + int((50_000 + 24_000) * 1.25)
    t = Pools(None, "0x", [{"pool": P1.upper(), "venue": "uniswap", "gas_k": 1.3}, {"pool": P2, "venue": "pancake"}])
    assert t.pools[P1.lower()].gas_k == 1.3 and t.pools[P2.lower()].gas_k == 1.0


def test_plan_stops_where_selling_stops_paying():
    ps = pools(pool(P1, COLL, USDC, 10 ** 17))
    full = Book(ps, Params(min_edge=0.0, max_move=0.9)).plan(COLL, USDC, 10 ** 16, repaid_per_coll=0.5)
    part = Book(ps, Params(min_edge=0.0, max_move=0.9)).plan(COLL, USDC, 10 ** 16, repaid_per_coll=0.95)
    assert full["seized"] == 10 ** 16 and 0 < part["seized"] < 10 ** 16               # частичная «по деньгам»
    assert part["out"] >= part["seized"] * 0.95
    none = Book(ps, Params(min_edge=0.0)).plan(COLL, USDC, 10 ** 16, repaid_per_coll=1.01)
    assert none == {"seized": 0, "out": 0.0, "gas": 0, "legs": []}
    capped = Book(ps, Params(min_edge=0.0, max_move=0.01)).plan(COLL, USDC, 10 ** 16, repaid_per_coll=0.5)
    assert 0 < capped["seized"] < 10 ** 16                                             # колпак сдвига цены пула


def test_atlas_reservation_lowers_our_exit():
    ps = pools(pool(P1, COLL, USDC, 10 ** 18))
    params = Params(min_edge=0.0, max_move=0.5)
    alone = Book(ps, params).plan(COLL, USDC, 10 ** 16, repaid_per_coll=0.9)
    bk = Book(ps, params)
    sold = bk.consume(COLL, USDC, 5 * 10 ** 16)                    # Atlas продаёт раньше нас в том же блоке
    after = bk.plan(COLL, USDC, 10 ** 16, repaid_per_coll=0.9)
    assert sold > 0 and after["out"] < alone["out"] * 0.95
    assert Book(ps, params).consume(USDC, WETH, 10 ** 16) == 0.0   # нет пути — брони нет


def test_two_hop_through_mid_and_stale_pool_is_skipped():
    ps = pools(pool(P1, COLL, WETH, 10 ** 18), pool(P2, USDC, WETH, 10 ** 18), pool(P3, COLL, USDC, 10 ** 18, age=120))
    bk = Book(ps, Params(mids=(WETH,), min_edge=0.0, max_age_s=30))
    r = bk.plan(COLL, USDC, 10 ** 15, repaid_per_coll=0.9)
    assert [l["hops"] for l in r["legs"]] == [[(P1, WETH), (P2, USDC)]]               # прямой пул устарел — не взят
    assert Book(ps, Params(mids=(WETH,), max_hops=1, max_age_s=30)).plan(COLL, USDC, 10 ** 15, 0.9)["seized"] == 0
    lo, hi = bk.sim[P1].price_band(0.02)
    assert lo < bk.sim[P1].sp * Q96 < hi and math.isclose((lo / hi) ** 2, 0.98 ** 2, rel_tol=1e-6)



def test_route_ticks_counts_our_crossings_from_shifted_price():
    """17.12: тики, которые пересекут наши ноги из цены, сдвинутой против нас (газ на сдвиге допуска ворот)."""
    from dex.gates import GateParams, legs_gas, route_ticks
    ticks = {t: 0 for t in range(-2000, -400, 20)}                         # густо на 4–20% ниже цены
    st = pool(P1, COLL, USDC, 10 ** 15, tick=0, ticks=ticks)
    legs = [{"amount": 10 ** 13, "hops": [(P1, USDC)], "pools": [P1]}]
    at0 = route_ticks(legs, COLL, {P1: st}, 0.0, (), GateParams())
    at10 = route_ticks(legs, COLL, {P1: st}, 0.10, (), GateParams())
    assert at0 is not None and at10 is not None and at10[P1] > at0[P1]
    assert legs_gas(legs, COLL, {P1: st}, [0.0, 0.10], (), GateParams()) > legs_gas(legs, COLL, {P1: st}, [0.0], (),
                                                                                    GateParams())
    assert route_ticks(legs, COLL, {P1: st}, 0.99, (), GateParams()) is None   # за окном — не исполнимо
