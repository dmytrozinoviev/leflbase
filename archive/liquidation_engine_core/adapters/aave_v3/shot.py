"""Выстрел (S4, 16.10.2026): Detection.hits → пара, размер, маршрут → симуляция → подпись → fan-out в блок transmit.

1. План (локально, по ценам AaveOracle ПОД override из того же eth_call детектора и балансам книги): все пары
   залог × долг позиции; размер по правилам пула 3.3+ (close factor 50% при HF > 0.95 и залоге / долге резерва
   ≥ $2 000, иначе 100%; ограничение залогом; бонус e-mode; доля бонуса в казну); правило «пыли» (остаток долга и
   залога ≥ $1 000 или ноль) — размер урезается, а не отказ. Ожидаемый профит → лучшие `pairs` пар.
2. Маршруты: простые пути залог → долг по графу [pools] (v3 в обе стороны, Curve по индексам, ERC4626 deposit /
   redeem) ≤ `max_hops`, короткие первыми, ≤ `max_routes`. Не таблица: какие пулы живы на этом блоке, решает
   симуляция (GB 10.2025 выходил через wstETH/GNO 0.05%, сейчас пустой; GNO/USDC.e 0.3% появился в 2026).
3. Симуляция: eth_call `liquidate` от оператора на pn − 1 под тем же override агрегатора и blockOverrides; minProfit =
   PROBE → реверт ProfitTooLow отдаёт точный профит (liquidator.probe_profit). Все варианты (пары × пути × источник
   флеша) — параллельно. Лучший < 70% ожидаемого (тонкий выход) — вторая волна долями размера `sizes`.
   Сбой ВСЕХ симуляций (FAIL узлов, не реверт) — не вердикт «нет пути»: стреляем лучшим по плану коротким путём
   (контракт сам ревертит убыток, цена промаха ≈ газ). Реверт всех — вердикт: не стреляем.
   S8 (17.10): **поздний transmit** — увидели позже `blind_late_s` в слоте (S6: 9 / 30 transmit в последние 0.5 с,
   там решают 100 мс) → без снимка ликвидности и симуляции: лучшая по плану пара, короткий путь (≥ min_profit_usd по
   плану); minProfit — доля ожидаемого. Промах = ProfitTooLow / precheck контракта → газ, не деньги.
4. Отправка: type 2, maxFee = maxPrio = цена transmit (δ = 0: G4 — 90% в блоке transmit, 0% до него), deadline =
   ts(pn) + deadline_s, лимит газа по числу шагов. Несколько позиций на transmit — подряд по nonce, крупные первыми.
   MODE=sim или нет контракта / ключа — всё то же без подписи и отправки (журнал «shot» с sent=false).
"""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from eth_abi import encode

from adapters.aave_v3 import hf as H
from adapters.aave_v3 import liquidator as L
from core import config
from core.journal import Journal
from core.multicall import aggregate
from core.rpc import FAIL, NEG, OK, Pool
from triggers.chainlink_ocr.override import block_overrides, build_state

CLOSE_FACTOR_HF = 95 * 10 ** 16          # 0.95: ниже — 100% (Aave 3.3+)
FLASH_POOL_BPS = 5                        # премия flashLoanSimple пула Gnosis 0.05% (G9) — только для оценки плана
_EXEC = ThreadPoolExecutor(max_workers=16, thread_name_prefix="sim")


# ── план ─────────────────────────────────────────────────────────────────────────────────────────
@dataclass
class Plan:
    coll: str                 # резерв (lower)
    debt: str
    coll_sym: str
    debt_sym: str
    debt_amt: int             # долг к покрытию (единицы токена долга)
    coll_amt: int             # залог, который снимет пул (с бонусом, до доли казны)
    seized: int               # получит ликвидатор
    cover: int                # debtToCover: MAX (пул сам ограничит) или явный (урезан из-за «пыли» / доля размера)
    exp_base: int             # ожидаемый профит в базе оракула до выхода (бонус − доля казны − премия флеша пула)
    why: str = ""             # close50 / full / coll_cap / dust


def _pmul(a: int, bps: int) -> int:
    return (a * bps + 5000) // 10000


def _pdiv(a: int, bps: int) -> int:
    return (a * 10000 + bps // 2) // bps


def plan_pair(pos: H.Position, hf: int, total_debt_base: int, coll: str, debt: str, prices: dict[str, int],
              reserves: dict[str, H.Reserve], emodes: dict[int, H.EMode], base_unit: int = 10 ** 8,
              frac: float = 1.0) -> Plan | None:
    """Размер одной пары по LiquidationLogic 3.3+ (пул Gnosis — ревизия 11). None — пара не ликвидируема."""
    rc, rd = reserves.get(coll), reserves.get(debt)
    if rc is None or rd is None or rc.paused or rd.paused:
        return None
    cb, db = pos.coll.get(coll, 0), pos.debt.get(debt, 0)
    pc, pd = prices.get(coll, 0), prices.get(debt, 0)
    if not (cb and db and pc and pd):
        return None
    em = emodes.get(pos.emode) if pos.emode else None
    lt = em.lt if em and em.is_coll(rc.id) else rc.lt
    if lt == 0:
        return None
    bonus = H.liq_bonus(pos, coll, reserves, emodes)
    cu, du = 10 ** rc.decimals, 10 ** rd.decimals
    coll_base, debt_res_base = cb * pc // cu, db * pd // du
    thr = 2000 * base_unit
    max_debt, why = db, "full"
    if coll_base >= thr and debt_res_base >= thr and hf > CLOSE_FACTOR_HF:
        half = _pmul(total_debt_base, 5000)
        if debt_res_base > half:
            max_debt, why = half * du // pd, "close50"
    debt_amt = max_debt if frac >= 1 else int(max_debt * frac)
    coll_amt = _pmul(debt_amt * pd * cu // (pc * du), bonus)
    if coll_amt > cb:                                   # залога не хватает на бонус — пул берёт весь залог
        coll_amt = cb
        debt_amt = _pdiv(cb * pc * du // (pd * cu), bonus)
        why = "coll_cap"
    cover = L.MAX if frac >= 1 and why != "dust" else debt_amt
    # «пыль»: не весь долг и не весь залог → остатки обязаны быть ≥ $1 000 (иначе пул ревертит MUST_NOT_LEAVE_DUST)
    left = 1000 * base_unit
    if debt_amt < db and coll_amt < cb:
        d_left = (db - debt_amt) * pd // du
        c_left = (cb - coll_amt) * pc // cu
        if d_left < left or c_left < left:
            need_d = max(0, -(-(left - d_left) * du // pd)) if d_left < left else 0
            need_c = max(0, -(-(left - c_left) * cu // pc)) if c_left < left else 0
            # сколько долга убрать, чтобы освободить need_c залога: залог ∝ долгу × бонус
            cut_c = -(-need_c * pc * du // (pd * cu)) * 10000 // bonus + 1 if need_c else 0
            debt_amt = max(0, debt_amt - max(need_d, cut_c) - 1)
            coll_amt = _pmul(debt_amt * pd * cu // (pc * du), bonus)
            cover, why = debt_amt, "dust"
            if debt_amt == 0:
                return None
    fee = _pmul(coll_amt - _pdiv(coll_amt, bonus), rc.liq_fee)
    seized = coll_amt - fee
    exp = seized * pc // cu - debt_amt * pd // du - _pmul(debt_amt * pd // du, FLASH_POOL_BPS)
    return Plan(coll, debt, rc.symbol, rd.symbol, debt_amt, coll_amt, seized, cover, exp, why)


def plan_pairs(pos: H.Position, hf: int, total_debt_base: int, prices, reserves, emodes,
               base_unit: int = 10 ** 8) -> list[Plan]:
    """Все пары позиции, лучшие по ожидаемому профиту первыми."""
    out = []
    for c in pos.coll:
        for d in pos.debt:
            p = plan_pair(pos, hf, total_debt_base, c, d, prices, reserves, emodes, base_unit)
            if p and p.exp_base > 0:
                out.append(p)
    return sorted(out, key=lambda p: -p.exp_base)


# ── маршруты ─────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Route:
    hops: tuple[L.Hop, ...]
    names: tuple[str, ...]

    @property
    def label(self) -> str:
        return " → ".join(self.names) if self.names else "без свопа"


def edges(net: config.Net) -> dict[str, list[tuple[str, L.Hop, str]]]:
    """Граф: токен (lower) → [(токен-выход, шаг контракта, имя пула)]."""
    g: dict[str, list] = {}
    addr = {s: t.address.lower() for s, t in net.tokens.items()}

    def add(a, b, hop, name):
        g.setdefault(a, []).append((b, hop, name))

    for p in net.pools.values():
        a, b = addr[p.a], addr[p.b]
        if p.kind == "v3":
            add(a, b, L.Hop(L.HOP_V3, p.address, L.cs(b)), p.name)
            add(b, a, L.Hop(L.HOP_V3, p.address, L.cs(a)), p.name)
        elif p.kind == "curve":
            add(a, b, L.Hop(L.HOP_CURVE, p.address, L.cs(b), encode(["int128", "int128"], [p.i, p.j])), p.name)
            add(b, a, L.Hop(L.HOP_CURVE, p.address, L.cs(a), encode(["int128", "int128"], [p.j, p.i])), p.name)
        elif p.kind == "erc4626":                       # a = vault: redeem a → b, deposit b → a
            add(a, b, L.Hop(L.HOP_ERC4626, p.address, L.cs(b)), p.name)
            add(b, a, L.Hop(L.HOP_ERC4626, p.address, L.cs(a)), p.name)
    return g


def routes(graph, src: str, dst: str, max_hops: int = 4, limit: int = 8, cap: dict[str, float] | None = None,
           size_usd: float = 0.0) -> list[Route]:
    """Простые пути src → dst (токен не повторяется). src == dst → один пустой путь.
    cap {пул: $ на выходе шага} — снимок ликвидности: пустые / несуществующие на блоке пулы (cap < $1) отпадают;
    пути, чьё узкое место ≥ размера сделки, — первыми (короткие раньше), дальше — по узкому месту. Без cap —
    короткие первыми."""
    src, dst = src.lower(), dst.lower()
    if src == dst:
        return [Route((), ())]
    out: list[Route] = []

    def dfs(tok, seen, hops, names):
        if len(hops) >= max_hops:
            return
        for nxt, hop, name in graph.get(tok, []):
            if nxt in seen:
                continue
            if nxt == dst:
                out.append(Route(tuple(hops + [hop]), tuple(names + [name])))
            else:
                dfs(nxt, seen | {nxt}, hops + [hop], names + [name])

    dfs(src, {src}, [], [])
    if cap is None:
        out.sort(key=lambda r: (len(r.hops), r.names))
        return out[:limit]

    def neck(r: Route) -> float:
        return min(cap.get(f"{n}>{h.token_out.lower()}", 0.0) for n, h in zip(r.names, r.hops))

    live = [(neck(r), r) for r in out]
    live = [(c, r) for c, r in live if c >= 1.0]
    live.sort(key=lambda x: (x[0] < size_usd, len(x[1].hops) if x[0] >= size_usd else 0, -x[0], x[1].names))
    return [r for _, r in live[:limit]]


def swap_targets(net: config.Net) -> list[str]:
    """Цели, которым контракт требует белый список (setSwapTarget): Curve и ERC4626; V3 — по колбэку."""
    return sorted({p.address for p in net.pools.values() if p.kind in ("curve", "erc4626")})


def liquidity_calls(net: config.Net) -> tuple[list[tuple[str, bytes]], list[tuple[str, str]]]:
    """Вызовы снимка ликвидности: balanceOf(токен, пул) по обоим токенам каждого v3 / curve пула. ERC4626 — без
    предела (vault: deposit / redeem по курсу) — в снимке не нужен."""
    calls, keys = [], []
    for p in net.pools.values():
        if p.kind == "erc4626":
            continue
        for sym in (p.a, p.b):
            t = net.tokens[sym].address
            calls.append((t, H.enc_balance(p.address)))
            keys.append((p.name, t.lower()))
    return calls, keys


def liquidity(net: config.Net, keys, out, prices: dict[str, int], decimals: dict[str, int],
              base_unit: int = 10 ** 8) -> dict[str, float]:
    """→ {"пул>токен-выход": $ этого токена в пуле}; vault — бесконечность; пул без кода / пустой — 0."""
    cap: dict[str, float] = {}
    for (name, tok), o in zip(keys, out):
        bal = H.u256(o)
        px, dec = prices.get(tok, 0), decimals.get(tok, 18)
        cap[f"{name}>{tok}"] = bal * px / 10 ** dec / base_unit if px else (1e9 if bal else 0.0)
    for p in net.pools.values():
        if p.kind == "erc4626":
            for sym in (p.a, p.b):
                cap[f"{p.name}>{net.tokens[sym].address.lower()}"] = float("inf")
    return cap


# ── симуляция ────────────────────────────────────────────────────────────────────────────────────
@dataclass
class Sim:
    plan: Plan
    route: Route
    flash: int
    shot: L.Shot
    status: str = ""          # profit / revert / skip / fail
    profit: int = 0           # единицы долга (может быть < 0)
    usd: float = 0.0
    err: str = ""
    ms: float = 0.0


@dataclass
class Outcome:
    pn: int
    user: str
    sims: list[Sim] = field(default_factory=list)
    best: Sim | None = None
    blind: bool = False       # все симуляции FAIL или поздний transmit — стреляем по плану
    late: bool = False        # S8: поздний transmit — симуляцию пропустили
    verdict: str = ""         # shot / no_route / no_profit / no_pairs / no_position / dup
    tx: str = ""
    nonce: int | None = None
    sent: bool = False
    send: dict | None = None
    gas: int = 0
    price: int = 0
    ms_plan: float = 0.0
    ms_sim: float = 0.0
    ms_total: float = 0.0     # увидели transmit → отправили / решили


class Shooter:
    def __init__(self, net: config.Net, book, operator=None, sender=None, pool: Pool | None = None,
                 journal: Journal | None = None, log=print, liquidator: str | None = None, timeout: float = 2.0,
                 tg=None):
        self.net = net
        self.book = book
        self.op = operator
        self.sender = sender
        self.pool = pool or Pool(net.rpc_read, "sim", timeout=timeout)
        self.journal = journal
        self.log = log
        self.tg = tg
        self.timeout = timeout
        c = net.shot
        self.max_hops = int(c.get("max_hops", 4))
        self.max_routes = int(c.get("max_routes", 8))
        self.n_pairs = int(c.get("pairs", 2))
        self.min_usd = float(c.get("min_profit_usd", 1.0))
        self.min_frac = float(c.get("min_profit_frac", 0.3))
        self.margin = float(c.get("flash_margin", 1.001))
        self.deadline_s = int(c.get("deadline_s", 10))
        self.sim_gate = bool(c.get("sim_gate", True))
        self.blind_late_s = float(c.get("blind_late_s", 0) or 0)
        self.gas_base = int(c.get("gas_base", 900_000))
        self.gas_hop = int(c.get("gas_per_hop", 150_000))
        self.sizes = [float(x) for x in c.get("sizes", [0.5, 0.25, 0.1, 0.05])]
        self.liquidator = liquidator if liquidator is not None else net.liquidator
        self.graph = edges(net)
        self.targets = swap_targets(net)
        self.liq_ttl = float(c.get("liquidity_ttl_s", 300))
        self.cap: dict[str, float] | None = None
        self._t_cap = 0.0
        self.fired: dict[tuple[int, str], str] = {}
        self.stats = {"detections": 0, "hits": 0, "shots": 0, "sent": 0, "no_route": 0, "no_profit": 0, "blind": 0}

    # адрес и state override контракта: развёрнутый — как есть; нет — виртуальный (симуляция до деплоя)
    @property
    def target(self) -> str:
        return self.liquidator or L.VIRTUAL

    def contract_state(self) -> dict:
        if self.liquidator:
            return {}
        return L.virtual_state(self.net, self.sender_addr, self.targets)

    @property
    def sender_addr(self) -> str:
        return self.op.address if self.op else L.VIRTUAL_OWNER

    @property
    def live(self) -> bool:
        return self.net.mode == "live" and bool(self.liquidator) and self.op is not None and self.sender is not None

    def usd(self, asset: str, amt: int, prices: dict[str, int]) -> float:
        r = self.book.reserves[asset]
        return amt * prices.get(asset, 0) / 10 ** r.decimals / self.book.base_unit

    # ── построение ──────────────────────────────────────────────────────────────────────────────
    def flash_sources(self, debt: str) -> list[int]:
        out = [L.FLASH_POOL]
        bal = {self.net.tokens[s].address.lower() for s in self.net.balancer_tokens}
        if self.net.balancer_vault and debt in bal:
            out.append(L.FLASH_BALANCER)
        return out

    def build(self, p: Plan, r: Route, flash: int, user: str, deadline: int) -> L.Shot:
        fl = int(p.debt_amt * self.margin) + 1
        return L.Shot(L.cs(p.coll), L.cs(p.debt), L.cs(user), p.cover, fl, flash, 0, deadline,
                      [list(r.hops)] if r.hops else [])

    def gas_for(self, shot: L.Shot) -> int:
        n = sum(len(leg) for leg in shot.legs)
        return min(self.net.gas_limit, self.gas_base + self.gas_hop * max(n, 1))

    def refresh_liquidity(self, block: int | str, prices: dict[str, int]) -> dict[str, float]:
        """Снимок ликвидности пулов на блоке (≈ 30 balanceOf одним multicall). Живьём — раз в liquidity_ttl_s
        (пулы на Gnosis двигаются медленно; размер выхода всё равно проверяет симуляция)."""
        calls, keys = liquidity_calls(self.net)
        out = aggregate(self.pool, self.net.multicall3, calls, block, timeout=self.timeout)
        dec = {a: r.decimals for a, r in self.book.reserves.items()}
        self.cap = liquidity(self.net, keys, out, prices, dec, self.book.base_unit)
        self._t_cap = time.monotonic()
        return self.cap

    def simulate(self, sims: list[Sim], parent: int, state: dict, bo: dict, prices: dict[str, int]) -> None:
        """Все варианты параллельно; Sim заполняется на месте."""
        def one(s: Sim):
            t0 = time.perf_counter()
            r = self.pool.eth_call(self.target, s.shot.calldata(L.PROBE), parent, frm=self.sender_addr,
                                   state=state, block_ovr=bo, gas=self.net.gas_limit * 2, timeout=self.timeout)
            s.ms = (time.perf_counter() - t0) * 1000
            if r.status == OK:
                s.status, s.err = "skip", "precheck: позиция не ликвидируема на этом блоке"
            elif r.status == NEG:
                data = L.revert_data(r.value)
                pr = L.probe_profit(data)
                if pr is None:
                    s.status, s.err = "revert", L.describe_revert(data) if data else r.error[:160]
                else:
                    s.status, s.profit = "profit", pr
                    s.usd = self.usd(s.plan.debt, pr, prices)
            else:
                s.status, s.err = "fail", r.error[:160]
        list(_EXEC.map(one, sims))

    def plan_user(self, user: str, hf: int, debt_base: int, prices) -> list[Plan]:
        pos = self.book.positions.get(user)
        if pos is None:
            return []
        return plan_pairs(pos, hf, debt_base, prices, self.book.reserves, self.book.emodes,
                          self.book.base_unit)[:self.n_pairs]

    def choose(self, d, hits) -> list[Outcome]:
        """Detection + hits → Outcome на позицию (без отправки)."""
        t0 = time.perf_counter()
        prices = d.prices or {}
        parent, ts = d.pn - 1, d.ts
        state = {**build_state(d.transmits, ts), **self.contract_state()}
        bo = block_overrides(d.pn, ts)
        deadline = ts + self.deadline_s
        phase = time.time() - (ts - self.net.block_s)
        # только реальное время: реплей / стенд на старых блоках дают фазу в часы — там симулируем всегда
        late = bool(self.blind_late_s) and self.blind_late_s <= phase < 3 * self.net.block_s
        if not late and (self.cap is None or time.monotonic() - self._t_cap > self.liq_ttl):
            try:
                self.refresh_liquidity(parent, prices)
            except Exception as e:                      # noqa: BLE001 — без снимка: короткие пути первыми
                self.log(f"снимок ликвидности @ {parent:,}: {type(e).__name__}: {str(e)[:150]}")
        outs, sims = [], []
        for h in hits:
            o = Outcome(d.pn, h.user)
            outs.append(o)
            if (d.pn, h.user) in self.fired:
                o.verdict = "dup"
                continue
            if h.user not in self.book.positions:
                o.verdict = "no_position"
                continue
            plans = self.plan_user(h.user, h.hf, h.debt_base, prices)
            if not plans:
                o.verdict = "no_pairs"
                continue
            for p in plans:
                size = self.usd(p.coll, p.seized, prices)
                for r in routes(self.graph, p.coll, p.debt, self.max_hops, self.max_routes, self.cap, size):
                    for fs in self.flash_sources(p.debt):
                        o.sims.append(Sim(p, r, fs, self.build(p, r, fs, h.user, deadline)))
            if not o.sims:
                o.verdict = "no_route"
            sims += o.sims
        t1 = time.perf_counter()
        if late:
            for o in outs:
                o.ms_plan = (t1 - t0) * 1000
                if o.verdict:
                    continue
                o.late = True
                first = o.sims[0]                        # лучшая по плану пара, короткий путь (порядок построения)
                if first.plan.exp_base < self.min_usd * self.book.base_unit:
                    o.verdict = "no_profit"
                    continue
                o.blind, o.best, o.verdict = True, first, "shot"
            return outs
        if sims:
            self.simulate(sims, parent, state, bo, prices)
        # вторая волна: тонкий выход — доли размера по лучшему пути (и когда все варианты в минусе: позиция больше,
        # чем держат пулы на этом блоке — 45970074: $122k GNO-долга при $97k GNO в пулах, победитель взял ≈ $10k)
        wave2 = []
        for o in outs:
            if not o.sims:
                continue
            best = self._best(o)
            if best is not None and best.usd >= 0.7 * best.plan.exp_base / self.book.base_unit:
                continue
            base = best or max((s for s in o.sims if s.status == "profit"), key=lambda s: s.profit, default=None)
            if base is None:
                continue
            pos = self.book.positions[o.user]
            hit = next(h for h in hits if h.user == o.user)
            fr = {f for f in self.sizes if f < 1}
            size = self.usd(base.plan.coll, base.plan.seized, prices)
            if self.cap is not None and size > 0 and base.route.hops:
                neck = min(self.cap.get(f"{n}>{h.token_out.lower()}", 0.0) for n, h in zip(base.route.names, base.route.hops))
                if 0 < neck < size:
                    fr.add(round(0.5 * neck / size, 4))          # половина узкого места пути
            for f in sorted(fr, reverse=True):
                p = plan_pair(pos, hit.hf, hit.debt_base, base.plan.coll, base.plan.debt, prices,
                              self.book.reserves, self.book.emodes, self.book.base_unit, frac=f)
                if p:
                    s = Sim(p, base.route, base.flash, self.build(p, base.route, base.flash, o.user, deadline))
                    o.sims.append(s)
                    wave2.append(s)
        if wave2:
            self.simulate(wave2, parent, state, bo, prices)
        ms_sim = (time.perf_counter() - t1) * 1000
        for o in outs:
            o.ms_plan, o.ms_sim = (t1 - t0) * 1000, ms_sim
            if o.verdict:
                continue
            o.best = self._best(o)
            if o.best is None:
                if o.sims and all(s.status == "fail" for s in o.sims):
                    o.blind, o.best = True, o.sims[0]        # сбой узлов ≠ «нет пути»: короткий путь лучшей пары
                    o.verdict = "shot"
                elif any(s.status == "profit" for s in o.sims):
                    o.verdict = "no_profit"
                else:
                    o.verdict = "no_route"
                continue
            o.verdict = "shot"
        return outs

    def _best(self, o: Outcome) -> Sim | None:
        ok = [s for s in o.sims if s.status == "profit" and s.profit > 0
              and s.usd >= self.min_usd]
        return max(ok, key=lambda s: s.usd, default=None)

    def finalize(self, o: Outcome, prices: dict[str, int]) -> L.Shot | None:
        """minProfit: max($min_usd, frac × профит симуляции) в единицах долга; слепой — от ожидаемого плана."""
        s = o.best
        if s is None:
            return None
        px = prices.get(s.plan.debt, 0)
        du = 10 ** self.book.reserves[s.plan.debt].decimals
        unit_usd = px / du / self.book.base_unit if px else 0
        floor = int(self.min_usd / unit_usd) if unit_usd else 0
        ref = s.profit if not o.blind else int(s.plan.exp_base * du // max(px, 1))
        s.shot.min_profit = max(floor, int(ref * self.min_frac))
        return s.shot

    # ── вход из детектора ───────────────────────────────────────────────────────────────────────
    def on_detection(self, d) -> list[Outcome]:
        self.stats["detections"] += 1
        hits = [h for h in d.hits if h.debt_base]
        self.stats["hits"] += len(hits)
        outs = self.choose(d, hits)
        price = min((t.price for t in d.transmits), default=0)
        for o in sorted(outs, key=lambda o: -(o.best.usd if o.best else 0)):
            if o.verdict != "shot":
                self.stats[o.verdict] = self.stats.get(o.verdict, 0) + 1
                self._report(o, d)
                continue
            shot = self.finalize(o, d.prices or {})
            o.gas, o.price = self.gas_for(shot), price
            self.stats["shots"] += 1
            self.stats["blind"] += o.blind
            if self.live and price:
                data = shot.calldata()
                o.nonce = self.op.take_nonce()
                raw, o.tx = self.op.sign(to=self.liquidator, data=data, nonce=o.nonce, gas=o.gas,
                                         max_fee=price, max_prio=price)
                rep = self.sender.broadcast(raw)
                o.sent, o.send = rep.ok, rep.summary()
                if rep.nonce_too_low:
                    self.op.reset_nonce()
                self.stats["sent"] += o.sent
            self.fired[(d.pn, o.user)] = o.tx or "sim"
            o.ms_total = (time.time() - d.t_seen) * 1000 if d.t_seen else 0.0
            self._report(o, d)
        if len(self.fired) > 2000:
            for k in sorted(self.fired)[:1000]:
                self.fired.pop(k, None)
        return outs

    def _report(self, o: Outcome, d) -> None:
        b = o.best
        n = {k: sum(1 for s in o.sims if s.status == k) for k in ("profit", "revert", "skip", "fail")}
        if b:
            msg = (f"🎯 выстрел {o.user[:10]} блок {o.pn:,}: {b.plan.coll_sym}/{b.plan.debt_sym} "
                   f"{b.route.label} флеш {'Balancer' if b.flash == L.FLASH_BALANCER else 'пул'}, "
                   f"профит сим ${b.usd:,.2f} (план ${b.plan.exp_base / self.book.base_unit:,.2f}, {b.plan.why})"
                   f"{(' — ВСЛЕПУЮ, поздний transmit' if o.late else ' — ВСЛЕПУЮ, симуляции сбой') if o.blind else ''}"
                   f"; вариантов {len(o.sims)} {n}; "
                   f"{'отправлено ' + o.tx[:12] if o.sent else ('НЕ ПРИНЯТО' if o.tx else 'sim, без отправки')}"
                   f", газ {o.gas:,} × {o.price / 1e9:.3f} gwei; сим {o.ms_sim:.0f} мс, увидели → решение "
                   f"{o.ms_total:.0f} мс")
        else:
            why = {s.err for s in o.sims if s.err}
            msg = (f"✗ {o.user[:10]} блок {o.pn:,}: {o.verdict}; вариантов {len(o.sims)} {n}"
                   + (f"; причины: {'; '.join(sorted(why))[:300]}" if why else ""))
        self.log(msg)
        if self.tg and b:
            self.tg.send(msg)
        if self.journal:
            self.journal.write(
                "shot", pn=o.pn, user=o.user, verdict=o.verdict, blind=o.blind, late=o.late,
                pair=[b.plan.coll_sym, b.plan.debt_sym] if b else None,
                route=list(b.route.names) if b else None, flash=b.flash if b else None,
                cover=(None if not b else ("max" if b.shot.debt_to_cover == L.MAX else b.shot.debt_to_cover)),
                flash_amount=b.shot.flash_amount if b else None, min_profit=b.shot.min_profit if b else None,
                sim_profit=b.profit if b else None, sim_usd=round(b.usd, 2) if b else None,
                plan_usd=round(b.plan.exp_base / self.book.base_unit, 2) if b else None, why=b.plan.why if b else None,
                sims=n, errs=sorted({s.err for s in o.sims if s.err})[:6],
                tx=o.tx or None, nonce=o.nonce, sent=o.sent, send=o.send, gas=o.gas, price=o.price,
                transmits=[t.hash for t in d.transmits],
                ms_plan=round(o.ms_plan, 1), ms_sim=round(o.ms_sim, 1), ms_total=round(o.ms_total, 1))
