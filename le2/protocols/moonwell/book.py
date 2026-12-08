"""Книга Moonwell (Base) в памяти: рынки, фиды оракула, заёмщики (перенос v1 `services/moonwell_book.py` и
`moonwell_feeds.py` на asyncio, без потоков и замков).

  • реестр рынков: Comptroller.getAllMarkets → состояние процентов, CF, цена оракула — пачкой на одном блоке;
  • позиции — в две фазы: getAssetsIn всех → getAccountSnapshot только по их рынкам (залог вне getAssetsIn не
    считается, заём сам входит в рынок — значит, этого достаточно и это точно);
  • события Comptroller и mToken → «грязные» адреса и новые заёмщики; «мёртвые» (плохой долг, пыль) не обновляются,
    их будит событие, после которого может появиться залог или долг;
  • фид рынка: ChainlinkOracle.getFeed(symbol) → обёртка ChainlinkOEVWrapper (`priceFeed()` = прокси Chainlink) либо
    композит. Самопроверка: цена из ответа фида обязана совпасть с getUnderlyingPrice до единицы — иначе у рынка
    ручная цена оракула и по transmit его не считаем;
  • цели раунда — те, кто уходит в shortfall под ожидающей ценой (модель `math.liquidity`, копия Comptroller).
Страж условной tx — слот `accountBorrows[заёмщик].principal` рынка долга (MVG v1): взяли или погасил → tx не
включается.
"""
from __future__ import annotations

from dataclasses import dataclass

from eth_abi import encode as abi_encode
from eth_utils import keccak

from chain.codec import decode
from chain.multicall import aggregate
from chain.rpc import Pool, RpcError
from exec.validity import pred_storage
from protocols.moonwell.math import AccountState, MarketState, hf, liquidity

ACCOUNT_BORROWS_SLOT = 16             # MErc20Delegate: mapping accountBorrows → {principal, interestIndex}
ZERO = "0x" + "0" * 40


def _sel(sig: str) -> bytes:
    return keccak(text=sig)[:4]


def _topic(sig: str) -> str:
    return "0x" + keccak(text=sig).hex()


def _arg(a: str) -> bytes:
    return bytes(12) + bytes.fromhex(a[2:])


S_ALL_MARKETS, S_MARKETS = _sel("getAllMarkets()"), _sel("markets(address)")
S_GLOBAL = (_sel("closeFactorMantissa()"), _sel("liquidationIncentiveMantissa()"), _sel("seizeGuardianPaused()"))
S_ASSETS_IN, S_SNAPSHOT, S_PRICE = _sel("getAssetsIn(address)"), _sel("getAccountSnapshot(address)"), _sel("getUnderlyingPrice(address)")
S_UNDERLYING, S_PSS, S_SYMBOL, S_DECIMALS = _sel("underlying()"), _sel("protocolSeizeShareMantissa()"), _sel("symbol()"), _sel("decimals()")
S_PER = tuple(_sel(s) for s in ("exchangeRateStored()", "borrowIndex()", "accrualBlockTimestamp()", "borrowRatePerTimestamp()",
                                "totalBorrows()", "totalReserves()", "reserveFactorMantissa()", "getCash()", "totalSupply()"))
S_MC_TS = _sel("getCurrentBlockTimestamp()")
S_GET_FEED, S_PRICE_FEED, S_DELAY, S_LATEST = _sel("getFeed(string)"), _sel("priceFeed()"), _sel("maxRoundDelay()"), _sel("latestRoundData()")

EV = {_topic(s): n for n, s in {
    "Mint": "Mint(address,uint256,uint256)", "Redeem": "Redeem(address,uint256,uint256)",
    "Borrow": "Borrow(address,uint256,uint256,uint256)", "RepayBorrow": "RepayBorrow(address,address,uint256,uint256,uint256)",
    "LiquidateBorrow": "LiquidateBorrow(address,address,uint256,address,uint256)",
    "Transfer": "Transfer(address,address,uint256)", "MarketEntered": "MarketEntered(address,address)",
    "MarketExited": "MarketExited(address,address)"}.items()}
_WORDS = {"Mint": (0,), "Redeem": (0,), "Borrow": (0,), "RepayBorrow": (1,), "LiquidateBorrow": (0, 1),
          "MarketEntered": (1,), "MarketExited": (1,)}       # из каких слов data брать адреса позиции
_WAKE = {"Mint", "Borrow", "Transfer", "MarketEntered"}


def _u(b: bytes | None, i: int = 0) -> int:
    return int.from_bytes(b[32 * i:32 * i + 32], "big") if b is not None and len(b) >= 32 * (i + 1) else 0


def oracle_price(answer: int, feed_decimals: int, token_decimals: int) -> int:
    """ChainlinkOracle: ответ фида → цена рынка (масштаб 1e(36 − dec токена)), целые, как в контракте."""
    p = answer * 10 ** (18 - feed_decimals) if feed_decimals <= 18 else answer // 10 ** (feed_decimals - 18)
    return p * 10 ** (18 - token_decimals) if token_decimals <= 18 else p


def borrows_slot(borrower: str) -> int:
    return int.from_bytes(keccak(bytes(12) + bytes.fromhex(borrower[2:]) + ACCOUNT_BORROWS_SLOT.to_bytes(32, "big")), "big")


def guard_predicate(m_loan: str, borrower: str, principal: int) -> dict:
    """accountBorrows[заёмщик].principal рынка долга не изменился с момента чтения."""
    return pred_storage(m_loan, borrows_slot(borrower), "=", int(principal))


@dataclass
class FeedInfo:
    m: str
    feed: str                      # что стоит в оракуле: обёртка или композит
    proxy: str = ""                # прокси Chainlink за обёрткой (пусто — композит)
    feed_decimals: int = 8
    delay: int = 10                # maxRoundDelay обёртки: бесплатно цена применится через столько секунд
    self_check: bool = False


class MoonwellBook:
    def __init__(self, read: Pool, multicall3: str, comptroller: str, oracle: str, min_debt_usd: float = 10.0):
        self.read, self.mc = read, multicall3
        self.comptroller, self.oracle = comptroller.lower(), oracle.lower()
        self.min_debt_usd = min_debt_usd
        self.markets: dict[str, MarketState] = {}
        self.feeds: dict[str, FeedInfo] = {}
        self.by_proxy: dict[str, list[str]] = {}       # прокси → рынки (USDC и USDbC — один фид)
        self.accounts: dict[str, AccountState] = {}
        self.dead: set[str] = set()
        self.dirty: set[str] = set()
        self.close_factor = self.liquidation_incentive = 0
        self.seize_paused = False
        self.block = self.ts = 0
        self._verify_i = 0
        self.stats = {"events": 0, "refreshed": 0, "snapshot_err": 0, "self_check_fail": 0}

    def log_addresses(self) -> list[str]:
        return [*self.markets, self.comptroller]

    # ── рынки и фиды ───────────────────────────────────────────────────────────────────────────────
    async def load_markets(self, block: int) -> int:
        """Реестр рынков; для новых — underlying, символ, знаки, доля протокола, фид оракула и его цепочка."""
        r = await self.read.eth_call(self.comptroller, S_ALL_MARKETS, block)
        if not r.ok:
            raise RpcError(f"getAllMarkets: {r.status} {r.error[:160]}")
        new = [m.lower() for m in decode(["address[]"], r.value)[0] if m.lower() not in self.markets]
        if not new:
            return 0
        s = await aggregate(self.read, self.mc, [(m, x) for m in new for x in (S_UNDERLYING, S_PSS)], block)
        und = {m: ("0x" + s[2 * i][12:32].hex()) if s[2 * i] else "" for i, m in enumerate(new)}
        t = await aggregate(self.read, self.mc, [(und[m] or ZERO, x) for m in new for x in (S_SYMBOL, S_DECIMALS)], block)
        fresh: dict[str, MarketState] = {}
        for i, m in enumerate(new):
            try:
                sym = decode(["string"], t[2 * i])[0] if t[2 * i] else ""
            except Exception:                           # noqa: BLE001
                sym = ""
            fresh[m] = MarketState(m=m, underlying=und[m], symbol=sym, decimals=_u(t[2 * i + 1]) or 18,
                                   protocol_seize_share=_u(s[2 * i + 1]) or 3 * 10 ** 16)
        f = await aggregate(self.read, self.mc, [(self.oracle, S_GET_FEED + abi_encode(["string"], [fresh[m].symbol]))
                                                 for m in new], block)
        feeds = {m: "0x" + f[i][12:32].hex() for i, m in enumerate(new) if f[i] and _u(f[i])}
        ms = list(feeds)
        c = await aggregate(self.read, self.mc, [(feeds[m], x) for m in ms for x in (S_PRICE_FEED, S_DECIMALS, S_DELAY)],
                            block) if ms else []
        for i, m in enumerate(ms):
            pf, dec, dl = c[3 * i:3 * i + 3]
            proxy = ("0x" + pf[12:32].hex()) if pf and len(pf) >= 32 else ""
            self.feeds[m] = FeedInfo(m=m, feed=feeds[m], proxy="" if proxy == ZERO else proxy,
                                     feed_decimals=_u(dec) or 8, delay=_u(dl) or 10)
        self.markets.update(fresh)
        self.by_proxy = {}
        for fi in self.feeds.values():
            if fi.proxy:
                self.by_proxy.setdefault(fi.proxy, []).append(fi.m)
        return len(new)

    def feed_proxies(self) -> set[str]:
        return set(self.by_proxy)

    async def tick(self, block: int) -> None:
        """Состояние рынков, глобальные параметры, ts блока и ответы фидов — одной пачкой на блоке."""
        mks = list(self.markets)
        calls = [(self.mc, S_MC_TS)] + [(self.comptroller, x) for x in S_GLOBAL]
        for m in mks:
            calls += [(self.oracle, S_PRICE + _arg(m)), (self.comptroller, S_MARKETS + _arg(m))] + [(m, x) for x in S_PER]
        fl = [fi for fi in self.feeds.values() if fi.proxy]
        calls += [(fi.feed, S_LATEST) for fi in fl]
        r = await aggregate(self.read, self.mc, calls, block)
        self.ts = _u(r[0])
        self.close_factor, self.liquidation_incentive = _u(r[1]) or self.close_factor, _u(r[2]) or self.liquidation_incentive
        self.seize_paused = bool(_u(r[3]))
        k = 2 + len(S_PER)
        for i, m in enumerate(mks):
            x = r[4 + i * k:4 + (i + 1) * k]
            if any(v is None for v in x):
                continue                                # рынок не прочитан — оставляем прошлое состояние
            mk = self.markets[m]
            mk.price, mk.cf = _u(x[0]), _u(x[1], 1)
            (mk.exchange_rate, mk.borrow_index, mk.accrual_ts, mk.borrow_rate, mk.total_borrows, mk.total_reserves,
             mk.reserve_factor, mk.cash, mk.total_supply) = [_u(v) for v in x[2:]]
        for fi, lr in zip(fl, r[4 + len(mks) * k:]):
            ans = int.from_bytes(lr[32:64], "big", signed=True) if lr and len(lr) >= 160 else 0
            mk = self.markets[fi.m]
            fi.self_check = ans > 0 and oracle_price(ans, fi.feed_decimals, mk.decimals) == mk.price
        self.stats["self_check_fail"] = sum(1 for fi in fl if not fi.self_check)
        self.block = block

    # ── позиции ────────────────────────────────────────────────────────────────────────────────────
    def add(self, addrs) -> None:
        for a in addrs:
            a = a.lower()
            self.dead.discard(a)
            if a not in self.accounts:
                self.accounts[a] = AccountState(a=a)
                self.dirty.add(a)

    async def refresh(self, addrs, block: int) -> int:
        """getAssetsIn → getAccountSnapshot по рынкам адреса на одном блоке."""
        addrs = [a.lower() for a in addrs]
        if not addrs:
            return 0
        r = await aggregate(self.read, self.mc, [(self.comptroller, S_ASSETS_IN + _arg(a)) for a in addrs], block)
        ins = {a: tuple(m.lower() for m in decode(["address[]"], x)[0]) for a, x in zip(addrs, r) if x is not None}
        idx = [(a, m) for a, ms in ins.items() for m in ms]
        r2 = await aggregate(self.read, self.mc, [(m, S_SNAPSHOT + _arg(a)) for a, m in idx], block) if idx else []
        snaps: dict[str, dict[str, tuple[int, int]]] = {a: {} for a in ins}
        bad: set[str] = set()
        for (a, m), x in zip(idx, r2):
            if x is None or _u(x, 0) != 0 or m not in self.markets:
                bad.add(a)                              # SNAPSHOT_ERROR / неизвестный рынок — не гадаем
                continue
            snaps[a][m] = (_u(x, 1), _u(x, 2))
        self.stats["snapshot_err"] += len(bad)
        n = 0
        for a, ms in ins.items():
            if a in bad:
                continue
            st = self.accounts.setdefault(a, AccountState(a=a))
            st.assets_in = ms
            st.m_balance = {m: snaps[a][m][0] for m in ms if snaps[a][m][0]}
            st.borrow = {m: snaps[a][m][1] for m in ms if snaps[a][m][1]}
            st.borrow_index_at = {m: self.markets[m].borrow_index for m in st.borrow}
            st.block = block
            self.dirty.discard(a)
            n += 1
            if not st.borrow or self.debt_usd(a) < self.min_debt_usd:
                del self.accounts[a]                    # нет долга / пыль: будит только событие
                self.dead.add(a)
        self.stats["refreshed"] += n
        return n

    def verify_batch(self, n: int) -> list[str]:
        keys = list(self.dirty)
        if n > 0 and self.accounts:
            allk = list(self.accounts)
            i = self._verify_i % len(allk)
            keys += [a for a in allk[i:i + n] if a not in self.dirty]
            self._verify_i = i + n if i + n < len(allk) else 0
        return keys

    def apply_log(self, lg: dict) -> dict | None:
        """Лог mToken / Comptroller → событие; затронутые адреса — в dirty. LiquidateBorrow отдаётся аудитору."""
        topics = lg.get("topics") or []
        name = EV.get(topics[0].lower()) if topics else None
        addr = lg.get("address", "").lower()
        if name is None or (addr not in self.markets and addr != self.comptroller):
            return None
        data = lg.get("data") or "0x"
        if name == "Transfer":
            if len(topics) < 3:
                return None
            who = ["0x" + t[-40:].lower() for t in topics[1:3]]
        else:
            who = ["0x" + data[2 + 64 * w + 24:66 + 64 * w].lower() for w in _WORDS[name]]
        self.stats["events"] += 1
        for a in who:
            if a in self.accounts:
                self.dirty.add(a)
            elif name == "Borrow" or (a in self.dead and name in _WAKE):
                self.dead.discard(a)
                self.accounts[a] = AccountState(a=a)
                self.dirty.add(a)
        if name != "LiquidateBorrow" or len(data) < 2 + 64 * 5:
            return {"ev": name, "who": who}
        w = [int(data[2 + 64 * i:66 + 64 * i], 16) for i in range(5)]
        return {"ev": name, "m_loan": addr, "liquidator": who[0], "borrower": who[1], "repaid": w[2],
                "m_coll": "0x" + data[2 + 64 * 3 + 24:66 + 64 * 3].lower(), "seized": w[4],
                "block": int(lg.get("blockNumber", "0x0"), 16), "tx": lg.get("transactionHash", ""),
                "tx_idx": int(lg.get("transactionIndex", "0x0"), 16), "log_idx": int(lg.get("logIndex", "0x0"), 16)}

    # ── модель ─────────────────────────────────────────────────────────────────────────────────────
    def debt_usd(self, a: str) -> float:
        st = self.accounts.get(a)
        return sum(b * self.markets[m].price / 1e36 for m, b in st.borrow.items()) if st else 0.0

    def hf(self, a: str, prices: dict[str, int] | None = None) -> float | None:
        st = self.accounts.get(a)
        if st is None or not st.borrow:
            return None
        try:
            return hf(st, self.markets, prices=prices or {})
        except (KeyError, ZeroDivisionError):
            return None

    def pending_prices(self, proxy: str, answer: int) -> dict[str, int]:
        """Ожидающая цена по рынкам прокси (только с пройденной самопроверкой)."""
        return {m: oracle_price(answer, self.feeds[m].feed_decimals, self.markets[m].decimals)
                for m in self.by_proxy.get(proxy, ()) if self.feeds[m].self_check}

    def round_targets(self, prices: dict[str, int], ts: int = 0) -> list[dict]:
        """Заёмщики, уходящие в shortfall под ценами `prices` ({mToken: цена}); лучшая пара долг/залог — по USD."""
        out = []
        for a, st in self.accounts.items():
            if not st.borrow or not (set(prices) & set(st.assets_in)):
                continue
            try:
                _liq, short = liquidity(st, self.markets, prices=prices)
            except (ValueError, KeyError):
                continue
            if short <= 0:
                continue
            px = lambda m: prices.get(m, self.markets[m].price)                       # noqa: E731
            m_loan = max(st.borrow, key=lambda m: st.borrow[m] * px(m))
            colls = {m: b * self.markets[m].exchange_rate // 10 ** 18 * px(m) for m, b in st.m_balance.items()}
            if not colls:
                continue
            out.append({"borrower": a, "m_loan": m_loan, "m_coll": max(colls, key=colls.get), "shortfall": short,
                        "debt_usd": st.borrow[m_loan] * px(m_loan) / 1e36, "hf": hf(st, self.markets, prices=prices)})
        return sorted(out, key=lambda t: -t["debt_usd"])

    # ── снимок (формат посева v1: адреса без 0x) ───────────────────────────────────────────────────
    def dump(self) -> dict:
        return {"block": self.block, "live": sorted(a[2:] for a in self.accounts),
                "dead": sorted(a[2:] for a in self.dead if a not in self.accounts)}

    def load(self, d: dict) -> int:
        self.add("0x" + a for a in d.get("live", ()))
        self.dead |= {"0x" + a for a in d.get("dead", ())} - set(self.accounts)
        return int(d.get("block", 0))

    def summary(self) -> dict:
        return {"markets": len(self.markets), "accounts": len(self.accounts), "dead": len(self.dead),
                "dirty": len(self.dirty), "block": self.block, "paused": self.seize_paused, **self.stats}
