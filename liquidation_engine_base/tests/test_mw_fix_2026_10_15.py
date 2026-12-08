"""MW-FIX (15.10.2026) — дефекты ревью Moonwell R1–R10 (docs/2026-10_MOONWELL/2026-10-15_MW_REVIEW.md §5).

R1 полоса по кандидату раунда + overdraft; R2 резерв полос снайпер ↔ Moonwell ↔ SVR_SHOT; R3 запасная пара;
R4 пулы AERO/VVV/MORPHO/VIRTUAL/MAMO/rETH; R5 свой процент ставки; R6 досрочный разлок; R7 разбор раундов
между фазами прохода; R8 6 выстрелов на раунд; R9 `no_profit_route`; R10 начисление только по рынкам пары."""
from __future__ import annotations

import queue
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from eth_account import Account

import config
from analysis.moonwell_hf import EXP, AccountState, MarketState
from cache import operator_pool as op_pool
from workers import moonwell_shot as shot
from workers import moonwell_worker as mw
from workers import sniper_broadcast as sb
from workers import sniper_loop, svr_shot

BAL = 10 ** 16          # 0.01 ETH на полосу


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    shot._entries.clear()
    shot._skips.clear()
    svr_shot._shots.clear()
    monkeypatch.setattr(config, "MOONWELL_CONTRACT_ADDRESS", "0xCA3709983d581ac5DA87770E2d1bc4A43385CC11")
    monkeypatch.setattr(config, "MOONWELL_LANE_BY_CANDIDATE", True)
    monkeypatch.setattr(config, "MOONWELL_LANE_RESERVE", True)
    monkeypatch.setattr(sb, "_hot_loop", object())
    monkeypatch.setattr(shot.asyncio, "run_coroutine_threadsafe", lambda coro, _loop: coro.close())
    yield
    shot._entries.clear()
    svr_shot._shots.clear()


def _op(nonce=0, bal=BAL):
    acct = Account.create()
    op_pool.register(acct, nonce)
    op_pool.set_balance_wei(acct.address, bal)
    return acct


def _pl(est=50.0, gas=1_500_000):
    return {"repay": 1, "redeem": 1, "legs": [], "out": 1.0, "gas": gas, "gas_usd": 0.01, "est_usd": est}


def _sign(lanes, borrower, lane_idx, *, gas_limit=2_000_000, t_sends=None):
    with patch.object(shot, "_lanes", return_value=lanes):
        return shot._sign_series({"borrower": borrower, "pair": {"coll_sym": "WETH", "loan_sym": "USDC"},
                                  "hf": 0.99}, _pl(), b"\x00", gas_limit,
                                 t_sends or [time.time() + 5], "ocr2", 100, ("agg", 1), "head", lane_idx)


def _bor(i):
    return "0x" + f"{i:02x}" * 20


# ── R1 ───────────────────────────────────────────────────────────────────────

def test_r1_round_candidates_get_distinct_lanes():
    lanes = [_op(), _op(), _op(), _op()]
    ops = [_sign(lanes, _bor(i), i)[0]["operator"].address for i in range(3)]
    assert len(set(ops)) == 3                       # было: все три на lanes[0] (nonce n, n+1, n+2)


def test_r1_shared_lane_budget_never_overdrafts():
    lanes = [_op(), _op()]
    got = [e for i in range(4) for e in _sign(lanes, _bor(10 + i), i)]
    assert len(got) == 4
    for op in lanes:
        spent = sum(e["cost_wei"] for e in got if e["operator"] is op)
        assert spent <= BAL                         # сумма gas × maxFee ожидающих tx ≤ баланса полосы


def test_r1_skip_overdraft_when_every_lane_is_committed(monkeypatch):
    lane = _op(bal=int(2_000_000 * 0.02e9))       # хватает ровно на один выстрел с минимальной ставкой
    monkeypatch.setattr(config, "BASE_MIN_GAS_PRICE_WEI", int(0.005e9))
    monkeypatch.setattr(config, "GAS_TIP_FLOOR_WEI", int(0.002e9))
    first = _sign([lane], _bor(20), 0)
    assert first
    second = _sign([lane], _bor(21), 1)
    assert second == [] and shot._skips.get("overdraft") == 1


def test_r1_flag_off_is_previous_behaviour(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_LANE_BY_CANDIDATE", False)
    lanes = [_op(), _op()]
    ops = {_sign(lanes, _bor(30 + i), i)[0]["operator"].address for i in range(2)}
    assert ops == {lanes[0].address}


def test_r1_sent_shot_keeps_budget_for_hold_window():
    lane = _op()
    e = _sign([lane], _bor(40), 0)[0]
    e["status"], e["t_fired"] = "sent", time.time()
    assert shot._committed_wei(lane.address) == e["cost_wei"]
    e["t_fired"] = time.time() - 60
    assert shot._committed_wei(lane.address) == 0


# ── R2 ───────────────────────────────────────────────────────────────────────

def test_r2_sniper_avoids_lane_with_signed_moonwell_shot(monkeypatch, capsys):
    busy, idle = _op(), _op()
    _sign([busy], _bor(50), 0)
    assert shot.held_operator_addresses() == {busy.address.lower()}
    sniper_loop._lane_reserve_log_ts[0] = 0.0
    assert sniper_loop._lane_reserve([busy, idle]) == [idle]
    assert "avoid held=1/2 mw=1" in capsys.readouterr().out
    monkeypatch.setattr(config, "MOONWELL_LANE_RESERVE", False)
    sniper_loop._lane_reserve_log_ts[0] = 0.0
    assert sniper_loop._lane_reserve([busy, idle]) == [busy, idle]
    assert "would_avoid" in capsys.readouterr().out


def test_r2_sent_moonwell_shot_frees_the_lane():
    busy = _op()
    e = _sign([busy], _bor(51), 0)[0]
    e["status"] = "sent"
    assert shot.held_operator_addresses() == set()


def test_r2_moonwell_lanes_skip_svr_shot_lanes(monkeypatch):
    a, b = _op(), _op()
    adapter = SimpleNamespace(pool_operators=[a, b])
    monkeypatch.setattr("core.adapters.registry.get_adapter", lambda _n: adapter)
    monkeypatch.setattr(svr_shot, "held_operator_addresses", lambda: {a.address.lower()})
    assert shot._lanes() == [b]
    monkeypatch.setattr(svr_shot, "held_operator_addresses", lambda: {a.address.lower(), b.address.lower()})
    assert set(x.address for x in shot._lanes()) == {a.address, b.address}     # все заняты — как есть


# ── R3 / R9 ──────────────────────────────────────────────────────────────────

def _book():
    return SimpleNamespace(_lock=threading.Lock(), markets={}, liquidation_incentive=int(1.08 * EXP))


def test_r3_no_route_falls_back_to_next_pair(monkeypatch):
    monkeypatch.setattr(config, "moonwell_mode", lambda: "shadow")
    best = {"coll_sym": "AERO", "loan_sym": "USDC", "m_loan": "l", "m_coll": "a", "p_loan": EXP * 10 ** 12}
    alt = {"coll_sym": "WETH", "loan_sym": "USDC", "m_loan": "l", "m_coll": "w", "p_loan": EXP * 10 ** 12}

    def fake_plan(pair, _m):
        if pair is best:
            raise shot.NoRoute("нет маршрута AERO→USDC", "no_route")
        return _pl()
    monkeypatch.setattr(shot, "plan", fake_plan)
    monkeypatch.setattr(shot, "encode_liquidate", lambda *a, **k: b"")
    got = shot.arm({"borrower": _bor(60), "pair": best, "alts": [alt], "hf": 0.9}, _book(), kind="ocr2",
                   t_sends=[time.time() + 5], ts_target=1, n_target=1)
    assert got and got[0]["pair"] is alt
    monkeypatch.setattr(config, "MOONWELL_PAIR_FALLBACK", False)
    assert shot.arm({"borrower": _bor(61), "pair": best, "alts": [alt], "hf": 0.9}, _book(), kind="ocr2",
                    t_sends=[time.time() + 5], ts_target=1, n_target=1) == []


def test_r9_paths_without_profit_are_no_profit_route(monkeypatch):
    ml = MarketState(m="l", underlying="0x1", symbol="USDC", decimals=6)
    mc = MarketState(m="c", underlying="0x2", symbol="AERO")
    pair = {"m_loan": "l", "m_coll": "c", "coll_sym": "AERO", "loan_sym": "USDC", "p_loan": EXP * 10 ** 12,
            "quote": {"repay": 10 ** 6, "redeem": 10 ** 18}}
    for paths, reason in ((2, "no_profit_route"), (0, "no_route")):
        monkeypatch.setattr("core.adapters.morpho_v5_router.plan_split",
                            lambda *a, _p=paths, **k: {"seized": 0, "paths": _p, "legs": [], "out": 0, "gas": 0})
        with pytest.raises(shot.NoRoute) as ex:
            shot.plan(pair, {"l": ml, "c": mc}, get_state=lambda *_: None, gas_gwei=0.01, eth_usd=2000.0)
        assert ex.value.reason == reason


def test_r3_rank_pairs_orders_all_pairs_by_gross():
    usdc = MarketState(m="u", symbol="USDC", decimals=6, cf=8 * EXP // 10, price=10 ** 30, exchange_rate=EXP, borrow_index=EXP,
                       cash=10 ** 15)
    weth = MarketState(m="w", symbol="WETH", cf=8 * EXP // 10, price=2000 * EXP, exchange_rate=EXP, cash=10 ** 22)
    aero = MarketState(m="a", symbol="AERO", cf=6 * EXP // 10, price=EXP, exchange_rate=EXP, cash=10 ** 24)
    acc = AccountState(a="x", assets_in=("u", "w", "a"), m_balance={"w": 10 ** 18, "a": 5000 * EXP},
                       borrow={"u": 5000 * 10 ** 6}, borrow_index_at={"u": EXP})
    r = shot.rank_pairs(acc, {"u": usdc, "w": weth, "a": aero}, close_factor=EXP // 2,
                        liquidation_incentive=int(1.08 * EXP), ts=0, excluded_loan=frozenset())
    assert len(r) == 2 and r[0]["gross_usd"] >= r[1]["gross_usd"]
    assert shot.pick_pair(acc, {"u": usdc, "w": weth, "a": aero}, close_factor=EXP // 2,
                          liquidation_incentive=int(1.08 * EXP), ts=0, excluded_loan=frozenset()) == r[0]


# ── R4 ───────────────────────────────────────────────────────────────────────

def test_r4_moonwell_pools_are_routable_and_capped_per_pair():
    from core.adapters import morpho_v5_router as router
    from core.adapters import v5_pools
    assert config.MOONWELL_V5_POOLS
    for p in v5_pools.V5_POOLS_MOONWELL:
        assert p in v5_pools.V5_POOLS
        assert config.token_address(p["t0"]) and config.token_address(p["t1"])
        assert len(v5_pools.pools_for_pair(p["t0"], p["t1"])) <= 3
    for coll, loan in (("USDC", "AERO"), ("AERO", "USDC"), ("cbBTC", "AERO"), ("VVV", "USDC"),
                       ("MORPHO", "WETH"), ("VIRTUAL", "USDC"), ("rETH", "USDC")):
        assert router.has_route(coll, loan), (coll, loan)
    # Morpho-периметр: ни одного нового символа среди залогов/долгов Morpho
    assert not set(config.V5_EXTRA_TOKENS) & set(config.COLLATERAL_BY_SYMBOL)


# ── R5 ───────────────────────────────────────────────────────────────────────

def test_r5_moonwell_tip_pct_overrides_global(monkeypatch):
    from cache import gas_cache
    monkeypatch.setattr("cache.price_cache.get_price", lambda _s: 2000.0)
    monkeypatch.setattr(config, "GAS_TIP_MAX_WEI", int(1000e9))
    base = gas_cache.get_fire_tip_wei(100.0, 2_000_000, race=True, expected_gas=1_000_000)
    dbl = gas_cache.get_fire_tip_wei(100.0, 2_000_000, race=True, expected_gas=1_000_000,
                                     tip_pct=2 * config.GAS_TIP_PROFIT_PCT)
    assert dbl == pytest.approx(2 * base, rel=1e-6)
    assert gas_cache.get_fire_tip_wei(100.0, 2_000_000, race=True, expected_gas=1_000_000, tip_pct=None) == base


# ── R6 ───────────────────────────────────────────────────────────────────────

def _mw_book(price, head=100):
    return SimpleNamespace(_lock=threading.Lock(), markets_block=head,
                           markets={"m": MarketState(m="m", price=price)})


def test_r6_early_unlock_fires_signed_shot_now(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_EARLY_UNLOCK", True)
    book, state = _mw_book(100 * EXP), mw.WorkerState()
    mw._watch_early(book, state, "b1", 105, {"m": 90 * EXP}, {"m"})
    calls = []
    monkeypatch.setattr(shot, "fire_now", lambda b, n: calls.append((b, n)) or 1)
    mw._early_unlock(book, state)
    assert calls == []                                  # цена ещё старая
    book.markets["m"].price = 90 * EXP                  # чужой updatePriceEarlyAndLiquidate
    state.round_armed["b1"] = 110
    mw._early_unlock(book, state)
    assert calls == [("b1", 105)] and "b1" not in state.round_pending
    assert state.round_armed["b1"] == 110               # выстрел ушёл — реактив не нужен


def test_r6_without_signed_shot_unsuppresses_reactive(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_EARLY_UNLOCK", True)
    book, state = _mw_book(100 * EXP), mw.WorkerState()
    mw._watch_early(book, state, "b2", 105, {"m": 90 * EXP}, {"m"})
    state.round_armed["b2"] = 110
    book.markets["m"].price = 90 * EXP
    monkeypatch.setattr(shot, "fire_now", lambda b, n: 0)
    mw._early_unlock(book, state)
    assert "b2" not in state.round_armed


def test_r6_watch_ends_at_n_star(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_EARLY_UNLOCK", True)
    book, state = _mw_book(100 * EXP), mw.WorkerState()
    mw._watch_early(book, state, "b3", 105, {"m": 90 * EXP}, {"m"})
    book.markets_block, book.markets["m"].price = 105, 90 * EXP
    monkeypatch.setattr(shot, "fire_now", lambda b, n: pytest.fail("в N* — штатный путь"))
    mw._early_unlock(book, state)
    assert state.round_pending == {}


def test_r6_fire_now_moves_t_send_of_signed_shot():
    lane = _op()
    e = _sign([lane], _bor(70), 0, t_sends=[time.time() + 8])[0]
    assert shot.fire_now(_bor(70), 100) == 1
    assert e["t_send"] <= time.time() and e["early"]
    assert shot.fire_now(_bor(70), 999) == 0            # другой N* — не трогаем


# ── R7 ───────────────────────────────────────────────────────────────────────

def test_r7_rounds_drained_between_pass_phases(monkeypatch):
    order = []

    class Book:
        dirty = ["x"]
        accounts: dict = {}

        def tick(self, _):
            return 10, 20

        def log_filter(self):
            return {}

        def apply_log(self, _):
            pass

        def refresh(self, *_):
            order.append("refresh")

        def tiers(self):
            return {"hot": []}

    def reader(*_):
        mw._rounds.put_nowait({"x": 1})                 # раунд пришёл посреди прохода
        mw._round_ready.set()
        return []

    monkeypatch.setattr(mw, "_arm_round", lambda *a, **k: order.append("arm"))
    monkeypatch.setattr(mw, "_reactive", lambda *a, **k: None)
    monkeypatch.setattr(mw.mwtg, "on_tick", lambda *a: None)
    monkeypatch.setattr(config, "MOONWELL_CATCHUP_BATCHES", 1)
    state = mw.WorkerState(last_log_block=9, last_hot=time.time(), last_full=time.time())
    mw.run_once(Book(), None, state=state, log_reader=reader)
    assert order[:2] == ["arm", "refresh"]              # раунд разобран до refresh, а не через проход
    while not mw._rounds.empty():
        mw._rounds.get_nowait()


# ── R8 ───────────────────────────────────────────────────────────────────────

def test_r8_six_shots_per_round_default():
    assert config.MOONWELL_MAX_SHOTS_PER_ROUND == 6


# ── R10 ──────────────────────────────────────────────────────────────────────

def test_r10_round_candidate_kept_when_only_non_pair_accrual_makes_applied_shortfall():
    """Долг «other» с высокой ставкой и старым начислением: все рынки вперёд → applied shortfall (было:
    кандидат исключён); контракт начисляет только пару → applied 0, pending > 0 → кандидат."""
    coll = MarketState(m="coll", cf=EXP // 2, price=EXP, exchange_rate=EXP)
    loan = MarketState(m="loan", price=EXP, exchange_rate=EXP, borrow_index=EXP)
    other = MarketState(m="other", price=EXP, exchange_rate=EXP, borrow_index=EXP, borrow_rate=EXP // 10,
                        accrual_ts=0, total_borrows=10 ** 30)
    markets = {"coll": coll, "loan": loan, "other": other}
    acc = AccountState(a="b", assets_in=("coll", "loan", "other"), m_balance={"coll": 100 * EXP},
                       borrow={"loan": 30 * EXP, "other": 15 * EXP}, borrow_index_at={"loan": EXP, "other": EXP})
    pair = {"gross_usd": 5, "m_loan": "loan", "m_coll": "coll"}
    from analysis.moonwell_hf import liquidity
    assert liquidity(acc, markets, accrue=acc.assets_in, ts=7)[1] > 0          # всё вперёд: «уже в shortfall»
    assert shot.shortfall_at(acc, markets, ts=7, pair=pair) == 0              # как контракт: нет
    with patch("workers.moonwell_worker._snapshot", return_value=({"b": acc}, markets, EXP // 2, EXP)), \
         patch("workers.moonwell_shot.rank_pairs", return_value=[pair]):
        got = mw._candidates(SimpleNamespace(), ts=7, prices={"coll": 8 * EXP // 10}, round_markets={"coll"})
    assert [c["borrower"] for c in got] == ["b"]


def test_r1_unknown_balance_lane_is_fail_open_fallback():
    """Кэш балансов пуст (сразу после старта): 2-й кандидат на единственной полосе не теряется в `overdraft`."""
    lane = Account.create()
    op_pool.register(lane, 0)
    op_pool._balances.pop(lane.address.lower(), None)
    assert _sign([lane], _bor(80), 0) and _sign([lane], _bor(81), 1)
    assert not shot._skips.get("overdraft")
