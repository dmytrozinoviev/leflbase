"""Moonwell Base — книга заёмщиков в памяти (L2 MW-L, 13.10.2026; docs/2026-10_MOONWELL/2026-10-12_MW0_MOONWELL_PLAN.md §5.0).

Что делает:
  • реестр рынков: Comptroller.getAllMarkets → по рынку underlying/символ/знаки, CF, цена оракула, состояние
    процентов (borrowIndex, accrualBlockTimestamp, borrowRatePerTimestamp, totalBorrows/Reserves, RF, cash, supply);
    глобально — closeFactor, liquidationIncentive, seizeGuardianPaused (R4: риск протокола — паузы держать в уме);
  • посев: книга R4 (`mw_r4_book.json.gz`) → живые (долг ≥ $10 и залог > $1) — в книгу; плохой долг (залог ≤ $1) и
    пыль — в «мёртвые»: не обновляются, будятся только событием адреса (Mint/Borrow/Transfer/MarketEntered);
  • обновление пачкой Multicall3 в две фазы: getAssetsIn всех → getAccountSnapshot только по их рынкам (заём
    сам входит в рынок, залог вне getAssetsIn не считается — значит, этого достаточно и это точно);
  • события Comptroller/mToken → «грязный» набор (адрес) и новые заёмщики; что делать с грязными — решает вызывающий
    (L3: обновить в том же тике и пересчитать модель);
  • уровни: hot (HF < HOT_HF), warm (< WARM_HF), cold — для каденции обновления.

Без таблиц и без своего RPC: `call(to, data: bytes, block) -> bytes` даёт вызывающий (L3 привяжет протокольный
пул le-base; приёмка L2 — бесплатные узлы). Модель — analysis/moonwell_hf.py (целые, копия Comptroller).
"""
from __future__ import annotations

import gzip
import json
import os
import threading
import time
from typing import Callable, Dict, Iterable, List, Optional, Set, Tuple

from eth_abi import decode, encode
from eth_utils import keccak

from analysis.moonwell_hf import AccountState, MarketState, hf, liquidity

COMPTROLLER = "0xfbb21d0380bee3312b33c4353c8936a0f13ef26c"
ORACLE = "0xec942be8a8114bfd0396a5052c36027f2ca6a9d0"          # ChainlinkOracle, getFeed(symbol)
MULTICALL3 = "0xca11bde05977b3631167028862be2a173976ca11"
DEPLOY_BLOCK = 2_162_514                                        # первый блок с рынками (R4)

HOT_HF = 1.05
WARM_HF = 1.25
# 22.10: в env — боевая проверка берёт пыль (MOONWELL_MIN_DEBT_USD=0); по умолчанию как было.
LIVE_MIN_DEBT_USD = float(os.getenv("MOONWELL_MIN_DEBT_USD", "10.0"))
LIVE_MIN_COLL_USD = float(os.getenv("MOONWELL_MIN_COLL_USD", "1.0"))
SUBCALLS_PER_MC = 200                                          # подвызовов в одном aggregate3 (R4: 180–200 без отказов)

Call = Callable[[str, bytes, object], bytes]


def _sel(sig: str) -> bytes:
    return keccak(text=sig)[:4]


def _topic(sig: str) -> str:
    return "0x" + keccak(text=sig).hex()


def _addr_arg(a: str) -> bytes:
    return bytes(12) + bytes.fromhex(a[2:].lower())


S_ALL_MARKETS = _sel("getAllMarkets()")
S_MARKETS = _sel("markets(address)")
S_CLOSE_FACTOR = _sel("closeFactorMantissa()")
S_LIQ_INCENTIVE = _sel("liquidationIncentiveMantissa()")
S_SEIZE_PAUSED = _sel("seizeGuardianPaused()")
S_ASSETS_IN = _sel("getAssetsIn(address)")
S_LIQUIDITY = _sel("getAccountLiquidity(address)")
S_PRICE = _sel("getUnderlyingPrice(address)")
S_SNAPSHOT = _sel("getAccountSnapshot(address)")
S_UNDERLYING = _sel("underlying()")
S_SYMBOL = _sel("symbol()")
S_DECIMALS = _sel("decimals()")
S_ER = _sel("exchangeRateStored()")
S_BI = _sel("borrowIndex()")
S_ACC_TS = _sel("accrualBlockTimestamp()")
S_RATE = _sel("borrowRatePerTimestamp()")
S_TB = _sel("totalBorrows()")
S_TR = _sel("totalReserves()")
S_RF = _sel("reserveFactorMantissa()")
S_CASH = _sel("getCash()")
S_SUPPLY = _sel("totalSupply()")
S_PSS = _sel("protocolSeizeShareMantissa()")
S_MC_BLOCK = _sel("getBlockNumber()")                          # Multicall3
S_MC_TS = _sel("getCurrentBlockTimestamp()")

# События: адрес заёмщика/держателя — слово data (Compound v2 не индексирует), у Transfer — топики.
EV = {
    "Mint": _topic("Mint(address,uint256,uint256)"),
    "Redeem": _topic("Redeem(address,uint256,uint256)"),
    "Borrow": _topic("Borrow(address,uint256,uint256,uint256)"),
    "RepayBorrow": _topic("RepayBorrow(address,address,uint256,uint256,uint256)"),
    "LiquidateBorrow": _topic("LiquidateBorrow(address,address,uint256,address,uint256)"),
    "Transfer": _topic("Transfer(address,address,uint256)"),
    "MarketEntered": _topic("MarketEntered(address,address)"),
    "MarketExited": _topic("MarketExited(address,address)"),
    "AccrueInterest": _topic("AccrueInterest(uint256,uint256,uint256,uint256)"),
}
EV_NAME = {v: k for k, v in EV.items()}
# из какого слова data брать адрес(а) позиции
_EV_ACCOUNT_WORDS = {"Mint": (0,), "Redeem": (0,), "Borrow": (0,), "RepayBorrow": (1,),
                     "LiquidateBorrow": (0, 1), "MarketEntered": (1,), "MarketExited": (1,)}
# события, которые будят «мёртвый» адрес (может появиться залог или долг)
_WAKE = {"Mint", "Borrow", "Transfer", "MarketEntered"}


def _u(b: Optional[bytes], i: int = 0) -> Optional[int]:
    return int.from_bytes(b[32 * i: 32 * i + 32], "big") if b is not None and len(b) >= 32 * (i + 1) else None


class MoonwellBook:
    """Книга Moonwell в памяти. Потокобезопасна для чтения снимков: всё под одним локом."""

    def __init__(self, call: Call, log: Callable[[str], None] = print):
        self._call = call
        self._log = log
        self._lock = threading.RLock()
        self.markets: Dict[str, MarketState] = {}
        self.close_factor = 0
        self.liquidation_incentive = 0
        self.seize_paused = False
        self.feeds: Dict[str, str] = {}             # mToken → фид оракула (getFeed(symbol)), класс — в L3
        self.accounts: Dict[str, AccountState] = {}
        self.dead: Set[str] = set()                 # плохой долг / пыль: только по событию
        self.dirty: Set[str] = set()
        self.liquidated: Dict[str, int] = {}        # MW-REST: заёмщик → блок последней LiquidateBorrow
        self.markets_block = 0
        self.markets_ts = 0
        self.stats = {"mc_calls": 0, "subcalls": 0, "mc_failed": 0}

    # ── RPC ────────────────────────────────────────────────────────────────────

    def _mc(self, calls: List[Tuple[str, bytes]], block) -> List[Optional[bytes]]:
        """Multicall3.aggregate3(allowFailure) пачками; сбой пачки — исключение (три исхода RPC: вызывающий
        не должен принять «нет ответа» за «нет позиции»)."""
        out: List[Optional[bytes]] = []
        sel = _sel("aggregate3((address,bool,bytes)[])")
        for i in range(0, len(calls), SUBCALLS_PER_MC):
            part = calls[i:i + SUBCALLS_PER_MC]
            data = sel + encode(["(address,bool,bytes)[]"], [[(t, True, d) for t, d in part]])
            try:
                raw = self._call(MULTICALL3, data, block)
            except Exception:
                self.stats["mc_failed"] += 1
                raise
            self.stats["mc_calls"] += 1
            self.stats["subcalls"] += len(part)
            res = decode(["(bool,bytes)[]"], raw)[0]
            out += [rd if ok else None for ok, rd in res]
        return out

    # ── рынки ──────────────────────────────────────────────────────────────────

    def load_markets(self, block="latest") -> int:
        """Реестр рынков + их состояние на блоке. Повторный вызов обновляет состояние (каждый тик L3)."""
        raw = self._call(COMPTROLLER, S_ALL_MARKETS, block)
        mks = [a.lower() for a in decode(["address[]"], raw)[0]]
        g = self._mc([(COMPTROLLER, S_CLOSE_FACTOR), (COMPTROLLER, S_LIQ_INCENTIVE), (COMPTROLLER, S_SEIZE_PAUSED)], block)
        new = [m for m in mks if m not in self.markets]
        if new:
            self._load_static(new, block)
        per = [S_ER, S_BI, S_ACC_TS, S_RATE, S_TB, S_TR, S_RF, S_CASH, S_SUPPLY]
        calls = []
        for m in mks:
            calls.append((ORACLE, S_PRICE + _addr_arg(m)))
            calls.append((COMPTROLLER, S_MARKETS + _addr_arg(m)))
            calls += [(m, s) for s in per]
        r = self._mc(calls, block)
        k = 2 + len(per)
        with self._lock:
            self.close_factor = _u(g[0]) or 0
            self.liquidation_incentive = _u(g[1]) or 0
            self.seize_paused = bool(_u(g[2]))
            for i, m in enumerate(mks):
                x = r[i * k:(i + 1) * k]
                mk = self.markets[m]
                mk.price = _u(x[0]) or 0
                mk.cf = _u(x[1], 1) or 0
                (mk.exchange_rate, mk.borrow_index, mk.accrual_ts, mk.borrow_rate, mk.total_borrows,
                 mk.total_reserves, mk.reserve_factor, mk.cash, mk.total_supply) = [_u(v) or 0 for v in x[2:]]
            self.markets_block = block if isinstance(block, int) else self.markets_block
        return len(mks)

    def tick(self, block="latest") -> Tuple[int, int]:
        """L3: состояние известных рынков + глобальные параметры + номер и ts блока — ОДНИМ aggregate3 (≈ 234
        подвызова, 2 пачки). Блок берётся из самого Multicall3, поэтому состояние и номер — с одного узла и
        одного блока. Новые рынки (getAllMarkets) — только load_markets (раз в час). Возвращает (блок, ts)."""
        mks = list(self.markets)
        per = [S_ER, S_BI, S_ACC_TS, S_RATE, S_TB, S_TR, S_RF, S_CASH, S_SUPPLY]
        calls = [(MULTICALL3, S_MC_BLOCK), (MULTICALL3, S_MC_TS), (COMPTROLLER, S_CLOSE_FACTOR),
                 (COMPTROLLER, S_LIQ_INCENTIVE), (COMPTROLLER, S_SEIZE_PAUSED)]
        for m in mks:
            calls.append((ORACLE, S_PRICE + _addr_arg(m)))
            calls.append((COMPTROLLER, S_MARKETS + _addr_arg(m)))
            calls += [(m, s) for s in per]
        r = self._mc(calls[:SUBCALLS_PER_MC], block)
        bn, ts = _u(r[0]) or 0, _u(r[1]) or 0
        if not bn:
            raise RuntimeError("moonwell tick: getBlockNumber не прочитан")
        if len(calls) > SUBCALLS_PER_MC:                       # хвост — строго на том же блоке, что и голова
            r += self._mc(calls[SUBCALLS_PER_MC:], bn if not isinstance(block, int) else block)
        k = 2 + len(per)
        with self._lock:
            self.close_factor = _u(r[2]) or self.close_factor
            self.liquidation_incentive = _u(r[3]) or self.liquidation_incentive
            self.seize_paused = bool(_u(r[4]))
            for i, m in enumerate(mks):
                x = r[5 + i * k:5 + (i + 1) * k]
                if any(v is None for v in x):
                    continue                                   # рынок не прочитан — оставляем прошлое состояние
                mk = self.markets[m]
                mk.price = _u(x[0]) or 0
                mk.cf = _u(x[1], 1) or 0
                (mk.exchange_rate, mk.borrow_index, mk.accrual_ts, mk.borrow_rate, mk.total_borrows,
                 mk.total_reserves, mk.reserve_factor, mk.cash, mk.total_supply) = [_u(v) or 0 for v in x[2:]]
            self.markets_block = bn
            self.markets_ts = ts
        return bn, ts

    def _load_static(self, mks: List[str], block) -> None:
        r = self._mc([(m, s) for m in mks for s in (S_UNDERLYING, S_PSS)], block)
        und = {m: "0x" + r[2 * i][12:32].hex() for i, m in enumerate(mks) if r[2 * i]}
        pss = {m: _u(r[2 * i + 1]) for i, m in enumerate(mks)}
        r2 = self._mc([(und[m], s) for m in mks for s in (S_SYMBOL, S_DECIMALS)], block)
        for i, m in enumerate(mks):
            sym = decode(["string"], r2[2 * i])[0] if r2[2 * i] else ""
            dec = _u(r2[2 * i + 1]) or 18
            self.markets[m] = MarketState(m=m, underlying=und.get(m, ""), symbol=sym, decimals=dec,
                                          protocol_seize_share=pss.get(m) or 3 * 10 ** 16)
        r3 = self._mc([(ORACLE, _sel("getFeed(string)") + encode(["string"], [self.markets[m].symbol])) for m in mks],
                      block)
        for i, m in enumerate(mks):
            if r3[i]:
                self.feeds[m] = "0x" + r3[i][12:32].hex()

    # ── посев ──────────────────────────────────────────────────────────────────

    def seed_from_r4(self, path: str) -> Tuple[int, int]:
        """Книга R4 (строки {a, debt, coll_adj, hf, …}) → живые в книгу, остальные — в мёртвые. Позиции живых
        пустые до первого refresh()."""
        rows = json.load(gzip.open(path, "rt"))
        live = dead = 0
        with self._lock:
            for r in rows:
                a = r["a"].lower()
                if r["debt"] >= LIVE_MIN_DEBT_USD and r["coll_adj"] > LIVE_MIN_COLL_USD:
                    self.accounts.setdefault(a, AccountState(a=a))
                    live += 1
                else:
                    self.dead.add(a)
                    dead += 1
        return live, dead

    def seed_compact(self, path: str) -> Tuple[int, int, int]:
        """L3: компактный посев `data/moonwell_seed_<блок>.json.gz` ({block, live, dead}, адреса без 0x) — тот же
        отбор, что seed_from_r4. Возвращает (живых, мёртвых, блок снимка) — от блока догоняются события."""
        d = json.load(gzip.open(path, "rt"))
        with self._lock:
            for a in d["live"]:
                a = "0x" + a
                self.accounts.setdefault(a, AccountState(a=a))
            for a in d["dead"]:
                a = "0x" + a
                if a not in self.accounts:
                    self.dead.add(a)
        return len(d["live"]), len(d["dead"]), int(d["block"])

    def compact(self, block: int) -> dict:
        """Набор адресов книги в формате посева на блоке курсора логов (L4: рестарт догоняет от него, а не от
        посева 12.10). Позиции не нужны — старт перечитывает их на latest."""
        with self._lock:
            live = sorted(a[2:] for a in self.accounts)
            dead = sorted(a[2:] for a in self.dead if a not in self.accounts)
        return {"block": int(block), "source": "moonwell_worker", "live": live, "dead": dead}

    @staticmethod
    def write_compact(path: str, d: dict) -> None:
        """Атомарно: tmp + rename — рестарт посреди записи оставляет прежний снимок."""
        tmp = f"{path}.tmp"
        with gzip.open(tmp, "wt") as f:
            json.dump(d, f, separators=(",", ":"))
        os.replace(tmp, path)

    def add(self, addrs: Iterable[str]) -> None:
        with self._lock:
            for a in addrs:
                a = a.lower()
                self.dead.discard(a)
                self.accounts.setdefault(a, AccountState(a=a))

    # ── обновление позиций ─────────────────────────────────────────────────────

    def refresh(self, addrs: Iterable[str], block) -> int:
        """getAssetsIn → getAccountSnapshot по рынкам адреса, на одном блоке. Возвращает число обновлённых.
        Адрес без долга и без залога остаётся в книге (L3 решает, когда выселять)."""
        addrs = [a.lower() for a in addrs]
        if not addrs:
            return 0
        r = self._mc([(COMPTROLLER, S_ASSETS_IN + _addr_arg(a)) for a in addrs], block)
        ins: Dict[str, Tuple[str, ...]] = {}
        for a, x in zip(addrs, r):
            if x is None:
                continue
            ins[a] = tuple(m.lower() for m in decode(["address[]"], x)[0])
        calls, idx = [], []
        for a, ms in ins.items():
            for m in ms:
                calls.append((m, S_SNAPSHOT + _addr_arg(a)))
                idx.append((a, m))
        r2 = self._mc(calls, block) if calls else []
        snaps: Dict[str, Dict[str, Tuple[int, int]]] = {a: {} for a in ins}
        bad: Set[str] = set()
        for (a, m), x in zip(idx, r2):
            if x is None or (_u(x, 0) or 0) != 0:
                bad.add(a)                         # SNAPSHOT_ERROR — Comptroller тоже вернул бы ошибку
                continue
            snaps[a][m] = (_u(x, 1) or 0, _u(x, 2) or 0)
        n = 0
        with self._lock:
            for a, ms in ins.items():
                if a in bad:
                    continue
                st = self.accounts.setdefault(a, AccountState(a=a))
                st.assets_in = ms
                st.m_balance = {m: snaps[a][m][0] for m in ms if snaps[a][m][0]}
                st.borrow = {m: snaps[a][m][1] for m in ms if snaps[a][m][1]}
                st.borrow_index_at = {m: self.markets[m].borrow_index for m in st.borrow if m in self.markets}
                st.block = block if isinstance(block, int) else 0
                self.dirty.discard(a)
                n += 1
        return n

    # ── события ────────────────────────────────────────────────────────────────

    def log_filter(self) -> dict:
        """Фильтр подписки (eth_subscribe logs / eth_getLogs): все mToken + Comptroller, нужные topic0."""
        return {"address": list(self.markets) + [COMPTROLLER],
                "topics": [[EV[k] for k in ("Mint", "Redeem", "Borrow", "RepayBorrow", "LiquidateBorrow",
                                             "Transfer", "MarketEntered", "MarketExited")]]}

    def apply_log(self, log: dict) -> List[str]:
        """Лог → адреса, чья позиция изменилась (в dirty). Новый заёмщик (Borrow) попадает в книгу сразу;
        мёртвый адрес будится событиями, после которых может появиться залог или долг."""
        topics = log.get("topics") or []
        if not topics:
            return []
        t0 = topics[0] if isinstance(topics[0], str) else "0x" + bytes(topics[0]).hex()
        name = EV_NAME.get(t0.lower())
        if name is None or name == "AccrueInterest":
            return []
        data = log.get("data") or "0x"
        if not isinstance(data, str):
            data = "0x" + bytes(data).hex()
        if name == "Transfer":
            if len(topics) < 3:
                return []
            who = ["0x" + (t if isinstance(t, str) else "0x" + bytes(t).hex())[-40:] for t in topics[1:3]]
        else:
            who = ["0x" + data[2 + 64 * w + 24: 66 + 64 * w] for w in _EV_ACCOUNT_WORDS[name]]
        out = []
        with self._lock:
            if name == "LiquidateBorrow":
                bn = log.get("blockNumber") or 0
                bn = int(bn, 16) if isinstance(bn, str) else int(bn)
                b = who[1].lower()
                self.liquidated[b] = max(self.liquidated.get(b, 0), bn)
            for a in who:
                a = a.lower()
                if a in self.accounts:
                    pass
                elif a in self.dead and name in _WAKE:
                    self.dead.discard(a)
                    self.accounts[a] = AccountState(a=a)
                elif name == "Borrow":
                    self.accounts[a] = AccountState(a=a)
                else:
                    continue
                self.dirty.add(a)
                out.append(a)
        return out

    # ── модель ─────────────────────────────────────────────────────────────────

    def liquidity_of(self, a: str, **kw) -> Tuple[int, int]:
        with self._lock:
            return liquidity(self.accounts[a.lower()], self.markets, **kw)

    def hf_of(self, a: str, **kw) -> float:
        with self._lock:
            return hf(self.accounts[a.lower()], self.markets, **kw)

    def debt_usd(self, a: str) -> float:
        with self._lock:
            st = self.accounts[a.lower()]
            return sum(b * self.markets[m].price / 1e36 for m, b in st.borrow.items())

    def tiers(self) -> Dict[str, List[str]]:
        """hot / warm / cold по HF применённой цены; без долга — 'empty'."""
        out = {"hot": [], "warm": [], "cold": [], "empty": []}
        with self._lock:
            for a, st in self.accounts.items():
                if not st.borrow:
                    out["empty"].append(a)
                    continue
                h = hf(st, self.markets)
                out["hot" if h < HOT_HF else "warm" if h < WARM_HF else "cold"].append(a)
        return out


def rpc_caller(urls: List[str], timeout: float = 20.0, gap: float = 0.0) -> Call:
    """Простой eth_call по списку узлов с ротацией на ошибке — для приёмки и стендов (в проде — пул le-base)."""
    import urllib.request

    state = {"i": 0, "last": 0.0}

    def call(to: str, data: bytes, block) -> bytes:
        tag = hex(block) if isinstance(block, int) else block
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                           "params": [{"to": to, "data": "0x" + data.hex()}, tag]}).encode()
        last = None
        for k in range(len(urls) * 3):
            url = urls[(state["i"] + k) % len(urls)]
            wait = state["last"] + gap - time.time()
            if wait > 0:
                time.sleep(wait)
            state["last"] = time.time()
            try:
                req = urllib.request.Request(url, body, {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
                d = json.loads(urllib.request.urlopen(req, timeout=timeout).read())
                if d.get("result") is not None:
                    state["i"] = (state["i"] + k) % len(urls)
                    return bytes.fromhex(d["result"][2:])
                last = str(d.get("error"))[:160]
            except Exception as e:                      # noqa: BLE001
                last = str(e)[:160]
            time.sleep(min(8, 0.5 * (k + 1)))
        raise RuntimeError(f"eth_call {to}: {last}")

    return call
