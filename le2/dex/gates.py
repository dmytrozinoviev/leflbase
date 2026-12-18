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
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from typing import Mapping

from dex.pools import PoolState
from dex.router import GAS_PER_LEG, SimPool, hop_gas, sqrt_at, tick_gas
from dex.tickmath import sqrt_ratio_at_tick, tick_at_sqrt_ratio
from eth_utils import keccak
from exec.validity import pred_storage

SQRTP_MASK = (1 << 160) - 1
LIQ_MASK = (1 << 128) - 1
STAKED_SLOT = {"slipstreamN": 12, "slipstream": 15, "slipstream2": 15, "slipstream3": 15}   # stakedLiquidity, 113/113 17.12
TICK_MASK = 0xFFFFFF << 160                          # int24 tick в слоте slot0 сразу за √P (Uniswap, Pancake, SlipStream)
LIQ_SLOT = {"uniswap": 4, "pancake": 5, "slipstreamN": 13,             # золотые векторы 17.12 (tools/pool_slots.py)
            "slipstream": 16, "slipstream2": 16, "slipstream3": 16}
MAX_MOVE_ITERS = 14
L2_MAX_STARTS = 16                                   # точек старта слоя 2 на пул (больше — одна, строже)
LOW128 = (1 << 128) - 1
NET_MASK = LOW128 << 128                             # Tick.Info слово 0: liquidityGross (младшие 128) | liquidityNet (старшие)


@dataclass
class GateParams:
    mid_move: float = 0.003        # допуск магистральных пулов (v1 V6_VT_SAFE_MID_MOVE)
    buf: float = 0.01              # запас модели к порогу выхода (v1 V6_VT_SAFE_MODEL_BUF)
    max_move: float = 0.15         # потолок допуска пулов залога (v1 V6_VT_SAFE_MAX_MOVE)
    l_min_frac: float = 0.0        # L ≥ доля·L₀ на каждом пуле; 0 — без условия глубины
    max_pools: int = 4             # больше пулов в маршруте — не ставим (v1 V6_VT_SAFE_MAX_POOLS)
    l2: bool = False               # слой 2 (аудит §9.2, 17.12): условия на ликвидность зоны — карта тиков, net тиков, L ≥ T
    l2_drop: float = 0.1           # T = (1 − доля)·min L достижимых отрезков
    up_move: float = 0.01          # потолок движения цены в нашу пользу (√P), чтобы достижимые отрезки были известны
    l2_max_preds: int = 40         # бюджет условий слоя 2 на tx (секвенсер — 64 условия; прочие ≤ 23); больше — x меньше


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


def ticks_slot(venue: str) -> int | None:
    """mapping ticks (золотые векторы 17.12, 44 пула): слот L + 1; tickBitmap — L + 2."""
    ls = liq_slot(venue)
    return None if ls is None else ls + 1


L2_WHY: dict[str, int] = {}     # причины, по которым слой 2 не строится (диагностика реплея / учений)


def _l2_no(why: str) -> None:
    L2_WHY[why] = L2_WHY.get(why, 0) + 1


def _mkey(key: int, slot: int) -> int:
    """Слот mapping(intN => …)[key] при базе slot: keccak(int256(key) · slot)."""
    return int.from_bytes(keccak((key & ((1 << 256) - 1)).to_bytes(32, "big") + slot.to_bytes(32, "big")), "big")


def _cap(st: PoolState, tin: str, up: float) -> int:
    """Потолок √P в нашу пользу (сдвиг цены на up): продаём token0 (порог снизу) — √P ≤ √P₀·√(1+up), token1 — ≥ √P₀/√(1+up)."""
    s = math.sqrt(1.0 + up)
    return min(SQRTP_MASK, math.floor(st.sqrt_p * s)) if tin == st.t0 else max(1, math.ceil(st.sqrt_p / s))


def l2_reach(st: PoolState, tin: str, move: float, p: GateParams) -> tuple[int, int, int, int] | None:
    """(T, R, тик потолка, min L): T = (1 − l2_drop)·min L отрезков, где цена может быть к исполнению ([порог,
    потолок]), R = max L этих отрезков − T. None — границы вне окна тиков."""
    if st.ticks is None or st.sqrt_p <= 0:
        return None
    try:
        t_thr, t_cap = tick_at_sqrt_ratio(_thr(st, tin, move)), tick_at_sqrt_ratio(_cap(st, tin, p.up_move))
    except ValueError:
        return None
    tu, td = max(t_thr, t_cap), min(t_thr, t_cap)
    if not st.lo <= td <= tu <= st.hi:
        _l2_no("порог/потолок вне окна тиков")
        return None
    net, L, Ls = st.net or {}, st.liq, [st.liq]
    for k in st.ticks:                               # вверх: пересекаем (tick, tu]
        if st.tick < k <= tu:
            L += net.get(k, 0)
            Ls.append(L)
    L = st.liq
    for k in reversed(st.ticks):                     # вниз: пересекаем (td, tick]
        if td < k <= st.tick:
            L -= net.get(k, 0)
            Ls.append(L)
    lo = min(Ls)
    if lo <= 0:
        _l2_no("пустой отрезок в [порог, потолок]")
        return None
    T = math.floor(lo * (1.0 - p.l2_drop))
    return T, max(Ls) - T, t_cap, lo


def _zone_preds(st: PoolState, z_lo: int, z_hi: int, count: bool = False) -> list[dict] | int | None:
    """Зона [z_lo, z_hi] (тики, которые может пересечь наш своп): liquidityNet каждого инициализированного тика ==
    нынешнему (вывод или mint с краем в зоне меняет net — tx выключена) и биты карты тиков зоны == нынешним (новый тик в
    зоне — тоже). None — площадка без сверенных слотов, шаг тиков неизвестен или зона шире окна."""
    ts = ticks_slot(st.venue)
    if ts is None or st.spacing <= 0 or z_lo < st.lo or z_hi > st.hi:
        _l2_no("площадка без слотов" if ts is None or st.spacing <= 0 else "зона свопа шире окна тиков")
        return None
    if count:                                        # бисекция допуска: только число условий (без keccak)
        i, j = bisect_left(st.ticks, z_lo), bisect_right(st.ticks, z_hi)
        return (j - i) + ((z_hi // st.spacing) >> 8) - ((z_lo // st.spacing) >> 8) + 1
    net, out, words = st.net or {}, [], {}
    gross = st.gross or {}
    live = [k for k in st.ticks if gross.get(k, 1) > 0]   # учения №5–6: полный вывод оставляет тик в окне с gross 0,
    for k in live:                                        # а бит карты на цепи снят — «=» не совпадало
        if z_lo <= k <= z_hi:
            out.append(pred_storage(st.addr, _mkey(k, ts), "=", (net.get(k, 0) & LOW128) << 128, NET_MASK))
    c_lo, c_hi = z_lo // st.spacing, z_hi // st.spacing
    for c in range(c_lo, c_hi + 1):                 # маска — биты зоны в каждом слове, значение — инициализированные тики
        m, v = words.get(c >> 8, (0, 0))
        words[c >> 8] = (m | 1 << (c & 255), v)
    for k in live:
        c = k // st.spacing
        if c_lo <= c <= c_hi:
            m, v = words[c >> 8]
            words[c >> 8] = (m, v | 1 << (c & 255))
    for w, (m, v) in sorted(words.items()):
        out.append(pred_storage(st.addr, _mkey(w, ts + 1), "=", v, m))
    return out


def l2_preds(legs: list[dict], coll: str, states: Mapping[str, PoolState], move: float, mids,
             p: GateParams) -> list[dict] | None:
    """Слой 2 для ног при допуске move: по пулу — потолок √P, L ≥ T, условия зоны. Зона — от потолка до конца нашего
    свопа из порога (модель с L − R). None — не строится или условий больше бюджета `l2_max_preds`."""
    r = _route_sim(legs, coll, states, move, mids, p, 0.0)
    return None if r is None else _l2(r[0], states, move, mids, p, False)


def _l2(sim: dict, states: Mapping[str, PoolState], move: float, mids, p: GateParams, count: bool):
    """Условия слоя 2 (или их число при count) по пулам после нашего свопа `sim` (`_route_sim`)."""
    out: list[dict] = []
    n = 0
    for addr, (sp, tin, _t0, edge, T) in sim.items():
        st = states[addr]
        if is_mid(st, mids):                         # магистральные пулы — прежняя модель (строгая глубина + «L ≥
            continue                                 # доля»), без слоя 2 (реплей 17.12: их зоны съедали допуск и бюджет)
        end = min(sp.tc, edge) if tin == st.t0 else max(sp.tc, edge)
        r = l2_reach(st, tin, move, p)
        slot, ls = sqrtp_slot(st.venue), liq_slot(st.venue)
        if r is None or slot is None or ls is None or not T or T <= 0:
            if r is not None:
                _l2_no("нет слота √P/L")
            return None
        _T1, _R, t_cap, _lo = r
        zp = _zone_preds(st, min(end, t_cap), max(end, t_cap), count)
        if zp is None:
            return None
        n += 2 + (zp if count else len(zp))
        if n > p.l2_max_preds:
            _l2_no("бюджет условий")
            return None
        if not count:
            out.append(pred_storage(st.addr, slot, "<=" if tin == st.t0 else ">=", _cap(st, tin, p.up_move), SQRTP_MASK))
            out.append(pred_storage(st.addr, ls, ">=", T, LIQ_MASK))
            out += zp
    return n if count else out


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


def l2_cands(st: PoolState, tin: str, move: float, p: GateParams) -> list[int]:
    """Кандидаты T условия «L ≥ T» (17.12 вечер, реплей: T от самого тонкого отрезка пропускает вывод всей базы, пока
    цена в толстом отрезке): (1 − l2_drop)·min L отрезков [порог, потолок] и (1 − l2_drop)·L текущего отрезка — tx
    выключена в отрезках тоньше T, зато вывод D ≤ L(a) − T мал. Выбор — по худшему выходу (`_route_sim`)."""
    r = l2_reach(st, tin, move, p)
    if r is None:
        return []
    T2 = math.floor(st.liq * (1.0 - p.l2_drop))
    return [r[0]] + ([T2] if T2 > r[0] else [])


def _l2_starts(st: PoolState, tin: str, move: float, p: GateParams, T: int | None = None) -> list[SimPool] | None:
    """Слой 2: точки, из которых может начаться наш своп при истинных условиях, — порог и каждая граница тика между
    порогом и потолком; в отрезке тоньше T tx исполнима только после чужого широкого mint до T; чужой широкий вывод
    D ≤ min(L(a) − T, min L достижимых отрезков): «L ≥ T» на a и позиции, покрывающие всю зону, покрывают и самый тонкий
    её отрезок (net тиков зоны закреплены). Выход пула — минимум по точкам (`_route_sim`). Точек больше L2_MAX_STARTS —
    одна: порог с наибольшим D (строже)."""
    base, r = _shifted(st, tin, move, 0.0), l2_reach(st, tin, move, p)
    if base is None or r is None:
        return None
    T1, _R, t_cap, lmin = r
    T = T1 if T is None else T

    def at(sp: float, L: float, tc: int) -> SimPool:
        q = SimPool(st)
        q.sp, q.L, q.tc = sp, L, tc
        # L(a) ≥ T: чужой широкий вывод D ≤ min(L(a) − T, lmin); L(a) < T: tx исполнима только после чужого широкого
        # mint M ≥ T − L(a) (оба края вне зоны — условия его не видят; 2-е ревью 17.12) — худший — наименьший: red = −M
        q.red = float(max(0, min(L - T, lmin))) if L >= T else float(L - T)
        return q
    out, net, L = [at(base.sp, base.L, base.tc)], st.net or {}, base.L
    if tin == st.t0:                                 # порог снизу: границы (порог, потолок] — над каждой отрезок a
        for k in st.ticks:
            if base.tc < k <= t_cap:
                L += net.get(k, 0)
                out.append(at(sqrt_at(k), L, k))
    else:                                            # порог сверху: границы (потолок, порог] — под каждой отрезок a
        for k in reversed(st.ticks):
            if t_cap < k <= base.tc:
                L -= net.get(k, 0)
                out.append(at(sqrt_at(k), L, k - 1))
    if len(out) > L2_MAX_STARTS:
        q = out[0]
        q.red = max(x.red for x in out)
        return [q]
    return out


def _route_sim(legs: list[dict], coll: str, states: Mapping[str, PoolState], move: float, mids, p: GateParams,
               l_frac: float) -> tuple[dict[str, tuple[SimPool, str, int, int]], float] | None:
    """Наши ноги (по порядку, общие пулы — последовательно) из цен пулов, сдвинутых против нас: пулы залога — на move,
    магистральные — на p.mid_move; глубина — × l_frac; слой 2 — худшая точка старта (`_l2_starts`). ({пул: (пул после
    свопа, что продаём, тик до, самый дальний конец свопа первой ноги по точкам старта слоя 2)}, выход). None — ноги не
    исполнимы по модели."""
    want = _route(legs, coll, states)
    if want is None:
        return None
    sim: dict[str, tuple[SimPool, str, int, int, int]] = {}
    total = 0.0
    for leg in legs:
        a, tin = float(leg["amount"]), coll
        for addr, tout in leg["hops"]:
            if addr not in sim:
                st = states[addr]
                mv = p.mid_move if is_mid(st, mids) else move
                edge, T_ = None, 0
                if p.l2 and not is_mid(st, mids):    # худшая из точек старта, лучший из кандидатов T (на объёме ноги)
                    sp, best = None, None
                    for T in l2_cands(st, tin, mv, p):
                        cs = _l2_starts(st, tin, mv, p, T)
                        if not cs:
                            continue
                        runs = [(q.step(tin, a), q) for q in cs]
                        w_ = min(runs, key=lambda x: x[0][0])
                        if best is None or w_[0][0] > best:
                            ends = [r[1][2] for r, _q in runs]
                            best, sp, T_ = (w_[0][0], w_[1], T)
                            edge = min(ends) if tin == st.t0 else max(ends)   # самый дальний конец свопа — граница зоны
                    if sp is None:
                        _l2_no("нет точек старта")
                else:
                    sp = _shifted(st, tin, mv, l_frac)
                if sp is None:
                    return None
                sim[addr] = (sp, tin, sp.tc, sp.tc if edge is None else edge, T_)
            sp = sim[addr][0]
            out, s2 = sp.step(tin, a)
            if out <= 0:
                return None
            sp.apply(tin, out, s2)
            a, tin = out, tout
        total += a
    return sim, total


def route_out_at(legs: list[dict], coll: str, states: Mapping[str, PoolState], move: float, mids,
                 p: GateParams) -> float:
    """Выход фиксированных ног (ноги по порядку, общие пулы — последовательно) при ценах пулов, сдвинутых против нас:
    пулы залога — на move, магистральные — на p.mid_move; глубина — × p.l_min_frac. 0 — ноги не исполнимы по модели."""
    r = _route_sim(legs, coll, states, move, mids, p, p.l_min_frac)
    if r is None:
        return 0.0
    total = r[1]
    if p.l2 and _l2(r[0], states, move, mids, p, True) is None:
        return 0.0                                   # слой 2 не строится или не влезает в бюджет условий — x меньше
    return total


def route_ticks(legs: list[dict], coll: str, states: Mapping[str, PoolState], move: float, mids,
                p: GateParams) -> dict[str, int] | None:
    """Инициализированные тики, которые пересекут НАШИ ноги, если цены пулов залога сдвинуты против нас на move (как в
    `route_out_at`): {пул: тиков}. Газ выстрела, впущенного воротами на сдвиге до x, считается здесь, а не только на
    текущей цене (17.12: лимит по текущей цене — откат по газу, если в сдвинутой области тики гуще). None — не исполнимо."""
    r = _route_sim(legs, coll, states, move, mids, p, 0.0)
    if r is None:
        return None
    return {a: abs(bisect_right(sp.tk, sp.tc) - bisect_right(sp.tk, t0)) for a, (sp, _tin, t0, _e, _T) in r[0].items()}


def legs_gas(legs: list[dict], coll: str, states: Mapping[str, PoolState], moves, mids, p: GateParams) -> int:
    """Газ ног (без обвязки контракта) — худший по точкам сдвига `moves` цен пулов залога против нас (`route_ticks`);
    точка, где ноги не исполнимы (за окном), пропускается. 0 — нигде не исполнимо."""
    worst = 0
    for mv in moves:
        ticks = route_ticks(legs, coll, states, mv, mids, p)
        if ticks is not None:
            g = (sum(GAS_PER_LEG + sum(hop_gas(states[a]) for a in leg["pools"]) for leg in legs)
                 + sum(tick_gas(states[a], n, sum(a in leg["pools"] for leg in legs)) for a, n in ticks.items()))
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
    preds = pool_preds(legs, coll, states, move, mids, p)
    return None if preds is None else worst_at(*preds_bounds(preds, states, True), states)


def worst_at(thr: Mapping[str, int], lmin: Mapping[str, int] | None, zone: Mapping[str, set] | None,
             states: Mapping[str, PoolState]) -> dict | None:
    """Худшая точка пулов по порогам √P {пул: порог} (из `worst_fields` или из условий стоящей tx — повтор симуляции,
    17.12): √P на пороге, тик и активная L — как после свопа до него по нынешнему окну тиков. lmin {пул: T} (слой 2) —
    широкий вывод D, который пропустит условие «L ≥ T»: D = min(L на пороге − T, min L отрезков зоны за порогом) —
    позиции, покрывающие зону, покрывают и её тонкий отрезок (иначе точка несогласована — откат «LS» в учениях №5);
    zone {пул: тики зоны из условий}. stakedLiquidity SlipStream — не больше L (L поднимает симуляция)."""
    out, staked = [], []
    for addr, sp in thr.items():
        st = states.get(addr)
        if st is None:
            return None
        slot, ls = sqrtp_slot(st.venue), liq_slot(st.venue)
        if slot is None or ls is None or st.ticks is None or st.sqrt_p <= 0:
            return None
        try:
            t = tick_at_sqrt_ratio(sp)
        except ValueError:
            return None
        if not st.lo <= t <= st.hi:
            return None
        net, down = st.net or {}, t < st.tick
        crossed = [k for k in st.ticks if (t < k <= st.tick if down else st.tick < k <= t)]   # вниз (t, tick], вверх (tick, t]
        L = st.liq - sum(net.get(k, 0) for k in crossed) if down else st.liq + sum(net.get(k, 0) for k in crossed)
        T = (lmin or {}).get(addr)
        minted = T is not None and T > L             # на пороге «L ≥ T» истинно только после чужого широкого mint до T
        if minted:                                   # (оба края вне зоны; 2-е ревью 17.12) — худшая точка: L = T, D = 0
            L = T
        if L < 0 or L > LIQ_MASK or (T is not None and T > L):
            return None
        if T is not None and not minted:
            D, run = L - T, L
            path = sorted((k for k in (zone or {}).get(addr, ()) if (k <= t if down else k > t)), reverse=down)
            for k in path:                           # отрезки зоны за порогом в сторону нашего свопа
                run = run - net.get(k, 0) if down else run + net.get(k, 0)
                D = min(D, max(0, run))
            L -= max(0, D)
        out += [(addr, slot, SQRTP_MASK, sp), (addr, slot, TICK_MASK, (t & 0xFFFFFF) << 160), (addr, ls, LIQ_MASK, L)]
        if st.venue in STAKED_SLOT:
            staked.append((addr, STAKED_SLOT[st.venue], tuple(crossed), down, L, ls))
    return {"fields": out, "staked": staked}


def preds_bounds(preds: list[dict], states: Mapping[str, PoolState], keep_zone: bool = True
                 ) -> tuple[dict[str, int], dict[str, int], dict[str, set]]:
    """Из условий tx: пороги √P ворот {пул: значение}, «L ≥ T» слоя 2 {пул: T} и тики зоны {пул: {тик}} — для
    `worst_at` (повтор симуляции). Порог √P — первое условие √P пула (`pool_preds` ставит порог ворот раньше потолка
    слоя 2 на том же слоте)."""
    thr, lmin, zone = {}, {}, {}
    slots: dict[str, set] = {}
    for q in (x["params"] for x in preds if x.get("type") == "storage"):
        st = states.get(q["address"].lower())
        if st is None:
            continue
        slot, mask, v = int(q["slot"], 16), int(q.get("mask", "0x0"), 16), int(q["value"], 16)
        if mask == SQRTP_MASK and slot == sqrtp_slot(st.venue):
            thr.setdefault(st.addr, v)
        elif mask == LIQ_MASK and slot == liq_slot(st.venue) and q["op"] == ">=":
            lmin[st.addr] = v
        elif mask == NET_MASK and q["op"] == "=":
            slots.setdefault(st.addr, set()).add(slot)
    for addr, ss in slots.items():
        st, ts = states[addr], ticks_slot(states[addr].venue)
        zone[addr] = {k for k in (st.ticks or ()) if _mkey(k, ts) in ss} if keep_zone and ts is not None else set()
    return thr, lmin, zone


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
    if p.l2:
        l2 = l2_preds(legs, coll, states, move, mids, p)
        if l2 is None:
            return None
        out += l2
    return out


def gate(legs: list[dict], coll: str, states: Mapping[str, PoolState], floor_out: float, mids,
         p: GateParams) -> tuple[float, list[dict]] | None:
    """(допуск x, условия) для ног плана или None — не окупается без сдвига либо условие не построить."""
    x = safe_move(legs, coll, states, floor_out, mids, p)
    if x <= 0:
        return None
    preds = pool_preds(legs, coll, states, x, mids, p)
    return (x, preds) if preds else None

