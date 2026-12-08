"""MW-RQ (27.10.2026): платный выстрел Moonwell опаздывал на кадр/блок — разбор 26.10 23:05 AERO 0xeb2751d5.

1. Раунд из хука ставился только между фазами прохода воркера (getLogs/refresh): приём кадра → [MW] OCR2
   p50 0.62 с, p90 2.65 с (685 раундов), AERO +806 мс. Теперь свой поток раундов (MOONWELL_ROUND_THREAD).
2. Ставка платного — свой процент MOONWELL_PAID_TIP_PCT (конкурент 0xcbE8B450 отдаёт 63–70% приза).
3. Строка раунда несёт q= (очередь), arm= (постановка), fb=idx<k>+<мс> (кадр transmit → постановка).
"""

from __future__ import annotations

import queue
import threading
import time
from unittest.mock import patch

import pytest
from eth_account import Account

import config
import services.flashblocks_feed as fb
from cache import gas_cache
from cache import operator_pool as op_pool
from services.moonwell_feeds import ANSWER_UPDATED_TOPIC
from workers import moonwell_shot as shot
from workers import moonwell_worker as mw
from workers import sniper_broadcast as sb


def _clear():
    while True:
        try:
            mw._rounds.get_nowait()
        except queue.Empty:
            break
    mw._round_keys.clear()
    mw._ocr2_aggs.clear()
    mw._round_ready.clear()


@pytest.fixture(autouse=True)
def _clean():
    _clear()
    yield
    _clear()


_AGG = "0x" + "ab" * 20


def _log(upd=1793055947, src=None):
    log = {"address": _AGG,
           "topics": [ANSWER_UPDATED_TOPIC,
                      "0x" + (10 ** 8).to_bytes(32, "big").hex(), "0x" + (7).to_bytes(32, "big").hex()],
           "data": "0x" + upd.to_bytes(32, "big").hex(), "blockNumber": hex(53133300),
           "transactionHash": "0x" + "cd" * 32}
    if src:
        log["_src"] = src
    return log


# ── 3. метки ─────────────────────────────────────────────────────────────────

def test_hook_stamps_enqueue_time():
    mw._ocr2_aggs.add(_AGG)
    with patch.object(config, "moonwell_mode", lambda: "live"):
        t0 = time.time()
        mw.on_preconf_answer(_log())
    got = mw._rounds.get_nowait()
    assert t0 <= got["_mw_enq"] <= time.time()


def test_feed_passes_frame_recv_and_index_only_for_stream():
    seen = []
    with patch.object(config, "moonwell_mode", lambda: "live"), \
         patch.object(mw, "on_preconf_answer", seen.append), \
         patch.object(fb, "_frame_recv_t", [1234.5]), \
         patch.object(fb, "_frame_meta", [(53133300, 5, None)]), \
         patch.object(fb, "_is_duplicate", lambda _k: False):
        fb._handle_answer_updated(_log(src="stream"), {})
        fb._handle_answer_updated(_log(), {})
    assert seen[0]["_fb_recv"] == 1234.5 and seen[0]["_fb_idx"] == 5
    assert "_fb_recv" not in seen[1]                  # опрос: кадра нет — метки не врут


def test_round_timing_format():
    now = time.time()
    s = mw._round_timing({"_mw_enq": now - 0.012, "_fb_recv": now - 0.033, "_fb_idx": 5}, now)
    assert " q=12ms" in s and " arm=" in s and " fb=idx5+33ms" in s
    assert mw._round_timing({}, now).strip().startswith("arm=")   # опрос/тест — без q/fb


# ── 1. поток раундов ─────────────────────────────────────────────────────────

def test_round_thread_arms_without_waiting_for_pass(monkeypatch):
    armed = []
    monkeypatch.setattr(mw, "_arm_round", lambda _b, _f, log, state=None: armed.append((time.time(), log)))
    stop = threading.Event()
    th = threading.Thread(target=mw._round_loop, args=(None, None, mw.WorkerState(), stop), daemon=True)
    th.start()
    try:
        t0 = time.time()
        mw._rounds.put_nowait({"x": 1})
        mw._round_ready.set()
        for _ in range(100):
            if armed:
                break
            time.sleep(0.005)
        assert armed and armed[0][0] - t0 < 0.2       # было: ждал фазу прохода (p50 0.62 с)
    finally:
        stop.set()
        th.join(2.0)
    assert not th.is_alive()                          # стоп воркера гасит поток раундов


def test_drain_keeps_round_that_arrives_during_drain(monkeypatch):
    armed = []

    def arm(_b, _f, log, state=None):
        armed.append(log)
        if len(armed) == 1:                           # второй раунд пришёл посреди разбора первого
            mw._rounds.put_nowait({"n": 2})
            mw._round_ready.set()

    monkeypatch.setattr(mw, "_arm_round", arm)
    mw._rounds.put_nowait({"n": 1})
    mw._round_ready.set()
    mw._drain_rounds(None, None, mw.WorkerState())
    assert [a["n"] for a in armed] == [1, 2]
    assert mw._rounds.empty()


def test_flag_default_on():
    assert config.MOONWELL_ROUND_THREAD is True


# ── 2. ставка платного ───────────────────────────────────────────────────────

@pytest.fixture
def _signing(monkeypatch):
    shot._entries.clear()
    shot._skips.clear()
    monkeypatch.setattr(config, "MOONWELL_CONTRACT_ADDRESS", "0xCA3709983d581ac5DA87770E2d1bc4A43385CC11")
    monkeypatch.setattr(sb, "_hot_loop", object())
    monkeypatch.setattr(shot.asyncio, "run_coroutine_threadsafe", lambda coro, _loop: coro.close())
    acct = Account.create()
    op_pool.register(acct, 0)
    op_pool.set_balance_wei(acct.address, 10 ** 17)
    got = []
    real = gas_cache.get_fire_fee_params_wei

    def fees(*a, **k):
        got.append(k.get("tip_pct"))
        return real(*a, **k)

    monkeypatch.setattr(gas_cache, "get_fire_fee_params_wei", fees)
    yield acct, got
    shot._entries.clear()


def _sign(acct, kind, borrower):
    pl = {"repay": 1, "redeem": 1, "legs": [], "out": 1.0, "gas": 2_000_000, "gas_usd": 0.01, "est_usd": 7.7}
    with patch.object(shot, "_lanes", return_value=[acct]):
        return shot._sign_series({"borrower": borrower, "pair": {"coll_sym": "AERO", "loan_sym": "USDC"},
                                  "hf": 0.99}, pl, b"\x00", 3_000_000, [time.time()], kind, 100,
                                 ("agg", 1), "head")


def test_paid_uses_paid_tip_pct(monkeypatch, _signing):
    acct, got = _signing
    monkeypatch.setattr(config, "MOONWELL_PAID_TIP_PCT", 0.7)
    monkeypatch.setattr(config, "MOONWELL_TIP_PROFIT_PCT", None)
    assert _sign(acct, "paid", "0x" + "71" * 20)
    assert _sign(acct, "ocr2", "0x" + "72" * 20)
    assert got == [0.7, None]                         # обычный выстрел — как было


def test_paid_tip_pct_unset_falls_back(monkeypatch, _signing):
    acct, got = _signing
    monkeypatch.setattr(config, "MOONWELL_PAID_TIP_PCT", None)
    monkeypatch.setattr(config, "MOONWELL_TIP_PROFIT_PCT", 0.2)
    assert _sign(acct, "paid", "0x" + "73" * 20)
    assert got == [0.2]


# ── MW-RQ2: ноги платного по ставке гонки ────────────────────────────────────

def _plan(gas, legs, est):
    return {"repay": 1, "redeem": 1, "legs": [{}] * legs, "out": 1.0, "gas": gas, "gas_usd": 0.01, "est_usd": est}


@pytest.fixture
def _race(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_PAID_LEG_RACE", True)
    monkeypatch.setattr(config, "MOONWELL_PAID_LEG_RACE_MAX_LOSS", 0.10)
    monkeypatch.setattr(config, "MOONWELL_PAID_TIP_PCT", 0.7)
    monkeypatch.setattr(shot, "_eth_usd", lambda _m: 2628.0)


def test_race_legs_take_fewer_gas_plan(monkeypatch, _race):
    """AERO 26.10: 3 ноги 2.85M+250k → 1 нога; ставка на газ растёт при той же доле."""
    seen = {}

    def alt(_pair, _m, leg_gwei=0.0):
        seen["leg_gwei"] = leg_gwei
        return _plan(2_050_000, 1, 7.40)

    monkeypatch.setattr(shot, "plan", alt)
    pl = shot._paid_race_legs(_plan(3_100_000, 3, 7.70), {}, {}, "0x" + "aa" * 20, 250_000)
    assert 0.6 < seen["leg_gwei"] < 0.7                 # 0.7 × $7.70 / 3.1M газа ≈ 0.66 gwei
    assert pl["gas"] == 2_300_000 and len(pl["legs"]) == 1
    assert shot._paid_tip_gwei(pl["est_usd"], pl["gas"], 2628.0) > 0.66


def test_race_legs_keep_base_when_estimate_drops_too_much(monkeypatch, _race):
    monkeypatch.setattr(shot, "plan", lambda *_a, **_k: _plan(1_500_000, 1, 5.0))   # −35% оценки
    base = _plan(3_100_000, 3, 7.70)
    assert shot._paid_race_legs(base, {}, {}, "0x" + "ab" * 20, 250_000) is base


def test_race_legs_off_or_no_legs_is_noop(monkeypatch, _race):
    monkeypatch.setattr(shot, "plan", lambda *_a, **_k: pytest.fail("второй план не нужен"))
    one = _plan(2_000_000, 0, 7.0)
    assert shot._paid_race_legs(one, {}, {}, "0x" + "ac" * 20, 250_000) is one
    monkeypatch.setattr(config, "MOONWELL_PAID_LEG_RACE", False)
    base = _plan(3_100_000, 3, 7.70)
    assert shot._paid_race_legs(base, {}, {}, "0x" + "ad" * 20, 250_000) is base


def test_plan_prices_legs_at_race_gwei_despite_excl_gas(monkeypatch):
    from core.adapters import morpho_v5_router as router
    from types import SimpleNamespace as NS
    got = []

    def split(_c, _l, redeem, _r, per_unit, *_a, **_k):
        got.append(per_unit)
        return {"seized": redeem, "out": float(redeem), "legs": [{}], "gas": 400_000, "paths": 1}

    monkeypatch.setattr(router, "plan_split", split)
    monkeypatch.setattr(config, "PROFIT_GATE_EXCL_GAS", True)
    monkeypatch.setattr(config, "MOONWELL_ROUTER_EXCL_GAS", True)
    mk = {"L": NS(underlying="0x" + "01" * 20), "C": NS(underlying="0x" + "02" * 20)}
    pair = {"m_loan": "L", "m_coll": "C", "quote": {"repay": 10 ** 6, "redeem": 10 ** 18},
            "p_loan": 10 ** 30, "coll_sym": "AERO", "loan_sym": "USDC", "n_assets": 2}
    kw = dict(get_state=lambda *_: None, get_ticks=None, gas_gwei=0.005, eth_usd=2628.0)
    shot.plan(pair, mk, **kw)
    shot.plan(pair, mk, leg_gwei=0.66, **kw)
    assert got[0] == 0.0 and got[1] > 0                 # база — бесплатно (MWRV2), гонка — по ставке


# ── MW-RQ3: рынки начислены один раз за раунд ────────────────────────────────

def _book_synth(n=2000, seed=7):
    import random
    from analysis.moonwell_hf import EXP, AccountState, MarketState
    rnd = random.Random(seed)
    mk = {}
    for i in range(8):
        m = "0x" + f"{i + 1:02x}" * 20
        mk[m] = MarketState(m=m, symbol=f"T{i}", decimals=18, cf=(5 + i % 3) * EXP // 10, price=(i + 1) * EXP,
                            exchange_rate=2 * 10 ** 26, borrow_index=EXP, accrual_ts=1_000,
                            borrow_rate=10 ** 9, total_borrows=10 ** 24, total_reserves=10 ** 21,
                            reserve_factor=EXP // 10, cash=10 ** 24,
                            total_supply=(2 * 10 ** 24 - 10 ** 21) * EXP // (2 * 10 ** 26))   # курс согласован
    ms = list(mk)
    accs = {}
    for j in range(n):
        a = "0x" + f"{j:040x}"
        ins = tuple(rnd.sample(ms, rnd.randint(1, 5)))
        bal = {m: rnd.randint(1, 10 ** 12) for m in ins}
        bor = {ins[-1]: int(sum(bal[m] * 2 * 10 ** 8 * mk[m].cf // EXP * mk[m].price // EXP for m in ins[:-1] or ins)
                            / mk[ins[-1]].price * EXP * (rnd.uniform(0.9, 1.05) if rnd.random() < 0.15 else rnd.uniform(0.1, 0.7)))}
        accs[a] = AccountState(a=a, assets_in=ins, m_balance=bal, borrow=bor, borrow_index_at={ins[-1]: EXP})
    return SimpleNamespace(_lock=threading.RLock(), accounts=accs, markets=mk, close_factor=EXP // 2,
                           liquidation_incentive=108 * EXP // 100)


from types import SimpleNamespace  # noqa: E402


def test_candidates_same_as_per_account_accrual(monkeypatch):
    from analysis import moonwell_hf as mh
    book = _book_synth(600)
    m0 = next(iter(book.markets))
    prices = {m0: book.markets[m0].price * 110 // 100}
    kw = dict(ts=50_000, prices=prices, round_markets={m0})
    fast = mw._candidates(book, **kw)
    real_hf = mh.hf

    def hf_old(acc, markets, **k):                      # как было: начисление по каждому счёту
        return real_hf(acc, book.markets, prices=k.get("prices"), accrue=acc.assets_in, ts=kw["ts"])

    monkeypatch.setattr(mw, "hf", hf_old)
    slow = mw._candidates(book, **kw)
    assert fast and [(c["borrower"], c["hf"]) for c in fast] == [(c["borrower"], c["hf"]) for c in slow]


def test_candidates_round_is_fast():
    book = _book_synth(2000)
    m0 = next(iter(book.markets))
    t0 = time.perf_counter()
    mw._candidates(book, ts=50_000, prices={m0: book.markets[m0].price}, round_markets={m0})
    assert time.perf_counter() - t0 < 0.15


# ── MW-RQ3: раунд по снимку прохода (счета у границы) ────────────────────────

@pytest.fixture
def _near_env(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_REACTIVE", True)
    monkeypatch.setattr(config, "MOONWELL_ROUND_NEAR", True)
    monkeypatch.setattr(config, "MOONWELL_ROUND_NEAR_MAX_AGE_SEC", 60.0)
    monkeypatch.setattr(config, "MOONWELL_STANDING_RETRY_SEC", 0.0)
    monkeypatch.setattr(config, "MOONWELL_STANDING_ON_LIQ", False)
    monkeypatch.setattr(mw, "_near", None)
    book = _book_synth(1500, seed=11)
    for i, acc in enumerate(book.accounts.values()):
        acc.block = 100 + i % 3
    book.markets_block = 102
    mw._reactive(book, mw.WorkerState(), ts=49_990, now=100.0)   # проход: снимок (блок, hf)
    assert mw._near is not None and len(mw._near[1]) == len(book.accounts)
    return book


def _round(book, factor, scan=None, monkeypatch=None):
    m0 = next(iter(book.markets))
    prices = {m0: book.markets[m0].price * factor[0] // factor[1]}
    return mw._candidates(book, ts=50_000, prices=prices, round_markets={m0}, scan=scan)


def _ids(c):
    return [(x["borrower"], x["hf"]) for x in c]


def test_near_same_candidates_as_full_scan(monkeypatch, _near_env):
    book = _near_env
    for f in ((99, 100), (103, 100), (105, 100)):
        sc = {}
        near = _round(book, f, sc)
        assert sc["mode"] == "near" and sc["n"] < sc["total"] / 3     # считаем малую часть книги
        monkeypatch.setattr(config, "MOONWELL_ROUND_NEAR", False)
        full = _round(book, f)
        monkeypatch.setattr(config, "MOONWELL_ROUND_NEAR", True)
        assert _ids(near) == _ids(full)
    assert _ids(_round(book, (103, 100)))                          # кандидаты вообще есть


def test_near_big_move_widens_to_whole_book(monkeypatch, _near_env):
    book = _near_env
    sc = {}
    near = _round(book, (160, 100), sc)                             # +60%: порог растёт, считаем больше
    monkeypatch.setattr(config, "MOONWELL_ROUND_NEAR", False)
    assert sc["n"] > 0 and _ids(near) == _ids(_round(book, (160, 100)))


def test_near_refreshed_account_is_always_evaluated(monkeypatch, _near_env):
    """Счёт далеко от границы на проходе (долг в m0), затем refresh (новый блок) подвёл его к границе — раунд обязан его взять."""
    book = _near_env
    m0 = next(iter(book.markets))
    hf_pass = {b: rec[1] for b, rec in mw._near[1].items()}
    acc = next(a for b, a in book.accounts.items()
               if m0 in a.borrow and hf_pass[b] > 2.0)
    debt_m = next(iter(acc.borrow))
    base = acc.borrow[debt_m]
    acc.block = 999
    monkeypatch.setattr(config, "MOONWELL_ROUND_NEAR", False)
    for k in range(100, 600):                       # подобрать долг: полный перебор берёт счёт в раунде +3%
        acc.borrow[debt_m] = base * k // 100
        if acc.a in {c["borrower"] for c in _round(book, (103, 100))}:
            break
    else:
        pytest.skip("синтетика не дала перехода")
    full = _round(book, (103, 100))
    monkeypatch.setattr(config, "MOONWELL_ROUND_NEAR", True)
    assert _ids(_round(book, (103, 100))) == _ids(full)


def test_near_stale_snapshot_is_full_scan(monkeypatch, _near_env):
    book = _near_env
    monkeypatch.setattr(mw, "_near", (mw._near[0] - 61, mw._near[1], mw._near[2]))
    sc = {}
    _round(book, (99, 100), sc)
    assert sc["mode"] == "full" and sc["n"] > 0


def test_near_threshold_bound():
    from analysis.moonwell_hf import MarketState
    mk = {"a": MarketState(m="a", price=100, cf=5), "b": MarketState(m="b", price=10, cf=5)}
    snap = {"a": (100, 5), "b": (10, 5)}
    assert mw._near_threshold(mk, {}, snap) == pytest.approx(mw._HF_PREFILTER * 1.002)
    assert mw._near_threshold(mk, {"a": 90}, snap) == pytest.approx(mw._HF_PREFILTER * (100 / 90) ** 2 * 1.002)
    assert mw._near_threshold(mk, {}, {"a": (100, 5)}) == float("inf")   # рынок без снимка
