"""M1 «Morpho за разлоком» (b0 + хвост, сессия 5) — поставщик плана стоящих validity tx. Исполняет ядро (`exec/vt_lane`).

Механизм один на b0 и хвост (план сессий §3): стоящая tx с предикатом разлока Dual (или answer(R+1)), стражем долга
под наш размер и воротами по цене пулов маршрута. В какой блок она ляжет, решают ворота, а не код: окупается в блоке
metacall — ляжет в b0; нет — ворота держат её до блока, где пулы восстановились (хвост +1..150), а невключённая tx
ничего не стоит. Деньги v1 сделаны этим механизмом (VT6 за metacall, `review_v1/01_MONEY.md` §2).

Шаги на цель (по убыванию премии; планов не больше свободных EOA, по убыванию маржи):
  1. Цели — `MorphoBook.round_targets` под ответом раунда R (по transmit) или позиции у порога (заранее, answer(R+1)).
  2. Кусок — `router.Book` раунда: сначала бронь `consume` × изъятый залог всех целей раунда (продажа Atlas в b0 раньше
     нас; сессия 2: cbBTC ≈ 21% — параметр), затем наши планы на общей ёмкости.
  3. Ставка и класс — сцепка v1 SS3 (`v6_batch.py:1384`): наибольший tip ≤ `exec/bid` класса, при котором допуск
     ворот x ≥ нужного сдвига. `min_move` — запас на чужие продажи сверх ожидаемого состояния пула в блоке посадки.
     Класс b0 — x ≥ сдвиг пулов маршрута продажей Atlas по модели + `min_move`; иначе хвост (пулы восстановились,
     x ≥ `min_move`). Порог выхода ворот включает газ ПО ЭТОЙ ставке: включилась — в плюсе по модели.
  4. Условия: раунд · страж «долей у цели ≥ нашего куска» · ворота √P (и L при `[gate] l_min_frac` > 0); `block ≤ ub`
     добавляет ядро. Раунд: по transmit — разлок ≥ R и последний раунд ≤ R; заранее — answer(R+1) за порогом, разлок ≥
     R+1 и последний ≤ R+1. Привязка «последний ≤ R» обязательна: без неё «разлок ≥ R» истинно и после разлока R+1 с
     ценой, при которой цель уже здорова (ревёрт в Morpho — газ платим).
  5. Calldata — Lite V3 (`seizedAssets` от ядра — `math.shot_seized`, 16.12), `encode_lite_v3`.
  6. Второй фид рынка (16.12, (а)): Dual за ценой размера не пустит, но второй множитель оракула (CBETH/ETH, RETH/ETH,
     CHF/USD, RedStone…) может сдвинуть цену, пока tx стоит: долей на изъятие не хватит или позиция станет здоровой
     (откат в Morpho, газ платим). Размер — по живому ответу второго фида (поток логов, не тик книги); на каждый
     проверяемый фид (OCR2/Dual со сверенной раскладкой, раунд виден, у Dual нет неприменённого transmit) — условие
     «последний раунд ≤ раунда размера»; сменился раунд — план снимается (`alive`, `on_round`). Непроверяемый фид (не
     Chainlink, раскладка не сверена) — кусок урезается до полного по долгу ÷ (1+second_move) ДО роутера; риск
     «позиция стала здоровой» на нём остаётся (решение владельца). Вольт оракула (BASE_VAULT) — рост за минуты ≈1e-7.

Перекат и новый раунд: перекат — пока цель жива (долей ≥ нашего куска) и, по transmit, ≤ `max_blocks` от раунда.
Новый AnswerUpdated решает `on_round` (G11): под новым ответом цель ликвидируема → KEEP (если это раунд плана) или
условия на этот раунд; нет, но порог в полосе `adv_band` → условия заранее на следующий раунд; иначе — снять. После
посадки цель ставится снова (`again`). Порог answer — граница позиции по текущим суммам, строже на `ADV_SLACK`.

Только Dual (Atlas/SVR) и рынки, где фид входит в цену один раз со степенью ±1. OCR2 без Atlas — M4 (сессия 9),
cutoff без разлока — M3 (сессия 7). Стратегия не шлёт tx, не трогает nonce и кошельки; в `main.py` не подключена
(сессия 6 — тень движка Morpho после разрезки 3а).
"""
from __future__ import annotations

import dataclasses
import functools
import math
import time
from dataclasses import dataclass, field
from typing import Callable

from chain.gas import need_balance
from dex import gates
from dex.gates import GateParams
from dex.pools import Pools
from dex.router import Book, Params as RouterParams
from exec.bid import BidClass, bid
from exec.vt_lane import KEEP, Plan
from ops.config import M1 as M1Params             # числа — `[m1]` network.toml (один источник значений)
from oracle.aggregators import Feed, Feeds, Round, answer_predicates, latest_le_predicate, unlock_predicate
from protocols.morpho import math as M
from protocols.morpho.book import Market, MorphoBook
from protocols.morpho.encode import (collateral_min_predicate, collateral_predicate, encode_lite_v3, guard_predicate,
                                     route_legs)

ROLE = "m1"
GWEI = 10 ** 9
TIP_ITERS = 10                    # бисекция ставки (v1 SS3 — 10)
ADV_SLACK = 0.001                 # порог answer строже границы позиции на 0.1% (второй фид рынка, округления)


@dataclass
class Env:
    """Срез ядра на момент решения (стратегия сама сеть не читает)."""
    head: int
    ts: int                                    # время блока (проценты Morpho)
    base_wei: int
    tip_floor_wei: int                         # `VtLane.tip_floor()` (G10)
    balance_wei: int                           # баланс свободного EOA роли (наибольший)
    l1_fee_wei: int
    free: int                                  # свободных EOA роли
    bump: float                                # `[vt] replace_bump` (без умолчания: потолок замены = ядру)
    mult: float                                # `[vt] basefee_mult`
    reserve_pct: float                         # `[vt] reserve_pct`
    busy: set = field(default_factory=set)     # ключи уже стоящих планов (`VtLane.standing`)
    deadline: float = math.inf                 # time.perf_counter(), после которого расчёт обрезается (`[m1] budget_ms`)
    balances: list = field(default_factory=list)   # балансы свободных EOA роли по убыванию (17.12: i-я цель — i-я полоса)


@dataclass
class Cand:
    """Цель до плана: позиция, цена оракула размера, раунд и порог answer."""
    m: Market
    who: str
    price: int                                 # цена оракула, по которой размеряем (заранее — граница позиции)
    feed: Feed
    round: int                                 # R (по transmit) | R+1 (заранее)
    mode: str                                  # "transmit" | "advance"
    th: int                                    # порог answer: за ним цель ликвидируема и не дороже цены размера
    sign: int                                  # −1 — answer ниже th, +1 — выше
    block0: int
    answer_pred: bool = False                  # в условиях есть answer(round) за порогом (заранее, перестановка)


def price_move(sp0: float, sp: float) -> float:
    """Сдвиг цены пула (доля), как его меряют ворота: √P·√(1−x) или √P/√(1−x)."""
    if sp0 <= 0 or sp <= 0:
        return 0.0
    r = (sp / sp0) ** 2
    return max(1.0 - r, 1.0 - 1.0 / r)


def threshold(m: Market, f: Feed, lp: int, price: int = 0) -> tuple[int, int] | None:
    """(порог answer, знак) для границы цены позиции lp: цена оракула ∝ answer^±1 от пары (цена, m.feed_ans).
    `price` — цена при ответе m.feed_ans[f] и живых ответах прочих фидов (по умолчанию m.price тика).
    None — фид входит в цену не один раз или не со степенью ±1, либо ответ на блоке цены неизвестен."""
    exps = [e for px, e in m.feeds if px == f.proxy]
    a0, px0 = m.feed_ans.get(f.proxy, 0), price or m.price
    if len(exps) != 1 or abs(exps[0]) != 1 or a0 <= 0 or px0 <= 0 or lp <= 0:
        return None
    lim = lp * (1.0 - ADV_SLACK)
    if exps[0] > 0:
        return math.floor(a0 * lim / px0), -1
    return math.ceil(a0 * px0 / lim), 1


def trig_preds(agg: str, slot: int, rnd: int, th: int, sign: int, with_answer: bool) -> list[dict]:
    """Условия раунда: [answer(rnd) за порогом] + разлок ≥ rnd + последний раунд ≤ rnd."""
    pre = answer_predicates(agg, slot, rnd, th, sign) if with_answer else []
    return pre + [unlock_predicate(agg, rnd), latest_le_predicate(agg, rnd)]


class MorphoUnlock:
    def __init__(self, book: MorphoBook, feeds: Feeds, pools: Pools, *, lite: str, p: M1Params, gate: GateParams,
                 router: RouterParams, classes: dict[str, BidClass], wei_per: Callable[[str], float | None],
                 role: str = ROLE):
        """wei_per(токен) — wei ETH за сырую единицу токена займа (газ → единицы займа); None — цены нет, не ставим."""
        self.book, self.feeds, self.pools, self.lite = book, feeds, pools, lite.lower()
        self.p, self.gp, self.rp, self.cls, self.wei_per, self.role = p, gate, router, classes, wei_per, role
        self.again_q: dict[str, Cand] = {}         # севшие цели — поставить снова
        self.stats = {"plans": 0, "b0": 0, "tail": 0, "advance": 0, "cut2": 0, "budget": 0}
        self.why: dict[str, int] = {}
        self.cut = ""                              # где последний расчёт обрезан по бюджету ("" — не обрезан)

    def _over(self, env: Env, where: str) -> bool:
        """Бюджет расчёта вышел: отметить место (первое) и прекратить сбор/расчёт. Время — perf_counter."""
        if time.perf_counter() < env.deadline:
            return False
        if not self.cut:
            self.cut = where
            self.stats["budget"] += 1
        return True

    # ── входы ядра ──────────────────────────────────────────────────────────────────────────────────
    def on_transmit(self, r: Round, env: Env) -> list[Plan]:
        """AnswerUpdated агрегатора Dual (R ещё не разлочен): цели под новым ответом; условие — разлок R."""
        self.cut = ""
        fs = [f for f in self.feeds.by_agg.get(r.agg, []) if f.kind == "dual" and f.slots]
        if not fs or r.kind != "round":
            return []
        by_proxy = {f.proxy: f for f in fs}
        cands = []                                      # сбор целей не режем: бронь Atlas b0 — по всем целям раунда
        for mid in {mid for f in fs for mid in self.book.by_proxy.get(f.proxy, ())}:
            m = self.book.markets[mid]
            f = next((by_proxy[px] for px, _e in m.feeds if px in by_proxy), None)
            if f is None:
                continue
            live = self._live2(m, f)                    # (а): прочие фиды — живые ответы, а не тик книги (≤ 30 с)
            base = m.price_under(live) if live else m.price
            if base <= 0:
                self._skip("нет цены рынка")
                continue
            mine = {px: r.answer for px, _e in m.feeds if self._same(px, f)}   # все прокси агрегатора раунда
            for t in self.book.targets(m, m.price_under({**live, **mine}), env.ts):
                c = self._transmit_cand(m, f, t, r, base, env)
                if c is not None:
                    cands.append(c)
        return self._plans(cands, env)

    def _transmit_cand(self, m: Market, f: Feed, t: dict, r: Round, base: int, env: Env) -> Cand | None:
        pos = self.book.pos.get((m.id, t["borrower"]))
        if pos is None:
            return None
        thr = threshold(m, f, M.liq_price(pos.coll, pos.shares, m.tba_at(env.ts), m.tbs, m.lltv), base)
        if thr is None:
            return self._skip("фид рынка не один или степень ≠ ±1")
        # calldata и ворота размерены по цене R: на новом раунде — только ответ не дальше answer(R) (ревью п.1)
        th, sign = thr
        th = min(th, r.answer + 1) if sign < 0 else max(th, r.answer - 1)
        return Cand(m, t["borrower"], t["price"], f, r.round_id, "transmit", th, sign, r.block)

    def advance(self, agg: str, env: Env) -> list[Plan]:
        """Заранее на answer(R+1): позиции фидов Dual агрегатора, которым до границы ≤ adv_band."""
        cands = []
        self.cut = ""
        for f in self.feeds.by_agg.get(agg, []):
            if f.kind != "dual" or not f.slots or f.round <= 0:      # раунд ещё не видели (рестарт) — не гадаем
                continue
            for mid in self.book.by_proxy.get(f.proxy, ()):
                m = self.book.markets[mid]
                if self._live2(m, f):                   # (а): второй фид сдвинулся после тика — ждём тик (≤ 30 с)
                    self._skip("заранее: второй фид после тика")
                    continue
                for who, lp in self._near(m, env.ts):
                    thr = threshold(m, f, lp)
                    if thr is None:
                        self._skip("фид рынка не один или степень ≠ ±1")
                        break
                    cands.append(Cand(m, who, int(lp * (1.0 - ADV_SLACK)), f, f.round + 1, "advance", *thr, env.head,
                                      True))
        return self._plans(cands, env)

    def again(self, env: Env) -> list[Plan]:
        """Севшие цели — снова: страж под новый кусок, ворота по свежим пулам, раунд — на котором план стоял к посадке."""
        self.cut = ""
        cs = [c for c in self.again_q.values() if env.head - c.block0 <= self._max_age(c)]
        self.again_q.clear()
        out = self._plans(cs, env)
        if self.cut or env.free <= 0 or not self.lite:  # не считали (бюджет, нет полос, нет Lite) — вернуть в очередь
            done = {pl.key for pl in out}
            for c in cs:
                if self.key(c) not in done and self.key(c) not in env.busy:
                    self.again_q.setdefault(self.key(c), c)
        return out

    # ── отбор и план ────────────────────────────────────────────────────────────────────────────────
    def _near(self, m: Market, ts: int) -> list[tuple[str, int]]:
        """Здоровые позиции рынка с границей цены в [price·(1−band), price): (заёмщик, граница по текущим суммам)."""
        if m.price <= 0:
            return []
        tba, lo, out = m.tba_at(ts), m.price * (1.0 - self.p.adv_band), []
        for who in self.book.by_market.get(m.id, ()):
            pos = self.book.pos.get((m.id, who))
            if pos is None or not pos.shares or not pos.coll:
                continue
            lp = M.liq_price(pos.coll, pos.shares, tba, m.tbs, m.lltv)
            if lo <= lp < m.price:
                out.append((who, lp))
        return out

    def _plans(self, cands: list[Cand], env: Env) -> list[Plan]:
        if not self.lite or env.free <= 0 or not cands:
            return []
        every = []
        for c in cands:
            pos = self.book.pos.get((c.m.id, c.who))
            if pos is None or not pos.shares:
                continue
            q = M.quote(pos.coll, pos.shares, c.m.tba_at(env.ts), c.m.tbs, c.price, c.m.lltv)
            if q["seized"] > 0 and q["repaid_assets"] > 0:
                every.append((c, pos, q))
        quotes = sorted((x for x in every if self.key(x[0]) not in env.busy), key=lambda x: -x[2]["bonus"])
        b0, tail = Book(self.pools, self.rp), Book(self.pools, self.rp)
        if self.p.consume > 0 or self.p.consume_by:
            # бронь Atlas (книга b0): все ликвидируемые цели раунда, и те, где мы уже стоим, — Atlas продаёт и их залог;
            # позиции «заранее» ещё не ликвидируемы — не в брони (ревью п.6)
            sold: dict[tuple[str, str], int] = {}
            for c, _pos, q in every:
                if c.mode == "advance":
                    continue
                sold[(c.m.coll, c.m.loan)] = sold.get((c.m.coll, c.m.loan), 0) + q["seized"]
            for (coll, loan), amt in sold.items():
                k = self.p.consume_by.get(coll.lower(), self.p.consume)
                if k > 0:
                    b0.consume(coll, loan, int(amt * k))
        atlas_move = {a: price_move(s.sp0, s.sp) for a, s in b0.sim.items()}
        out: list[Plan] = []
        for i, (c, pos, q) in enumerate(quotes[:env.free * 3]):
            if len(out) >= env.free or (i and self._over(env, "планы")):
                break                                   # бюджет: лучшая по премии цель считается всегда
            k = len(out)                                # i-я поставленная цель (по убыванию премии) — i-я по балансу полоса
            lane_env = dataclasses.replace(env, balance_wei=env.balances[k]) if k < len(env.balances) else env
            pl = self._one(c, pos, q, (b0, tail), atlas_move, lane_env)
            if pl is not None:
                out.append(pl)
        out.sort(key=lambda pl: -pl.meta["edge_wei"])
        self.stats["plans"] += len(out)
        return out

    def _one(self, c: Cand, pos, q: dict, books: tuple[Book, Book], atlas_move: dict, env: Env) -> Plan | None:
        """Класс b0 — кусок на книге b0 (после брони Atlas), хвост — на книге без брони (пулы к посадке восстановились).
        Неудачный план b0 остаётся в книге b0 (её ёмкость только занижена — в безопасную сторону)."""
        m, wpl = c.m, self.wei_per(c.m.loan)
        if not wpl or wpl <= 0:
            return self._skip("нет цены токена займа")
        rpc = q["repaid_assets"] / q["seized"]
        gas_unit = (env.base_wei + self.cls["tail"].cap_gwei * GWEI) / wpl
        # (а): проверяемые прочие фиды — условие их раунда; непроверяемый — кусок ≤ полное по долгу ÷ (1+second_move)
        feed2, pinned, blind = self._second(m, c.feed)
        want = q["seized"]
        if blind:
            debt = M.quote(1 << 200, pos.shares, m.tba_at(env.ts), m.tbs, c.price, m.lltv)["seized"]
            want = min(want, M.mul_div_down(debt, M.WAD, M.WAD + int(self.p.second_move * M.WAD)))
        mids, why = self.rp.mids, "маршрут"
        for klass, book in zip(("b0", "tail"), books):
            plan = book.plan(m.coll, m.loan, want, rpc, gas_unit)
            if not plan["legs"]:
                continue
            part, legs = plan["seized"], plan["legs"]
            repaid = part * rpc
            gas_exp = self.p.gas_base + plan["gas"]
            limit = int(gas_exp * self.p.limit_mult)
            edge_wei = int((plan["out"] - repaid) * wpl)
            if c.mode == "advance" and edge_wei < self.p.adv_min_eth * 1e18:
                why = "заранее: маржа не окупает замены"
                continue
            states = {a: self.pools.pools[a] for leg in legs for a in leg["pools"]}
            a_move = max((atlas_move.get(a, 0.0) for a, st in states.items() if not gates.is_mid(st, mids)),
                         default=0.0)

            # порог выхода ворот: газ — весь лимит по ставке после одной замены (×bump, ревью п.2) + L1 fee + запас;
            # дороже такой ставки ядро замену не ставит (`Plan.max_tip`)
            def tol(tip: int, legs=legs, states=states, repaid=repaid, limit=limit, out=plan["out"]) -> float:
                cost = limit * (env.base_wei + tip * env.bump + 1) + env.l1_fee_wei + self.p.min_net_eth * 1e18
                floor_out = repaid + cost / wpl
                return gates.safe_move(legs, m.coll, states, floor_out, mids, self.gp) if floor_out < out else 0.0

            b = bid(edge_wei, limit, self.cls[klass], floor_wei=env.tip_floor_wei, balance_wei=env.balance_wei,
                    base_wei=env.base_wei, l1_fee_wei=env.l1_fee_wei, basefee_mult=env.mult,
                    reserve_pct=env.reserve_pct, headroom=env.bump, gas_spend=gas_exp)
            need = a_move + self.p.min_move if klass == "b0" else self.p.min_move
            got = self._tip_for(tol, max(1, env.tip_floor_wei), b.tip_wei, need) if b.tip_wei > 0 else None
            why = "ставка или ворота"
            if got is None:
                continue
            # газ на сдвиге допуска (17.12): ворота пускают tx и при цене пулов, сдвинутой против нас до x, — свой своп
            # идёт из другой точки и пересекает другие тики; лимит — по худшей из точек 0..x, ставка и допуск — заново;
            # не держит — следующий класс (хвост: допуск от min_move)
            gas_w = gates.legs_gas(legs, m.coll, states, [got[1] * k / 4 for k in (1, 2, 3, 4)], mids, self.gp)
            if self.p.gas_base + gas_w > gas_exp:
                gas_exp = self.p.gas_base + gas_w
                limit = int(gas_exp * self.p.limit_mult)
                tol = functools.partial(tol, limit=limit)
                b = bid(edge_wei, limit, self.cls[klass], floor_wei=env.tip_floor_wei, balance_wei=env.balance_wei,
                        base_wei=env.base_wei, l1_fee_wei=env.l1_fee_wei, basefee_mult=env.mult,
                        reserve_pct=env.reserve_pct, headroom=env.bump, gas_spend=gas_exp)
                got = self._tip_for(tol, max(1, env.tip_floor_wei), b.tip_wei, need) if b.tip_wei > 0 else None
                why = "газ на сдвиге допуска"
            if got is not None:
                break
        else:
            return self._skip(why)
        tip, x = got
        gp = gates.pool_preds(legs, m.coll, states, x, mids, self.gp)
        worst = gates.worst_fields(legs, m.coll, states, x, mids, self.gp)     # пулы худшей точки — симуляция (слой 1)
        if not gp or worst is None:
            return self._skip("условия ворот")
        frac = min(1.0, part / q["seized"])                     # для журнала; доли стража — целым (ревью 17.12)
        # страж долей (17.12): ≥ нашего куска и ≥ границы ликвидируемости при нынешнем залоге по цене размера — частичное
        # погашение, пред-ликвидация Morpho или чужой кусок, после которых позиция здорова, не пускают tx (откат в Morpho
        # «healthy position» — газ по ставке платим); долей ≥ границы при залоге ≤ нашего — позиция ликвидируема
        liq_min = M.min_liq_shares(pos.coll, m.tba_at(env.ts), m.tbs, c.price, m.lltv)
        if liq_min > pos.shares:
            return self._skip("не ликвидируема по цене размера")
        need_shares = max(1, pos.shares if part >= q["seized"] else pos.shares * part // q["seized"], liq_min)
        # размер от ядра (16.12): seizedAssets ≤ кусок роутера и ≤ (полное, залог) × (1 − 0.2%) — объём в ногах не больше
        # смоделированного (ревью п.5), долей Morpho спишет не больше frac × долей при любой цене исполнения ≤ цены размера
        seized = M.shot_seized(q["seized"], part, pos.coll)
        if seized <= 0:
            return self._skip("кусок 0")
        # страж: долей ≥ нашего куска, залог не вырос (довнесли — позиция могла стать здоровой, ревью п.3) и не меньше
        # изъятия (цель частично взяли раньше нас — Morpho откатился бы, а газ платится)
        guard = [guard_predicate(self.book.morpho, m.id, c.who, need_shares, 1.0),
                 collateral_predicate(self.book.morpho, m.id, c.who, pos.coll),
                 collateral_min_predicate(self.book.morpho, m.id, c.who, seized)] + feed2
        data = encode_lite_v3(m.params(), c.who, seized, 0, route_legs(legs))
        key, slot = self.key(c), c.feed.slots[1]
        base = trig_preds(c.feed.agg, slot, c.round, c.th, c.sign, c.answer_pred) + guard + gp
        pin = {"cur": c, "pending": None}      # раунд, на котором стоит tx в пуле; новый — только после удачной замены

        def alive(head: int) -> bool:
            ps = self.book.pos.get((m.id, c.who))
            return (ps is not None and ps.shares >= need_shares and head - c.block0 <= self._max_age(c)
                    and not self._moved(pinned))

        def done(outcome: str, rec: dict) -> None:
            if outcome == "landed" and rec.get("status") == 1:     # откат (GL, проигрыш) — не ставить снова тем же планом
                self.again_q[key] = pin["cur"]

        def rearmed(_rid: int, ok: bool) -> None:
            if ok and pin["pending"] is not None:
                pin["cur"] = pin["pending"]
            pin["pending"] = None

        self.stats[klass] += 1
        self.stats["advance"] += c.mode == "advance"
        self.stats["cut2"] += want < q["seized"]                 # поставленные планы с урезанным куском (а)
        meta = {"mode": c.mode, "klass": klass, "x": round(x, 5), "a_move": round(a_move, 5), "edge_wei": edge_wei,
                "tip_gwei": round(tip / GWEI, 3), "market": m.id, "borrower": c.who, "agg": c.feed.agg,
                "round": c.round, "th": c.th, "seized": seized, "part": round(frac, 4), "gas_exp": gas_exp,
                "block0": c.block0, "pools": list(states),     # пулы ног — калибровка газа по площадкам (G18)
                "feed2": pinned, "worst": worst, "loan": m.loan, "wpl": wpl}
        # баланс под ставку с запасом на замену: аренда возьмёт наименьшую полосу не меньше (17.12)
        min_bal = need_balance(limit, tip, env.base_wei, env.mult, env.l1_fee_wei, env.reserve_pct, env.bump)
        return Plan(key=key, role=self.role, to=self.lite, data=data, gas_limit=limit, tip_wei=tip, min_balance=min_bal,
                    preds=lambda _ub: base, keep=alive, meta=meta, on_done=done,
                    round=(c.feed.agg, c.round if c.answer_pred else c.round + 1),
                    on_round=self._on_round(pin, guard + gp, pinned), on_rearm=rearmed, max_tip=int(tip * env.bump) + 1)

    def _second(self, m: Market, dual: Feed) -> tuple[list[dict], dict[str, int], bool]:
        """Другие фиды оракула рынка: (предикаты «раунд не сменился», {агрегатор: раунд}, есть ли непроверяемый).
        Dual с неприменённым transmit — непроверяемый: его цена сменится разлоком или по cutoff без записи раунда."""
        preds, pinned, blind = [], {}, False
        for px, _e in m.feeds:
            f = self.feeds.by_proxy.get(px)
            if self._same(px, dual):
                continue
            if (f is None or not f.slots or f.layout_ok is not True or f.round <= 0
                    or (f.kind == "dual" and (f.secondary < f.round or f.pending))):
                blind = True
            elif f.agg not in pinned:
                pinned[f.agg] = f.round
                preds.append(latest_le_predicate(f.agg, f.round, f.kind))
        return preds, pinned, blind

    def _same(self, px: str, dual: Feed) -> bool:
        """Прокси `px` читает тот же агрегатор, что фид раунда (или это он сам)."""
        f = self.feeds.by_proxy.get(px)
        return px == dual.proxy or (f is not None and bool(f.agg) and f.agg == dual.agg)

    def _live2(self, m: Market, dual: Feed) -> dict[str, int]:
        """{прокси: живой ответ} прочих фидов рынка, сдвинувшихся после тика книги. Живой — только у фидов, которые ведёт
        поток логов: OCR2 со сверенной раскладкой и Dual без неприменённого transmit (после cutoff прокси отдаёт новый
        раунд без лога разлока). Адаптеры, RedStone, композиты (`other`: ответ — из `resolve` раз в час) — тик книги."""
        out = {}
        for px, _e in m.feeds:
            f = self.feeds.by_proxy.get(px)
            if (self._same(px, dual) or f is None or f.answer <= 0 or f.layout_ok is not True or not f.slots
                    or (f.kind == "dual" and (f.secondary < f.round or f.pending))):
                continue
            if f.answer != m.feed_ans.get(px, 0):
                out[px] = f.answer
        return out

    def _moved(self, pinned: dict[str, int]) -> bool:
        """Раунд закреплённого второго фида сменился (или сменился его агрегатор) — условие tx ложно навсегда."""
        return any(max((f.round for f in self.feeds.by_agg.get(a, [])), default=0) != r for a, r in pinned.items())

    @staticmethod
    def _tip_for(tol: Callable[[int], float], lo: int, hi: int, need: float) -> tuple[int, float] | None:
        """v1 SS3: наибольший tip в [lo, hi], при котором допуск ворот ≥ need. None — не держит и на полу."""
        if hi < lo:
            return None
        x_hi = tol(hi)
        if x_hi >= need:
            return hi, x_hi
        x_lo = tol(lo)
        if x_lo < need:
            return None
        best = (lo, x_lo)
        for _ in range(TIP_ITERS):
            mid = (lo + hi) // 2
            x = tol(mid)
            if x >= need:
                lo, best = mid, (mid, x)
            else:
                hi = mid
        return best

    def _on_round(self, pin: dict, rest: list[dict], pinned: dict[str, int] | None = None) -> Callable[[int, int], object]:
        """Новый раунд (G11, `VtLane.on_round`): под ответом цель ликвидируема → KEEP, если tx в пуле уже стоит на этот
        раунд с порогом answer, иначе условия на него; порог в полосе → заранее на следующий; иначе снять (None).
        Данные tx не меняются: ворота — абсолютные пороги √P тех же ног, страж — тот же кусок, порог answer — не дальше
        цены размера. Предложенный раунд вступает в силу только после удачной замены (`on_rearm`, ревью п.4).
        Сменился раунд второго фида (`pinned`, (а)) — снять: кусок размерен по его старой цене, план даст новый transmit."""
        def cb(rid: int, answer: int):
            c = pin["cur"]
            if answer <= 0 or self._moved(pinned or {}):
                return None
            if (answer < c.th) if c.sign < 0 else (answer > c.th):
                if rid == c.round and c.answer_pred:
                    return KEEP
                nxt = rid
            else:
                dist = (answer - c.th) / answer if c.sign < 0 else (c.th - answer) / c.th
                if dist > self.p.adv_band:
                    return None
                nxt = rid + 1
            pin["pending"] = dataclasses.replace(c, round=nxt, answer_pred=True)
            preds = trig_preds(c.feed.agg, c.feed.slots[1], nxt, c.th, c.sign, True) + rest
            return lambda _ub: preds
        return cb

    # ── служебное ───────────────────────────────────────────────────────────────────────────────────
    def _max_age(self, c: Cand) -> int:
        """Сколько блоков от постановки план живёт: по transmit — хвост раунда, заранее — `adv_max_blocks`."""
        return self.p.adv_max_blocks if c.mode == "advance" else self.p.max_blocks

    def key(self, c: Cand) -> str:
        return f"{self.role}:{c.m.id[:18]}:{c.who}"

    def _skip(self, why: str) -> None:
        self.why[why] = self.why.get(why, 0) + 1

    def summary(self) -> dict:
        return {**self.stats, "why": dict(self.why), "again": len(self.again_q)}
