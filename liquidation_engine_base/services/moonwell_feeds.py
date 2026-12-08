"""Moonwell Base — фиды оракула по рынкам: класс, агрегатор, ожидающая цена, N* (L3 MW-L, 13.10.2026).

Цепочка (читается с цепи на старте и раз в MOONWELL_FEEDS_REFRESH_SEC, адресов в коде нет):
    ChainlinkOracle.getFeed(symbol) → фид рынка
        фид отвечает на priceFeed()  → обёртка ChainlinkOEVWrapper; priceFeed() = прокси Chainlink
        иначе                         → композит / прямой прокси (не ядро v1)
    прокси.aggregator() → агрегатор (он эмитит AnswerUpdated); typeAndVersion: «DualAggregator…» = SVR

Классы (MW0 §2.2, R2):
    ocr2_wrapper — обёртка над OCR2: ядро MW-L. Цена в Comptroller = раунд, ставший публичным в первом блоке с
                   ts ≥ updatedAt + maxRoundDelay (10 с; R2 583/587) — N* известен в момент transmit.
    dual_wrapper — обёртка над Dual (WETH, cbBTC, cbXRP): цена = max(R, первый блок ts ≥ updatedAt + 10)
                   (R2 117/119; R — разлок Atlas или cutoff Dual) — MW-D, под MOONWELL_DUAL_WRAPPER.
    composite    — LST/LBTC на сыром Dual без обёртки — не в v1.

FP (06.11.2026): обёртки WETH/cbBTC/cbXRP сменились (0x8109f724 / 0x1b7b50d7 / 0xb6af8c9a) и читают БЫСТРЫЙ прокси
Dual — раунд виден в блоке transmit (WETH 12331, cbXRP 2302 — по цепи, до разлока Atlas в T+12). Такой рынок живёт
как ocr2_wrapper: бесплатно в первом блоке ts ≥ U + 10, платный разлок — с T+0. Агрегатор с быстрым прокси —
в `fast_aggs` (MOONWELL_FAST_PROXY_AGGS + доказательство по цепи на раунде, mark_fast), его рынки получают
klass ocr2_wrapper и dual=True.

Цена оракула (ChainlinkOracle.getUnderlyingPrice): answer · 10^(18 − dec фида) · 10^(18 − dec токена)
= answer · 10^(36 − dec фида − dec токена). Ручная цена оракула (prices[symbol]) её перекрывает — поэтому на
старте самопроверка: цена, посчитанная из latestRoundData обёртки, обязана совпасть с getUnderlyingPrice
рынка до единицы; иначе рынок помечается `self_check=False` и по transmit не стреляется.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from eth_abi import decode
from eth_utils import keccak

ORACLE = "0xec942be8a8114bfd0396a5052c36027f2ca6a9d0"
ANSWER_UPDATED_TOPIC = "0x" + keccak(text="AnswerUpdated(int256,uint256,uint256)").hex()

Call = Callable[[str, bytes, object], bytes]


def _sel(sig: str) -> bytes:
    return keccak(text=sig)[:4]


S_PRICE_FEED = _sel("priceFeed()")
S_AGGREGATOR = _sel("aggregator()")
S_TYPE = _sel("typeAndVersion()")
S_DECIMALS = _sel("decimals()")
S_DELAY = _sel("maxRoundDelay()")
S_LATEST = _sel("latestRoundData()")
S_PRICE = _sel("getUnderlyingPrice(address)")


@dataclass
class FeedInfo:
    m: str                         # mToken
    symbol: str
    token_decimals: int
    feed: str                      # фид в оракуле (обёртка / композит)
    klass: str                     # ocr2_wrapper | dual_wrapper | composite | unknown
    proxy: str = ""
    aggregator: str = ""
    feed_decimals: int = 8
    delay: int = 10                # maxRoundDelay обёртки
    self_check: bool = False       # цена из фида == getUnderlyingPrice
    dual: bool = False             # FP: агрегатор — DualAggregator (у быстрого прокси klass всё равно ocr2_wrapper)


def oracle_price(answer: int, feed_decimals: int, token_decimals: int) -> int:
    """ChainlinkOracle: answer → цена рынка (масштаб 1e(36 − dec токена)), целые, как в контракте."""
    p = answer * 10 ** (18 - feed_decimals) if feed_decimals <= 18 else answer // 10 ** (feed_decimals - 18)
    return p * 10 ** (18 - token_decimals) if token_decimals <= 18 else p


def n_star(updated_at: int, delay: int, genesis_ts: int, block_time: int = 2) -> int:
    """Первый блок с ts ≥ updatedAt + delay (у обёртки условие нестрогое: `ts < updatedAt + delay` → прошлый раунд)."""
    t = updated_at + delay - genesis_ts
    return -(-t // block_time)


def _try(call: Call, to: str, data: bytes, block) -> Optional[bytes]:
    try:
        r = call(to, data, block)
        return r if r and len(r) >= 32 else None
    except Exception:
        return None


def _addr(b: Optional[bytes]) -> str:
    return ("0x" + b[12:32].hex()) if b else ""


class MoonwellFeeds:
    """Реестр фидов рынков книги. Чтение — под локом; resolve() перечитывает цепочки целиком."""

    def __init__(self, call: Call, log: Callable[[str], None] = print, fast_aggs=None):
        self._call = call
        self._log = log
        self._lock = threading.RLock()
        self.by_market: Dict[str, FeedInfo] = {}
        self.by_agg: Dict[str, List[str]] = {}          # агрегатор → рынки (USDC и USDbC — один)
        self.fast_aggs: set = {str(a).strip().lower() for a in (fast_aggs or ()) if str(a).strip()}

    def is_fast(self, agg: str) -> bool:
        with self._lock:
            return (agg or "").lower() in self.fast_aggs

    def mark_fast(self, agg: str) -> bool:
        """FP: агрегатор Dual с быстрым прокси → его рынки ocr2_wrapper. True — новое (было dual_wrapper)."""
        a = (agg or "").lower()
        with self._lock:
            if a in self.fast_aggs:
                return False
            self.fast_aggs.add(a)
            for m in self.by_agg.get(a, ()):
                fi = self.by_market.get(m)
                if fi is not None and fi.klass == "dual_wrapper":
                    fi.klass = "ocr2_wrapper"
        return True

    def resolve(self, markets: Dict[str, object], feeds: Dict[str, str], block="latest") -> Dict[str, int]:
        """markets — MoonwellBook.markets (symbol/decimals/price), feeds — MoonwellBook.feeds (mToken → фид).
        Возвращает счётчик классов. Ошибка чтения цепочки рынка → класс unknown (рынок не стреляется)."""
        # Freeze the few fields used below before doing RPC.  ``markets`` belongs
        # to the tick thread and may otherwise be updated between latestRoundData
        # and the comparison, creating a false self-check failure.
        market_meta = {m: (mk.symbol, mk.decimals, int(mk.price)) for m, mk in markets.items()}
        out: Dict[str, FeedInfo] = {}
        for m, feed in feeds.items():
            meta = market_meta.get(m)
            if meta is None or not feed:
                continue
            symbol, token_decimals, market_price = meta
            fi = FeedInfo(m=m, symbol=symbol, token_decimals=token_decimals, feed=feed.lower(), klass="unknown")
            proxy = _addr(_try(self._call, feed, S_PRICE_FEED, block))
            wrapper = bool(proxy) and proxy != "0x" + "0" * 40
            if not wrapper:
                fi.klass = "composite"
                out[m] = fi
                continue
            fi.proxy = proxy.lower()
            fi.aggregator = _addr(_try(self._call, proxy, S_AGGREGATOR, block)).lower()
            tv = _try(self._call, fi.aggregator, S_TYPE, block) if fi.aggregator else None
            try:
                tvs = decode(["string"], tv)[0] if tv else ""
            except Exception:
                tvs = ""
            dec = _try(self._call, feed, S_DECIMALS, block)
            dl = _try(self._call, feed, S_DELAY, block)
            if not fi.aggregator or not tvs or dec is None or dl is None:
                out[m] = fi                                   # unknown: цепочка не прочиталась
                continue
            fi.feed_decimals = int.from_bytes(dec[:32], "big")
            fi.delay = int.from_bytes(dl[:32], "big")
            fi.dual = tvs.startswith("DualAggregator")
            with self._lock:
                fast = fi.aggregator in self.fast_aggs
            fi.klass = "dual_wrapper" if fi.dual and not fast else "ocr2_wrapper"
            lr = _try(self._call, feed, S_LATEST, block)
            if lr is not None and len(lr) >= 160:
                ans = int.from_bytes(lr[32:64], "big", signed=True)
                fi.self_check = ans > 0 and oracle_price(ans, fi.feed_decimals, fi.token_decimals) == market_price
            out[m] = fi
        by_agg: Dict[str, List[str]] = {}
        for m, fi in out.items():
            if fi.aggregator:
                by_agg.setdefault(fi.aggregator, []).append(m)
        with self._lock:
            self.by_market, self.by_agg = out, by_agg
        cnt: Dict[str, int] = {}
        for fi in out.values():
            cnt[fi.klass] = cnt.get(fi.klass, 0) + 1
        cnt["self_check_fail"] = sum(1 for fi in out.values() if fi.klass == "ocr2_wrapper" and not fi.self_check)
        return cnt

    @staticmethod
    def _shootable(fi: FeedInfo, include_dual: bool) -> bool:
        ok = ("ocr2_wrapper", "dual_wrapper") if include_dual else ("ocr2_wrapper",)
        return fi.klass in ok and fi.self_check

    def ocr2_aggregators(self, include_dual: bool = False) -> List[str]:
        """Агрегаторы, по transmit которых стреляет ядро: OCR2-обёртка (MW-D: и Dual-обёртка) с пройденной
        самопроверкой."""
        with self._lock:
            return sorted(a for a, ms in self.by_agg.items()
                          if any(self._shootable(self.by_market[m], include_dual) for m in ms))

    def markets_of(self, agg: str, include_dual: bool = False) -> List[FeedInfo]:
        with self._lock:
            return [self.by_market[m] for m in self.by_agg.get(agg.lower(), ())
                    if self._shootable(self.by_market[m], include_dual)]

    def pending_prices(self, agg: str, answer: int, include_dual: bool = False) -> Dict[str, int]:
        """Ожидающая цена (станет ценой Comptroller в N*) по каждому рынку агрегатора."""
        return {fi.m: oracle_price(answer, fi.feed_decimals, fi.token_decimals)
                for fi in self.markets_of(agg, include_dual)}

    def summary(self) -> str:
        with self._lock:
            rows = []
            for fi in sorted(self.by_market.values(), key=lambda x: x.symbol):
                flag = "" if fi.klass != "ocr2_wrapper" else (" ✓" if fi.self_check else " ✗self_check")
                rows.append(f"{fi.symbol}:{fi.klass}{'(dual-fast)' if fi.dual and fi.klass == 'ocr2_wrapper' else ''}{flag}")
            return " ".join(rows)


def decode_answer_updated(log: dict) -> Optional[Tuple[str, int, int, int, int]]:
    """AnswerUpdated(int256 indexed current, uint256 indexed roundId, uint256 updatedAt) →
    (агрегатор, answer, roundId, updatedAt, блок) или None."""
    topics = log.get("topics") or []
    if len(topics) < 3:
        return None

    def hx(t) -> str:
        return t if isinstance(t, str) else "0x" + bytes(t).hex()
    if hx(topics[0]).lower() != ANSWER_UPDATED_TOPIC:
        return None
    ans = int(hx(topics[1]), 16)
    if ans >= 1 << 255:
        ans -= 1 << 256
    rid = int(hx(topics[2]), 16)
    data = log.get("data") or "0x"
    if not isinstance(data, str):
        data = "0x" + bytes(data).hex()
    if len(data) < 66:
        return None
    upd = int(data[2:66], 16)
    bn = log.get("blockNumber") or 0
    bn = int(bn, 16) if isinstance(bn, str) else int(bn)
    return (str(log.get("address") or "").lower(), ans, rid, upd, bn)
