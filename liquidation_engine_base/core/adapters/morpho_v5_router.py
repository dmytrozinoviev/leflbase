"""B5b (2026-09-28): маршрут и размер продажи залога для контракта v5 — чистая арифметика.

Контракт v5 продаёт изъятый залог по НОГАМ (legs): каждая нога — цепочка хопов `pool.swap`,
заканчивается в loanToken. Здесь решается, сколько залога брать и как его разложить.

Модель выхода — constant product на виртуальных резервах активного диапазона пула:
x = L/√P, y = L·√P, вход уменьшается на fee() пула. Внутри диапазона это точная формула
UniV3-свопа; на форке 15.09 она предсказала выход трёх ног победителя с ошибкой 0.014%
(88 668.07 против 88 655.69 USDC). За краем диапазона модель не годится — поэтому сдвиг цены
в пуле ограничен (MORPHO_V5_MAX_POOL_MOVE), а выход — долей реального резерва
(MORPHO_V5_POOL_MAX_OUT_FRAC).

Разбивка — «налив»: залог режется на N равных кусков, каждый кусок уходит в путь с лучшим
предельным выходом при УЖЕ налитом объёме (пул, общий для двух путей, помнит, сколько через
него прошло — как у победителя, где cbXRP/WETH SlipStream-3 кормит две ноги). Открытие новой
ноги стоит газа её хопов — он вычитается из предельного выхода, амортизированный на
оставшиеся куски. Налив останавливается, когда кусок приносит меньше, чем за него придётся
вернуть Morpho (repaid на единицу залога × (1 + MORPHO_V5_MIN_EDGE)) — это и есть
частичная ликвидация «по деньгам», без отдельного оптимизатора размера.

BR9c (2026-10-05): тиковая модель. За краем диапазона одна L переоценивала выход (реплей BR9a,
блок 51357175: модель 1.016–1.034× нужного, факт 0.68–0.996× → 16 ProfitTooLow). С тиками
(services/v5_pool_state.read_ticks) своп идёт шагами между инициализированными тиками, как в
UniswapV3Pool.swap: в шаге — та же формула на текущей L, на тике — L ± liquidityNet. За краем
ПРОЧИТАННОГО окна ликвидность неизвестна → остаток не продаётся (выход 0, fail-closed).
Включается передачей get_ticks в plan_split (MORPHO_V5_TICK_MODEL=on); без него — как было.

BR14b (2026-10-07): цена газа ноги. Газ открытия ноги вычитается по цене, которую передал вызывающий
(gas_cost_per_unit). По умолчанию это базовая цена Base (~0.01 gwei) — ноги почти бесплатны, налив
дробит продажу на 3–4 ноги. В гонке ставок за крупный приз газ стоит 100+ gwei; лидер 0x0d35bdf9 берёт
те же призы за 1–2 обмена (BR0 §5.14). MorphoAdapter._plan_v5 с MORPHO_V5_LEG_GAS_RACE строит второй
план по цене ставки гонки; сравнение копится здесь (note_leg_gas → [V5_LEG_GAS]).

Без RPC: состояние пулов даёт services/v5_pool_state (или тест/реплей через get_state).
"""
from __future__ import annotations

import math
import threading
from bisect import bisect_right

import config
from core.adapters.v5_pools import (V5_GAS_BASE, V5_GAS_PER_HOP, V5_GAS_PER_LEG, V5_GAS_PER_TICK_CROSS,
                                     pools_for_pair)

_Q96 = float(2 ** 96)
_MIDS = ("WETH", "cbBTC", "USDC", "EURC")


def _sqrt_at(tick: int) -> float:
    return math.exp(tick * _HALF_LN_TICK)


_HALF_LN_TICK = 0.5 * math.log(1.0001)


class _Pool:
    """Симулируемое состояние одного пула (общее для всех путей через него)."""
    __slots__ = ("addr", "venue", "t0", "t1", "L", "sp", "sp0", "fee", "bal0", "bal1",
                 "out0", "out1", "tc", "tk", "net", "lo", "hi")

    def __init__(self, meta: dict, st: dict, ticks: dict | None = None):
        self.addr, self.venue = meta["pool"], meta["venue"]
        self.t0, self.t1 = meta["t0"], meta["t1"]
        self.L = float(st["L"])
        self.sp = float(st["sqrtP"]) / _Q96
        # BR9d: состояние из наложения (после выстрелов раунда, consume_legs) несёт цену ДО раунда
        # и уже выведенное — колпаки сдвига и резерва считаются накопительно на весь раунд.
        self.sp0 = float(st.get("sqrtP0") or st["sqrtP"]) / _Q96
        self.fee = int(st["fee"])
        self.bal0, self.bal1 = float(st["bal0"]), float(st["bal1"])
        self.out0 = float(st.get("out0", 0.0))  # уже выведено из пула (кап по резерву)
        self.out1 = float(st.get("out1", 0.0))
        # BR9c: тики (None — модель одной L, как было). tc — текущий tick в смысле UniV3:
        # √P(tc) ≤ √P < √P(tc+1); вниз пересекаем тики ≤ tc, вверх — > tc.
        self.tk = None
        if ticks is not None:
            t = st.get("tick")
            if t is None and self.sp > 0:
                t = math.floor(math.log(self.sp) / _HALF_LN_TICK)
            self.tc = int(t) if t is not None else 0
            self.tk, self.net = ticks["tk"], ticks["net"]
            self.lo, self.hi = int(ticks["lo"]), int(ticks["hi"])

    def quote(self, tok_in: str, amt: float, sp: float | None = None) -> tuple[float, float]:
        """(выход, новый √P) для amt токена tok_in. Выход 0 — своп невозможен."""
        out, st = self.step(tok_in, amt, sp)
        return out, st[0]

    def step(self, tok_in: str, amt: float, sp: float | None = None,
             partial: bool = False) -> tuple[float, tuple]:
        """(выход, (√P, L, tc) после свопа). Без тиков — CP на одной L; с тиками — UniV3 по тикам.
        partial — за краем окна вернуть выход до края (как pool.swap без лимита цены, когда дальше
        ликвидности нет: остаток входа не берётся); по умолчанию 0 — для сайзинга «не продаётся»."""
        sp = self.sp if sp is None else sp
        if self.tk is not None:
            return self._step_ticks(tok_in == self.t0, amt, sp, partial)
        if self.L <= 0 or sp <= 0 or amt <= 0:
            return 0.0, (sp, self.L, None)
        a = amt * (1.0 - self.fee / 1e6)
        if tok_in == self.t0:                  # продаём token0 → √P падает
            sp2 = self.L / (self.L / sp + a)
            return self.L * (sp - sp2), (sp2, self.L, None)
        sp2 = sp + a / self.L                  # продаём token1 → √P растёт
        return self.L * (1.0 / sp - 1.0 / sp2), (sp2, self.L, None)

    def _step_ticks(self, zero_for_one: bool, amt: float, sp: float,
                    partial: bool = False) -> tuple[float, tuple]:
        L, tc = self.L, self.tc
        if sp <= 0 or amt <= 0:
            return 0.0, (sp, L, tc)
        a = amt * (1.0 - self.fee / 1e6)       # комиссия со всего входа = сумма по шагам UniV3
        out = 0.0
        tk = self.tk
        while a > 0:
            if zero_for_one:                   # √P падает: следующий тик ≤ tc
                i = bisect_right(tk, tc) - 1
                t_next, edge = (tk[i], False) if i >= 0 and tk[i] >= self.lo else (self.lo, True)
                sp_t = _sqrt_at(t_next)
                if sp_t >= sp:                 # уже на тике (после пересечения) — сразу пересечь
                    need = 0.0
                else:
                    need = L * (1.0 / sp_t - 1.0 / sp) if L > 0 else 0.0
                if L > 0 and a < need:
                    sp2 = L / (L / sp + a)
                    return out + L * (sp - sp2), (sp2, L, tc)
                out += L * (sp - sp_t) if L > 0 and sp_t < sp else 0.0
                a -= need
                if edge:                       # за окном ликвидность неизвестна
                    return (out if partial else 0.0), (sp_t, L, tc)
                sp, L, tc = sp_t, max(0.0, L - self.net[t_next]), t_next - 1
            else:                              # √P растёт: следующий тик > tc
                i = bisect_right(tk, tc)
                t_next, edge = (tk[i], False) if i < len(tk) and tk[i] <= self.hi else (self.hi, True)
                sp_t = _sqrt_at(t_next)
                need = L * (sp_t - sp) if L > 0 and sp_t > sp else 0.0
                if L > 0 and a < need:
                    sp2 = sp + a / L
                    return out + L * (1.0 / sp - 1.0 / sp2), (sp2, L, tc)
                out += L * (1.0 / sp - 1.0 / sp_t) if L > 0 and sp_t > sp else 0.0
                a -= need
                if edge:
                    return (out if partial else 0.0), (sp_t, L, tc)
                sp, L, tc = sp_t, max(0.0, L + self.net[t_next]), t_next
        return out, (sp, L, tc)

    def apply(self, tok_in: str, out: float, st: tuple) -> None:
        """Записать результат свопа в пул (налив / последовательные ноги)."""
        self.sp, self.L = st[0], st[1]
        if st[2] is not None:
            self.tc = st[2]
        if tok_in == self.t0:
            self.out1 += out
        else:
            self.out0 += out

    def within_caps(self, tok_in: str, out: float, sp2: float) -> bool:
        max_move = float(getattr(config, "MORPHO_V5_MAX_POOL_MOVE", 0.04))
        frac = float(getattr(config, "MORPHO_V5_POOL_MAX_OUT_FRAC", 0.60))
        r = (sp2 / self.sp0) ** 2
        move = (1.0 - r) if tok_in == self.t0 else (1.0 - 1.0 / r)
        if move > max_move:
            return False
        if tok_in == self.t0:
            return self.out1 + out <= frac * self.bal1
        return self.out0 + out <= frac * self.bal0


def _paths(coll_sym: str, loan_sym: str, get_state, now: float, get_ticks=None) -> list[list[tuple]]:
    """Все пути коллатераль → loan длиной 1–2 хопа по пулам со свежим состоянием.

    Хоп = (_Pool, tok_in, tok_out). Пулов на пару берём не больше MORPHO_V5_POOLS_PER_PAIR
    (V5_POOLS внутри пары отсортирован по резерву) — длинный хвост мелких пулов ничего не
    добавляет к размеру, но умножает перебор. get_ticks задан (BR9c) — пул без свежих тиков
    пропускается, как пул без свежего состояния."""
    per_pair = int(getattr(config, "MORPHO_V5_POOLS_PER_PAIR", 3))
    extra_live = max(0, int(getattr(config, "MORPHO_V5_POOLS_EXTRA_LIVE", 0) or 0))
    cache: dict[str, _Pool] = {}

    def _depth(meta: dict, st: dict, a: str) -> float:
        # PR (ревью пролива 10.11): виртуальный резерв продаваемого токена a в активном диапазоне — x = L/√P (token0)
        # или y = L·√P (token1); в одной паре единицы одинаковы, сравнение честное
        sp = float(st.get("sqrtP") or 0) / _Q96
        L = float(st.get("L") or 0)
        if sp <= 0 or L <= 0:
            return 0.0
        return L / sp if meta["t0"] == a else L * sp

    def live(a: str, b: str) -> list[_Pool]:
        cand, rest = [], []
        for meta in pools_for_pair(a, b):
            if len(cand) >= per_pair and not extra_live:
                break
            st = get_state(meta["pool"], now)
            if st is None:
                continue
            tk = None
            if get_ticks is not None:
                tk = get_ticks(meta["pool"], now)
                if tk is None:
                    continue
            (cand if len(cand) < per_pair else rest).append((meta, st, tk))
        if extra_live and rest and not (a in _MIDS and b in _MIDS):
            # только пары с залогом вне магистрали: на WETH/USDC, cbBTC/USDC и т.п. добавка занимала ногу жадного сплита
            # (лимит MORPHO_V5_MAX_LEGS) и вытесняла глубокий Uni 0x6c561B — ёмкость WETH/USDC $2.0M → $1.4M, SOL −25%
            # PR (ревью пролива 10.11, cbXRP 2459): к первым per_pair по порядку V5_POOLS — ещё extra_live самых глубоких
            # из остальных по живой глубине. Пулы новых фабрик (NF 05.11) дописаны в конец списка — самый глубокий
            # WETH/cbXRP 0xf0844016 (через него конкуренты продали cbXRP 2459 12 раз) в маршрут не попадал.
            # Именно ДОБАВКА, не пересортировка: активная L — плохой суррогат глубины (замена по ней отбрасывала
            # Uni 0x6c561B и роняла ёмкость WETH/USDC вдвое); с добавкой путей только больше.
            rest.sort(key=lambda x: _depth(x[0], x[1], a), reverse=True)
            cand += rest[:extra_live]
        out = []
        for meta, st, tk in cand:
            p = cache.get(meta["pool"])
            if p is None:
                p = cache[meta["pool"]] = _Pool(meta, st, tk)
            out.append(p)
        return out

    paths: list[list[tuple]] = [[(p, coll_sym, loan_sym)] for p in live(coll_sym, loan_sym)]
    for mid in _MIDS:
        if mid in (coll_sym, loan_sym):
            continue
        firsts = live(coll_sym, mid)
        if not firsts:
            continue
        for p1 in firsts:
            for p2 in live(mid, loan_sym):
                paths.append([(p1, coll_sym, mid), (p2, mid, loan_sym)])
    return paths


def has_route(coll_sym: str, loan_sym: str) -> bool:
    """Есть ли в таблице хоть один путь (без учёта свежести состояния) — для гейта периметра."""
    if pools_for_pair(coll_sym, loan_sym):
        return True
    return any(pools_for_pair(coll_sym, m) and pools_for_pair(m, loan_sym)
               for m in _MIDS if m not in (coll_sym, loan_sym))


def route_pools(coll_sym: str, loan_sym: str) -> list[str]:
    """Адреса пулов, через которые _paths может пройти для пары (1–2 хопа, без учёта свежести)."""
    out: list[str] = []
    pairs = [(coll_sym, loan_sym)] + [(a, b) for m in _MIDS if m not in (coll_sym, loan_sym)
                                      for a, b in ((coll_sym, m), (m, loan_sym))]
    for a, b in pairs:
        for meta in pools_for_pair(a, b):
            if meta["pool"] not in out:
                out.append(meta["pool"])
    return out


def _ticks_crossed(paths: list[list[tuple]], tc0: dict) -> int:
    """MP4 (27.10): сколько инициализированных тиков пересекли пулы плана (модель тиков; без тиков — 0).
    Пул общий для ног, ноги продают в одну сторону последовательно — счёт от стартового tc до итогового.
    Реплей 24.10 (cbETH 30.8k$, 4 ноги): исполнение 1.67M против модели «хоп = константа» 1.30M."""
    seen: set = set()
    n = 0
    for path in paths:
        for p, _i, _o in path:
            if p.tk is None or id(p) in seen or id(p) not in tc0:
                continue
            seen.add(id(p))
            a, b = sorted((tc0[id(p)], p.tc))
            if a != b:                          # инициализированные тики в (a, b]
                n += bisect_right(p.tk, b) - bisect_right(p.tk, a)
    return n


def path_gas(path: list[tuple]) -> int:
    """Газ ноги по этому пути: обвязка ноги + хопы по площадкам (v5_pools)."""
    return V5_GAS_PER_LEG + sum(V5_GAS_PER_HOP.get(p.venue, 200_000) for p, _i, _o in path)


def _sim(path: list[tuple], amt: float) -> tuple[float, list] | None:
    """Выход пути для amt залога на ТЕКУЩЕМ состоянии пулов; None — упёрлись в кап."""
    moves = []
    for p, tin, _tout in path:
        out, st = p.step(tin, amt)
        if out <= 0 or not p.within_caps(tin, out, st[0]):
            return None
        moves.append((p, tin, out, st))
        amt = out
    return amt, moves


def is_mid_pool(meta: dict) -> bool:
    """SS: магистральный пул (оба токена — WETH/cbBTC/USDC/EURC) — глубокий, внутри блока почти не двигается."""
    return meta.get("t0") in _MIDS and meta.get("t1") in _MIDS


def route_out_at(legs_hops: list, amounts: list, get_state, now: float, get_ticks=None,
                 move_coll: float = 0.0, move_mid: float = 0.0) -> float:
    """SS: выход ФИКСИРОВАННЫХ ног (как в calldata: ноги по порядку, пулы общие — последовательно) при ценах пулов,
    сдвинутых ПРОТИВ нас: пулы залога — на move_coll, магистральные — на move_mid (доля цены). 0 — ноги не исполнимы
    по модели (нет состояния/тиков, край окна тиков)."""
    from core.adapters.v5_pools import V5_POOLS
    meta_of = {str(m["pool"]).lower(): m for m in V5_POOLS}
    pools: dict = {}
    total = 0.0
    for hops, amt in zip(legs_hops, amounts):
        a = float(amt)
        for hop in hops:
            addr, tin = str(hop[0]).lower(), hop[1]
            p = pools.get(addr)
            if p is None:
                meta = meta_of.get(addr)
                st = get_state(addr, now) if meta else None
                tk = get_ticks(addr, now) if (meta and get_ticks is not None) else None
                if meta is None or st is None or (get_ticks is not None and tk is None):
                    return 0.0
                x = move_mid if is_mid_pool(meta) else move_coll
                k = math.sqrt(max(1e-9, 1.0 - x))
                st = dict(st, tick=None)               # тик — от сдвинутой цены
                st["sqrtP"] = float(st["sqrtP"]) * k if tin == meta["t0"] else float(st["sqrtP"]) / k
                p = pools[addr] = _Pool(meta, st, tk)
            out, s2 = p.step(tin, a)
            if out <= 0:
                return 0.0
            p.apply(tin, out, s2)
            a = out
        total += a
    return total


_plan_tl = threading.local()


def plan_split(coll_sym: str, loan_sym: str, collateral_raw: int, repaid_per_coll: float,
               gas_cost_per_unit: float, get_state, now: float, get_ticks=None) -> dict:
    """Сколько залога продать и как — см. модуль.

    repaid_per_coll    — сколько loan-raw вернуть Morpho за 1 raw залога (oracle × 1/LIF).
    gas_cost_per_unit  — стоимость единицы газа в loan-raw (для решения «открывать ли ногу»).
    Возвращает {"seized", "legs": [{"amount", "hops", "out", "gas"}], "out", "gas", "paths"};
    seized = 0 — продавать нечего или некуда (гейт скипнет)."""
    n = max(1, int(getattr(config, "MORPHO_V5_SPLIT_CHUNKS", 40)))
    ml = getattr(_plan_tl, "max_legs", None)       # VSL2 (20.11): потолок ног пути (VTS2) на время сборки его плана
    max_legs = max(1, int(ml if ml else getattr(config, "MORPHO_V5_MAX_LEGS", 4)))
    edge = float(getattr(config, "MORPHO_V5_MIN_EDGE", 0.002))
    paths = _paths(coll_sym, loan_sym, get_state, now, get_ticks)
    empty = {"seized": 0, "legs": [], "out": 0.0, "gas": V5_GAS_BASE, "paths": len(paths)}
    if not paths or collateral_raw <= 0:
        return empty

    # MP4 (27.10): стартовый тик пулов — после плана считаем пересечённые инициализированные тики (газ крупного свопа).
    tc0 = {id(p): p.tc for path in paths for p, _i, _o in path if p.tk is not None}
    chunk = collateral_raw / n
    need = chunk * repaid_per_coll * (1.0 + edge)
    used: dict[int, dict] = {}
    for step in range(n):
        amort = max(1, min(n - step, n // 4))
        best = None
        for i, path in enumerate(paths):
            if i not in used and len(used) >= max_legs:
                continue
            r = _sim(path, chunk)
            if r is None:
                continue
            out, moves = r
            score = out - (0.0 if i in used else path_gas(path) * gas_cost_per_unit / amort)
            if best is None or score > best[0]:
                best = (score, i, out, moves)
        if best is None or best[0] < need:
            break
        _score, i, out, moves = best
        for p, tin, o, st in moves:
            p.apply(tin, o, st)
        leg = used.setdefault(i, {"chunks": 0, "out": 0.0})
        leg["chunks"] += 1
        leg["out"] += out

    if not used:
        return empty
    crossed = _ticks_crossed(paths, tc0)
    total_chunks = sum(l["chunks"] for l in used.values())
    seized = int(chunk * total_chunks)
    legs = []
    for i, l in sorted(used.items(), key=lambda kv: -kv[1]["chunks"]):
        legs.append({"amount": int(chunk * l["chunks"]),
                     "hops": [(p.addr, tin, tout, p.venue) for p, tin, tout in paths[i]],
                     "out": l["out"], "gas": path_gas(paths[i])})
    return {"seized": seized, "legs": legs, "out": sum(l["out"] for l in legs),
            "gas": V5_GAS_BASE + sum(l["gas"] for l in legs) + crossed * V5_GAS_PER_TICK_CROSS,
            "paths": len(paths), "ticks_crossed": crossed}


_leg_lock = threading.Lock()
_leg_cmp: dict = {"n": 0, "fewer": 0, "applied": 0, "gas": [], "out": [], "gwei": []}


def note_leg_gas(gas_base: int, gas_race: int, out_base: float, out_race: float, race_gwei: float,
                 applied: bool) -> None:
    """BR14b тень: план по базовой цене газа против плана по ставке гонки (газ, выход, цена)."""
    with _leg_lock:
        c = _leg_cmp
        c["n"] += 1
        c["fewer"] += gas_race < gas_base
        c["applied"] += applied
        for k, v in (("gas", gas_race / gas_base if gas_base else 1.0),
                     ("out", out_race / out_base if out_base else 1.0), ("gwei", race_gwei)):
            c[k].append(v)
            if len(c[k]) > 500:
                del c[k][:250]


def leg_gas_summary() -> str:
    """Строка [V5_LEG_GAS]: одна и та же в shadow и on (правило 2 §6.1); счётчики обнуляются."""
    with _leg_lock:
        c = dict(_leg_cmp)
        _leg_cmp.update(n=0, fewer=0, applied=0, gas=[], out=[], gwei=[])

    def q(xs, p):
        xs = sorted(xs)
        return xs[min(len(xs) - 1, int(p * len(xs)))] if xs else float("nan")

    return (f"mode={getattr(config, 'MORPHO_V5_LEG_GAS_RACE', 'off')} plans={c['n']} fewer_gas={c['fewer']} "
            f"applied={c['applied']} gas_race/base p50={q(c['gas'], .5):.2f} min={q(c['gas'], 0):.2f} "
            f"out_race/base p50={q(c['out'], .5):.4f} min={q(c['out'], 0):.4f} race_gwei p50={q(c['gwei'], .5):.2f} "
            f"max={q(c['gwei'], 1):.1f}")


def overlaid(get_state, overlay: dict | None):
    """BR9d: get_state, в котором пулы из наложения (consume_legs) видны в состоянии ПОСЛЕ
    уже спланированных выстрелов раунда. Пустое наложение — сам get_state."""
    if not overlay:
        return get_state

    def get(pool: str, now: float | None = None):
        st = overlay.get(pool.lower())
        return st if st is not None else get_state(pool, now)
    return get


def consume_legs(legs: list[dict], get_state, now: float, get_ticks=None,
                 overlay: dict | None = None, caps: str | None = None) -> dict:
    """BR9d (совместная продажа): провести ноги плана через пулы — как их исполнит контракт (нога за
    ногой, целиком; за краем окна тиков — выход до края, как pool.swap) — и записать состояние
    пулов ПОСЛЕ в наложение {pool: state}. Следующий выстрел того же N* планируется на нём:
    в блоке он встанет после этого (чаевые по порядку плана), и пулы, общие у выстрелов раунда,
    будут уже сдвинуты. caps (SVR_SHOT_JOINT_CAPS): "shot" — колпаки сдвига и резерва у каждого
    выстрела свои, от состояния после предыдущих (резервы bal0/bal1 — уже текущие), как у одиночного
    выстрела; "round" — накопительные на раунд от цены до него (sqrtP0/out0/out1). Реальный раунд
    51354208 (BR9d): "round" недобирает ~15% — колпак 4% режет 2-й и 3-й выстрелы, которые в цепи
    исполняются целиком. Пул без состояния — пропуск ноги. Возвращает то же наложение (новое, если None)."""
    if caps is None:
        caps = str(getattr(config, "SVR_SHOT_JOINT_CAPS", "shot")).lower()
    from core.adapters.v5_pools import V5_POOLS
    overlay = {} if overlay is None else overlay
    meta = {m["pool"].lower(): m for m in V5_POOLS}
    get = overlaid(get_state, overlay)
    touched: dict[str, tuple[_Pool, dict]] = {}
    ins: dict[str, list] = {}                  # пул → [вход token0, вход token1] (в резерв)
    for leg in legs:
        amt = float(leg["amount"])
        for addr, tin, _tout, _venue in leg["hops"]:
            k = addr.lower()
            if k not in touched:
                st = get(addr, now)
                tk = get_ticks(addr, now) if get_ticks is not None else None
                if st is None or k not in meta:
                    amt = 0.0
                    break
                touched[k] = (_Pool(meta[k], st, tk), st)
            p = touched[k][0]
            out, st2 = p.step(tin, amt, partial=True)
            if out <= 0:
                break
            p.apply(tin, out, st2)
            io = ins.setdefault(k, [0.0, 0.0])
            io[0 if tin == p.t0 else 1] += amt
            amt = out
    for k, (p, st) in touched.items():
        tick = p.tc if p.tk is not None else (math.floor(math.log(p.sp) / _HALF_LN_TICK) if p.sp > 0 else None)
        new = {**st, "sqrtP": p.sp * _Q96, "L": p.L, "tick": tick}
        if caps == "round":
            new.update({"sqrtP0": p.sp0 * _Q96, "out0": p.out0, "out1": p.out1})
        else:
            i0, i1 = ins.get(k, (0.0, 0.0))
            o0, o1 = p.out0 - float(st.get("out0", 0.0)), p.out1 - float(st.get("out1", 0.0))
            new.update({"sqrtP0": None, "out0": 0.0, "out1": 0.0,
                        "bal0": max(0.0, float(st["bal0"]) + i0 - o0),
                        "bal1": max(0.0, float(st["bal1"]) + i1 - o1)})
        overlay[k] = new
    return overlay


def reprice_legs(legs: list[dict], get_state, now: float, get_ticks=None,
                 partial: bool = False) -> float | None:
    """BR9c: выход готовых ног (как их исполнит контракт — нога за ногой, целиком) по модели
    get_ticks ? тики : одна L. Без колпаков — это оценка, а не сайзинг. None — у какого-то пула нет
    состояния/тиков; 0 — какая-то нога не продаётся (за окном тиков)."""
    from core.adapters.v5_pools import V5_POOLS
    meta = {m["pool"].lower(): m for m in V5_POOLS}
    cache: dict[str, _Pool] = {}
    total = 0.0
    for leg in legs:
        amt = float(leg["amount"])
        for addr, tin, _tout, _venue in leg["hops"]:
            k = addr.lower()
            p = cache.get(k)
            if p is None:
                st = get_state(addr, now)
                tk = get_ticks(addr, now) if get_ticks is not None else None
                if st is None or k not in meta or (get_ticks is not None and tk is None):
                    return None
                p = cache[k] = _Pool(meta[k], st, tk)
            out, st2 = p.step(tin, amt, partial=partial)
            if out <= 0:
                return 0.0
            p.apply(tin, out, st2)
            amt = out
        total += amt
    return total
