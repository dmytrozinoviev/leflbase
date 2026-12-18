"""Роутер продажи залога — перенос v1 `core/adapters/morpho_v5_router.py` без глобального состояния.

Модель выхода — своп UniV3 шагами между инициализированными тиками (в шаге — формула постоянного произведения на
текущей L, на тике L ± liquidityNet). На форке 15.09 формула предсказала выход трёх ног победителя с ошибкой 0.014%;
модель одной L за краем диапазона переоценивала выход (16 ProfitTooLow, BR9c) — поэтому здесь ТОЛЬКО тики, а за
краем прочитанного окна остаток не продаётся.

Ёмкость общая на блок (урок 2 v1: каждая tx цепочки считала ёмкость от нетронутых пулов): все расчёты одного
раунда идут через один `Book` — симулируемые пулы помнят уже проданное. Бронь под продажу Atlas — тот же `consume`
до своих планов: metacall продаёт раньше нас в том же блоке, и наш выход считается на состоянии ПОСЛЕ него.

Разбивка — «налив»: залог режется на равные куски, каждый уходит в путь с лучшим предельным выходом при уже налитом
объёме; открытие ноги стоит газа её хопов; налив останавливается, когда кусок приносит меньше, чем за него вернуть
Morpho × (1 + min_edge) — это и есть частичная ликвидация «по деньгам».
"""
from __future__ import annotations

import math
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass

from dex.pools import Pools, PoolState

Q96 = float(2 ** 96)
HALF_LN_TICK = 0.5 * math.log(1.0001)
# Газ хопа = a + b × пересечённые инициализированные тики (G18, калибровка 16.12 по трассам реплея пролива, 20 посадок,
# газ вызова пула с колбэком и gauge — docs/2026-12-16_POUR_0306_CHECKS.md §5): uniswap n=29, slipstreamN n=16 (gauge
# проверяет gasleft и платит за тик). Было 90k/130k/200k + 13k за тик: факт/модель 0.58–3.17, стало 0.93–1.13.
# 17.12 (3б): pancake и старые slipstream* — Foundry-форк `contracts/test/GasHop.fork.t.sol` (research/gas_hop, блок
# 71580760, 63 пула × 5 объёмов, 590 свопов; медиана газа при 0 тиков и медиана наклона, выбросы до 26M газа на тонких
# пулах — вне МНК). Контроль метода против G18: uniswap a 114k (модель 101k), slipstreamN 324k (306k) — форк даёт на
# 6–13% больше, поправку не вычитаем (запас). Pancake было 325k (n=2 реплея, ≈100 тиков) — завышение ×2.4.
# 18.12 (ревью п.2 калибровки, research/gas_hop/fit3.py): газ ноги = a + [тики ≥ 1]·cross + b·тики, × `gas_k` пула.
# `cross` — разовая доплата за первое пересечение тика в свопе (gauge/staking, слово битовой карты): p90 остатка над
# a + b·тики по свопам рабочей зоны форка (сдвиг ≤ 4%, 1 348 свопов, 130 пулов). Наклон b по p90 («в лоб») не годится:
# на реальных посадках реплея (66 хопов, до 53 тиков) прежний наклон точен (факт/модель 0.8–1.3), p90 форка завышал ×2–3
# (slipstreamN 11 тиков: факт 992k, модель была бы 3.3M) — у форка почти все свопы с 0–2 тиками. `gas_k` — 21 пул, где
# форк ÷ 1.06 (форк выше факта на 6–13%) превышает модель > 1.10 (вверх до 0.05). Итог: форк факт/модель max 1.88 → 1.16
# (было 10 пулов > 1.35 — лимит ×1.35 их не держал), реальные посадки — max 1.00, p50 0.74 (запас). Выбросы до 26M (17.12)
# — только вне рабочей зоны (сдвиг > 4%), роутер туда не ходит.
GAS_HOP = {"uniswap": (101_000, 24_000), "pancake": (137_000, 40_000), "slipstream": (203_000, 43_000),
           "slipstream2": (198_000, 61_000), "slipstream3": (168_000, 73_000)}
GAS_HOP_DEFAULT, GAS_PER_LEG = (306_000, 63_000), 20_000         # slipstreamN (G18) и неизвестные площадки
GAS_CROSS = {"uniswap": 50_000, "pancake": 23_000, "slipstream": 28_000, "slipstream2": 28_000, "slipstream3": 36_000}
GAS_CROSS_DEFAULT = 191_000                                       # slipstreamN и неизвестные
# slipstream2 — в форке 6 свопов без тиков (замера нет): доплата как у slipstream (ревью 18.12)


def sqrt_at(tick: int) -> float:
    return math.exp(tick * HALF_LN_TICK)


class SimPool:
    """Симулируемый пул раунда: общий для всех путей и всех планов, проходящих через него."""
    __slots__ = ("addr", "venue", "gas_k", "t0", "t1", "L", "sp", "sp0", "fee", "bal0", "bal1", "out0", "out1",
                 "tc", "tk", "net", "lo", "hi", "red")

    def __init__(self, p: PoolState):
        self.addr, self.venue, self.gas_k, self.t0, self.t1 = p.addr, p.venue, p.gas_k, p.t0, p.t1
        self.L, self.sp, self.fee = float(p.liq), p.sqrt_p / Q96, p.fee
        self.sp0, self.bal0, self.bal1 = self.sp, float(p.bal0), float(p.bal1)
        self.out0 = self.out1 = 0.0
        self.tc = p.tick
        self.tk, self.net, self.lo, self.hi = p.ticks or [], p.net or {}, p.lo, p.hi
        self.red = 0.0                                  # слой 2 (ворота): L каждого отрезка − red (широкий вывод ≤ R)

    def step(self, tok_in: str, amt: float, partial: bool = False) -> tuple[float, tuple]:
        """(выход, (√P, L, tick) после). За краем окна: partial — выход до края (как pool.swap без лимита цены),
        иначе 0 — «не продаётся»."""
        L, tc, sp, tk = self.L, self.tc, self.sp, self.tk
        if sp <= 0 or amt <= 0:
            return 0.0, (sp, L, tc)
        a, out, down, red = amt * (1.0 - self.fee / 1e6), 0.0, tok_in == self.t0, self.red
        while a > 0:
            Le = L - red if L > red else 0.0            # L отрезка в модели (raw L ведёт пересечения тиков)
            if down:                                    # продаём token0: √P падает, следующий тик ≤ tc
                i = bisect_right(tk, tc) - 1
                t_next, edge = (tk[i], False) if i >= 0 and tk[i] >= self.lo else (self.lo, True)
                sp_t = sqrt_at(t_next)
                need = Le * (1.0 / sp_t - 1.0 / sp) if Le > 0 and sp_t < sp else 0.0
                if Le > 0 and a < need:
                    sp2 = Le / (Le / sp + a)
                    return out + Le * (sp - sp2), (sp2, L, tc)
                out += Le * (sp - sp_t) if Le > 0 and sp_t < sp else 0.0
                a -= need
                if edge:
                    return (out if partial else 0.0), (sp_t, L, tc)
                sp, L, tc = sp_t, max(0.0, L - self.net[t_next]), t_next - 1
            else:                                       # продаём token1: √P растёт, следующий тик > tc
                i = bisect_right(tk, tc)
                t_next, edge = (tk[i], False) if i < len(tk) and tk[i] <= self.hi else (self.hi, True)
                sp_t = sqrt_at(t_next)
                need = Le * (sp_t - sp) if Le > 0 and sp_t > sp else 0.0
                if Le > 0 and a < need:
                    sp2 = sp + a / Le
                    return out + Le * (1.0 / sp - 1.0 / sp2), (sp2, L, tc)
                out += Le * (1.0 / sp - 1.0 / sp_t) if Le > 0 and sp_t > sp else 0.0
                a -= need
                if edge:
                    return (out if partial else 0.0), (sp_t, L, tc)
                sp, L, tc = sp_t, max(0.0, L + self.net[t_next]), t_next
        return out, (sp, L, tc)

    def apply(self, tok_in: str, out: float, st: tuple) -> None:
        self.sp, self.L, self.tc = st
        if tok_in == self.t0:
            self.out1 += out
        else:
            self.out0 += out

    def within(self, tok_in: str, out: float, sp2: float, max_move: float, max_out_frac: float) -> bool:
        """Колпаки от состояния ДО раунда: сдвиг цены пула и доля реального резерва."""
        r = (sp2 / self.sp0) ** 2
        if ((1.0 - r) if tok_in == self.t0 else (1.0 - 1.0 / r)) > max_move:
            return False
        return (self.out1 + out <= max_out_frac * self.bal1) if tok_in == self.t0 else \
            (self.out0 + out <= max_out_frac * self.bal0)

    def price_band(self, move: float) -> tuple[int, int]:
        """Коридор sqrtPriceX96 ±move от текущей цены — для предиката validity tx на slot0 пула."""
        k = math.sqrt(max(1e-9, 1.0 - move))
        return int(self.sp * k * Q96), int(self.sp / k * Q96)


@dataclass
class Params:
    mids: tuple = ()               # магистральные токены (WETH, cbBTC, USDC, EURC) — середина 2-хопового пути
    pools_per_pair: int = 3
    chunks: int = 40
    max_legs: int = 2
    max_hops: int = 2
    min_edge: float = 0.002
    max_move: float = 0.04
    max_out_frac: float = 0.60
    max_age_s: float = 30.0


class Book:
    """Пулы одного раунда: одна общая ёмкость на все планы и бронь."""

    def __init__(self, pools: Pools, params: Params, now: float | None = None):
        self.pools, self.p, self.now = pools, params, now
        self.sim: dict[str, SimPool] = {}

    def _pool(self, addr: str) -> SimPool | None:
        if addr not in self.sim:
            st = self.pools.fresh(addr, self.p.max_age_s, self.now)
            if st is None or st.liq <= 0:
                return None
            self.sim[addr] = SimPool(st)
        return self.sim[addr]

    def _live(self, a: str, b: str) -> list[SimPool]:
        """Самые глубокие пулы пары по виртуальному резерву продаваемого токена a (x = L/√P или y = L·√P)."""
        ps = [s for st in self.pools.for_pair(a, b) if (s := self._pool(st.addr)) is not None]
        ps.sort(key=lambda s: -(s.L / s.sp if s.t0 == a else s.L * s.sp))
        return ps[:self.p.pools_per_pair]

    def paths(self, coll: str, loan: str) -> list[list[tuple[SimPool, str, str]]]:
        out = [[(p, coll, loan)] for p in self._live(coll, loan)]
        if self.p.max_hops >= 2:
            for mid in self.p.mids:
                if mid in (coll, loan):
                    continue
                for p1 in self._live(coll, mid):
                    out += [[(p1, coll, mid), (p2, mid, loan)] for p2 in self._live(mid, loan)]
        return out

    def _sim(self, path, amt: float):
        moves = []
        for p, tin, _tout in path:
            out, st = p.step(tin, amt)
            if out <= 0 or not p.within(tin, out, st[0], self.p.max_move, self.p.max_out_frac):
                return None
            moves.append((p, tin, out, st))
            amt = out
        return amt, moves

    def plan(self, coll: str, loan: str, collateral: int, repaid_per_coll: float, gas_cost_per_unit: float = 0.0) -> dict:
        """Сколько залога продать и как. repaid_per_coll — сколько loan-raw вернуть Morpho за 1 raw залога
        (цена оракула / LIF); gas_cost_per_unit — цена единицы газа в loan-raw (по ставке, а не по base fee).
        Проданное остаётся в пулах книги (следующий план раунда видит их сдвинутыми).
        {"seized", "out", "gas", "legs": [{"amount", "bps", "hops": [(пул, токен выхода)], "out", "pools"}]}."""
        paths = self.paths(coll, loan)
        empty = {"seized": 0, "out": 0.0, "gas": 0, "legs": []}
        if not paths or collateral <= 0:
            return empty
        n = max(1, self.p.chunks)
        tc_start = {id(p): p.tc for path in paths for p, _i, _o in path}    # тики считаем только своего плана (G18)
        chunk = collateral / n
        need = chunk * repaid_per_coll * (1.0 + self.p.min_edge)
        used: dict[int, dict] = {}
        for step in range(n):
            amort, best = max(1, min(n - step, n // 4)), None
            for i, path in enumerate(paths):
                if i not in used and len(used) >= self.p.max_legs:
                    continue
                r = self._sim(path, chunk)
                if r is None:
                    continue
                score = r[0] - (0.0 if i in used else path_gas(path) * gas_cost_per_unit / amort)
                if best is None or score > best[0]:
                    best = (score, i, r[0], r[1])
            if best is None or best[0] < need:
                break
            _s, i, out, moves = best
            for p, tin, o, st in moves:
                p.apply(tin, o, st)
            leg = used.setdefault(i, {"chunks": 0, "out": 0.0})
            leg["chunks"] += 1
            leg["out"] += out
        if not used:
            return empty
        total = sum(u["chunks"] for u in used.values())
        order = sorted(used.items(), key=lambda kv: -kv[1]["chunks"])
        legs = []
        for k, (i, u) in enumerate(order):
            last = k == len(order) - 1
            legs.append({"amount": int(chunk * u["chunks"]), "bps": 0 if last else int(10_000 * u["chunks"] / total),
                         "hops": [(p.addr, tout) for p, _tin, tout in paths[i]], "out": u["out"],
                         "pools": [p.addr for p, _i, _o in paths[i]]})
        touched = {id(p): p for i in used for p, _a, _b in paths[i]}.values()
        swaps = Counter(id(p) for i in used for p, _a, _b in paths[i])          # ноги через общий пул — свопы раздельные
        cross = sum(tick_gas(p, abs(bisect_right(p.tk, p.tc) - bisect_right(p.tk, tc_start[id(p)])), swaps[id(p)])
                    for p in touched)
        return {"seized": int(chunk * total), "out": sum(l["out"] for l in legs), "legs": legs,
                "gas": sum(path_gas(paths[i]) for i in used) + cross}

    def consume(self, coll: str, loan: str, amount: int) -> float:
        """Бронь: провести чужую продажу `amount` залога по лучшим путям без колпаков и порога выгоды (как её
        исполнит рынок) — пулы книги сдвигаются. Возвращает модельный выход."""
        paths, n, total = self.paths(coll, loan), max(1, self.p.chunks), 0.0
        if not paths or amount <= 0:
            return 0.0
        for _ in range(n):
            best = None
            for path in paths:
                amt, moves = amount / n, []
                for p, tin, _tout in path:
                    out, st = p.step(tin, amt, partial=True)
                    if out <= 0:
                        moves = None
                        break
                    moves.append((p, tin, out, st))
                    amt = out
                if moves and (best is None or amt > best[0]):
                    best = (amt, moves)
            if best is None:
                break
            for p, tin, o, st in best[1]:
                p.apply(tin, o, st)
            total += best[0]
        return total


def hop_gas(p) -> int:
    """Газ вызова пула без пересечений тиков: модель площадки × `gas_k` пула (PoolState или SimPool)."""
    return int(GAS_HOP.get(p.venue, GAS_HOP_DEFAULT)[0] * p.gas_k)


def tick_gas(p, n: int, swaps: int = 1) -> int:
    """Газ пересечения n инициализированных тиков пулом за `swaps` свопов плана (ноги через общий пул — свопы раздельные):
    разовая доплата — на каждый своп, который пересекает тик (не больше n), + наклон, × `gas_k` пула. Сколько тиков
    пересечёт каждый своп, модель не делит — доплата берётся на min(swaps, n) свопов (сверху)."""
    if n <= 0:
        return 0
    return int((GAS_CROSS.get(p.venue, GAS_CROSS_DEFAULT) * min(max(1, swaps), n)
                + GAS_HOP.get(p.venue, GAS_HOP_DEFAULT)[1] * n) * p.gas_k)


def path_gas(path) -> int:
    """Газ открытия ноги без тиков: обвязка ноги + вызовы пулов."""
    return GAS_PER_LEG + sum(hop_gas(p) for p, _i, _o in path)
