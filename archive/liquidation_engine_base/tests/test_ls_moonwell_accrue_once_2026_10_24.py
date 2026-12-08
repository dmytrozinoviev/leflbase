"""LS (24.10, le-base без кредитов CPU Lightsail): реактивный путь Moonwell начислял рынки на каждый счёт
(~1.9k × рынки × dataclasses.replace ≈ 10% CPU). Теперь — один раз за тик; shortfall обязан совпасть до единицы.
"""
import random

from analysis.moonwell_hf import AccountState, MarketState
from workers import moonwell_shot as shot

EXP = 10 ** 18


def _market(m, rnd):
    return MarketState(m=m, symbol=m.upper(), cf=rnd.randint(5, 85) * 10 ** 16, price=rnd.randint(1, 5000) * 10 ** 18,
                       exchange_rate=rnd.randint(2, 3) * 10 ** 16 + rnd.randint(0, 10 ** 15),
                       borrow_index=EXP + rnd.randint(0, 10 ** 17), accrual_ts=1_000,
                       borrow_rate=rnd.randint(0, 10 ** 10), total_borrows=rnd.randint(10 ** 20, 10 ** 24),
                       total_reserves=rnd.randint(0, 10 ** 21), reserve_factor=rnd.randint(0, 30) * 10 ** 16,
                       cash=rnd.randint(0, 10 ** 24), total_supply=rnd.randint(10 ** 22, 10 ** 26))


def test_accrue_once_per_tick_equals_per_account_accrual():
    rnd = random.Random(2410)
    markets = {m: _market(m, rnd) for m in ("weth", "usdc", "cbeth", "aero", "dai")}
    names = list(markets)
    ts = 1_000 + 3_600
    accrued = {m: mk.accrued(ts) for m, mk in markets.items()}
    n_nonzero = 0
    for i in range(400):
        ins = tuple(rnd.sample(names, rnd.randint(1, 4)))
        acc = AccountState(a=f"0x{i:040x}", assets_in=ins,
                           m_balance={m: rnd.randint(0, 10 ** 12) for m in ins},
                           borrow={m: rnd.randint(0, 10 ** 22) for m in ins if rnd.random() < 0.6},
                           borrow_index_at={m: markets[m].borrow_index for m in ins})
        old = shot.shortfall_at(acc, markets, ts=ts)
        assert shot.shortfall_at(acc, accrued, ts=0) == old
        n_nonzero += old > 0
    assert n_nonzero > 20                     # сверка покрывает и позиции под водой


def test_market_missing_still_raises_keyerror():
    acc = AccountState(a="0x1", assets_in=("ghost",), borrow={"ghost": 1})
    try:
        shot.shortfall_at(acc, {}, ts=0)
    except KeyError:
        return
    raise AssertionError("ожидали KeyError — _reactive пропускает такой счёт")
