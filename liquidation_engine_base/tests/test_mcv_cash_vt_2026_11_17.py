"""MCV 17.11.2026: Moonwell — стоящие validity tx на пополнение сухого рынка залога (workers/mw_cash_vt.py)."""
from __future__ import annotations

from types import SimpleNamespace

import config
from analysis.moonwell_hf import AccountState, MarketState
from workers import mw_cash_vt as mcv

VIRTUAL = "0x0b3e328455c4059eeb9e3f84b5543f74e24e7e1b"
M_VIRTUAL = "0xde8df9d942d78ede3ca06e60712582f79cfffc64"
M_USDC = "0xedc817a28e8b93b03976fbd4a3ddbc9f7d176c22"
USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
BORROWER = "0xaab6733c6ce3cb200bbbd73e5982aad93bac68b6"
LANE = "0xb0a907ab3d98675a4a1eadf72774ec58c7024745"
KEY8 = "0x5f127c0c73950ead6fd915bf36186bf2e636fa83"
KEY9 = "0x87f90c68144f7cc3b106203dfa148d46cf57ce9d"

import pytest


@pytest.fixture(autouse=True)
def _fresh_state():
    mcv._scan_cache.update(t=0.0, res=None)
    mcv._LANES.clear()
    mcv._scanner.update(alive=False, n=0, sec=0.0, wake_lanes=False)
    yield
    mcv._scan_cache.update(t=0.0, res=None)
    mcv._LANES.clear()
    mcv._scanner.update(alive=False, n=0, sec=0.0, wake_lanes=False)


def test_account_borrows_slot_matches_chain_probe():
    """17.11: eth_getStorageAt(mUSDC, keccak(aab6…, 16)) = 415265483 = principal (подмена слота меняла
    borrowBalanceStored). Ключ — стандартный mapping: keccak(pad(addr) ‖ pad(slot))."""
    from eth_utils import keccak
    want = int.from_bytes(keccak(bytes.fromhex(BORROWER[2:].rjust(64, "0") + "10".rjust(64, "0"))), "big")
    assert mcv.map_slot(BORROWER, mcv.ACCOUNT_BORROWS_SLOT) == want


def test_cash_slot_known_and_unknown_tokens():
    assert mcv.cash_slot(VIRTUAL, M_VIRTUAL) == mcv.map_slot(M_VIRTUAL, 5)
    assert mcv.cash_slot(USDC.upper().replace("0X", "0x"), M_USDC) == mcv.map_slot(M_USDC, 9)
    assert mcv.cash_slot("0xedfa23602d0ec14714057867a78d01e94176bea0", "0x" + "11" * 20) is None   # wrsETH


def test_predicates_cash_guard_and_window():
    ps = mcv.predicates(VIRTUAL, M_VIRTUAL, 10**21, M_USDC, BORROWER, 415265483, 58377700)
    cash, guard, blk = ps
    assert cash["type"] == "storage" and cash["params"]["address"] == VIRTUAL
    assert cash["params"]["op"] == ">=" and int(cash["params"]["value"], 16) == 10**21
    assert int(cash["params"]["mask"], 16) == (1 << 255) - 1          # FiatToken: бит 255 — blacklist
    assert int(cash["params"]["slot"], 16) == mcv.map_slot(M_VIRTUAL, 5)
    assert guard["params"]["address"] == M_USDC and guard["params"]["op"] == "="     # "=" — как в пробе VTG-P
    assert int(guard["params"]["value"], 16) == 415265483
    assert int(guard["params"]["slot"], 16) == mcv.map_slot(BORROWER, 16)
    assert blk == {"type": "block_number", "params": {"op": "<=", "value": hex(58377700)}}


def test_order_chain_top_by_value_then_need_asc():
    items = [{"value": v, "need": n} for v, n in ((29, 900), (28, 800), (5, 10), (16, 300), (1, 1))]
    ch = mcv.order_chain(items, 3)
    assert [it["value"] for it in ch] == [16, 28, 29]                 # топ-3 по оценке, nonce — по нужному кэшу ↑


def test_enabled_needs_flag_lane_and_free_lane(monkeypatch):
    monkeypatch.setattr(config, "MW_CV_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "MW_CV_LANE", LANE, raising=False)
    monkeypatch.setattr(config, "MW_CV_PINNED", "", raising=False)
    monkeypatch.setattr(config, "MOONWELL_CONTRACT_ADDRESS", "0x" + "fb" * 20, raising=False)
    monkeypatch.setattr(config, "moonwell_mode", lambda: "live")
    monkeypatch.setattr(config, "MW_VT_LANE", "0x" + "3f" * 20, raising=False)
    monkeypatch.setattr(config, "MOONWELL_OWN_LANES", ("0x" + "1c" * 20,), raising=False)
    from services import base_time as bt
    monkeypatch.setattr(bt, "denim_on", lambda: True)
    assert mcv.enabled() is True
    ln = mcv.lanes()[0]
    assert mcv.lane_ok(ln) is True
    monkeypatch.setattr(config, "MOONWELL_OWN_LANES", (LANE,), raising=False)      # полоса реактивных — нельзя
    assert mcv.lane_ok(ln) is False
    monkeypatch.setattr(config, "MW_CV_ENABLED", False, raising=False)
    assert mcv.enabled() is False


def test_pinned_lanes_and_floating_excludes_them(monkeypatch):
    monkeypatch.setattr(config, "MW_CV_LANE", LANE, raising=False)
    monkeypatch.setattr(config, "MW_CV_PINNED", f"{KEY8}:cbBTC,{KEY9}:USDC", raising=False)
    ls = mcv.lanes()
    assert [(l.addr, l.only, l.exclude) for l in ls] == [(KEY8, {"cbBTC"}, None), (KEY9, {"USDC"}, None),
                                                          (LANE, None, {"cbBTC", "USDC"})]
    assert mcv.parse_pinned(f"{KEY8}:cbBTC|cbETH") == [(KEY8, {"cbBTC", "cbETH"})]


def test_scan_picks_best_market_per_lane(monkeypatch):
    res = {"a": {"sym": "cbBTC", "value": 300.0}, "b": {"sym": "USDC", "value": 100.0},
           "c": {"sym": "cbETH", "value": 50.0}}
    monkeypatch.setattr(mcv, "_scan_markets", lambda: res)
    assert mcv.scan()["sym"] == "cbBTC"
    assert mcv.scan(only={"USDC"})["sym"] == "USDC"
    assert mcv.scan(exclude={"cbBTC", "USDC"})["sym"] == "cbETH"
    assert mcv.scan(only={"VIRTUAL"}) is None


def test_lane_excluded_from_morpho_pool_and_moonwell_lanes(monkeypatch):
    from workers import moonwell_shot as shot
    monkeypatch.setattr(config, "MW_CV_ALL_LANES", (LANE, KEY8, KEY9), raising=False)
    assert {LANE, KEY8, KEY9} <= shot._own_conflicts()
    src = open("core/adapters/base.py").read()
    assert 'MW_CV_ALL_LANES' in src


def _book(cash_virtual: int):
    mk_v = MarketState(m=M_VIRTUAL, underlying=VIRTUAL, symbol="VIRTUAL", cash=cash_virtual)
    mk_u = MarketState(m=M_USDC, underlying=USDC, symbol="USDC")
    acc = AccountState(a=BORROWER, assets_in=(M_VIRTUAL, M_USDC), m_balance={M_VIRTUAL: 10**12},
                       borrow={M_USDC: 830 * 10**6})
    import threading
    return SimpleNamespace(_lock=threading.RLock(), accounts={BORROWER: acc},
                           markets={M_VIRTUAL: mk_v, M_USDC: mk_u}, close_factor=5 * 10**17,
                           liquidation_incentive=11 * 10**17)


def _patch_scan(monkeypatch, book, cash):
    from analysis import moonwell_hf
    from workers import moonwell_shot as shot
    from workers import moonwell_worker as mw
    pair = {"m_coll": M_VIRTUAL, "m_loan": M_USDC, "coll_sym": "VIRTUAL", "loan_sym": "USDC", "p_loan": 1e30,
            "quote": {"redeem": 500 * 10**18, "repay": 415 * 10**6}}
    monkeypatch.setattr(mw, "get_book", lambda: book)
    monkeypatch.setattr(mw, "_snapshot", lambda b: (b.accounts, b.markets, b.close_factor, b.liquidation_incentive))
    monkeypatch.setattr(mw, "cash_now", lambda b, m: cash.get(m, 0))
    monkeypatch.setattr(moonwell_hf, "hf", lambda acc, mk, prices=None: 0.947)
    monkeypatch.setattr(MarketState, "accrued", lambda self, ts: self)
    monkeypatch.setattr(shot, "rank_pairs", lambda *a, **k: [pair])
    monkeypatch.setattr(shot, "best_plan", lambda pairs, markets: (
        {"est_usd": 28.85, "redeem": 500 * 10**18, "repay": 415 * 10**6, "gas": 1_760_000, "legs": []}, pairs[0], None))
    monkeypatch.setattr(mcv, "slot_verified", lambda t, m: True)


def test_scan_takes_dry_collateral(monkeypatch):
    book = _book(0)
    _patch_scan(monkeypatch, book, {M_VIRTUAL: 0})
    plan = mcv.scan()
    assert plan is not None and plan["m_coll"] == M_VIRTUAL and plan["token"] == VIRTUAL
    it = plan["items"][0]
    assert it["borrower"] == BORROWER and it["need"] == 500 * 10**18 and it["m_loan"] == M_USDC
    assert it["gas"] == min(int(config.MOONWELL_GAS_LIMIT_MAX), int(1_760_000 * 1.3))


def test_scan_skips_when_cash_already_enough(monkeypatch):
    """Кэша хватает на redeem — это работа реактивного пути (стоящая tx легла бы сразу, без гонки)."""
    book = _book(10**24)
    _patch_scan(monkeypatch, book, {M_VIRTUAL: 10**24})
    assert mcv.scan() is None


def test_tip_floor_and_balance_cap(monkeypatch):
    monkeypatch.setattr(config, "MW_CV_TIP_PCT", 0.1, raising=False)
    monkeypatch.setattr(config, "VT_BASEFEE_MULT", 4.0, raising=False)
    # мелкая цель: пол 0.5 gwei (ниже пул секвенсера вытесняет)
    t = mcv.tip_wei(1.0, 1_700_000, 2_300_000, 1900.0, 10**17, 5_000_000)
    assert 0.45e9 <= t <= 0.55e9
    # баланс 0.0001 ETH: 2.3M × 0.45 gwei не влезает → 0 (не ставим)
    assert mcv.tip_wei(29.0, 1_700_000, 2_300_000, 1900.0, 10**14, 5_000_000) == 0


def test_real_quote_drops_dry_pair_but_uncapped_keeps_it():
    """16.11 22:2x: liquidation_quote при кэше 0 отдаёт repay=0 → rank_pairs выкидывает сухую пару, скан MCV видел 0.
    uncapped_markets: размер без потолка кэша (то, что нужно ПОСЛЕ пополнения), exchange_rate не тронут."""
    from workers import moonwell_shot as shot
    mv = MarketState(m=M_VIRTUAL, underlying=VIRTUAL, symbol="VIRTUAL", decimals=18, cf=int(0.65e18), price=int(0.7e18),
                     exchange_rate=int(2e26), borrow_index=10**18, accrual_ts=1000, cash=0, total_supply=10**20)
    mu = MarketState(m=M_USDC, underlying=USDC, symbol="USDC", decimals=6, cf=int(0.85e18), price=int(1e30),
                     exchange_rate=int(2e14), borrow_index=10**18, accrual_ts=1000, cash=10**12, total_supply=10**20)
    acc = AccountState(a=BORROWER, assets_in=(M_VIRTUAL, M_USDC), m_balance={M_VIRTUAL: int(1700e18 / 2e26 * 1e18)},
                       borrow={M_USDC: 830 * 10**6}, borrow_index_at={M_USDC: 10**18})
    mk = {M_VIRTUAL: mv, M_USDC: mu}
    kw = dict(close_factor=5 * 10**17, liquidation_incentive=int(1.1e18), ts=1000)
    assert shot.rank_pairs(acc, mk, **kw) == []
    unc = mcv.uncapped_markets(mk, 1000)
    assert unc[M_VIRTUAL].exchange_rate == mv.exchange_rate and mk[M_VIRTUAL].cash == 0
    r = shot.rank_pairs(acc, unc, **kw)
    assert len(r) == 1 and r[0]["m_coll"] == M_VIRTUAL
    assert r[0]["quote"]["repay"] == 415 * 10**6 and r[0]["quote"]["redeem"] > 600 * 10**18


# ── MCV3: перекат без дыры ────────────────────────────────────────────────────

def _items(n):
    return [{"borrower": "0x" + f"{i:040x}", "need": 10 * (i + 1), "value": 10.0 + i, "label": "cbETH/USDC",
             "usd_raw": 10**6, "m_loan": M_USDC, "exp_gas": 1_000_000, "gas": 1_300_000} for i in range(n)]


def test_build_reuses_old_nonces_in_order(monkeypatch):
    from workers import moonwell_shot as shot
    plan = {"items": _items(2), "token": VIRTUAL, "m_coll": M_VIRTUAL, "sym": "VIRTUAL", "value": 21.0, "cash": 0}
    monkeypatch.setattr(mcv, "scan", lambda: plan)
    monkeypatch.setattr(mcv, "_rpc", lambda m, p: hex(10**16))
    monkeypatch.setattr(mcv, "_principals", lambda items: {it["borrower"]: 777 for it in items})
    monkeypatch.setattr(mcv, "tip_wei", lambda *a: 5 * 10**8)
    monkeypatch.setattr(mcv, "_base_wei", lambda: 5 * 10**6)
    monkeypatch.setattr(mcv, "_eth_usd", lambda: 1800.0)
    monkeypatch.setattr(shot, "payback", lambda *a: (True, 0.1))
    monkeypatch.setattr(mcv, "_sign", lambda acct, x, n, d: b"raw%d" % n)
    from services import base_time as bt
    monkeypatch.setattr(bt, "ts", lambda n: 1000)
    b = mcv.build(SimpleNamespace(address=LANE), 500, reuse=[7, 5, 6])
    assert [x["nonce"] for x in b["items"]] == [5, 6] and b["items"][0]["raw"] == b"raw5"
    assert b["reuse"] == [5, 6, 7]
    g = b["items"][0]["preds"][1]
    assert g["params"]["op"] == "=" and int(g["params"]["value"], 16) == 777


def test_send_built_retries_underpriced_until_accept(monkeypatch):
    from services import validity_tx as vt
    calls = []

    def fake_send(raw, preds):
        calls.append(raw)
        return (False, "replacement transaction underpriced") if len(calls) < 3 else (True, "0xh")
    monkeypatch.setattr(vt, "send", fake_send)
    monkeypatch.setattr(config, "MW_CV_ROLL_STEP_SEC", 0.0, raising=False)
    it = _items(1)[0]
    b = {"plan": {"sym": "cbETH"}, "deadline": 1, "ub": 600,
         "items": [{"it": it, "tip": 1, "base": 1, "principal": 9, "preds": [], "nonce": 5, "raw": b"r5"}]}
    import time as _t
    entries, status, t_first = mcv.send_built(SimpleNamespace(address=LANE), b, retry_until=_t.time() + 5)
    assert len(calls) == 3 and status == "ok" and t_first > 0
    assert entries[0]["nonce"] == 5 and entries[0]["ub"] == 600
    # без окна повтора — отказ сразу (обычная постановка не ждёт)
    calls.clear()
    monkeypatch.setattr(vt, "send", lambda raw, preds: (False, "replacement transaction underpriced"))
    entries, status, _ = mcv.send_built(SimpleNamespace(address=LANE), b, retry_until=0)
    assert entries == [] and status == "underpriced"


def _roll_env(monkeypatch, sent_nonces):
    from cache import operator_pool as op
    from services import base_time as bt
    resets = []
    monkeypatch.setattr(op, "reset_nonce_for", lambda acct, n: resets.append(n))
    monkeypatch.setattr(bt, "ts_ms", lambda n: 0)                   # истечение уже наступило — без паузы
    monkeypatch.setattr(mcv, "_guards_ok", lambda: True)
    monkeypatch.setattr(config, "SNIPER_DRY_RUN", False, raising=False)
    b = {"plan": {"sym": "cbETH", "m_coll": "0x" + "3b" * 20, "cash": 0}, "ub": 666, "bal": 10**16,
         "reuse": [5, 6, 7], "items": []}
    monkeypatch.setattr(mcv, "build", lambda acct, ub, reuse=None, ln=None: dict(b, ub=ub))
    ents = [{"nonce": n, "value": 1.0, "pair": "p", "borrower": "0x" + "ab" * 20, "need": 1, "tip": 10**9, "ub": 666}
            for n in sent_nonces]
    monkeypatch.setattr(mcv, "send_built", lambda acct, bb, retry_until=0.0: (ents, "ok" if ents else "underpriced", 1.0))
    return resets


def test_roll_frees_leftover_nonces_top_down(monkeypatch):
    resets = _roll_env(monkeypatch, [5, 6])
    old = [{"nonce": n, "ub": 600} for n in (5, 6, 7)]
    ln = mcv.Lane(LANE)
    assert mcv.roll(ln, SimpleNamespace(address=LANE), {"entries": old}, old) == "rolled"
    assert resets == [7]                                              # новая цепочка короче — 7 свободен
    assert ln.chain["ub"] == 600 + 1 + int(getattr(config, "VT_MAX_LIFETIME_BLOCKS", 65))
    assert [e["nonce"] for e in ln.chain["entries"]] == [5, 6]


def test_roll_fail_keeps_old_chain_for_expiry_path(monkeypatch):
    resets = _roll_env(monkeypatch, [])
    ln = mcv.Lane(LANE)
    ln.chain = {"entries": [{"nonce": 5, "ub": 600}], "ub": 600}
    old = [{"nonce": 5, "ub": 600}]
    assert mcv.roll(ln, SimpleNamespace(address=LANE), dict(ln.chain), old) == "fail"
    assert resets == [] and ln.chain["entries"][0]["nonce"] == 5     # не трогаем — истечёт, settle вернёт nonce


# ── MCV4: профит полосы → обратно на неё ──────────────────────────────────────

def test_credit_written_by_engine_and_paid_first_by_sweep(tmp_path):
    import importlib.util
    path = str(tmp_path / "sweep_credits.json")
    mcv.add_credit(KEY8, 30.0, path)
    mcv.add_credit(KEY8, 10.0, path)
    mcv.add_credit(KEY9, 5.0, path)
    spec = importlib.util.spec_from_file_location("ops", "scripts/owner_profit_sweep.py")
    ops = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ops)
    cr = ops.load_credits(path)
    assert cr == {KEY8: 40.0, KEY9: 5.0}
    # свободно 0.015 ETH при $2000: KEY_8 $40 = 0.02 → отдаём всё свободное (0.015 = $30), остаток $10 ждёт;
    # KEY_9 — свободного не осталось
    plan, left = ops.pay_credits(int(0.015e18), cr, 2000.0, int(0.0002e18))
    assert [(a.lower(), v) for a, v in plan] == [(KEY8, int(0.015e18))]
    assert left == {KEY8: 10.0, KEY9: 5.0}
    # пока платили, движок дописал KEY_9 +$3 — списание дельтой его не теряет
    mcv.add_credit(KEY9, 3.0, path)
    ops._save_credit_delta(path, cr, left)
    assert ops.load_credits(path) == {KEY8: 10.0, KEY9: 8.0}
    # пыль не шлём, без цены ETH — ничего
    assert ops.pay_credits(int(1e18), {KEY9: 0.1}, 2000.0, int(0.0002e18))[0] == []
    assert ops.pay_credits(int(1e18), cr, 0.0, 1)[0] == []


# ── MC1 (20.11): один поток-сканер, полосы только читают ──

def test_mc1_lanes_read_scanner_result_without_rescanning(monkeypatch):
    calls = []
    res = {"m1": {"m_coll": "m1", "sym": "cbBTC", "value": 50.0, "items": [], "cash": 0}}
    monkeypatch.setattr(mcv, "_scan_markets", lambda: calls.append(1) or res)
    mcv._scan_refresh()                                   # сканер посчитал один раз
    mcv._scanner["alive"] = True
    for _ in range(20):                                   # три полосы × перекаты — без пересчёта книги
        assert mcv.scan(only={"cbBTC"})["sym"] == "cbBTC"
        assert mcv.scan(only={"USDC"}) is None
    assert len(calls) == 1 and mcv._scanner["n"] == 1


def test_mc1_stale_scanner_result_means_no_target(monkeypatch):
    monkeypatch.setattr(mcv, "_scan_markets", lambda: {"m1": {"m_coll": "m1", "sym": "cbBTC", "value": 5.0,
                                                               "items": [], "cash": 0}})
    mcv._scan_refresh()
    mcv._scanner["alive"] = True
    mcv._scan_cache["t"] -= 60                            # сканер встал минуту назад
    assert mcv.scan() is None


def test_mc1_cash_event_wakes_scanner_first(monkeypatch):
    ln = mcv.Lane(LANE)
    mcv._LANES.append(ln)
    mcv._scanner["alive"] = True
    mcv._scan_wake.clear()
    mcv.on_cash_event("m1")
    assert mcv._scan_wake.is_set() and mcv._scanner["wake_lanes"] and not ln.wake.is_set()
    mcv._scanner["alive"] = False                         # без сканера — как раньше, полосы сразу
    mcv.on_cash_event("m1")
    assert ln.wake.is_set()
