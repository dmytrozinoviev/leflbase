"""Книга Morpho Blue в памяти: все рынки контракта и все позиции с долгом.

Перенос v1 (`morpho_discovery`, `morpho_positions_fetcher`, `svr_shot.scan_candidates`) без БД и потоков:
  • один адрес (Morpho Blue) даёт события всех рынков — периметр не режется списком символов;
  • позиция ведётся по дельтам событий (Borrow / Repay / SupplyCollateral / WithdrawCollateral / Liquidate) и
    перечитывается с цепи: тронутые — ближайшим проходом, остальные — по кругу (`verify`); расхождение считается
    (`drift`), а не молча затирается;
  • рынок: суммы, ставка IRM и цена оракула читаются пачкой на одном блоке; проценты до момента выстрела доначисляет
    модель (Morpho.liquidate первым делом делает _accrueInterest — урок №9 v1);
  • модель раунда без RPC: оракул MorphoChainlinkOracleV2 — price ∝ BASE_FEED_1·BASE_FEED_2 / (QUOTE_FEED_1·QUOTE_FEED_2),
    поэтому цена под новым ответом фида = цена на цепи × new/old в степени ±1 (сколько раз рынок читает фид);
  • цели раунда — бисекцией по отсортированным порогам цены (`order`), точный вердикт — целочисленным `healthy`:
    перебор всех позиций рынка на каждом transmit в v1 держал GIL (урок 29).
Рынок, чей оракул не отдал цену или не раскрыл фиды, остаётся в книге (покрытие аудита), но целей раунда не даёт.
"""
from __future__ import annotations

import asyncio
from bisect import bisect_right
from dataclasses import dataclass, field

from eth_abi import encode as abi_encode
from eth_utils import keccak

from chain.codec import decode
from chain.multicall import aggregate
from chain.rpc import Pool
from protocols.morpho import math as M

ZERO = "0x" + "0" * 40
MP_TYPE = "(address,address,address,address,uint256)"
MK_TYPE = "(uint128,uint128,uint128,uint128,uint128,uint128)"


def _sel(sig: str) -> bytes:
    return keccak(text=sig)[:4]


def _topic(sig: str) -> str:
    return "0x" + keccak(text=sig).hex()


S_PARAMS, S_MARKET, S_POSITION = _sel("idToMarketParams(bytes32)"), _sel("market(bytes32)"), _sel("position(bytes32,address)")
S_RATE = _sel(f"borrowRateView({MP_TYPE},{MK_TYPE})")
S_PRICE, S_SYMBOL, S_DECIMALS, S_LATEST_ANSWER = _sel("price()"), _sel("symbol()"), _sel("decimals()"), _sel("latestAnswer()")
FEED_FNS = ((_sel("BASE_FEED_1()"), 1), (_sel("BASE_FEED_2()"), 1), (_sel("QUOTE_FEED_1()"), -1), (_sel("QUOTE_FEED_2()"), -1))
EV = {
    _topic(f"CreateMarket(bytes32,{MP_TYPE})"): "CreateMarket",
    _topic("Borrow(bytes32,address,address,address,uint256,uint256)"): "Borrow",
    _topic("Repay(bytes32,address,address,uint256,uint256)"): "Repay",
    _topic("SupplyCollateral(bytes32,address,address,uint256)"): "SupplyCollateral",
    _topic("WithdrawCollateral(bytes32,address,address,address,uint256)"): "WithdrawCollateral",
    _topic("Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)"): "Liquidate",
}
# событие → (номер топика с заёмщиком, слов в data до сумм)
_WHO = {"Borrow": (2, 1), "Repay": (3, 0), "SupplyCollateral": (3, 0), "WithdrawCollateral": (2, 1), "Liquidate": (3, 0)}


def market_id(loan: str, coll: str, oracle: str, irm: str, lltv: int) -> str:
    return "0x" + keccak(abi_encode(["address", "address", "address", "address", "uint256"],
                                    [loan, coll, oracle, irm, lltv])).hex()


@dataclass
class Market:
    id: str
    loan: str
    coll: str
    oracle: str
    irm: str
    lltv: int
    loan_sym: str = ""
    coll_sym: str = ""
    loan_dec: int = 18
    coll_dec: int = 18
    tba: int = 0                   # totalBorrowAssets (сохранённые)
    tbs: int = 0
    last_update: int = 0
    rate: int = 0                  # borrowRateView на блоке чтения
    price: int = 0                 # oracle.price(); 0 — не прочитана
    feeds: tuple = ()              # ((прокси, степень), …); пусто — оракул не раскрывает фиды
    feed_ans: dict = field(default_factory=dict)     # прокси → ответ на блоке чтения цены
    block: int = 0
    order: list = field(default_factory=list)        # [(порог цены, заёмщик)] по возрастанию
    order_ref: tuple = (0, 0)                        # (tba, tbs) в момент сборки order
    touched: set = field(default_factory=set)        # заёмщики, изменившиеся после сборки order

    def params(self) -> tuple:
        return (self.loan, self.coll, self.oracle, self.irm, self.lltv)

    def tba_at(self, ts: int) -> int:
        return M.accrue(self.tba, self.rate, ts - self.last_update) if ts else self.tba

    def price_under(self, answers: dict[str, int]) -> int:
        """Цена оракула, если фиды отдадут `answers` ({прокси: ответ}); 0 — пересчитать нельзя."""
        p = self.price
        for proxy, exp in self.feeds:
            new, old = answers.get(proxy), self.feed_ans.get(proxy, 0)
            if new is None:
                continue
            if old <= 0 or new <= 0:
                return 0
            for _ in range(abs(exp)):               # рынок может читать один фид дважды
                p = p * new // old if exp > 0 else p * old // new
        return p


@dataclass
class Pos:
    shares: int = 0
    coll: int = 0
    block: int = 0                 # блок последнего чтения с цепи; дельты событий ≤ него уже учтены
    seen: int = 0                  # блок последнего применённого лога: чтение старше него позицию не затирает


class MorphoBook:
    def __init__(self, read: Pool, multicall3: str, morpho: str):
        self.read, self.mc, self.morpho = read, multicall3, morpho.lower()
        self.markets: dict[str, Market] = {}
        self.pos: dict[tuple[str, str], Pos] = {}
        self.by_market: dict[str, set[str]] = {}
        self.dirty: set[tuple[str, str]] = set()
        self.new_markets: set[str] = set()
        self.by_proxy: dict[str, set[str]] = {}       # прокси фида → рынки
        self._tokens: dict[str, tuple[str, int]] = {}
        self._bad: set[str] = set()                   # рынки, чьи параметры не прочитались (повтор — retry_bad)
        self.excluded: dict[str, Market] = {}         # рынки вне состава книги (`restrict`): события и посев мимо
        self._verify_i = 0
        self.block = 0
        self.stats = {"events": 0, "refreshed": 0, "drift": 0, "late_log": 0, "stale_read": 0, "unpriced": 0,
                      "no_feeds": 0, "bad_market": 0}
        self._suspect: dict[tuple[str, str], int] = {}  # drift → блок чтения; лог ≤ него придёт позже — не drift

    # ── события ────────────────────────────────────────────────────────────────────────────────────
    def apply_log(self, lg: dict) -> dict | None:
        """Лог Morpho → событие {ev, id, borrower, …}; позиция сдвигается на дельту и помечается на сверку."""
        topics = lg.get("topics") or []
        ev = EV.get(topics[0].lower()) if topics else None
        if ev is None or lg.get("address", "").lower() != self.morpho or len(topics) < 2:
            return None
        mid = topics[1].lower()
        if mid in self.excluded:
            return None
        if mid not in self.markets and mid not in self._bad:
            self.new_markets.add(mid)
        if ev == "CreateMarket":
            return {"ev": ev, "id": mid}
        ti, skip = _WHO[ev]
        if len(topics) <= ti:
            return None
        who = "0x" + topics[ti][-40:].lower()
        data = bytes.fromhex(lg.get("data", "0x")[2:])
        w = [int.from_bytes(data[i:i + 32], "big") for i in range(32 * skip, len(data), 32)]
        block = int(lg.get("blockNumber", "0x0"), 16)
        out = {"ev": ev, "id": mid, "borrower": who, "block": block, "tx": lg.get("transactionHash", ""),
               "tx_idx": int(lg.get("transactionIndex", "0x0"), 16), "log_idx": int(lg.get("logIndex", "0x0"), 16)}
        d_shares = d_coll = 0
        if ev == "Borrow" and len(w) >= 2:
            d_shares = w[1]
        elif ev == "Repay" and len(w) >= 2:
            d_shares = -w[1]
        elif ev == "SupplyCollateral" and w:
            d_coll = w[0]
        elif ev == "WithdrawCollateral" and w:
            d_coll = -w[0]
        elif ev == "Liquidate" and len(w) >= 5:
            out.update(liquidator="0x" + topics[2][-40:].lower(), repaid=w[0], repaid_shares=w[1], seized=w[2],
                       bad_debt=w[3], bad_debt_shares=w[4])
            d_shares, d_coll = -(w[1] + w[4]), -w[2]
        self.stats["events"] += 1
        key = (mid, who)
        p = self.pos.get(key)
        if p is None:
            p = self.pos[key] = Pos()
            self.by_market.setdefault(mid, set()).add(who)
        if self._suspect.get(key, -1) >= block:        # чтение опередило лог своего блока: опоздание, не пропуск
            del self._suspect[key]                      # (и после _drop: опоздавший лог закрытой позиции)
            self.stats["drift"] -= 1
            self.stats["late_log"] += 1
        if block > p.block:
            p.shares, p.coll = max(0, p.shares + d_shares), max(0, p.coll + d_coll)
        p.seen = max(p.seen, block)
        self.dirty.add(key)
        if mid in self.markets:
            self.markets[mid].touched.add(who)
        return out

    def add(self, keys) -> int:
        """Посев (census / снимок): позиции без значений до первого чтения с цепи."""
        n = 0
        for mid, who in keys:
            key = (mid.lower(), who.lower())
            if key[0] in self.excluded:
                continue
            if key not in self.pos:
                self.pos[key] = Pos()
                self.by_market.setdefault(key[0], set()).add(key[1])
                self.dirty.add(key)
                n += 1
            if key[0] not in self.markets and key[0] not in self._bad:
                self.new_markets.add(key[0])
        return n

    def retry_bad(self) -> None:
        """Непрочитанные рынки — снова в очередь (раз в час, а не на каждом событии)."""
        self.new_markets |= self._bad
        self._bad = set()

    # ── чтение цепи ────────────────────────────────────────────────────────────────────────────────
    async def load_markets(self, block: int) -> int:
        """Новые рынки: параметры, токены, фиды оракула. Возвращает число добавленных."""
        ids = sorted(self.new_markets - set(self.markets))
        if not ids:
            return 0
        res = await aggregate(self.read, self.mc, [(self.morpho, S_PARAMS + bytes.fromhex(i[2:])) for i in ids], block)
        fresh: list[Market] = []
        for mid, r in zip(ids, res):
            self.new_markets.discard(mid)
            loan, coll, oracle, irm, lltv = (decode(["address", "address", "address", "address", "uint256"], r)
                                             if r and len(r) >= 160 else (ZERO, ZERO, ZERO, ZERO, 0))
            if loan == ZERO:
                self._bad.add(mid)
                self.stats["bad_market"] = len(self._bad)
                continue
            fresh.append(Market(mid, loan.lower(), coll.lower(), oracle.lower(), irm.lower(), int(lltv)))
        toks = sorted({t for m in fresh for t in (m.loan, m.coll)} - set(self._tokens) - {ZERO})
        if toks:
            tr = await aggregate(self.read, self.mc, [(t, s) for t in toks for s in (S_SYMBOL, S_DECIMALS)], block)
            for i, t in enumerate(toks):
                self._tokens[t] = (_symbol(tr[2 * i]), int.from_bytes(tr[2 * i + 1][:32], "big") if tr[2 * i + 1] else 18)
        orc = [m for m in fresh if m.oracle != ZERO]
        fr = await aggregate(self.read, self.mc, [(m.oracle, s) for m in orc for s, _ in FEED_FNS], block) if orc else []
        for i, m in enumerate(orc):
            feeds: dict[str, int] = {}
            for j, (_s, exp) in enumerate(FEED_FNS):
                r = fr[4 * i + j]
                a = ("0x" + r[12:32].hex()) if r and len(r) >= 32 else ZERO
                if a != ZERO:
                    feeds[a] = feeds.get(a, 0) + exp
            m.feeds = tuple((a, e) for a, e in feeds.items() if e)
        for m in fresh:
            m.loan_sym, m.loan_dec = self._tokens.get(m.loan, ("?", 18))
            m.coll_sym, m.coll_dec = self._tokens.get(m.coll, ("?", 18))
            self.markets[m.id] = m
            self.by_market.setdefault(m.id, set())
            for a, _e in m.feeds:
                self.by_proxy.setdefault(a, set()).add(m.id)
        self.stats["no_feeds"] = sum(1 for m in self.markets.values() if not m.feeds)
        return len(fresh)

    def feed_proxies(self) -> set[str]:
        return set(self.by_proxy)

    def restrict(self, keep) -> int:
        """Состав книги (движок Morpho — только рынки с фидом Dual, решение владельца 16.12): рынок, для которого
        keep(m) ложно, уходит со всеми позициями и не принимается (события, посев, census), пока `readmit` его не
        вернёт. Возвращает число отсечённых."""
        out = [mid for mid, m in self.markets.items() if not keep(m)]
        for mid in out:
            m = self.markets.pop(mid)
            for who in self.by_market.pop(mid, set()):
                self.pos.pop((mid, who), None)
                self.dirty.discard((mid, who))
                self._suspect.pop((mid, who), None)
            for a, _e in m.feeds:
                ms = self.by_proxy.get(a)
                if ms is not None:
                    ms.discard(mid)
                    if not ms:
                        del self.by_proxy[a]
            self.excluded[mid] = m
        if out:
            self.stats["no_feeds"] = sum(1 for m in self.markets.values() if not m.feeds)
        self.stats["excluded"] = len(self.excluded)
        return len(out)

    def readmit(self, keep) -> list[str]:
        """Отсечённые рынки, для которых keep(m) стало истинно (фид перевели на Dual), — обратно в книгу, без позиций:
        их вносит census (вызывающий), новые — события. Цену и доли рынка обновит ближайший тик."""
        back = [mid for mid, m in self.excluded.items() if keep(m)]
        for mid in back:
            m = self.excluded.pop(mid)
            m.order_ref = (0, 0)                        # порядок целей пересоберёт ближайший тик
            self.markets[mid] = m
            self.by_market.setdefault(mid, set())
            for a, _e in m.feeds:
                self.by_proxy.setdefault(a, set()).add(mid)
        self.stats["excluded"] = len(self.excluded)
        return back

    async def tick(self, block: int) -> None:
        """Суммы рынков, цена оракула, ответы фидов и ставка IRM — на одном блоке."""
        mks = list(self.markets.values())
        if not mks:
            return
        proxies = sorted(self.by_proxy)
        calls = [c for m in mks for c in ((self.morpho, S_MARKET + bytes.fromhex(m.id[2:])), (m.oracle, S_PRICE))]
        calls += [(p, S_LATEST_ANSWER) for p in proxies]
        res = await aggregate(self.read, self.mc, calls, block)
        ans = {p: int.from_bytes(r[:32], "big", signed=True) for p, r in zip(proxies, res[2 * len(mks):]) if r}
        state: dict[str, tuple] = {}
        for i, m in enumerate(mks):
            r = res[2 * i]
            if r and len(r) >= 192:
                state[m.id] = decode(["uint128"] * 6, r)
        rc = [(m.irm, S_RATE + abi_encode([MP_TYPE, MK_TYPE], [m.params(), state[m.id]]))
              for m in mks if m.id in state and m.irm != ZERO]
        rates = await aggregate(self.read, self.mc, rc, block) if rc else []
        ri = iter(rates)
        unpriced = 0
        for i, m in enumerate(mks):
            if m.id not in state:
                continue
            st = state[m.id]
            rate = next(ri) if m.irm != ZERO else None
            m.tba, m.tbs, m.last_update = int(st[2]), int(st[3]), int(st[4])
            if rate or m.irm == ZERO:                   # ставка не прочитана — остаётся прежняя, а не 0
                m.rate = int.from_bytes(rate[:32], "big") if rate else 0
            pr = res[2 * i + 1]
            m.price = int.from_bytes(pr[:32], "big") if pr and len(pr) >= 32 else 0
            unpriced += m.price == 0
            m.feed_ans = {a: ans.get(a, 0) for a, _e in m.feeds}
            m.block = block
            if not m.order_ref[1] or len(m.touched) > 256:
                self.rebuild(m)
                await asyncio.sleep(0)                  # сортировка крупного рынка не держит цикл событий подряд
        self.stats["unpriced"] = unpriced
        self.block = block

    async def refresh(self, keys, block: int) -> int:
        """position(id, заёмщик) пачкой на блоке. Пустая позиция уходит из книги."""
        keys = list(keys)
        if not keys:
            return 0
        res = await aggregate(self.read, self.mc, [(self.morpho, S_POSITION + bytes.fromhex(mid[2:]) + bytes(12) +
                                                    bytes.fromhex(who[2:])) for mid, who in keys], block)
        n = 0
        for key, r in zip(keys, res):
            if not r or len(r) < 96:
                continue
            shares, coll = int.from_bytes(r[32:64], "big"), int.from_bytes(r[64:96], "big")
            p = self.pos.get(key)
            if p is not None and p.seen > block:        # пока шло чтение, применён лог новее блока чтения: не затирать,
                self.stats["stale_read"] += 1           # позиция остаётся в dirty и перечитается следующим проходом
                continue
            if p is not None and p.block and p.block < block and key not in self.dirty and (p.shares, p.coll) != (shares, coll):
                self.stats["drift"] += 1                # дельты событий разошлись с цепью: пропущен лог (или опоздал)
                if len(self._suspect) > 10_000:
                    self._suspect.clear()
                self._suspect[key] = block
            self.dirty.discard(key)
            if shares == 0:
                self._drop(key)
            else:
                if p is None:
                    p = self.pos[key] = Pos()
                    self.by_market.setdefault(key[0], set()).add(key[1])
                p.shares, p.coll, p.block = shares, coll, block
                if key[0] in self.markets:
                    self.markets[key[0]].touched.add(key[1])
            n += 1
        self.stats["refreshed"] += n
        return n

    def _drop(self, key: tuple[str, str]) -> None:
        self.pos.pop(key, None)
        self.by_market.get(key[0], set()).discard(key[1])

    def verify_batch(self, n: int) -> list[tuple[str, str]]:
        """Тронутые позиции + следующие n по кругу — что перечитать этим проходом."""
        keys = list(self.dirty)
        if n > 0 and self.pos:
            allk = list(self.pos)
            i = self._verify_i % len(allk)
            keys += [k for k in allk[i:i + n] if k not in self.dirty]
            self._verify_i = i + n if i + n < len(allk) else 0
        return keys

    # ── модель ─────────────────────────────────────────────────────────────────────────────────────
    def rebuild(self, m: Market) -> None:
        """Пороги цены позиций рынка по возрастанию: цели под ценой P — хвост списка за P. Проценты двигают пороги
        всех позиций рынка одним множителем (долг ∝ суммы рынка), поэтому порядок не устаревает: пересборка нужна,
        только когда накопились изменившиеся позиции (`touched`), а цена при поиске приводится к суммам сборки."""
        m.order = sorted((M.liq_price(p.coll, p.shares, m.tba, m.tbs, m.lltv), who)
                         for who in self.by_market.get(m.id, ()) if (p := self.pos[(m.id, who)]).shares)
        m.order_ref, m.touched = (m.tba, m.tbs or 1), set()

    def hf(self, mid: str, who: str, price: int | None = None, ts: int = 0) -> float | None:
        m, p = self.markets.get(mid), self.pos.get((mid, who))
        if m is None or p is None or not (price or m.price):
            return None
        return M.hf(p.coll, p.shares, m.tba_at(ts), m.tbs, price or m.price, m.lltv)

    def targets(self, m: Market, price: int, ts: int = 0, slack_ppm: int = 1000) -> list[dict]:
        """Позиции рынка, ликвидируемые по цене оракула `price` в момент `ts` — точный вердикт `healthy`."""
        if price <= 0:
            return []
        tba = m.tba_at(ts)
        ref_tba, ref_tbs = m.order_ref                  # порог в order посчитан на суммах сборки — цену туда же
        ref = price * (ref_tba + M.VIRTUAL_ASSETS) * (m.tbs + M.VIRTUAL_SHARES) // (
            (ref_tbs + M.VIRTUAL_SHARES) * (tba + M.VIRTUAL_ASSETS)) if ref_tbs else price
        cut = bisect_right(m.order, (ref - ref * slack_ppm // 10 ** 6, "￿"))
        out = []
        for who in {w for _px, w in m.order[cut:]} | m.touched:
            p = self.pos.get((m.id, who))
            if p is None or not p.shares or M.healthy(p.coll, p.shares, tba, m.tbs, price, m.lltv):
                continue
            q = M.quote(p.coll, p.shares, tba, m.tbs, price, m.lltv)
            if not q["seized"]:
                continue                                # залог ещё не дочитан (новая позиция) или его нет
            out.append({"market": m.id, "borrower": who, "price": price, "shares": p.shares, "coll": p.coll,
                        "hf": M.hf(p.coll, p.shares, tba, m.tbs, price, m.lltv), **q})
        return sorted(out, key=lambda t: -t["bonus"])

    def round_targets(self, answers: dict[str, int], ts: int = 0) -> list[dict]:
        """Цели раунда: фиды `answers` ({прокси: новый ответ}) → все позиции, ставшие ликвидируемыми. Без RPC."""
        out: list[dict] = []
        for mid in {m for p in answers for m in self.by_proxy.get(p, ())}:
            m = self.markets[mid]
            out += self.targets(m, m.price_under(answers), ts)
        return out

    async def confirm(self, targets: list[tuple[str, str]], answers: dict[str, int], block: int, ts: int,
                      override: dict | None = None) -> dict[tuple[str, str], bool | None]:
        """HF целей под подменой фидов ОДНИМ eth_call (урок 23: confirm по цене выстрела, а не по latest):
        цена — сам оракул рынка на подменённых прокси, позиция и суммы — с того же блока. True — ликвидируема,
        None — подвызов не прочитан. Сбой пачки — исключение (не вердикт)."""
        calls = []
        for mid, who in targets:
            m = self.markets[mid]
            calls += [(m.oracle, S_PRICE), (self.morpho, S_MARKET + bytes.fromhex(mid[2:])),
                      (self.morpho, S_POSITION + bytes.fromhex(mid[2:]) + bytes(12) + bytes.fromhex(who[2:]))]
        res = await aggregate(self.read, self.mc, calls, block, state=override)
        out: dict[tuple[str, str], bool | None] = {}
        for i, (mid, who) in enumerate(targets):
            pr, mk, ps = res[3 * i:3 * i + 3]
            if not pr or not mk or not ps or len(mk) < 192 or len(ps) < 96:
                out[(mid, who)] = None
                continue
            m, st = self.markets[mid], decode(["uint128"] * 6, mk)
            tba = M.accrue(int(st[2]), m.rate, ts - int(st[4]))
            out[(mid, who)] = not M.healthy(int.from_bytes(ps[64:96], "big"), int.from_bytes(ps[32:64], "big"), tba,
                                            int(st[3]), int.from_bytes(pr[:32], "big"), m.lltv)
        return out

    # ── снимок ─────────────────────────────────────────────────────────────────────────────────────
    def dump(self) -> dict:
        pos: dict[str, list] = {}
        for (mid, who), p in self.pos.items():
            pos.setdefault(mid, []).append([who[2:], p.shares, p.coll])
        return {"block": self.block, "pos": pos}

    def load(self, d: dict) -> int:
        """Снимок → позиции со значениями (block = 0: всё перечитается с цепи, дельты событий применяются)."""
        n = 0
        for mid, rows in d.get("pos", {}).items():
            for who, shares, coll in rows:
                key = (mid, "0x" + who)
                self.pos[key] = Pos(int(shares), int(coll), 0)
                self.by_market.setdefault(mid, set()).add(key[1])
                self.dirty.add(key)
                n += 1
            if mid not in self.markets:
                self.new_markets.add(mid)
        return n

    def summary(self) -> dict:
        return {"markets": len(self.markets), "positions": len(self.pos), "dirty": len(self.dirty),
                "block": self.block, **self.stats}


def _symbol(raw: bytes | None) -> str:
    if not raw:
        return "?"
    try:
        return decode(["string"], raw)[0][:16]
    except Exception:                                   # noqa: BLE001 — bytes32-символ у старых токенов
        return raw[:32].rstrip(b"\x00").decode("ascii", "replace")[:16] or "?"
