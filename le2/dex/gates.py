"""Ворота по цене и глубине пулов — условия validity tx «пулы маршрута не хуже порога» (G3).

Перенос v1 SS3 (`workers/v6_batch.py` `sqrtp_slot`, `safe_pool_preds`, `safe_move`; `core/adapters/morpho_v5_router.py`
`route_out_at`, `is_mid_pool`; LIVE 10.11, форк cbXRP 2459: «условие истинно, а tx в минус» — 0 из 24) без глобального
состояния и флагов, поверх `dex/router.SimPool`. Секвенсер проверяет условия прямо перед tx, в том числе после чужой
продажи раньше в том же блоке: если она сдвинула цену за порог, наша tx не включается и ничего не стоит.

- Продаём token0 → √P падает: условие √P ≥ √P₀·√(1−x); продаём token1 → √P растёт: √P ≤ √P₀/√(1−x). Пул, через который
  маршрут идёт в обе стороны, — порог не однозначен, не ставим.
- x — наибольший сдвиг цены пулов залога против нас, при котором ФИКСИРОВАННЫЕ ноги (как в calldata) по модели с тиками
  дают ≥ порога выхода (долг + газ по ставке + минимум, × (1 + буфер)); магистральные пулы (оба токена — магистральные)
  сдвинуты на свой малый допуск. Бисекция.
- Отличие от v1: сдвиг цены в модели идёт по тикам (L меняется на пересечённых тиках; в v1 L оставалась прежней).
- Глубина (`l_min_frac` > 0): условие L ≥ доля·L₀. На цепи оно видит только АКТИВНУЮ L, а за ближайшим тиком
  ликвидность могли вывести целиком (ревью 15.12: позиция кончается на соседнем тике). Поэтому модель строгая: L = доля·L₀
  ровно в диапазоне вокруг сдвинутой цены (границы — инициализированные тики прочитанного состояния; вывод позиций
  тики только убирает, диапазон шире), за его край не продаём (выход 0, как за окном). Это верно без чужого mint в том
  же блоке. 0 — условия L нет, модель как в v1 (вывод ликвидности не прикрыт).
- Пул без прочитанного окна тиков (`ticks is None`) — выход 0 (fail-closed, как `Pools.fresh`).
- Слот √P: Uniswap V3 и PancakeSwap V3 — 0, все Aerodrome SlipStream — 6 (v1 10.11, 128 пулов роутера; +72 пула 17.12 — те же фабрики). Слот L
  (младшие 128 бит; золотые векторы 17.12 с le2-base, блок 71 577 9xx, `eth_getStorageAt` против `liquidity()` на
  каждом пуле площадки, расхождений 0): Uniswap V3 — 4 (64 пула), Pancake — 5 (23), SlipStream новой фабрики
  (`slipstreamN`) — 13, старые `slipstream` / `slipstream3` / `slipstream2` — 16 (44 / 19 / 6). Площадка вне таблицы при
  `l_min_frac` > 0 не ставится (fail-closed).
"""
from __future__ import annotations

import math
from bisect import bisect_right
from dataclasses import dataclass
from typing import Mapping

from dex.pools import PoolState
from dex.router import GAS_PER_LEG, SimPool, hop_gas, sqrt_at
from dex.tickmath import tick_at_sqrt_ratio
from exec.validity import pred_storage

SQRTP_MASK = (1 << 160) - 1
LIQ_MASK = (1 << 128) - 1
STAKED_SLOT = {"slipstreamN": 12, "slipstream": 15, "slipstream2": 15, "slipstream3": 15}   # stakedLiquidity, 113/113 17.12
TICK_MASK = 0xFFFFFF << 160                          # int24 tick в слоте slot0 сразу за √P (Uniswap, Pancake, SlipStream)
LIQ_SLOT = {"uniswap": 4, "pancake": 5, "slipstreamN": 13,             # золотые векторы 17.12 (tools/pool_slots.py)
            "slipstream": 16, "slipstream2": 16, "slipstream3": 16}
MAX_MOVE_ITERS = 14


@dataclass
class GateParams:
    mid_move: float = 0.003        # допуск магистральных пулов (v1 V6_VT_SAFE_MID_MOVE)
    buf: float = 0.01              # запас модели к порогу выхода (v1 V6_VT_SAFE_MODEL_BUF)
    max_move: float = 0.15         # потолок допуска пулов залога (v1 V6_VT_SAFE_MAX_MOVE)
    l_min_frac: float = 0.0        # L ≥ доля·L₀ на каждом пуле; 0 — без условия глубины
    max_pools: int = 4             # больше пулов в маршруте — не ставим (v1 V6_VT_SAFE_MAX_POOLS)


def sqrtp_slot(venue: str) -> int | None:
    v = (venue or "").lower()
    if v in ("uniswap", "pancake"):
        return 0
    if v.startswith("slipstream"):
        return 6
    return None


def liq_slot(venue: str) -> int | None:
    return LIQ_SLOT.get(venue or "")                 # имя площадки как в pools.json (slipstreamN — с заглавной)


def is_mid(st: PoolState, mids) -> bool:
    return st.t0 in mids and st.t1 in mids


def _route(legs: list[dict], coll: str, states: Mapping[str, PoolState]) -> dict[str, str] | None:
    """Пул → токен, который в него продаём. None — пула нет, токен не его или пул в обе стороны."""
    want: dict[str, str] = {}
    for leg in legs:
        tin = coll
        for addr, tout in leg["hops"]:
            st = states.get(addr)
            if st is None or {tin, tout} != {st.t0, st.t1} or want.get(addr, tin) != tin:
                return None
            want[addr], tin = tin, tout
    return want


def _shifted(st: PoolState, tin: str, move: float, l_frac: float) -> SimPool | None:
    """Пул, цена которого сдвинута против нас на долю move (по тикам), с урезанной глубиной. None — сдвиг выходит
    за прочитанное окно тиков (ликвидность там неизвестна)."""
    if st.ticks is None:
        return None
    p = SimPool(st)
    if p.sp <= 0 or not 0.0 <= move < 1.0:
        return None
    down, k = tin == p.t0, math.sqrt(1.0 - move)
    target = p.sp * k if down else p.sp / k
    L, tc, tk = p.L, p.tc, p.tk
    if down:
        if target < sqrt_at(p.lo):
            return None
        i = bisect_right(tk, tc) - 1
        while i >= 0 and tk[i] >= p.lo and sqrt_at(tk[i]) > target:
            L, tc, i = max(0.0, L - p.net[tk[i]]), tk[i] - 1, i - 1
    else:
        if target > sqrt_at(p.hi):
            return None
        i = bisect_right(tk, tc)
        while i < len(tk) and tk[i] <= p.hi and sqrt_at(tk[i]) <= target:
            L, tc, i = max(0.0, L + p.net[tk[i]]), tk[i], i + 1
    if l_frac > 0:                                   # строгая глубина: только активный диапазон, L = доля·L₀
        j = bisect_right(tk, tc)
        lo = tk[j - 1] if j > 0 and tk[j - 1] >= p.lo else p.lo
        hi = tk[j] if j < len(tk) and tk[j] <= p.hi else p.hi
        L, p.tk, p.net, p.lo, p.hi = l_frac * p.L, [], {}, lo, hi
    p.sp, p.L, p.tc = target, L, tc
    return p


def route_out_at(legs: list[dict], coll: str, states: Mapping[str, PoolState], move: float, mids,
                 p: GateParams) -> float:
    """Выход фиксированных ног (ноги по порядку, общие пулы — последовательно) при ценах пулов, сдвинутых против нас:
    пулы залога — на move, магистральные — на p.mid_move; глубина — × p.l_min_frac. 0 — ноги не исполнимы по модели."""
    want = _route(legs, coll, states)
    if want is None:
        return 0.0
    sim: dict[str, SimPool] = {}
    total = 0.0
    for leg in legs:
        a, tin = float(leg["amount"]), coll
        for addr, tout in leg["hops"]:
            sp = sim.get(addr)
            if sp is None:
                st = states[addr]
                sp = _shifted(st, tin, p.mid_move if is_mid(st, mids) else move, p.l_min_frac)
                if sp is None:
                    return 0.0
                sim[addr] = sp
            out, s2 = sp.step(tin, a)
            if out <= 0:
                return 0.0
            sp.apply(tin, out, s2)
            a, tin = out, tout
        total += a
    return total


def route_ticks(legs: list[dict], coll: str, states: Mapping[str, PoolState], move: float, mids,
                p: GateParams) -> dict[str, int] | None:
    """Инициализированные тики, которые пересекут НАШИ ноги, если цены пулов залога сдвинуты против нас на move (как в
    `route_out_at`): {пул: тиков}. Газ выстрела, впущенного воротами на сдвиге до x, считается здесь, а не только на
    текущей цене (17.12: лимит по текущей цене — откат по газу, если в сдвинутой области тики гуще). None — не исполнимо."""
    want = _route(legs, coll, states)
    if want is None:
        return None
    sim: dict[str, SimPool] = {}
    start: dict[str, int] = {}
    for leg in legs:
        a, tin = float(leg["amount"]), coll
        for addr, tout in leg["hops"]:
            sp = sim.get(addr)
            if sp is None:
                st = states[addr]
                sp = _shifted(st, tin, p.mid_move if is_mid(st, mids) else move, 0.0)
                if sp is None:
                    return None
                sim[addr], start[addr] = sp, sp.tc
            out, s2 = sp.step(tin, a)
            if out <= 0:
                return None
            sp.apply(tin, out, s2)
            a, tin = out, tout
    return {a: abs(bisect_right(sp.tk, sp.tc) - bisect_right(sp.tk, start[a])) for a, sp in sim.items()}


def legs_gas(legs: list[dict], coll: str, states: Mapping[str, PoolState], moves, mids, p: GateParams) -> int:
    """Газ ног (без обвязки контракта) — худший по точкам сдвига `moves` цен пулов залога против нас (`route_ticks`);
    точка, где ноги не исполнимы (за окном), пропускается. 0 — нигде не исполнимо."""
    worst = 0
    for mv in moves:
        ticks = route_ticks(legs, coll, states, mv, mids, p)
        if ticks is not None:
            g = (sum(GAS_PER_LEG + sum(hop_gas(states[a].venue)[0] for a in leg["pools"]) for leg in legs)
                 + sum(n * hop_gas(states[a].venue)[1] for a, n in ticks.items()))
            worst = max(worst, g)
    return worst


def safe_move(legs: list[dict], coll: str, states: Mapping[str, PoolState], floor_out: float, mids,
              p: GateParams) -> float:
    """Наибольший сдвиг цены пулов залога против нас (≤ p.max_move), при котором ноги дают ≥ floor_out × (1 + buf).
    0 — не окупается и без сдвига."""
    need = floor_out * (1.0 + p.buf)

    def ok(x: float) -> bool:
        return route_out_at(legs, coll, states, x, mids, p) >= need

    if not ok(0.0):
        return 0.0
    lo, hi = 0.0, max(0.0, min(0.5, p.max_move))
    if ok(hi):
        return hi
    for _ in range(MAX_MOVE_ITERS):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if ok(mid) else (lo, mid)
    return lo


def _thr(st: PoolState, tin: str, move: float) -> int:
    """Порог √P условия: продаём token0 — √P не ниже √P₀·√(1−x), token1 — не выше √P₀/√(1−x) (округление — в строгую
    сторону)."""
    s = math.sqrt(1.0 - move)
    if tin == st.t0:
        return min(SQRTP_MASK, math.ceil(st.sqrt_p * s))
    return min(SQRTP_MASK, math.floor(st.sqrt_p / s))


def worst_fields(legs: list[dict], coll: str, states: Mapping[str, PoolState], move: float, mids,
                 p: GateParams) -> dict | None:
    """Слой 1 (17.12): худшее состояние пулов, которое пропустят условия ворот, — для симуляции плана. По пулу: √P ровно
    на пороге условия и согласованно тик и активная L, какими их сделал бы своп до этой цены (точная TickMath, L —
    целыми по liquidityNet окна). {"fields": [(пул, слот, маска, значение)], "staked": [(пул, слот, пересечённые тики,
    вниз ли, L на пороге)]} — SlipStream: stakedLiquidity на пороге дочитывает симуляция (`stakedLiquidityNet` тиков; при
    staked > L своп SlipStream падает — учения 17.12, «LS»). None — порог вне прочитанного окна тиков или площадка без
    сверенного слота (условие такой tx и так не строится)."""
    want = _route(legs, coll, states)
    if not want:
        return None
    out, staked = [], []
    for addr, tin in want.items():
        st = states[addr]
        slot, ls = sqrtp_slot(st.venue), liq_slot(st.venue)
        if slot is None or ls is None or st.ticks is None or st.sqrt_p <= 0:
            return None
        thr = _thr(st, tin, p.mid_move if is_mid(st, mids) else move)
        try:
            t = tick_at_sqrt_ratio(thr)
        except ValueError:
            return None
        if not st.lo <= t <= st.hi:
            return None
        net, down = st.net or {}, t < st.tick
        crossed = [k for k in st.ticks if (t < k <= st.tick if down else st.tick < k <= t)]   # вниз (t, tick], вверх (tick, t]
        L = st.liq - sum(net.get(k, 0) for k in crossed) if down else st.liq + sum(net.get(k, 0) for k in crossed)
        if L < 0 or L > LIQ_MASK:
            return None
        out += [(addr, slot, SQRTP_MASK, thr), (addr, slot, TICK_MASK, (t & 0xFFFFFF) << 160), (addr, ls, LIQ_MASK, L)]
        if st.venue in STAKED_SLOT:
            staked.append((addr, STAKED_SLOT[st.venue], tuple(crossed), down, L))
    return {"fields": out, "staked": staked}


def pool_preds(legs: list[dict], coll: str, states: Mapping[str, PoolState], move: float, mids,
               p: GateParams) -> list[dict] | None:
    """Условия validity tx на хранилище пулов маршрута. None — условие не построить: нет пула или состояния, пул в обе
    стороны, пулов больше p.max_pools, площадка без сверенного слота — такую tx не ставим (fail-closed)."""
    want = _route(legs, coll, states)
    if not want or len(want) > max(1, p.max_pools) or not 0.0 <= move < 1.0:
        return None
    out = []
    for addr, tin in want.items():
        st = states[addr]
        slot = sqrtp_slot(st.venue)
        if slot is None or st.sqrt_p <= 0:
            return None
        thr = _thr(st, tin, p.mid_move if is_mid(st, mids) else move)
        out.append(pred_storage(st.addr, slot, ">=" if tin == st.t0 else "<=", thr, SQRTP_MASK))
        if p.l_min_frac > 0:
            ls = liq_slot(st.venue)
            if ls is None or st.liq <= 0:
                return None
            out.append(pred_storage(st.addr, ls, ">=", min(LIQ_MASK, math.ceil(st.liq * p.l_min_frac)), LIQ_MASK))
    return out


def gate(legs: list[dict], coll: str, states: Mapping[str, PoolState], floor_out: float, mids,
         p: GateParams) -> tuple[float, list[dict]] | None:
    """(допуск x, условия) для ног плана или None — не окупается без сдвига либо условие не построить."""
    x = safe_move(legs, coll, states, floor_out, mids, p)
    if x <= 0:
        return None
    preds = pool_preds(legs, coll, states, x, mids, p)
    return (x, preds) if preds else None

