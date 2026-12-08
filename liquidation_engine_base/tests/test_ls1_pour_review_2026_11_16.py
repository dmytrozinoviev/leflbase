"""Ревью пролива 14–15.11 (§8.2), правки 16.11:
LS1 — остатки Atlas: верхние цели одиночками без стража, лимит газа LEFT по расходу, доля ставки 50% для крупных,
       резерв полосы под раунд крупнее; MVG — лимит газа MVT; MKP — стоп гонок Moonwell от прибыли дня;
OPR/LAD — солвер Atlas: пути через cbBTC, пересборка сплитов после раунда, лестница размеров вниз."""
import importlib
import os
import sys
import time

import pytest

import config
from workers import v6_batch as v6

from test_left_atlas_cap_2026_11_13 import (MID, _cands, left_cfg, left_env)  # noqa: F401
from test_v6_vt_2026_11_05 import _st, env  # noqa: F401


@pytest.fixture
def ls1(left_cfg, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "V6_VT_LEFT_SINGLE_MAX", 3, raising=False)
    monkeypatch.setattr(config, "V6_VT_LEFT_SINGLE_MIN_USD", 300.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_LEFT_SINGLE_GUARD", True, raising=False)
    monkeypatch.setattr(config, "V6_VT_LEFT_GAS_BASE", 300_000, raising=False)
    monkeypatch.setattr(config, "V6_VT_LEFT_GAS_PER_ITEM", 50_000, raising=False)
    monkeypatch.setattr(config, "V6_GAS_LEGS_MULT", 1.3, raising=False)
    monkeypatch.setattr(config, "V6_VT_LEFT_BIG_USD", 500.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_LEFT_TIP_PCT_BIG", 0.5, raising=False)
    monkeypatch.setattr(config, "V6_VT_LEFT_RESERVE_USD", 3000.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_LEFT_SMALL_FRAC", 0.4, raising=False)


# ── LS1: одиночки ──────────────────────────────────────────────────────────────

def test_left_pick_top_targets_single(ls1):
    # 22:09:14 cbBTC: верхний кусок 8×$4.3k — теперь верхние ≥ $300 по одной, остальное кусками по 8
    left = [2500.0, 900.0, 600.0, 310.0, 250.0] + [100.0 - i for i in range(10)]
    chunks = v6.left_pick(_cands([5000.0] * 30 + left))
    assert [len(ch) for ch in chunks] == [1, 1, 1, 8, 4]
    assert [ch[0][4] for ch in chunks[:3]] == [2500.0, 900.0, 600.0]      # не больше SINGLE_MAX
    assert chunks[3][0][4] == 310.0


def test_left_pick_no_singles_below_min(ls1):
    chunks = v6.left_pick(_cands([5000.0] * 30 + [250.0, 200.0, 100.0]))
    assert [len(ch) for ch in chunks] == [3]


def test_left_gas_by_usage(ls1, monkeypatch):
    # одиночка 10–15.11: ноги ≈200k, расход 446k → лимит 610k (было 708k); 8 целей, ноги 402k → 1.22M (было 1.31M)
    assert v6.left_gas(1, 200_000) == 300_000 + 50_000 + 260_000
    assert v6.left_gas(8, 402_000) == 300_000 + 400_000 + int(1.3 * 402_000)
    assert 446_000 / v6.left_gas(1, 200_000) < 0.75 and 900_000 / v6.left_gas(8, 402_000) < 0.75
    monkeypatch.setattr(config, "V6_VT_LEFT_GAS_BASE", 0, raising=False)
    assert v6.left_gas(1, 200_000) is None                               # выкл. — общая формула


def test_build_plans_left_uses_tight_limit_keeps_formula(ls1, monkeypatch):
    fit = {"recs": [("0xb", {})], "legs": [], "legs_gas": 200_000, "cap_frac": 1.0, "max_seized": 0, "cap": 0,
           "seized": 0}
    monkeypatch.setattr(v6, "predicted_price", lambda *a: 1)
    monkeypatch.setattr(v6, "gate_price", lambda *a: False)
    monkeypatch.setattr(v6, "fit_route", lambda *a: fit)
    monkeypatch.setattr(v6, "encode_batch", lambda *a: b"\x01")
    monkeypatch.setattr(v6, "_usd_to_loan_raw", lambda usd, rec: 1)
    rec = {"market_params": {"loanToken": "0x1", "collateralToken": "0x2", "oracle": "0x3", "irm": "0x4",
                             "lltv_wad": 1}, "collateral_symbol": "cbBTC", "debt_symbol": "USDC"}
    groups = {MID: [("0xb", rec)]}
    main = v6._build_plans("cbBTC", 1, groups, set(), 1.0, 0)[0]
    left = v6._build_plans("cbBTC", 1, groups, set(), 1.0, 0, left=True)[0]
    assert left["gas"] == v6.left_gas(1, 200_000) < main["gas"]
    assert left["gas_formula"] == main["gas_formula"]                   # ставка/окупаемость — по прежней формуле


def _single_round(monkeypatch):
    from test_review_p1p3_2026_11_10 import _p4_round
    monkeypatch.setattr(v6, "_vt_left_start_safe", lambda st: None)
    monkeypatch.setattr(v6.threading, "Thread",
                        lambda target, args, **kw: type("T", (), {"start": lambda self: target(*args)})())
    seen, _recs = _p4_round(monkeypatch, p4=False)
    return [p for p in seen["vt_left"] if len(p["borrowers"]) == 1]


def test_on_round_single_left_guarded_on_itself(ls1, monkeypatch):
    # LS1G: по умолчанию одиночка со стражем на СВОЕЙ цели — взяли раньше нас → tx не включается (0 газа)
    singles = _single_round(monkeypatch)
    assert singles and singles[0]["prize"] == 500.0
    assert singles[0]["guard"] == singles[0]["borrowers"][0]
    assert len(singles[0]["extra_preds"]) == 1


def test_on_round_single_left_has_no_guard(ls1, monkeypatch):
    monkeypatch.setattr(config, "V6_VT_LEFT_SINGLE_GUARD", False, raising=False)
    from test_review_p1p3_2026_11_10 import _p4_round
    monkeypatch.setattr(v6, "_vt_left_start_safe", lambda st: None)
    monkeypatch.setattr(v6.threading, "Thread",
                        lambda target, args, **kw: type("T", (), {"start": lambda self: target(*args)})())
    seen, recs = _p4_round(monkeypatch, p4=False)
    singles = [p for p in seen["vt_left"] if len(p["borrowers"]) == 1]
    assert singles and singles[0]["prize"] == 500.0                     # ранг 31 ($500) — одиночкой
    assert singles[0]["extra_preds"] == [] and "guard" not in singles[0]
    rest = [p for p in seen["vt_left"] if len(p["borrowers"]) > 1]
    assert all(p.get("extra_preds") for p in rest)                       # у кусков страж остаётся


# ── LS1: ставка и резерв полосы ───────────────────────────────────────────────

def _plan(prize, gas=600_000, formula=760_000, i=0):
    return {"calldata": b"\x03" * 8, "gas": gas, "gas_formula": formula, "pair": "cbBTC/USDC", "prize": prize,
            "borrowers": [f"0x{i + 1:040x}"], "extra_preds": []}


def test_big_left_bids_half_of_prize(left_env, ls1, monkeypatch):
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(5e18))  # баланс не режет
    monkeypatch.setattr(config, "V6_VT_LEFT_RESERVE_USD", 0.0, raising=False)
    st = _st(plans=1)
    st["prize"] = 100_000.0
    st["vt_left"] = [_plan(4000.0, i=0), _plan(400.0, i=1)]
    assert v6._vt_left_start(st) == "sent"
    s, _ctx = left_env["watch"][0]
    g = v6._tip_gas(v6.eff_gas(st["vt_left"][0]), "V6_VT_LEFT_TIP_GAS_FRAC")
    assert s[0]["tip0"] / 1e9 == pytest.approx(0.5 * 4000 / 2200 * 1e9 / g, rel=0.01)     # крупная — 50%
    g1 = v6._tip_gas(v6.eff_gas(st["vt_left"][1]), "V6_VT_LEFT_TIP_GAS_FRAC")
    assert s[1]["tip0"] / 1e9 == pytest.approx(0.35 * 400 / 2200 * 1e9 / g1, rel=0.01)     # мелкая — 35%


def test_left_reserve_small_round_spends_fraction(ls1, monkeypatch):
    # 22:08:59 cbXRP $876 при полосе 0.20: бюджет 40% × 0.9 × 0.20 = 0.072 ETH на всю цепочку
    monkeypatch.setattr(config, "VT_BASEFEE_MULT", 4.0, raising=False)
    plans = [_plan(654.0, 1_300_000, 1_300_000, 0), _plan(189.0, 1_200_000, 1_200_000, 1),
             _plan(33.0, 1_100_000, 1_100_000, 2)]
    order = [(plans[0], int(182e9), 182.0, "left"), (plans[1], int(56e9), 56.0, "left"),
             (plans[2], int(11e9), 11.0, "left")]
    bal = int(0.20e18)
    out = v6.left_reserve(order, 876.0, bal, 0.9, int(0.01e9), 0.1, {"asset": "cbXRP"}, 2662)
    spent = sum(v6._tip_gas(v6.eff_gas(p), "V6_VT_LEFT_TIP_GAS_FRAC") * (int(0.04e9) + t) for p, t, _w, _k in out)
    assert spent <= int(bal * 0.9 * 0.4)
    assert out and out[0][0] is plans[0] and out[0][1] < int(182e9)       # верхняя — с урезанной ставкой
    tips = [t for _p, t, _w, _k in out]
    assert tips == sorted(tips, reverse=True)


def test_left_reserve_big_round_untouched(ls1):
    order = [(_plan(4000.0), int(900e9), 900.0, "left")]
    assert v6.left_reserve(order, 6737.0, int(0.3e18), 0.9, 10**7, 0.1, {}, 1) == order
    assert v6.left_reserve(order, 100.0, int(0.3e18), 0.9, 10**7, 0.1, {}, 1) != order


def test_left_reserve_off(ls1, monkeypatch):
    monkeypatch.setattr(config, "V6_VT_LEFT_RESERVE_USD", 0.0, raising=False)
    order = [(_plan(100.0), int(900e9), 900.0, "left")]
    assert v6.left_reserve(order, 100.0, int(0.01e18), 0.9, 10**7, 0.1, {}, 1) == order


# ── MVG / MKP ────────────────────────────────────────────────────────────────

def test_mvt_gas_limit_mult_floor():
    assert config.MW_VT_GAS_LIMIT_MULT >= 1.15
    # взятая 20:54:54: ожидаемый 2.75M, расход 2.92M — лимит с запасом ≥ 10%
    assert 2_920_555 / (2_750_000 * config.MW_VT_GAS_LIMIT_MULT) < 0.91


@pytest.fixture
def switch(monkeypatch):
    import core.kill_switch as ks
    ks.EXEC_PAUSED_UNTIL = 0.0
    ks.MW_PAUSED_UNTIL = 0.0
    monkeypatch.setattr(config, "KILL_SWITCH_SPLIT_MW", True)
    monkeypatch.setattr(config, "KILL_SWITCH_LOSS_FIX", False)
    monkeypatch.setattr(config, "MOONWELL_KS_NET", True)
    monkeypatch.setattr(config, "MOONWELL_MAX_DAILY_RACE_LOSS_USD", 5.0)
    monkeypatch.setattr(config, "MOONWELL_RACE_LOSS_PROFIT_FRAC", 0.1)
    monkeypatch.setattr(ks.db, "insert_kill_switch", lambda *a, **k: None)
    monkeypatch.setattr(ks.db, "get_consecutive_reverts", lambda **k: 0)
    monkeypatch.setattr(ks.db, "get_daily_loss_usd",
                        lambda exclude_categories=(), path=None, exclude_path=None, since=0.0:
                        0.0 if exclude_categories else 40.0)           # гонки Moonwell $40
    yield ks
    ks.MW_PAUSED_UNTIL = 0.0


def test_mw_race_cap_scales_with_day_profit(switch, monkeypatch):
    # пролив: Moonwell без выигрыша, весь движок +$843 → порог $84 > $40 — путь не глушим
    monkeypatch.setattr(switch.db, "get_daily_win_usd", lambda path=None, since=0.0: 0.0 if path else 843.0)
    switch.KillSwitch()._check_moonwell(time.time())
    assert switch.MW_PAUSED_UNTIL == 0.0


def test_mw_race_cap_fixed_on_quiet_day(switch, monkeypatch):
    monkeypatch.setattr(switch.db, "get_daily_win_usd", lambda path=None, since=0.0: 0.0 if path else 20.0)
    switch.KillSwitch()._check_moonwell(time.time())
    assert switch.MW_PAUSED_UNTIL > time.time()                          # $40 > max($5, $2)


# ── солвер Atlas (scripts/atlas_solver_bot) ───────────────────────────────────

BOT_DIR = os.path.join(os.path.dirname(__file__), "..", "scripts", "atlas_solver_bot")


@pytest.fixture
def solver_mods(monkeypatch):
    monkeypatch.syspath_prepend(BOT_DIR)
    for m in ("sim", "opt", "markets"):
        sys.modules.pop(m, None)
    opt = importlib.import_module("opt")
    markets = importlib.import_module("markets")
    yield opt, markets
    for m in ("sim", "opt", "markets"):
        sys.modules.pop(m, None)


def test_opt_paths_through_cbbtc(solver_mods):
    _opt, mk = solver_mods
    xrp = "0xcb585250f852c6c6bf90434ab21a00f02833a4af"
    usdc = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
    paths = [x for x in mk.opt_pools_for(xrp, usdc) if isinstance(x[0], list)]
    assert len(paths) == 1
    (p1, mid), (p2, out) = paths[0]
    assert p1.lower().startswith("0x63e2f44e") and mid.lower() == mk.CBBTC and out == usdc
    weth = mk.WETH
    assert not [x for x in mk.opt_pools_for(weth, usdc) if isinstance(x[0], list)]   # WETH — только откуп
    cb = [x[0].lower()[:10] for x in mk.opt_pools_for(mk.CBBTC, usdc)]
    assert {"0xb94b2233", "0x160d7e9d", "0x42d4a22c", "0xec558e48"} <= set(cb)


def test_opt_greedy_multi_hop_legs(solver_mods, monkeypatch):
    opt, _mk = solver_mods
    w, u = opt.WETH, opt.USDC
    xrp, cb = "0x" + "11" * 20, "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf"
    a, b, c = "0x" + "aa" * 20, "0x" + "bb" * 20, "0x" + "cc" * 20
    calls = []

    def qin(pool, tin, amt, blk):
        calls.append((pool, tin))
        return {a: amt // 2, b: amt * 3, c: amt * 2, "0x" + "dd" * 20: amt}[pool]      # a: xrp→weth; b: xrp→cbbtc; c: cbbtc→usdc
    monkeypatch.setattr(opt, "qin", qin)
    monkeypatch.setattr(opt, "qout", lambda pool, tin, amt, blk: amt)
    monkeypatch.setattr(opt, "BUY", {u: [("0x" + "dd" * 20, None)]})
    r = opt.greedy(xrp, u, [[a, w], [[b, cb], [c, u]]], 1200, 100, "latest")
    assert r is not None
    _cap, sell, _buy = r
    hops = [h for _bps, h in sell]
    assert any(len(h) == 2 for h in hops)                                # путь в 2 шага — в легах контракта
    assert (c, cb) in calls                                              # второй шаг котируется из cbBTC


def test_bot_ladder_down_on_big_round(monkeypatch):
    monkeypatch.syspath_prepend(BOT_DIR)
    bot = sys.modules.get("bot")
    if bot is None:
        pytest.importorskip("websockets")
        bot = importlib.import_module("bot")
    opt = [(f"opt${k}k", [], []) for k in (4000, 2000, 1000, 500, 200, 60, 20)]
    near = sorted(opt, key=lambda r: abs(__import__("math").log(int(r[0][4:-1]) * 1000 / 6.3e6)))
    lad = bot.ladder_down(near, 6.3e6)
    assert [r[0] for r in lad] == ["opt$1000k", "opt$500k"]              # 22:09:14: ниже $4M/$2M
    near2 = sorted(opt, key=lambda r: abs(__import__("math").log(int(r[0][4:-1]) * 1000 / 210e3)))
    assert bot.ladder_down(near2, 210e3) == []                           # раунд не больше ближайших — как было


def test_bot_opt_kick_marks_markets(monkeypatch):
    monkeypatch.syspath_prepend(BOT_DIR)
    bot = sys.modules.get("bot")
    if bot is None:
        pytest.importorskip("websockets")
        bot = importlib.import_module("bot")
    bot.OPT_DIRTY.clear()
    bot.OPT_KICK.clear()
    bot.opt_kick(["0xabc"])
    assert "0xabc" in bot.OPT_DIRTY and bot.OPT_KICK.is_set()
    bot.OPT_DIRTY.clear()
    bot.OPT_KICK.clear()


# ── DSF: суточный стоп VT6 с худшим случаем цепочек в пуле ──────────────────

@pytest.fixture
def dsf(monkeypatch):
    from cache import price_cache
    monkeypatch.setattr(config, "V6_VT_EMPTY_WORST_GAS", 130_000, raising=False)
    monkeypatch.setattr(config, "VT_REPLACE_BUMP", 1.2, raising=False)
    monkeypatch.setattr(config, "V6_VT_DAILY_NET_LOSS_USD", 400.0, raising=False)
    monkeypatch.setattr(price_cache, "get_price", lambda s: 1810.0)
    monkeypatch.setattr(v6, "_base_wei", lambda: int(0.01e9))
    today = time.strftime("%Y-%m-%d", time.gmtime())
    v6._vt_daybook.update(date=today, gas_usd=0.0, profit_usd=0.0, capped=False)
    v6._vt_active.clear()
    yield
    v6._vt_active.clear()
    v6._vt_daybook.update(date="", gas_usd=0.0, profit_usd=0.0, capped=False)


def test_empty_worst_cost(dsf):
    # 130k × 1 000 gwei × 1.2 ≈ 0.156 ETH ≈ $282
    assert v6.empty_worst_usd(int(1000e9), 0, 1810.0) == pytest.approx(130_000 * 1200e9 / 1e18 * 1810.0)


def test_inflight_counts_unlanded_only(dsf):
    v6._vt_active["0xa"] = {"entries": [{"tip0": int(1000e9)}, {"tip0": int(500e9), "landed": True}]}
    v6._vt_active["0xb"] = {"entries": [{"tip0": int(100e9)}]}
    one = v6.empty_worst_usd(int(1000e9), int(0.01e9), 1810.0)
    assert v6.vt_inflight_worst_usd() == pytest.approx(one + v6.empty_worst_usd(int(100e9), int(0.01e9), 1810.0))
    assert v6.vt_inflight_worst_usd(skip_lane="0xb") == pytest.approx(one)


def test_budget_blocks_new_chain_by_inflight_not_day(dsf):
    v6._vt_daybook.update(gas_usd=300.0, profit_usd=0.0)           # факт дня $300 < $400
    assert v6.vt_budget_ok()
    v6._vt_active["0xa"] = {"entries": [{"tip0": int(1000e9)}]}     # + ≈$282 в пуле → ≥ $400
    assert not v6.vt_budget_ok()
    assert not v6.vt_day()["capped"]                                 # не стоп суток: цепочка ляжет/истечёт — снова можно
    v6._vt_active.clear()
    assert v6.vt_budget_ok()


def test_trim_new_chain_to_room(dsf):
    v6._vt_daybook.update(gas_usd=100.0, profit_usd=0.0)            # остаток $300
    order = [({"id": i}, int(t), 0.0, "left") for i, t in enumerate((1000e9, 600e9, 300e9))]
    out = v6.dsf_trim(order, int(0.01e9), "0xc", {"asset": "cbBTC"}, 1)
    worst = sum(v6.empty_worst_usd(x[1], int(0.01e9), 1810.0) for x in out)
    assert worst <= 300.0 and out[0][0]["id"] == 0                    # голова (самая ценная) остаётся
    assert [x[0]["id"] for x in out] == [0]                           # $282 + $169 > $300 → вторая и третья вне
    v6._vt_daybook.update(gas_usd=0.0)
    assert [x[0]["id"] for x in v6.dsf_trim(order, int(0.01e9), "0xc", {}, 1)] == [0, 2]   # $282+$169 > $400, $282+$85 — да


def test_trim_off_when_profit_covers(dsf):
    v6._vt_daybook.update(gas_usd=500.0, profit_usd=2000.0)         # день в плюсе — остаток $1 900
    order = [({"id": i}, int(1000e9), 0.0, "left") for i in range(4)]
    assert len(v6.dsf_trim(order, int(0.01e9), "0xc", {}, 1)) == 4


def test_trim_keeps_head_even_if_bigger_than_room(dsf):
    # начало пролива: прибыли ещё нет, остаток $100, голова VTS2 3 000 gwei (≈$850) — ставится, остальное — нет
    v6._vt_daybook.update(gas_usd=300.0, profit_usd=0.0)
    order = [({"id": 0}, int(3000e9), 0.0, "vts2"), ({"id": 1}, int(100e9), 0.0, "mid")]
    assert [x[0]["id"] for x in v6.dsf_trim(order, int(0.01e9), "0xc", {}, 1)] == [0]
    v6._vt_daybook.update(gas_usd=500.0)                              # день за порогом — ничего
    assert v6.dsf_trim(order, int(0.01e9), "0xc", {}, 1) == []
