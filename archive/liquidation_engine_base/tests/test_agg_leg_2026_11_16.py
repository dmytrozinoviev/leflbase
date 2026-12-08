"""AGG-LEG (16.11.2026): Atlas solver — aggregator leg (AtlasSolverV3 + scripts/atlas_solver_bot/agg.py)."""
import importlib
import os
import sys
import time

import pytest

BOT_DIR = os.path.join(os.path.dirname(__file__), "..", "scripts", "atlas_solver_bot")
CB = "0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf"
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
MID = "0x9103c3b4e834476c9a62ea009ba2c884ee42e94e6e314a26f04d312434191836"
MARKETS = {MID: {"coll_sym": "cbBTC", "loan_sym": "USDC", "mp": [USDC, CB, "0x" + "0" * 40, "0x" + "0" * 40, 86 * 10**16]}}
CONTRACT = "0x" + "e4" * 20


@pytest.fixture
def mods(monkeypatch):
    monkeypatch.syspath_prepend(BOT_DIR)
    for m in ("sim", "agg"):
        sys.modules.pop(m, None)
    sim = importlib.import_module("sim")
    agg = importlib.import_module("agg")
    yield sim, agg
    for m in ("sim", "agg"):
        sys.modules.pop(m, None)


def _book(agg, **env):
    e = {"ATLAS_AGG_ENABLED": "1", **env}
    return agg.AggBook(e, MARKETS, CONTRACT, lambda oracle: 65_000 * 10**6 * 10**36 // 10**8, lambda: 3000.0,
                       tg=lambda t: None)


def _entry(amt, age=0.0, usd=400_000):
    return {"amt": amt, "out": 1, "router": "0x6131b5fae19ea4f9d964eac0408e4408b66337b5", "data": b"\x01",
            "tokenOut": USDC, "gas": 280_000, "t": time.time() - age, "paths": [], "usd": usd}


# ── plan encoding ──

def test_v3_plan_roundtrip_with_and_without_leg(mods):
    sim, _ = mods
    from eth_abi import decode
    sim.use_v3("0x" + "ab" * 20)
    assert sim.SIM_ADDR == "0x" + "ab" * 20 and sim.SIM_CODE.startswith("0x6101")
    mp = (USDC, CB, "0x" + "11" * 20, "0x" + "22" * 20, 86 * 10**16)
    sell = [(0, [("0x" + "33" * 20, USDC)])]
    leg = ("0x6131b5fae19ea4f9d964eac0408e4408b66337b5", 5 * 10**8, USDC, b"\xde\xad")
    p = decode([sim.PLAN_T3], sim.encode_plan(mp, ["0x" + "44" * 20], sell, [], max_seized=7, agg=leg))[0]
    assert p[3] == 7 and p[7][1] == 5 * 10**8 and p[7][3] == b"\xde\xad" and p[7][0].lower() == leg[0]
    p0 = decode([sim.PLAN_T3], sim.encode_plan(mp, [], sell, []))[0]
    assert int(p0[7][0], 16) == 0 and p0[7][1] == 0                      # no leg = V1 behaviour in V3


def test_v1_plan_refuses_leg(mods):
    sim, _ = mods
    assert not sim.V3
    with pytest.raises(ValueError):
        sim.encode_plan((USDC, CB, CB, CB, 1), [], [], [], agg=("0x" + "11" * 20, 1, USDC, b""))


# ── AggBook ──

def test_off_by_default(mods):
    _, agg = mods
    b = agg.AggBook({}, MARKETS, CONTRACT, None, None, tg=lambda t: None)
    assert not b.active() and b.pick(MID, 10**12) == []


def test_pick_fresh_and_fits_round(mods):
    _, agg = mods
    b = _book(agg)
    b.entries[MID] = [_entry(2 * 10**8), _entry(6 * 10**8), _entry(14 * 10**8), _entry(3 * 10**8, age=30)]
    got = b.pick(MID, 10 * 10**8)                                      # seized 10 cbBTC → ≤ 9.5
    assert [e["amt"] for e in got] == [6 * 10**8, 2 * 10**8]           # stale 3 cbBTC and 14 > round dropped
    assert b.pick(MID, 1 * 10**8) == []


def test_disable_switches_off_and_pushes_once(mods):
    _, agg = mods
    pushed = []
    b = agg.AggBook({"ATLAS_AGG_ENABLED": "1"}, MARKETS, CONTRACT, None, None, tg=pushed.append)
    b.entries[MID] = [_entry(2 * 10**8)]
    b.disable("test"); b.disable("again")
    assert not b.active() and len(pushed) == 1 and b.pick(MID, 10**12) == []


def test_429_backs_off_without_entries(mods, monkeypatch):
    _, agg = mods
    b = _book(agg)
    monkeypatch.setattr(agg, "_get", lambda *a, **k: {"http_error": 429})
    b._refresh(MID)
    assert b.entries.get(MID) is None and b.stats["http429"] == 3 and b._backoff >= b.every


def test_router_not_allowed_is_skipped(mods, monkeypatch):
    _, agg = mods
    b = _book(agg)

    def fake(url, data=None, timeout=10):
        if "/routes?" in url:
            assert "gasInclude=true" in url and "gasPrice=15000000000" in url
            return {"data": {"routeSummary": {"amountOut": "100", "gas": "280000", "route": []}}}
        assert data["recipient"] == CONTRACT and data["sender"] == CONTRACT
        return {"data": {"routerAddress": "0x" + "66" * 20, "data": "0x01"}}
    monkeypatch.setattr(agg, "_get", fake)
    b._refresh(MID)
    assert b.entries.get(MID) is None and b.stats["skipped_router"] == 3


def test_heavy_route_dropped_without_build(mods, monkeypatch):
    _, agg = mods
    b = _book(agg)
    calls = []

    def fake(url, data=None, timeout=10):
        calls.append(url)
        return {"data": {"routeSummary": {"amountOut": "100", "gas": "7288836", "route": [[]] * 12}}}
    monkeypatch.setattr(agg, "_get", fake)
    b._refresh(MID)
    assert b.entries.get(MID) is None and b.stats["heavy"] == 3 and all("/routes?" in u for u in calls)


def test_sizes_to_collateral(mods, monkeypatch):
    _, agg = mods
    b = _book(agg, ATLAS_AGG_SIZES_USD="130000")
    seen = []

    def fake(url, data=None, timeout=10):
        if "/routes?" in url:
            seen.append(int(url.split("amountIn=")[1].split("&")[0]))
            return {"data": {"routeSummary": {"amountOut": "100", "gas": "280000", "route": []}}}
        return {"data": {"routerAddress": agg.KYBER_ROUTER, "data": "0x01"}}
    monkeypatch.setattr(agg, "_get", fake)
    b._refresh(MID)
    assert seen == [2 * 10**8]                                          # $130k at $65k = 2 cbBTC
    assert b.entries[MID][0]["usd"] == 130000 and b.entries[MID][0]["data"] == b"\x01"


# ── bot: agg jobs ──

def test_bot_agg_jobs(monkeypatch):
    monkeypatch.syspath_prepend(BOT_DIR)
    bot = sys.modules.get("bot")
    if bot is None:
        pytest.importorskip("websockets")
        bot = importlib.import_module("bot")
    agg = sys.modules["agg"]
    book = agg.AggBook({"ATLAS_AGG_ENABLED": "1"}, MARKETS, CONTRACT, None, None, tg=lambda t: None)
    book.entries[MID] = [_entry(2 * 10**8, usd=150_000), _entry(6 * 10**8, usd=400_000)]
    monkeypatch.setattr(bot, "AGG", book)
    snap = {"lif": 1.0438 * 10**18}
    price = 65_000 * 10**6 * 10**36 // 10**8
    routes = [("opt$500k", ["s"], ["b"]), ("opt$200k", [], [])]
    monkeypatch.setattr(bot.S, "V3", False)
    assert bot.agg_jobs(MID, snap, price, 450_000, 1.0, 6, routes, ["x"]) == []      # V1 contract → no leg
    monkeypatch.setattr(bot.S, "V3", True)
    jobs = bot.agg_jobs(MID, snap, price, 450_000, 1.0, 6, routes, ["x"])
    assert [j[0] for j in jobs] == ["opt$500k+kyb400k", "opt$500k+kyb150k", "opt$200k+kyb150k"] and jobs[0][1] == "all"
    assert jobs[0][3] == 0 and jobs[0][4] == ["s"] and jobs[0][6]["amt"] == 6 * 10**8
    capped = bot.agg_jobs(MID, snap, price, 2_000_000, 1.0, 6, [("opt$200k", [], [])], ["x"])
    assert [j[1] for j in capped] == ["max200k"]                       # $200k cap ≈3.2 cbBTC seized → only 2 cbBTC
    # every opt route of the wave gets a leg (nearest may be over gas): 2 on the first, 1 on the rest, not on fallbacks
    wave = [("opt$4000k", [], []), ("opt$2000k", [], []), ("u6_top70", [], []), ("opt$1000k", [], [])]
    j = bot.agg_jobs(MID, snap, price, 23_000_000, 1.0, 6, wave, ["x"])
    assert [x[0] for x in j] == ["opt$4000k+kyb400k", "opt$4000k+kyb150k", "opt$2000k+kyb400k", "opt$1000k+kyb400k"]
    book.disable("t")
    assert bot.agg_jobs(MID, snap, price, 450_000, 1.0, 6, routes, ["x"]) == []


# ── AGG-SAFE: the bid never relies on the leg ──

def _bot(monkeypatch):
    monkeypatch.syspath_prepend(BOT_DIR)
    bot = sys.modules.get("bot")
    if bot is None:
        pytest.importorskip("websockets")
        bot = importlib.import_module("bot")
    monkeypatch.setitem(bot.STATE, "eth_usd", 2000.0)
    return bot


def _x(route, cap, gas, agg_out=0, min_out=0):
    return {"route": route, "cap_weth": cap, "gas": gas, "n": 1, "repaid": 1, "agg_out": agg_out, "agg_min_out": min_out}


def test_safe_twin_requires_worst_case_not_worse(monkeypatch):
    bot = _bot(monkeypatch)
    m = MARKETS[MID]
    base = _x("opt$2000k/max2000k", 117.0, 4_000_000)
    # leg sold $900k: sim 899 455 USDC, min-return 0.1% lower → worst loss ≈ $900 = 0.45 ETH
    good = _x("opt$2000k+kyb900k/max2000k", 120.0, 3_400_000, 899_455 * 10**6, 898_555 * 10**6)
    thin = _x("opt$2000k+kyb400k/max2000k", 117.3, 3_600_000, 399_900 * 10**6, 399_500 * 10**6)  # +0.3 < 0.2 loss? ok
    risky = _x("opt$2000k+kyb150k/max2000k", 117.05, 3_900_000, 150_000 * 10**6, 149_000 * 10**6)  # loss 0.5 > gain
    other = _x("opt$1000k+kyb900k/max1000k", 200.0, 2_000_000, 1, 0)                           # not the base's twin
    ok = [(base, b"p"), (good, b"g"), (thin, b"t"), (risky, b"r"), (other, b"o")]
    assert bot.safe_twin(base, ok, m)[0] is good
    assert bot.safe_twin(base, [(base, b"p"), (risky, b"r")], m) is None
    assert bot.safe_twin(base, [(base, b"p"), (thin, b"t")], m)[0] is thin
    heavy = _x("opt$2000k/max2000k", 117.0, bot.MAX_SOLVE_GAS - 100_000)                      # no room for a failed leg
    assert bot.safe_twin(heavy, [(heavy, b"p"), (good, b"g")], m) is None


def test_fallback_bid_cap_pays_from_pools(monkeypatch):
    bot = _bot(monkeypatch)
    fee = 15_007_000_000
    best = {"cap_weth": 120.0, "solve_gas": 3_400_000, "fb": (117.0, 4_000_000, "opt$2000k/max2000k")}
    raw = 120.0 * (1 - bot.BID_MARGIN) - bot.atlas_gas_eth(3_400_000, fee)
    bid = bot.fallback_bid_cap(best, raw, fee)
    plain_bid = 117.0 * (1 - bot.BID_MARGIN) - bot.atlas_gas_eth(4_000_000, fee)
    assert bid < plain_bid                                             # never above what the pools alone pay
    assert bid + bot.atlas_gas_eth(4_000_000 + bot.AGG_FAIL_GAS, fee) <= 117.0 * (1 - bot.BID_MARGIN) + 1e-12
    assert 120.0 - bid - bot.atlas_gas_eth(3_400_000, fee) > 117.0 - plain_bid - bot.atlas_gas_eth(4_000_000, fee)


# ── MRG (20.11): margin = max(BID_MARGIN × capacity, MIN_PROFIT_USD) — small rounds are bid, not skipped ──

def test_margin_floor_min_profit(monkeypatch):
    bot = _bot(monkeypatch)                                            # eth_usd 2000
    monkeypatch.setattr(bot, "BID_MARGIN", 0.001)
    monkeypatch.setattr(bot, "MIN_PROFIT_USD", 1.0)
    # big round: 0.1% of 11.677 ETH (≈$23) > $1 → margin is the percentage (21:31 19.11: bid 11.604 > winner 11.591)
    assert abs(bot.margin_eth(11.677) - 0.011677) < 1e-12
    assert bot.bid_for(11.677, 0.0612) > 11.591
    # small round (cbLTC 01:54 20.11, cap ≈0.103 ETH): 0.1% = $0.21 < $1 → margin is the $1 floor, the bid exists
    small = bot.bid_for(0.103, 0.02)
    assert abs((0.103 - small - 0.02) * 2000 - 1.0) < 1e-9 and small > 0
    # capacity under gas + floor → no bid (bid ≤ 0 is the only skip left)
    assert bot.bid_for(0.02, 0.02) < 0
    # MAX_BID_ETH still caps
    assert bot.bid_for(500.0, 0.1) == bot.MAX_BID_ETH
