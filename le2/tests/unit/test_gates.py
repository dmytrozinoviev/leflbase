"""Ворота по пулам (перенос v1 SS3): слоты, условия на √P и L, сдвиг по тикам, допуск бисекцией и главный инвариант
«условия истинны ⇒ выход фиксированных ног по модели ≥ порога» на случайных чужих продажах и выводе ликвидности."""
import math
import random

import pytest

from dex import gates
from dex.gates import GateParams, LIQ_MASK, SQRTP_MASK
from dex.router import Book, Params, Q96, SimPool, sqrt_at
from tests.unit.test_router import COLL, P1, P2, P3, USDC, WETH, pool, pools

MIDS = (WETH, USDC)


def legs1(addr, amount, tout=USDC):
    return [{"amount": amount, "hops": [(addr, tout)]}]


def states(*ps):
    return {p.addr: p for p in ps}


def pv(pred):
    q = pred["params"]
    return int(q["slot"], 16), q["op"], int(q["value"], 16), int(q["mask"], 16)


def test_slots_by_venue():
    assert gates.sqrtp_slot("uniswap") == 0 and gates.sqrtp_slot("pancake") == 0
    assert all(gates.sqrtp_slot(v) == 6 for v in ("slipstream", "slipstreamN", "slipstream2", "slipstream3"))
    assert gates.sqrtp_slot("aerodrome_v2") is None
    assert gates.liq_slot("uniswap") == 4 and gates.liq_slot("pancake") == 5 and gates.liq_slot("slipstreamN") == 13
    assert gates.liq_slot("slipstream") == gates.liq_slot("slipstream2") == gates.liq_slot("slipstream3") == 16
    assert gates.liq_slot("curve") is None and gates.liq_slot("") is None       # неизвестная площадка — fail-closed


def test_preds_direction_mask_and_v1_formula():
    a = pool(P1, COLL, USDC, 10 ** 18, tick=1234)                        # продаём token0 → √P падает
    b = pool(P2, USDC, COLL, 10 ** 18, tick=-777, venue="slipstream3")   # продаём token1 → √P растёт
    p, x = GateParams(), 0.05
    pa = gates.pool_preds(legs1(P1, 10 ** 15), COLL, states(a), x, MIDS, p)
    pb = gates.pool_preds(legs1(P2, 10 ** 15), COLL, states(b), x, MIDS, p)
    s = math.sqrt(1 - x)
    slot, op, val, mask = pv(pa[0])
    assert (slot, op, mask) == (0, ">=", SQRTP_MASK) and pa[0]["params"]["address"] == P1
    assert 0 <= val - int(a.sqrt_p * s) <= 1                              # v1: int(sp·√(1−x)); здесь — вверх (строже)
    slot, op, val, mask = pv(pb[0])
    assert (slot, op) == (6, "<=") and 0 <= int(b.sqrt_p / s) - val <= 1
    assert len(pa) == len(pb) == 1                                        # l_min_frac = 0 — условия L нет


def test_preds_refuse_ambiguous_or_unknown():
    p = GateParams()
    a, w = pool(P1, COLL, WETH, 10 ** 18), pool(P2, WETH, USDC, 10 ** 18)
    two = [{"amount": 10, "hops": [(P1, WETH), (P2, USDC)]}, {"amount": 10, "hops": [(P2, COLL)]}]
    assert gates.pool_preds(two, COLL, states(a, w), 0.05, MIDS, p) is None          # P2 в обе стороны (и токен не тот)
    odd = pool(P3, COLL, USDC, 10 ** 18, venue="aerodrome_v2")
    assert gates.pool_preds(legs1(P3, 10), COLL, states(odd), 0.05, MIDS, p) is None  # слот √P неизвестен
    assert gates.pool_preds(legs1(P1, 10), COLL, {}, 0.05, MIDS, p) is None           # нет состояния
    assert gates.pool_preds(legs1(P1, 10, WETH), COLL, states(a), 0.05, MIDS, GateParams(max_pools=0)) is not None
    many = [{"amount": 1, "hops": [(f"0x{i:040x}", USDC)]} for i in range(5)]
    st5 = {f"0x{i:040x}": pool(f"0x{i:040x}", COLL, USDC, 10 ** 18) for i in range(5)}
    assert gates.pool_preds(many, COLL, st5, 0.05, MIDS, p) is None                   # пулов больше max_pools


def test_mid_pool_gets_mid_tolerance_and_depth_pred():
    a, w = pool(P1, COLL, WETH, 10 ** 18), pool(P2, WETH, USDC, 3 * 10 ** 18, tick=500)
    route = [{"amount": 10 ** 15, "hops": [(P1, WETH), (P2, USDC)]}]
    p = GateParams(l_min_frac=0.7)
    pr = gates.pool_preds(route, COLL, states(a, w), 0.08, MIDS, p)
    assert len(pr) == 4                                                    # √P и L на каждом пуле
    (_s, _o, v_mid, _m) = pv(pr[2])
    assert 0 <= v_mid - int(w.sqrt_p * math.sqrt(1 - p.mid_move)) <= 1     # магистраль — свой малый допуск
    (ls, lop, lv, lm) = pv(pr[1])
    assert (ls, lop, lm) == (4, ">=", LIQ_MASK) and lv == math.ceil(10 ** 18 * 0.7)
    ss = pool(P3, COLL, USDC, 10 ** 18, venue="slipstream")
    pss = gates.pool_preds(legs1(P3, 10), COLL, states(ss), 0.05, MIDS, p)        # 17.12: слот L SlipStream сверен — 16
    assert pss is not None and pv(pss[0])[0] == 6 and pv(pss[1])[0] == 16
    uv = pool(P3, COLL, USDC, 10 ** 18, venue="curve")
    assert gates.pool_preds(legs1(P3, 10), COLL, states(uv), 0.05, MIDS, p) is None   # площадка без слота — не ставим


def test_shift_crosses_ticks_and_out_falls_with_move():
    st = pool(P1, COLL, USDC, 10 ** 18, ticks={-300: 4 * 10 ** 17, 300: -4 * 10 ** 17})
    sh = gates._shifted(st, COLL, 0.05, 0.0)                               # −5% цены ≈ −513 тиков: пересекли −300
    assert sh.sp == pytest.approx(math.sqrt(0.95)) and sh.L == 6 * 10 ** 17 and sh.tc == -301
    up = gates._shifted(st, USDC, 0.05, 0.0)                               # продаём token1: цена против нас — вверх
    assert up.sp == pytest.approx(1 / math.sqrt(0.95)) and up.L == 6 * 10 ** 17 and up.tc == 300
    assert gates._shifted(st, COLL, 0.5, 0.0) is None                      # за окно тиков (−4000 ≈ −33%)
    p, lg = GateParams(), legs1(P1, 10 ** 16)
    o0 = gates.route_out_at(lg, COLL, states(st), 0.0, MIDS, p)
    assert o0 == pytest.approx(SimPool(st).step(COLL, 10 ** 16)[0])        # без сдвига — та же модель, что у роутера
    outs = [gates.route_out_at(lg, COLL, states(st), x, MIDS, p) for x in (0.0, 0.01, 0.03, 0.06)]
    assert all(a > b for a, b in zip(outs, outs[1:]))
    thin = gates.route_out_at(lg, COLL, states(st), 0.0, MIDS, GateParams(l_min_frac=0.5))
    assert thin < o0
    far = gates.route_out_at(legs1(P1, 4 * 10 ** 16), COLL, states(st), 0.0, MIDS, GateParams(l_min_frac=0.5))
    assert far == 0.0                     # с условием L за ближайший тик не продаём: там ликвидность могли вывести
    bare = pool(P2, COLL, USDC, 10 ** 18)
    bare.ticks = None
    assert gates.route_out_at(legs1(P2, 10 ** 15), COLL, states(bare), 0.0, MIDS, GateParams()) == 0.0


def test_safe_move_bisects_to_floor():
    st = pool(P1, COLL, USDC, 10 ** 18)
    lg, p = legs1(P1, 10 ** 16), GateParams(buf=0.0)
    o0 = gates.route_out_at(lg, COLL, states(st), 0.0, MIDS, p)
    assert gates.safe_move(lg, COLL, states(st), o0 * 1.001, MIDS, p) == 0.0          # не окупается и без сдвига
    assert gates.safe_move(lg, COLL, states(st), o0 * 0.1, MIDS, p) == p.max_move     # окупается и на потолке
    x = gates.safe_move(lg, COLL, states(st), o0 * 0.97, MIDS, p)
    assert 0.0 < x < p.max_move
    assert gates.route_out_at(lg, COLL, states(st), x, MIDS, p) >= o0 * 0.97
    assert gates.route_out_at(lg, COLL, states(st), x + 2e-4, MIDS, p) < o0 * 0.97
    g = gates.gate(lg, COLL, states(st), o0 * 0.97, MIDS, GateParams())
    assert g is not None and g[0] < x and len(g[1]) == 1                               # буфер 1% сужает допуск


def _holds(pred, st_after: SimPool, liq_after: float) -> bool:
    _slot, op, val, _mask = pv(pred)
    v = int(st_after.sp * Q96) if _slot in (0, 6) else int(liq_after)
    return v >= val if op == ">=" else v <= val


def test_invariant_preds_true_means_floor_met():
    """Главный инвариант SS3 на модели: чужая продажа любого размера в пулах залога и магистрали (по тикам) и
    пропорциональный вывод ликвидности; если все условия истинны — наши ноги дают ≥ порога выхода."""
    rng = random.Random(2459)
    checked = held = 0
    for case in range(60):
        nets_a = {t: rng.choice((1, -1)) * rng.randint(1, 4) * 10 ** 17 for t in rng.sample(range(-2000, 2000, 10), 12)}
        a = pool(P1, COLL, WETH, 2 * 10 ** 18, ticks=nets_a)
        b = pool(P2, COLL, USDC, 10 ** 18, tick=rng.randint(-50, 50), venue="uniswap")
        w = pool(P3, WETH, USDC, 5 * 10 ** 18, tick=100)
        st = states(a, b, w)
        ps = pools(a, b, w)
        lf = rng.choice((0.0, 0.6))
        plan = Book(ps, Params(mids=MIDS, min_edge=0.0, max_move=0.3, max_out_frac=1.0)).plan(
            COLL, USDC, rng.randint(1, 30) * 10 ** 16, repaid_per_coll=0.8)
        if not plan["legs"]:
            continue
        legs = [{"amount": l["amount"], "hops": l["hops"]} for l in plan["legs"]]
        gp = GateParams(l_min_frac=lf, buf=0.0)
        floor = gates.route_out_at(legs, COLL, st, 0.0, MIDS, gp) * rng.uniform(0.85, 0.99)
        g = gates.gate(legs, COLL, st, floor, MIDS, gp)
        if g is None:
            continue
        _x, preds = g
        for _trial in range(40):
            burn = rng.uniform(lf, 1.0) if lf else 1.0                     # без условия L вывод не прикрыт
            live = {}
            for s0 in (a, b, w):
                sp = SimPool(s0)
                sp.L *= burn
                sp.net = {t: v * burn for t, v in sp.net.items()}
                if rng.random() < 0.8:                                    # чужая продажа раньше нас в том же блоке
                    tin = s0.t0 if rng.random() < 0.85 else s0.t1
                    depth = sp.L / sp.sp if tin == s0.t0 else sp.L * sp.sp      # виртуальный резерв продаваемого
                    amt = rng.uniform(0, 0.12) * depth                          # сдвиг цены до ≈ −20%
                    o, s2 = sp.step(tin, amt, partial=True)
                    if o > 0:
                        sp.apply(tin, o, s2)
                live[s0.addr] = sp
            if not all(_holds(pr, live[pr["params"]["address"]], live[pr["params"]["address"]].L) for pr in preds):
                continue
            checked += 1
            total = 0.0
            for lg in legs:
                amt, tin = float(lg["amount"]), COLL
                for addr, tout in lg["hops"]:
                    o, s2 = live[addr].step(tin, amt)
                    live[addr].apply(tin, o, s2)
                    amt, tin = o, tout
                total += amt
            held += total >= floor * (1 - 1e-9)
    assert checked >= 200 and held == checked


def _to_threshold(sp: SimPool, pred) -> None:
    """Чужая продажа против нас (бисекция по объёму) — цена встаёт на порог условия √P (ещё истинно)."""
    _slot, op, val, _mask = pv(pred)
    tin = sp.t0 if op == ">=" else sp.t1
    depth = sp.L / sp.sp if tin == sp.t0 else sp.L * sp.sp
    lo, hi = 0.0, depth
    for _ in range(80):
        mid = (lo + hi) / 2
        o, s2 = sp.step(tin, mid, partial=True)
        ok = o > 0 and (int(s2[0] * Q96) >= val if op == ">=" else int(s2[0] * Q96) <= val)
        lo, hi = (mid, hi) if ok else (lo, mid)
    o, s2 = sp.step(tin, lo, partial=True)
    if o > 0:
        sp.apply(tin, o, s2)


def test_worst_corner_price_at_threshold_and_min_depth():
    """Угол условий: на каждом пуле цена ровно на пороге, L = доля·L₀ (вывод по всему окну). Выход ≥ порога."""
    rng = random.Random(7)
    n = 0
    for case in range(80):
        nets_a = {t: rng.choice((1, -1)) * rng.randint(1, 4) * 10 ** 17 for t in rng.sample(range(-2000, 2000, 10), 12)}
        a = pool(P1, COLL, WETH, 2 * 10 ** 18, ticks=nets_a)
        b = pool(P2, COLL, USDC, 10 ** 18, tick=rng.randint(-50, 50))
        w = pool(P3, WETH, USDC, 5 * 10 ** 18, tick=100)
        st, lf = states(a, b, w), rng.choice((0.0, 0.5, 0.8))
        plan = Book(pools(a, b, w), Params(mids=MIDS, min_edge=0.0, max_move=0.3, max_out_frac=1.0)).plan(
            COLL, USDC, rng.randint(1, 30) * 10 ** 16, repaid_per_coll=0.8)
        legs = [{"amount": l["amount"], "hops": l["hops"]} for l in plan["legs"]]
        gp = GateParams(l_min_frac=lf, buf=0.0)
        floor = gates.route_out_at(legs, COLL, st, 0.0, MIDS, gp) * rng.uniform(0.85, 0.99) if legs else 0
        g = gates.gate(legs, COLL, st, floor, MIDS, gp) if legs else None
        if g is None:
            continue
        live = {}
        for s0 in (a, b, w):
            sp = SimPool(s0)
            if lf:
                sp.L *= lf
                sp.net = {t: v * lf for t, v in sp.net.items()}
            live[s0.addr] = sp
        for pr in g[1]:
            if int(pr["params"]["slot"], 16) in (0, 6):
                _to_threshold(live[pr["params"]["address"]], pr)
        if rng.random() < 0.5 and lf:                         # неравномерный вывод: всё за пределами активного диапазона
            for sp in live.values():
                sp.net = {t: (sp.L if t <= sp.tc else -sp.L) for t in sp.net}     # за любым тиком L = 0
        if not all(_holds(pr, live[pr["params"]["address"]], live[pr["params"]["address"]].L) for pr in g[1]):
            continue                                          # условие L ложно — tx не включилась бы
        total = 0.0
        for lg in legs:
            amt, tin = float(lg["amount"]), COLL
            for addr, tout in lg["hops"]:
                o, s2 = live[addr].step(tin, amt)
                live[addr].apply(tin, o, s2)
                amt, tin = o, tout
            total += amt
        n += 1
        assert total >= floor * (1 - 1e-6), (case, lf, total / floor)
    assert n >= 30


# ── слой 2 (17.12): условия на ликвидность зоны ──────────────────────────────────────────────────────
LOW128 = (1 << 128) - 1


def _store(s0, sp: SimPool) -> dict[int, int]:
    """Слоты пула по модели (после чужих действий): √P, L, Tick.Info (net — старшие 128), карта тиков."""
    ts, out, words = gates.ticks_slot(s0.venue), {}, {}
    for k in sp.tk:
        out[gates._mkey(k, ts)] = (int(sp.net[k]) & LOW128) << 128 | 1
        c = k // s0.spacing
        words[c >> 8] = words.get(c >> 8, 0) | 1 << (c & 255)
    for w, v in words.items():
        out[gates._mkey(w, ts + 1)] = v
    out[gates.liq_slot(s0.venue)] = int(sp.L)
    out[gates.sqrtp_slot(s0.venue)] = int(sp.sp * Q96)
    return out


def _true(pred, store) -> bool:
    q = pred["params"]
    v, mask, op = store.get(int(q["slot"], 16), 0) & int(q["mask"], 16), int(q["mask"], 16), q["op"]
    w = int(q["value"], 16)
    return {"=": v == w, ">=": v >= w, "<=": v <= w}[op] and mask >= 0


def _segments_ok(sp: SimPool) -> bool:
    """Все отрезки окна с L ≥ 0 (иначе действие невозможно на цепи)."""
    L = sp.L
    for k in reversed([t for t in sp.tk if t <= sp.tc]):
        L -= sp.net[k]
        if L < 0:
            return False
    L = sp.L
    for k in [t for t in sp.tk if t > sp.tc]:
        L += sp.net[k]
        if L < 0:
            return False
    return True


def test_l2_invariant_any_liquidity_change_passing_preds_meets_floor():
    """Инвариант слоя 2: чужие действия — широкий вывод любого размера, mint/burn узких позиций где угодно, продажа и
    рост цены; если все условия tx истинны на слотах после них — наши ноги дают ≥ порога выхода."""
    rng = random.Random(1712)
    checked = held = blocked = 0
    gp = GateParams(buf=0.0, l2=True, l2_max_preds=60)
    for case in range(50):
        nets_a = {t: rng.choice((1, -1)) * rng.randint(1, 4) * 10 ** 17 for t in rng.sample(range(-2000, 2000, 10), 14)}
        a = pool(P1, COLL, WETH, 2 * 10 ** 18, ticks=nets_a)
        b = pool(P2, COLL, USDC, 10 ** 18, tick=rng.randint(-50, 50) * 10)
        w = pool(P3, WETH, USDC, 5 * 10 ** 18, tick=100)
        st = states(a, b, w)
        plan = Book(pools(a, b, w), Params(mids=MIDS, min_edge=0.0, max_move=0.3, max_out_frac=1.0)).plan(
            COLL, USDC, rng.randint(1, 30) * 10 ** 16, repaid_per_coll=0.8)
        if not plan["legs"]:
            continue
        legs = [{"amount": l["amount"], "hops": l["hops"]} for l in plan["legs"]]
        floor = gates.route_out_at(legs, COLL, st, 0.0, MIDS, GateParams(buf=0.0)) * rng.uniform(0.6, 0.95)
        g = gates.gate(legs, COLL, st, floor, MIDS, gp)
        if g is None:
            continue
        _x, preds = g
        for _trial in range(40):
            live, stores = {}, {}
            for s0 in (a, b, w):
                sp = SimPool(s0)
                sp.tk, sp.net = list(s0.ticks), dict(s0.net)
                for _op in range(rng.randint(0, 3)):
                    kind = rng.random()
                    if kind < 0.35:                                       # широкий вывод: L всех отрезков − D
                        D = int(sp.L * rng.uniform(0, 0.5))
                        sp.L -= D
                        if not _segments_ok(sp):
                            sp.L += D
                    elif kind < 0.7:                                      # узкая позиция: mint или burn
                        t1, t2 = sorted(rng.sample(range(-2000, 2001, 10), 2))
                        d = rng.choice((1, -1)) * rng.randint(1, 3) * 10 ** 17
                        old = (sp.L, dict(sp.net), list(sp.tk))
                        for t, v in ((t1, d), (t2, -d)):
                            sp.net[t] = sp.net.get(t, 0) + v
                            if t not in sp.tk:
                                sp.tk = sorted(sp.tk + [t])
                        if t1 <= sp.tc < t2:
                            sp.L += d
                        if sp.L < 0 or not _segments_ok(sp):
                            sp.L, sp.net, sp.tk = old
                    else:                                                 # продажа (против нас или в нашу пользу)
                        tin = s0.t0 if rng.random() < 0.7 else s0.t1
                        depth = sp.L / sp.sp if tin == s0.t0 else sp.L * sp.sp
                        o, s2 = sp.step(tin, rng.uniform(0, 0.1) * depth, partial=True)
                        if o > 0:
                            sp.apply(tin, o, s2)
                live[s0.addr], stores[s0.addr] = sp, _store(s0, sp)
            if not all(_true(pr, stores[pr["params"]["address"]]) for pr in preds):
                blocked += 1
                continue
            checked += 1
            total = 0.0
            for lg in legs:
                amt, tin = float(lg["amount"]), COLL
                for addr, tout in lg["hops"]:
                    o, s2 = live[addr].step(tin, amt)
                    live[addr].apply(tin, o, s2)
                    amt, tin = o, tout
                total += amt
            held += total >= floor * (1 - 1e-6)
    assert checked >= 150 and held == checked and blocked > 0, (checked, held, blocked)


def test_l2_preds_count_budget_and_worst_depth():
    nets = {t: (10 ** 16 if (t // 50) % 2 else -10 ** 16) for t in range(-1000, 1000, 50)}   # почти ровная L
    a = pool(P1, COLL, USDC, 2 * 10 ** 18, ticks=nets)
    legs, st = legs1(P1, 10 ** 16), states(a)
    gp = GateParams(l2=True, l2_max_preds=60)
    pr = gates.l2_preds(legs, COLL, st, 0.05, MIDS, gp)
    r = gates._route_sim(legs, COLL, st, 0.05, MIDS, gp, 0.0)
    assert pr is not None and gates._l2(r[0], st, 0.05, MIDS, gp, True) == len(pr)
    ops = [p["params"]["op"] for p in pr]
    assert ops[:2] == ["<=", ">="] and set(ops[2:]) == {"="}                  # потолок √P, L ≥ T, зона
    T, R, _tc, _lo = gates.l2_reach(a, COLL, 0.05, gp)
    assert pv(pr[1])[2] == T and R > 0
    assert gates.l2_preds(legs, COLL, st, 0.05, MIDS, GateParams(l2=True, l2_max_preds=3)) is None   # не влезает
    x_small = gates.safe_move(legs, COLL, st, 0.9 * gates.route_out_at(legs, COLL, st, 0, MIDS, GateParams()), MIDS,
                              GateParams(l2=True, l2_max_preds=8))
    x_big = gates.safe_move(legs, COLL, st, 0.9 * gates.route_out_at(legs, COLL, st, 0, MIDS, GateParams()), MIDS, gp)
    assert x_small < x_big                                                    # бюджет условий режет допуск
    wf = gates.worst_fields(legs, COLL, st, 0.05, MIDS, gp)
    Lw = [v for (_a, s, m, v) in wf["fields"] if m == LIQ_MASK][0]
    assert T <= Lw                                                             # худшая точка: L на пороге − D, D ≤ L − T
    allp = gates.pool_preds(legs, COLL, st, 0.05, MIDS, gp)
    thr, lmin, zone = gates.preds_bounds(allp, st)
    assert lmin == {P1: T} and thr[P1] == pv(allp[0])[2]                      # порог ворот, а не потолок
    assert zone[P1] and zone[P1] <= set(a.ticks)
    assert gates.worst_at(thr, lmin, zone, st) == wf


def test_l2_zone_skips_fully_burned_tick():
    """Учения №5–6: тик, у которого вывели всю ликвидность (gross 0), в окне остаётся — бит карты и net его не ждём."""
    a = pool(P1, COLL, USDC, 2 * 10 ** 18, ticks={-100: 10 ** 16, -50: -10 ** 16})
    a.gross = {-100: 10 ** 16, -50: 0}
    zp = gates._zone_preds(a, -200, 0)
    ts = gates.ticks_slot(a.venue)
    slots = {int(p["params"]["slot"], 16) for p in zp}
    assert gates._mkey(-100, ts) in slots and gates._mkey(-50, ts) not in slots
    word = [p for p in zp if int(p["params"]["slot"], 16) == gates._mkey(-1, ts + 1)][0]["params"]
    assert int(word["value"], 16) == 1 << ((-100 // 10) & 255)              # бит только у живого тика


def test_l2_thick_current_segment_picks_tight_T_and_worst_point_walks_up():
    """17.12 вечер (реплей: слой 2 с T от самого тонкого отрезка терял 5 из 8 целей): цена в толстом отрезке, ниже —
    тонкий. T = 0.9·L текущего: вывод мал, tx выключена в тонком отрезке; худшая точка — нижняя граница, где
    «L ≥ T» истинно, а не порог ворот."""
    a = pool(P1, COLL, USDC, 4 * 10 ** 18, ticks={-300: 5 * 10 ** 17, -100: 3 * 10 ** 18})   # ниже −100 L = 10**18
    legs, st = legs1(P1, 10 ** 16), states(a)
    gp = GateParams(l2=True, l2_max_preds=60)
    T1 = gates.l2_reach(a, COLL, 0.02, gp)[0]
    assert gates.l2_cands(a, COLL, 0.02, gp) == [T1, int(4 * 10 ** 18 * 0.9)]
    out_old = gates.route_out_at(legs, COLL, st, 0.02, MIDS, GateParams(l2=True, l2_max_preds=60, l2_drop=0.1))
    assert out_old > 0
    pr = gates.pool_preds(legs, COLL, st, 0.02, MIDS, gp)
    thr, lmin, zone = gates.preds_bounds(pr, st)
    assert lmin[P1] == int(4 * 10 ** 18 * 0.9)                                 # выбран T от текущего отрезка
    wf = gates.worst_at(thr, lmin, zone, st)
    f = {m: v for (_a, _s, m, v) in wf["fields"]}
    assert f[gates.SQRTP_MASK] == thr[P1] and f[LIQ_MASK] == lmin[P1]        # порог с L = T (чужой широкий mint)


def test_l2_wide_mint_into_thin_segment_keeps_floor():
    """2-е ревью 17.12: широкий mint (оба края вне зоны) условия не видят — он поднимает L тонкого отрезка до T, и tx
    исполнима на пороге в тонком отрезке. Модель считает и эти точки (L = T): при истинных условиях выход ≥ порога."""
    from dex.router import Q96
    for amt in (10 ** 15, 10 ** 16, 10 ** 17):
        for thin in (5 * 10 ** 16, 3 * 10 ** 17, 10 ** 18):
            a = pool(P1, COLL, USDC, 4 * 10 ** 18, ticks={-2000: thin, -100: 4 * 10 ** 18 - thin, 1900: -4 * 10 ** 18})
            legs, st = legs1(P1, amt), states(a)
            gp = GateParams(l2=True, l2_max_preds=60, buf=0.0)
            base = gates.route_out_at(legs, COLL, st, 0.0, (), GateParams(buf=0.0))
            for fr in (0.95, 0.9, 0.8):
                g = gates.gate(legs, COLL, st, base * fr, (), gp)
                if g is None:
                    continue
                thr, lmin, _z = gates.preds_bounds(g[1], st)
                tt = gates.tick_at_sqrt_ratio(thr[P1])
                Lseg = a.liq - sum(a.net[k] for k in a.ticks if tt < k <= a.tick)
                M = max(0, lmin[P1] - Lseg)
                sp = SimPool(a)
                sp.tk, sp.net = list(a.ticks), dict(a.net)
                sp.sp, sp.tc, sp.L = thr[P1] / Q96, tt, Lseg + M
                sp.net[-2000] += M
                sp.net[1900] -= M
                assert all(_true(q, _store(a, sp)) for q in g[1])
                out, _ = sp.step(COLL, float(legs[0]["amount"]))
                assert out >= base * fr * (1 - 1e-6), (amt, thin, fr, out / (base * fr))
