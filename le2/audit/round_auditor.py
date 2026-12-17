"""Аудитор раундов — главный инструмент наблюдения le2 (ревью §3.5): по каждой ликвидации на цепи отвечает,
кто взял, на каком месте блока, с какой ставкой и газом, сколько реально получил и что видела наша книга.

Раунд = (агрегатор, roundId): AnswerUpdated открывает его, SecondaryRoundIdUpdated (разлок Dual, metacall Atlas)
дописывает блок и tx разлока. В момент раунда аудитор спрашивает у книг цели раунда (модель без RPC) — это «что
увидели мы». Ликвидация привязывается к последнему раунду фидов своего рынка в пределах окна.

По ликвидации из квитанции и tx:
  • место (tx_idx), задержка от триггера в блоках, та же ли это tx, что разлок (Atlas);
  • ставка: effectiveGasPrice − base fee блока; газ; цена газа с L1 fee;
  • премия по оракулу (стоимость залога − погашение) и ФАКТ: чистые поступления токенов по событиям Transfer тем
    адресам, которые в tx только получали (контракт бота, его владелец, получатели ставки) — без протокола и пулов.
    Разница между ними и есть то, что v1 не учитывал (урок 1: премия $18.6k при выходе DEX $55);
  • была ли цель в книге ДО ликвидации и в целях раунда — критерий выхода фазы 2 (покрытие 100%);
  • класс (G6, классы разбора пролива 03–06.12, план сессий §0 п.3) — по последнему metacall (разлоку Dual) того же
    залога, с учётом места в блоке: b0 — в блоке metacall после него; tail — +1..10 блоков; dust — +11..150; cutoff —
    у залога есть Dual, а metacall рядом не было; no_atlas — у залога рынка нет Dual (Atlas его не продаёт);
  • кто взял (по образцу v1 `services/liq_attribution.py`): atlas — tx на Atlas EntryPoint; we — отправитель из нашего
    флота; rival — остальные.
  • продажа metacall (калибровка `[m1] consume`, как `research/pour_0306_s2/analyze_s2.py` п.3): в tx Atlas с
    ликвидациями Morpho — сколько изъятого залога ушло в пулы в той же tx (переводы залога адресам, выдавшим Swap V3 /
    Pancake V3 / V2 / Aerodrome classic / v4 PoolManager), по пулам; одна строка на (tx, залог) в таблице `sales`.
Разлоки Dual — в снимке книг (`dump`/`load`): дочитка после рестарта восстанавливает их только от блока снимка, а класс
смотрит на 150 блоков назад — без снимка ликвидации первых 150 блоков после него размечались бы cutoff.
Всё вне горячего пути: обратные вызовы только запоминают, квитанции читает фоновая задача из холодного пула.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Callable

from audit.store import Store
from chain.base_time import BaseClock
from chain.rpc import Pool
from oracle.aggregators import Feeds, Round
from protocols.moonwell.book import EV as MW_EV, MoonwellBook
from protocols.morpho.book import EV as MORPHO_EV, MorphoBook

T_TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
ZERO = "0x" + "0" * 40
LIQ_TOPICS = {t for t, n in {**MORPHO_EV, **MW_EV}.items() if n in ("Liquidate", "LiquidateBorrow")}
TAIL_BLOCKS, DUST_BLOCKS = 10, 150      # границы классов разбора пролива: +1..10 и +11..150 блоков после metacall
SWAPS = {"0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67",       # Uniswap V3 / SlipStream
         "0x19b47279256b2a23a1665c810c8d55a1758940ee09377d4f8d26497a3577dc83",       # Pancake V3
         "0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822",       # Uniswap V2
         "0xb3e2773606abfd36b5bd91394b3a54d1398336c65005baf7bf7a05efeffaf75b",       # Aerodrome classic (Solidly)
         "0x40e9cecb9f5f1f1c5b9c97dec2917b7ee92e57ba5563708daca94dd84ad7112f"}       # Uniswap v4 (PoolManager)
T_MORPHO_LIQ = next(t for t, n in MORPHO_EV.items() if n == "Liquidate")
UNLOCKS_KEEP = 64                       # разлоков на агрегатор в памяти (пролив: десятки за 150 блоков — с запасом)


@dataclass
class RoundRec:
    agg: str
    round_id: int
    feed: str
    kind: str
    answer: int
    block: int
    tx: str
    tx_idx: int
    unlock_block: int = 0
    unlock_tx: str = ""
    unlock_idx: int = 0
    targets: dict = field(default_factory=dict)      # (протокол, рынок, заёмщик) → премия по модели, USD
    proxies: tuple = ()

    def row(self) -> dict:
        top = sorted(self.targets.items(), key=lambda kv: -kv[1])[:20]
        return {"agg": self.agg, "round_id": self.round_id, "feed": self.feed, "kind": self.kind,
                "answer": str(self.answer), "block": self.block, "tx": self.tx, "tx_idx": self.tx_idx,
                "unlock_block": self.unlock_block, "unlock_tx": self.unlock_tx, "unlock_idx": self.unlock_idx,
                "n_targets": len(self.targets), "prize_usd": round(sum(self.targets.values()), 2),
                "targets": [[k[0], k[1][:10], k[2], round(v, 2)] for k, v in top]}


def transfers_net(logs: list[dict]) -> dict[str, dict[str, int]]:
    """Квитанция → {адрес: {токен: чистое поступление}} по событиям Transfer (ERC-20)."""
    net: dict[str, dict[str, int]] = {}
    for lg in logs:
        t = lg.get("topics") or []
        if len(t) != 3 or t[0].lower() != T_TRANSFER:
            continue
        tok, frm, to = lg["address"].lower(), "0x" + t[1][-40:].lower(), "0x" + t[2][-40:].lower()
        amt = int(lg.get("data") or "0x0", 16) if len(lg.get("data") or "0x") > 2 else 0
        net.setdefault(frm, {})[tok] = net.get(frm, {}).get(tok, 0) - amt
        net.setdefault(to, {})[tok] = net.get(to, {}).get(tok, 0) + amt
    return net


def gain_usd(net: dict[str, dict[str, int]], exclude: set[str], usd: Callable[[str], float | None]) -> float | None:
    """Сумма поступлений тем, кто в tx только получал (ни одного чистого расхода), кроме `exclude`.
    None — ни один токен получателей не оценён."""
    total, priced = 0.0, False
    for addr, toks in net.items():
        if addr in exclude or addr == ZERO or any(v < 0 for v in toks.values()):
            continue
        for tok, v in toks.items():
            p = usd(tok)
            if p is not None:
                total, priced = total + v * p, True
    return round(total, 2) if priced else None


def metacall_sale(logs: list[dict], morpho: str, coll_of: Callable[[str], str | None]) -> dict[str, dict]:
    """Квитанция metacall → {залог: {"seized", "sold", "pools": {адрес: продано}}}. Изъято — Liquidate Morpho этой tx
    (data: repaidAssets, repaidShares, seizedAssets, …); продано — переводы залога адресам, выдавшим Swap в этой же tx
    (пул или PoolManager v4). Залог рынка — `coll_of(id)`; рынок не в книге — его ликвидация не считается."""
    seized: dict[str, int] = {}
    for lg in logs:
        t = lg.get("topics") or []
        if len(t) >= 2 and t[0].lower() == T_MORPHO_LIQ and lg.get("address", "").lower() == morpho:
            coll, data = coll_of(t[1].lower()), lg.get("data") or "0x"
            if coll and len(data) >= 2 + 64 * 3:
                seized[coll] = seized.get(coll, 0) + int(data[2 + 128:2 + 192], 16)
    if not seized:
        return {}
    swappers = {lg.get("address", "").lower() for lg in logs if (lg.get("topics") or [""])[0].lower() in SWAPS}
    out = {c: {"seized": a, "sold": 0, "pools": {}} for c, a in seized.items()}
    for lg in logs:
        t, tok = lg.get("topics") or [], lg.get("address", "").lower()
        if tok in out and len(t) == 3 and t[0].lower() == T_TRANSFER and (to := "0x" + t[2][-40:].lower()) in swappers:
            amt = int(lg.get("data") or "0x0", 16) if len(lg.get("data") or "0x") > 2 else 0
            out[tok]["sold"] += amt
            out[tok]["pools"][to] = out[tok]["pools"].get(to, 0) + amt
    return out


class RoundAuditor:
    def __init__(self, *, read: Pool, store: Store, feeds: Feeds, morpho: MorphoBook, moonwell: MoonwellBook,
                 clock: BaseClock, atlas: str, window_blocks: int = 300, journal: Callable[..., object] | None = None,
                 moonwell_targets: bool = True, ours: set[str] | frozenset = frozenset()):
        self.read, self.store, self.feeds, self.morpho, self.moonwell = read, store, feeds, morpho, moonwell
        self.mw_targets = moonwell_targets             # флаг moonwell_off: цели раунда Moonwell не считаем
        self.clock, self.atlas, self.window = clock, atlas.lower(), window_blocks
        self.ours = {a.lower() for a in ours}           # адреса нашего флота — «кто взял: we»
        self.unlocks: dict[str, list[tuple[int, int]]] = {}   # агрегатор → разлоки (блок, idx) по возрастанию
        self._j = journal or (lambda kind, **kw: None)
        self.rounds: OrderedDict[tuple[str, int], RoundRec] = OrderedDict()
        self.last: dict[str, list[RoundRec]] = {}       # агрегатор → последние раунды
        self.base_fee: OrderedDict[int, int] = OrderedDict()
        self.plans: dict[tuple, dict] = {}              # фаза 3: что поставила бы стратегия по цели
        self.px: dict[str, float] = {}                  # токен → USD за сырую единицу
        self._tasks: set[asyncio.Task] = set()
        self._sem = asyncio.Semaphore(4)
        self._rc: OrderedDict[str, tuple[dict, dict]] = OrderedDict()
        self.stats = {"rounds": 0, "unlocks": 0, "liqs": 0, "atlas": 0, "missed_book": 0, "missed_targets": 0,
                      "no_round": 0, "rpc_fail": 0}
        self.klass_n: dict[str, int] = {}
        self.sales_seen: OrderedDict[str, None] = OrderedDict()     # tx metacall, продажа которых уже посчитана
        self.consume: dict[str, list[float]] = {}                    # символ залога → [изъято USD, продано USD]

    # ── цены для оценки в USD ──────────────────────────────────────────────────────────────────────
    def reprice(self) -> None:
        """USD за сырую единицу токена: underlying рынков Moonwell (цена оракула 1e(36−dec) — уже за сырую единицу),
        затем залоги Morpho через оракул рынка от известного токена займа."""
        px = {mk.underlying: mk.price / 1e36 for mk in self.moonwell.markets.values() if mk.underlying and mk.price}
        for _ in range(2):                              # второй проход — залоги, ставшие известными в первом
            for m in self.morpho.markets.values():
                if m.price and m.loan in px and m.coll not in px:
                    px[m.coll] = m.price / 1e36 * px[m.loan]
        self.px = px

    def usd(self, token: str) -> float | None:
        return self.px.get(token)

    # ── обратные вызовы потока (синхронные, быстрые) ───────────────────────────────────────────────
    def on_head(self, n: int, base_fee: int) -> None:
        self.base_fee[n] = base_fee
        while len(self.base_fee) > 3000:
            self.base_fee.popitem(last=False)

    def on_round(self, r: Round) -> None:
        if r.kind == "unlock":
            u = self.unlocks.setdefault(r.agg, [])
            if (r.block, r.tx_idx) not in u:
                u.append((r.block, r.tx_idx))
                u.sort()
                del u[:-UNLOCKS_KEEP]
            rec = self.rounds.get((r.agg, r.round_id)) or next(
                (x for x in reversed(self.last.get(r.agg, [])) if x.round_id <= r.round_id), None)
            if rec is None:
                return
            rec.unlock_block, rec.unlock_tx, rec.unlock_idx = r.block, r.tx, r.tx_idx
            self.stats["unlocks"] += 1
        else:
            fs = self.feeds.by_agg.get(r.agg, [])
            rec = RoundRec(r.agg, r.round_id, fs[0].desc if fs else "", fs[0].kind if fs else "", r.answer, r.block,
                           r.tx, r.tx_idx, proxies=tuple(f.proxy for f in fs))
            ts = self.clock.ts(r.block) if r.block >= self.clock.first_block else 0
            for proxy in rec.proxies:
                for t in self.morpho.round_targets({proxy: r.answer}, ts):
                    usd = self.usd(self.morpho.markets[t["market"]].loan)
                    rec.targets[("morpho", t["market"], t["borrower"])] = t["bonus"] * usd if usd else 0.0
                prices = self.moonwell.pending_prices(proxy, r.answer) if self.mw_targets else {}
                for t in self.moonwell.round_targets(prices) if prices else ():
                    li = self.moonwell.liquidation_incentive or 10 ** 18
                    rec.targets[("moonwell", t["m_loan"], t["borrower"])] = (
                        t["debt_usd"] * self.moonwell.close_factor / 1e18 * (li / 1e18 - 1))
            self.rounds[(r.agg, r.round_id)] = rec
            self.last.setdefault(r.agg, []).append(rec)
            del self.last[r.agg][:-20]
            while len(self.rounds) > 2000:
                self.rounds.popitem(last=False)
            self.stats["rounds"] += 1
        self._spawn(self.store.put_round(rec.row()))

    def morpho_pre(self, lg: dict) -> dict | None:
        """Состояние цели ДО применения лога Liquidate к книге (вызывать перед book.apply_log)."""
        t = lg.get("topics") or []
        if len(t) < 4:
            return None
        mid, who = t[1].lower(), "0x" + t[3][-40:].lower()
        p = self.morpho.pos.get((mid, who))
        return {"in_book": bool(p and p.shares), "hf": self.morpho.hf(mid, who) if p and p.shares else None}

    def moonwell_pre(self, borrower: str) -> dict:
        return {"in_book": borrower in self.moonwell.accounts, "hf": self.moonwell.hf(borrower)}

    def on_liq(self, proto: str, ev: dict, pre: dict | None) -> None:
        self.stats["liqs"] += 1
        self._spawn(self._audit(proto, ev, pre or {"in_book": False, "hf": None}))

    def _spawn(self, coro) -> None:
        t = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._done)

    def _done(self, t: asyncio.Task) -> None:
        self._tasks.discard(t)
        if not t.cancelled() and t.exception():
            self._j("audit_error", err=repr(t.exception())[:300])

    async def drain(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # ── разбор ликвидации ──────────────────────────────────────────────────────────────────────────
    def _trigger(self, proxies, block: int) -> RoundRec | None:
        """Раунд, вызвавший ликвидацию в блоке `block`: у Dual цена применяется разлоком, поэтому раунд с разлоком
        ≤ block важнее более свежего, но ещё не разлоченного; без разлока — последний transmit (путь cutoff)."""
        best, best_key = None, (-1, -1)
        for agg in {f.agg for p in proxies if (f := self.feeds.by_proxy.get(p)) is not None and f.agg}:
            for rec in reversed(self.last.get(agg, [])):
                if rec.block > block or block - rec.block > self.window:
                    continue
                unlocked = 0 < (rec.unlock_block or 0) <= block
                key = (int(unlocked), rec.unlock_block if unlocked else rec.block)
                if key > best_key:
                    best, best_key = rec, key
        return best

    def klass(self, coll_proxies, block: int, tx_idx: int) -> tuple[str, int | None]:
        """(класс, блоков от metacall того же залога). Metacall — разлок Dual агрегатора залога не позже (блок, idx)
        ликвидации; ликвидация в самой tx metacall — b0 (её берёт Atlas). Цена transmit без разлока читается только через
        cutoff Dual 30 с = 150 блоков (= DUST_BLOCKS), то есть такая ликвидация всегда > 150 блоков от прошлого разлока —
        отдельного правила для неразлоченного transmit не нужно (ревью 15.12). Разлоки переживают рестарт через снимок
        (`dump`/`load`) и дочитку; без снимка (холодный старт) первые 150 блоков Dual-залоги размечаются cutoff."""
        fs = [f for p in coll_proxies if (f := self.feeds.by_proxy.get(p)) is not None and f.agg]
        if not fs:
            return "unknown", None                      # фиды залога не раскрыты (оракул без фидов, композит)
        duals = {f.agg for f in fs if f.kind == "dual"}
        if not duals:
            return "no_atlas", None
        last = max((u for a in duals for u in self.unlocks.get(a, ()) if u <= (block, tx_idx)), default=None)
        d = block - last[0] if last else None
        if d is None or d > DUST_BLOCKS:
            return "cutoff", d
        return ("b0" if d == 0 else "tail" if d <= TAIL_BLOCKS else "dust"), d

    async def _receipt(self, tx: str) -> tuple[dict, dict] | None:
        """Квитанция и tx; tx с пачкой ликвидаций читается один раз, в пролив — не больше 4 чтений разом."""
        if tx in self._rc:
            return self._rc[tx]
        async with self._sem:
            if tx in self._rc:
                return self._rc[tx]
            for attempt in range(6):
                rc, t = await asyncio.gather(self.read.receipt(tx), self.read.call("eth_getTransactionByHash", [tx]))
                if rc.ok and t.ok and rc.value and t.value:
                    self._rc[tx] = (rc.value, t.value)
                    while len(self._rc) > 200:
                        self._rc.popitem(last=False)
                    return self._rc[tx]
                await asyncio.sleep(1.0 + attempt)       # узел отстал — не вердикт
        self.stats["rpc_fail"] += 1
        return None

    async def _audit(self, proto: str, ev: dict, pre: dict) -> None:
        if proto == "morpho":
            m = self.morpho.markets.get(ev["id"])
            market, proxies = ev["id"], [p for p, _e in m.feeds] if m else []
            coll_proxies = [p for p, e in m.feeds if e > 0] if m else []      # фиды залога: степень > 0 (нет — unknown)
            pair = f"{m.coll_sym}/{m.loan_sym}" if m else "?"
            exclude = {self.morpho.morpho, ev["borrower"]}
        else:
            ml, mc = self.moonwell.markets.get(ev["m_loan"]), self.moonwell.markets.get(ev["m_coll"])
            market = ev["m_loan"]
            proxies = [f.proxy for x in (ev["m_loan"], ev["m_coll"]) if (f := self.moonwell.feeds.get(x)) and f.proxy]
            fc = self.moonwell.feeds.get(ev["m_coll"])
            coll_proxies = [fc.proxy] if fc and fc.proxy else []
            pair = f"{mc.symbol if mc else '?'}/{ml.symbol if ml else '?'}"
            exclude = {*self.moonwell.markets, self.moonwell.comptroller, ev["borrower"]}
        rec = self._trigger(proxies, ev["block"])
        key = (proto, market, ev["borrower"])
        row = {"tx": ev["tx"], "log_idx": ev["log_idx"], "block": ev["block"], "tx_idx": ev["tx_idx"], "proto": proto,
               "market": market, "pair": pair, "borrower": ev["borrower"], "repaid": str(ev["repaid"]),
               "seized": str(ev["seized"]), "in_book": int(pre["in_book"]), "hf_model": pre["hf"],
               "in_targets": int(bool(rec and key in rec.targets)), "plan": self.plans.get(key)}
        if rec is not None:
            trig = rec.unlock_block if rec.unlock_block and rec.unlock_block <= ev["block"] else rec.block
            row.update(agg=rec.agg, round_id=rec.round_id, d_blocks=ev["block"] - trig,
                       same_tx=int(ev["tx"] in (rec.tx, rec.unlock_tx)))
        else:
            self.stats["no_round"] += 1
        k, d = self.klass(coll_proxies, ev["block"], ev["tx_idx"])
        row.update(klass=k, d_unlock=d)
        row.update(self._premium(proto, ev, rec))
        got = await self._receipt(ev["tx"])
        if got is not None:
            rc, tx = got
            sender, to = tx.get("from", "").lower(), (tx.get("to") or "").lower()
            n_liq = sum(1 for lg in rc.get("logs", []) if lg.get("topics") and lg["topics"][0].lower() in LIQ_TOPICS) or 1
            price, gas = int(rc.get("effectiveGasPrice", "0x0"), 16), int(rc.get("gasUsed", "0x0"), 16)
            base = self.base_fee.get(ev["block"])
            if base is None:
                b = await self.read.get_block(ev["block"])
                base = int(b.value.get("baseFeePerGas") or "0x0", 16) if b.ok else None
            g = gain_usd(transfers_net(rc.get("logs", [])), exclude, self.usd)
            if to == self.atlas:
                row.update(klass="b0", d_unlock=0)          # Atlas берёт в самой tx metacall
                if proto == "morpho" and ev["tx"] not in self.sales_seen:
                    self.sales_seen[ev["tx"]] = None    # сразу: вторая ликвидация той же tx не посчитает её снова
                    while len(self.sales_seen) > 2000:
                        self.sales_seen.popitem(last=False)
                    try:                                # сбой продажи не роняет строку ликвидации; повтор — следующей
                                                        # ликвидацией той же tx (если она есть)
                        await self._sale(ev["tx"], ev["block"], rc.get("logs", []))
                    except Exception as e:              # noqa: BLE001
                        self.sales_seen.pop(ev["tx"], None)
                        self._j("audit_error", err=f"sale {ev['tx']}: {type(e).__name__}: {e}"[:300])
            row.update(sender=sender, contract=to, atlas=int(to == self.atlas), gas_used=gas,
                       taker="atlas" if to == self.atlas else ("we" if sender in self.ours else "rival"),
                       tip_gwei=round((price - base) / 1e9, 3) if base is not None else None,
                       gas_eth=(gas * price + int(rc.get("l1Fee") or "0x0", 16)) / 1e18,
                       gain_usd=round(g / n_liq, 2) if g is not None else None)
            self.stats["atlas"] += row["atlas"]
        self.klass_n[row["klass"]] = self.klass_n.get(row["klass"], 0) + 1
        if not pre["in_book"]:
            self.stats["missed_book"] += 1
            self._j("audit_missed", proto=proto, pair=pair, borrower=ev["borrower"], tx=ev["tx"], block=ev["block"])
        elif rec is not None and not row["in_targets"]:
            self.stats["missed_targets"] += 1
        await self.store.put_liq(row)
        self._j("audit_liq", **{k: row.get(k) for k in ("proto", "pair", "market", "agg", "tx", "sender", "repaid_usd",
                                                          "borrower", "block", "tx_idx", "contract",
                                                          "atlas", "d_blocks", "tip_gwei", "gas_used", "bonus_usd",
                                                          "gain_usd", "in_book", "in_targets", "round_id", "klass",
                                                          "d_unlock", "taker")})

    def _premium(self, proto: str, ev: dict, rec: RoundRec | None) -> dict:
        """Погашение и премия по оракулу в USD (по цене раунда, если он найден)."""
        if proto == "morpho":
            m = self.morpho.markets.get(ev["id"])
            usd = self.usd(m.loan) if m else None
            if m is None or usd is None:
                return {"repaid_usd": None, "bonus_usd": None}
            price = (m.price_under({p: rec.answer for p in rec.proxies}) if rec else 0) or m.price
            return {"repaid_usd": round(ev["repaid"] * usd, 2),
                    "bonus_usd": round((ev["seized"] * price // 10 ** 36 - ev["repaid"]) * usd, 2)}
        ml, mc = self.moonwell.markets.get(ev["m_loan"]), self.moonwell.markets.get(ev["m_coll"])
        if ml is None or mc is None:
            return {"repaid_usd": None, "bonus_usd": None}
        prices = {}
        for proxy in (rec.proxies if rec else ()):
            prices.update(self.moonwell.pending_prices(proxy, rec.answer))
        repaid = ev["repaid"] * prices.get(ml.m, ml.price) / 1e36
        ours = ev["seized"] - ev["seized"] * mc.protocol_seize_share // 10 ** 18
        seized = ours * mc.exchange_rate // 10 ** 18 * prices.get(mc.m, mc.price) / 1e36
        return {"repaid_usd": round(repaid, 2), "bonus_usd": round(seized - repaid, 2)}

    async def _sale(self, tx: str, block: int, logs: list[dict]) -> None:
        """Продажа залога metacall в той же tx (калибровка `[m1] consume`): строки `sales` и сводка по залогу."""
        colls = {mid: m.coll for mid, m in self.morpho.markets.items()}
        syms = {m.coll: m.coll_sym for m in self.morpho.markets.values()}
        add = []                                        # сводка в памяти — только когда записаны все залоги tx
        for coll, v in metacall_sale(logs, self.morpho.morpho, colls.get).items():
            px = self.usd(coll)
            frac = min(1.0, v["sold"] / v["seized"]) if v["seized"] else 0.0
            su = v["seized"] * px if px is not None else None
            if su is not None:
                add.append((syms.get(coll) or coll[:10], su, su * frac))
            await self.store.put_sale({"tx": tx, "coll": coll, "sym": syms.get(coll, ""), "block": block,
                                       "seized": str(v["seized"]), "sold": str(v["sold"]), "frac": round(frac, 4),
                                       "seized_usd": round(su, 2) if su is not None else None,
                                       "pools": {a: str(x) for a, x in v["pools"].items()}})
        for sym, su, sold in add:
            c = self.consume.setdefault(sym, [0.0, 0.0])
            c[0], c[1] = c[0] + su, c[1] + sold

    # ── снимок ─────────────────────────────────────────────────────────────────────────────────────
    def dump(self) -> dict:
        return {"unlocks": {a: [list(u) for u in us] for a, us in self.unlocks.items()}}

    def load(self, d: dict) -> int:
        """Разлоки из снимка (сливаются с уже увиденными дочиткой). Возвращает число разлоков."""
        n = 0
        for agg, us in (d.get("unlocks") or {}).items():
            have = self.unlocks.setdefault(agg.lower(), [])
            have.extend(t for u in us if (t := (int(u[0]), int(u[1]))) not in have)
            have.sort()
            del have[:-UNLOCKS_KEEP]
            n += len(have)
        return n

    def summary(self) -> dict:
        cons = {k: round(v[1] / v[0], 3) for k, v in self.consume.items() if v[0] > 0}
        return {**self.stats, "pending": len(self._tasks), "klass": dict(self.klass_n), "consume": cons}
