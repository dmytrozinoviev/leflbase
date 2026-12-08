#!/usr/bin/env python3
"""Фаза 1 — скан ликвидаций за 365 сут по многим EVM-сетям (market_scan_2026-10/README.md §6).

Обобщение liquidation_engine_v3/scripts/arb_lending_market_watch.py: сеть задаётся конфигом (chains.json из
rpc_probe.py), адреса протоколов берутся из самих событий (getLogs без адреса — ловит форки).

На сеть (свой поток):
  1. диапазон 365 сут (двоичный поиск по времени блока; молодая сеть — с блока 1);
  2. getLogs по сигнатурам семейств: Aave V2/V3 и форки, Morpho Blue, Euler V2, Compound V2 (+форки), Compound V3
     (BuyCollateral), Fluid, Silo V2, Dolomite; окно — по возможностям узла, дробление пополам на ошибке;
  3. декод → залог/долг в токенах (вызовы — к эмиттеру события), цены DefiLlama на время блока (ключ сети, иначе
     coingecko по символу), премия = залог·P − долг·P;
  4. tx + квитанция: сегмент (atlas = metacall/разлок SVR; oracle_in_tx = апдейт Chainlink/Pyth/API3 в той же tx
     до ликвидации; open), победитель (tx.from/to), чаевые приоритета и полная комиссия tx в $ — метрика K2.
Сохранение по сети: <out>/<chainId>.json.gz (сырые логи кэшируются в <out>/<chainId>.logs.json.gz — повторный
запуск не сканирует заново).

    python ms_scan.py --chains chains.json --out ms_out --days 365 [--only 9745,143]
    python ms_report.py --out ms_out > report.txt
"""
import argparse
import gzip
import json
import os
import random
import statistics
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

from eth_utils import keccak

T = lambda s: "0x" + keccak(text=s).hex()                  # noqa: E731
S = lambda s: "0x" + keccak(text=s).hex()[:8]              # noqa: E731
_BU = "((bool,uint256),(bool,uint128))"
PROTOCOLS = {
    T("LiquidationCall(address,address,address,uint256,uint256,address,bool)"): "aave",
    T("Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)"): "morpho",
    T("LiquidateBorrow(address,address,uint256,address,uint256)"): "compound_v2",
    T("BuyCollateral(address,address,uint256,uint256)"): "comet",
    T("LogLiquidate(address,uint256,uint256,address)"): "fluid",
    T("Liquidate(address,address,address,uint256,uint256)"): "euler_v2",
    T("LiquidationCall(address,address,address,uint256,uint256,bool)"): "silo_v2",
    T(f"LogLiquidate(address,uint256,address,uint256,uint256,uint256,{_BU},{_BU},{_BU},{_BU})"): "dolomite",
}
SECONDARY = "0x8d530b9ddc4b318d28fdd4c3a21fcfecece54c1a72a824f262985b99afef009b"   # SVR SecondaryRoundIdUpdated
ORACLE_TOPICS = {SECONDARY: "svr_unlock", T("AnswerUpdated(int256,uint256,uint256)"): "chainlink",
                 T("NewTransmission(uint32,int192,address,uint32,int192[],bytes,int192,bytes32,uint40)"): "chainlink",
                 T("PriceFeedUpdate(bytes32,uint64,int64,uint64)"): "pyth"}
API3 = {"0x709944a48caf83535e43471680fda4905fb3920a"}         # Api3ServerV1 (один адрес во всех сетях) — эвристика
ATLAS_SELECTOR = "0x4317ca01"                                   # metacall
NATIVE = "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
UA = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0 radar-research"}

# символ → coingecko id (фолбэк цены, если DefiLlama не знает токен в этой сети)
CG = {"WETH": "ethereum", "ETH": "ethereum", "WBTC": "bitcoin", "CBBTC": "bitcoin", "BTC.B": "bitcoin", "UBTC": "bitcoin",
      "BTCB": "bitcoin", "LBTC": "lombard-staked-btc", "WSTETH": "wrapped-steth", "WEETH": "wrapped-eeth",
      "RSETH": "kelp-dao-restaked-eth", "EZETH": "renzo-restaked-eth", "CBETH": "coinbase-wrapped-staked-eth",
      "RETH": "rocket-pool-eth", "USDC": "usd-coin", "USDC.E": "usd-coin", "USDT": "tether", "USDT0": "tether",
      "USD₮0": "tether", "DAI": "dai", "USDE": "ethena-usde", "SUSDE": "ethena-staked-usde", "GHO": "gho",
      "WAVAX": "avalanche-2", "AVAX": "avalanche-2", "SAVAX": "benqi-liquid-staked-avax", "WMNT": "mantle",
      "MNT": "mantle", "METH": "mantle-staked-ether", "WHYPE": "hyperliquid", "HYPE": "hyperliquid",
      "KHYPE": "kinetiq-staked-hype", "WXPL": "plasma", "XPL": "plasma", "WMON": "monad", "MON": "monad",
      "WS": "sonic-3", "S": "sonic-3", "WSEI": "sei-network", "WBERA": "berachain-bera", "WFLR": "flare-networks",
      "WXDAI": "xdai", "XDAI": "xdai", "GNO": "gnosis", "WOKB": "okb", "OKB": "okb", "LINK": "chainlink",
      "ARB": "arbitrum", "OP": "optimism", "AAVE": "aave", "PENDLE": "pendle", "WLD": "worldcoin-wld",
      "SOLVBTC": "solv-btc", "FBTC": "ignition-fbtc", "XAUT": "tether-gold", "PAXG": "pax-gold", "EURC": "euro-coin",
      # U (11.10): нативные и частые токены новых сетей
      "WBNB": "binancecoin", "BNB": "binancecoin", "SLISBNB": "synclub-staked-bnb", "BTCB": "bitcoin", "WPOL": "polygon-ecosystem-token",
      "POL": "polygon-ecosystem-token", "WMATIC": "polygon-ecosystem-token", "MATIC": "polygon-ecosystem-token", "CELO": "celo",
      "WPLS": "pulsechain", "PLS": "pulsechain", "WRBTC": "rootstock", "RBTC": "rootstock", "WXTZ": "tezos", "XTZ": "tezos",
      "CBTC": "bitcoin", "WCBTC": "bitcoin", "WPLUME": "plume", "PLUME": "plume", "WXDC": "xdce-crowd-sale", "XDC": "xdce-crowd-sale",
      "WCFX": "conflux-token", "CFX": "conflux-token", "FDUSD": "first-digital-usd", "USD1": "usd1-wlfi", "LISUSD": "lista-usd",
      "XVS": "venus", "CAKE": "pancakeswap-token", "FRXUSD": "frax-usd", "SFRXETH": "staked-frax-ether"}


def _post(url, body, timeout):
    """POST с общим дедлайном на ответ: таймаут urllib — на каждый recv, и узел, тянущий ответ по кускам,
    держал поток часами (Robinhood 09.10: 15 ч в ssl.read)."""
    deadline = time.monotonic() + 2 * timeout
    with urllib.request.urlopen(urllib.request.Request(url, body, UA), timeout=timeout) as r:
        parts = []
        while True:
            if time.monotonic() > deadline:
                raise TimeoutError(f"ответ дольше {2 * timeout} с")
            chunk = r.read(1 << 16)
            if not chunk:
                return b"".join(parts)
            parts.append(chunk)


# ответ «окно велико / узел не успел» — счётчик дроблений в stats (видно, что окно из chains.json завышено)
_WINDOW_ERR = ("timed out", "timeout", "exceed", "spans", "max_blocks", "range", "too many results", "limit")


class Chain:
    def __init__(self, cid, cfg, log):
        self.cid, self.name, self.llama, self.native_cg = cid, cfg["name"], cfg["llama"], cfg["native_cg"]
        nodes = [n for n in cfg["nodes"] if "head" in n]
        # минимальное окно getLogs (U, 11.10): Polygon — у бесплатных узлов только drpc на 100 блоков
        self.min_win = cfg.get("min_window", 1000)
        self.call_nodes = [n["url"] for n in sorted(nodes, key=lambda n: n.get("lat_ms", 9e9))][:6]
        hist = [n for n in nodes if n.get("logs_hist") and n.get("logs_window", 0) >= self.min_win]
        self.young = not hist
        cand = hist or [n for n in nodes if n.get("logs_window", 0) >= self.min_win]
        cand.sort(key=lambda n: -n["logs_window"])
        # окно скана = минимум по выбранным узлам: узел на 1k не должен тянуть вниз узел на 10k (HyperEVM — 32k
        # запросов вместо 3.2k); берём узлы с окном ≥ половины лучшего, мелкие — только фолбэк при дроблении
        top = [n for n in cand if cand and n["logs_window"] * 2 >= cand[0]["logs_window"]]
        self.log_nodes = [(n["url"], n["logs_window"]) for n in top[:4]]
        self.log_fallback = [n["url"] for n in cand if n not in top[:4]][:3]
        self.bt = cfg["block_time"]
        self.gap = cfg.get("pace_s", 0.12)              # пауза между запросами к одному узлу (Robinhood: 429 на ~10 подряд)
        self.lock = threading.Lock()
        self.last = {}
        self.cool = {}
        self.cache = {}
        self.keylocks = {}
        self.log = log
        self.stats = defaultdict(int)

    def _pace(self, url, gap=None):
        gap = self.gap if gap is None else gap
        while True:
            with self.lock:
                now = time.time()
                ready = max(self.last.get(url, 0) + gap, self.cool.get(url, 0))
                if now >= ready:
                    self.last[url] = now
                    return
                w = ready - now
            time.sleep(min(w, 2))

    def rpc(self, m, p, nodes=None, tries=None, timeout=15, nonnull=False):
        nodes = nodes or self.call_nodes
        tries = tries or max(6, 2 * len(nodes))
        last = None
        start = random.randrange(len(nodes))
        for i in range(tries):
            url = nodes[(start + i) % len(nodes)]
            self._pace(url)
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode()
            try:
                d = json.loads(_post(url, body, timeout))
                self.stats["calls"] += 1
                if "error" in d:
                    msg = str(d["error"])[:160]
                    if "revert" in msg.lower() or (isinstance(d["error"], dict) and d["error"].get("code") == 3):
                        raise ValueError("revert " + msg)
                    if any(k in msg.lower() for k in ("rate", "too many", "limit", "capacity")):
                        with self.lock:
                            self.cool[url] = time.time() + 10
                    last = msg
                    continue
                if nonnull and d.get("result") is None:     # узел ещё не видит блок/tx (голова с другого узла)
                    last = f"{url}: null"
                    continue
                return d["result"]
            except ValueError:
                raise
            except Exception as e:                      # noqa: BLE001
                s = str(e)
                with self.lock:                         # любой сбой узла → пауза узла (таймаут держал потоки)
                    self.cool[url] = time.time() + (30 if ("429" in s or "403" in s) else 15)
                last = f"{url}: {s[:100]}"
                self.stats["errors"] += 1
                if i and i % len(nodes) == 0:
                    time.sleep(min(20, 2 ** (i // len(nodes))))
        raise RuntimeError(f"{m}: {last}")

    def cached(self, key, fn):
        """Один вычислитель на ключ: 24 потока не должны спрашивать decimals() одного токена 24 раза."""
        if key in self.cache:
            return self.cache[key]
        with self.lock:
            kl = self.keylocks.setdefault(key, threading.Lock())
        with kl:
            if key in self.cache:
                return self.cache[key]
            v = fn()
            self.cache[key] = v
            return v

    # ── блоки ──
    def head(self):
        return int(self.rpc("eth_blockNumber", []), 16)

    def ts(self, b):
        return self.cached(("ts", b), lambda: int(self.rpc("eth_getBlockByNumber", [hex(b), False], nonnull=True)["timestamp"], 16))

    def block_at(self, t, hd):
        lo, hi = 1, hd
        try:
            if self.ts(1) >= t:
                return 1
        except Exception:                               # noqa: BLE001
            pass
        while hi - lo > 1:
            mid = (lo + hi) // 2
            try:
                if self.ts(mid) <= t:
                    lo = mid
                else:
                    hi = mid
            except Exception:                           # noqa: BLE001 — узел без истории этого блока
                lo = mid
        try:                                            # lo мог встать на обрезанный блок (Sei хранит ~35 сут) —
            self.ts(lo)                                 # тогда старт с hi, первого блока, который узел отдал
        except Exception:                               # noqa: BLE001
            return hi
        return lo

    # ── логи ──
    def get_logs(self, lo, hi, url, depth=0):
        nodes = [url] + [u for u, _ in self.log_nodes if u != url] + (self.log_fallback if depth else [])
        try:
            # каждый узел по разу (минимум 2 попытки — на случай 429): раньше 4 круга × 60 с на каждом из 6 уровней
            # дробления = часы на окно, когда узел стабильно не успевает (globalstake, окно 200k)
            r = self.rpc("eth_getLogs", [{"fromBlock": hex(lo), "toBlock": hex(hi), "topics": [list(PROTOCOLS)]}],
                         nodes=nodes, tries=max(2, len(nodes)), timeout=60)
            return r, []
        except Exception as e:                          # noqa: BLE001
            if any(k in str(e).lower() for k in _WINDOW_ERR):
                self.stats["log_splits"] += 1
            if depth >= 6 or hi - lo < min(50, self.min_win // 2):
                return [], [(lo, hi, str(e)[:80])]
            mid = (lo + hi) // 2
            a, da = self.get_logs(lo, mid, url, depth + 1)
            b, db = self.get_logs(mid + 1, hi, url, depth + 1)
            return a + b, da + db

    def scan(self, lo, hi):
        if not self.log_nodes:
            return [], [(lo, hi, "нет узла с getLogs")]
        win = min(w for _, w in self.log_nodes)
        win = max(win, self.min_win)
        ranges = [(a, min(a + win - 1, hi)) for a in range(lo, hi + 1, win)]
        out, drops, done = [], [], [0]
        lk = threading.Lock()

        def work(i):
            a, b = ranges[i]
            url = self.log_nodes[i % len(self.log_nodes)][0]
            lg, dr = self.get_logs(a, b, url)
            with lk:
                out.extend(lg)
                drops.extend(dr)
                done[0] += 1
                if done[0] % 500 == 0:
                    self.log(f"{self.name}: getLogs {done[0]}/{len(ranges)}, логов {len(out)}, дропов {len(drops)}")
        with ThreadPoolExecutor(max(1, len(self.log_nodes))) as ex:
            list(ex.map(work, range(len(ranges))))
        return out, drops

    # ── вызовы ──
    def call(self, to, data, block="latest"):
        return self.rpc("eth_call", [{"to": to, "data": data}, block if isinstance(block, str) else hex(block)], tries=4)

    def call_at(self, to, data, block):
        try:
            return self.call(to, data, block)
        except Exception:                               # noqa: BLE001 — узел без архива → latest
            return self.call(to, data)

    def tok_meta(self, a):
        def f():
            if a == NATIVE:
                return 18, "ETH"
            try:
                d = int(self.call(a, S("decimals()"))[:66], 16)
            except Exception:                           # noqa: BLE001
                d = 18
            try:
                raw = self.call(a, S("symbol()"))
                h = raw[2:]
                if len(h) >= 192:
                    n = int(h[64:128], 16)
                    s = bytes.fromhex(h[128:128 + 2 * n]).decode(errors="replace")
                else:
                    s = bytes.fromhex(h[:64]).rstrip(b"\0").decode(errors="replace")
            except Exception:                           # noqa: BLE001
                s = "?"
            return d, s
        return self.cached(("meta", a), f)


def addr(w):
    return "0x" + w[-40:].lower()


def words(h):
    d = h[2:]
    return [d[i:i + 64] for i in range(0, len(d), 64)]


def pad(x):
    return (x[2:].lower() if isinstance(x, str) else format(x, "x")).rjust(64, "0")


# ── декодеры (как в arb_lending_market_watch.py, вызовы — к эмиттеру) ──

def d_aave(c, lg):
    t, w = lg["topics"], words(lg["data"])
    return dict(coll=addr(t[1]), debt=addr(t[2]), borrower=addr(t[3]), debt_raw=int(w[0], 16), coll_raw=int(w[1], 16),
                liquidator=addr(w[2]))


def d_morpho(c, lg):
    t, w = lg["topics"], words(lg["data"])
    em = lg["address"].lower()
    p = c.cached(("mp", em, t[1]), lambda: words(c.call(em, S("idToMarketParams(bytes32)") + t[1][2:])))
    return dict(coll=addr(p[1]), debt=addr(p[0]), liquidator=addr(t[2]), borrower=addr(t[3]), debt_raw=int(w[0], 16),
                coll_raw=int(w[2], 16), market=t[1], oracle=addr(p[2]))


def _und(c, ct):
    def f():
        try:
            return addr(c.call(ct, S("underlying()")))
        except Exception:                               # noqa: BLE001
            return NATIVE
    return c.cached(("und", ct), f)


def d_compound_v2(c, lg):
    w = words(lg["data"])
    dt, ct = lg["address"].lower(), addr(w[3])
    b = int(lg["blockNumber"], 16)
    # курс cToken за неделю меняется < 0.1% — кэш по (cToken, неделя): архивный вызов на каждое событие держал
    # Avalanche (11.6k событий Benqi, 3 из 5 узлов без архива → сбой + пауза узла) > 9 ч на декоде (09.10)
    wk = b * (c.bt or 1) // (7 * 86400)
    xr = c.cached(("xr", ct, wk), lambda: int(c.call_at(ct, S("exchangeRateStored()"), b)[:66], 16))
    return dict(coll=_und(c, ct), debt=_und(c, dt), liquidator=addr(w[0]), borrower=addr(w[1]), debt_raw=int(w[2], 16),
                coll_raw=int(w[4], 16) * xr // 10 ** 18, market2=ct)


def d_comet(c, lg):
    t, w = lg["topics"], words(lg["data"])
    em = lg["address"].lower()
    base = c.cached(("base", em), lambda: addr(c.call(em, S("baseToken()"))))
    return dict(coll=addr(t[2]), debt=base, liquidator=addr(t[1]), borrower=None, debt_raw=int(w[0], 16),
                coll_raw=int(w[1], 16))


def d_fluid(c, lg):
    w = words(lg["data"])
    em = lg["address"].lower()
    cw = c.cached(("fl", em), lambda: words(c.call(em, S("constantsView()"))))
    return dict(coll=addr(cw[4]), debt=addr(cw[5]), liquidator=addr(w[0]), borrower=None, coll_raw=int(w[1], 16),
                debt_raw=int(w[2], 16))


def _asset(c, v):
    return c.cached(("asset", v), lambda: addr(c.call(v, S("asset()"))))


def d_euler_v2(c, lg):
    t, w = lg["topics"], words(lg["data"])
    dv, cv = lg["address"].lower(), addr(w[0])
    sh = int(w[2], 16)
    b = int(lg["blockNumber"], 16)
    am = int(c.call_at(cv, S("convertToAssets(uint256)") + pad(sh), b)[:66], 16) if sh else 0
    return dict(coll=_asset(c, cv), debt=_asset(c, dv), liquidator=addr(t[1]), borrower=addr(t[2]),
                debt_raw=int(w[1], 16), coll_raw=am, market2=cv)


def d_silo_v2(c, lg):
    t, w = lg["topics"], words(lg["data"])
    ds = addr(t[2])

    def pair():
        cfg = addr(c.call(ds, S("config()")))
        ww = words(c.call(cfg, S("getSilos()")))
        s0, s1 = addr(ww[0]), addr(ww[1])
        return s1 if s0 == ds else s0
    cs = c.cached(("silo", ds), pair)
    return dict(coll=_asset(c, cs), debt=_asset(c, ds), liquidator=addr(t[1]), borrower=addr(t[3]),
                debt_raw=int(w[0], 16), coll_raw=int(w[1], 16))


def d_dolomite(c, lg):
    t, w = lg["topics"], words(lg["data"])
    em = lg["address"].lower()
    h, o = int(w[2], 16), int(w[3], 16)
    tk = lambda m: c.cached(("dolo", em, m), lambda: addr(c.call(em, S("getMarketTokenAddress(uint256)") + pad(m))))  # noqa
    return dict(coll=tk(h), debt=tk(o), liquidator=addr(t[1]), borrower=addr(t[2]), coll_raw=int(w[13], 16),
                debt_raw=int(w[17], 16))


DEC = {"aave": d_aave, "morpho": d_morpho, "compound_v2": d_compound_v2, "comet": d_comet, "fluid": d_fluid,
       "euler_v2": d_euler_v2, "silo_v2": d_silo_v2, "dolomite": d_dolomite}


def txr(c, h):
    def f():
        t = c.rpc("eth_getTransactionByHash", [h], nonnull=True)
        r = c.rpc("eth_getTransactionReceipt", [h], nonnull=True)
        eff = int(r.get("effectiveGasPrice") or t.get("gasPrice") or "0x0", 16)
        gu = int(r.get("gasUsed") or "0x0", 16)
        l1 = int(r.get("l1Fee") or "0x0", 16) if isinstance(r.get("l1Fee"), str) else 0
        tip = int(t["maxPriorityFeePerGas"], 16) if t.get("maxPriorityFeePerGas") else None
        return {"to": (t.get("to") or "").lower(), "sel": (t.get("input") or "0x")[:10].lower(),
                "from": (t.get("from") or "").lower(), "index": int(t.get("transactionIndex") or "0x0", 16),
                "eff_gwei": eff / 1e9, "tip_gwei": None if tip is None else tip / 1e9, "gas_used": gu,
                "fee_native": (eff * gu + l1) / 1e18, "status": int(r.get("status") or "0x1", 16),
                "logs": [(x["address"].lower(), x["topics"][0] if x["topics"] else None, int(x["logIndex"], 16))
                         for x in r["logs"]]}
    return c.cached(("txr", h), f)


def segment(x, li):
    kinds = {ORACLE_TOPICS[t] for a, t, i in x["logs"] if t in ORACLE_TOPICS and i < li}
    if x["sel"] == ATLAS_SELECTOR or "svr_unlock" in {ORACLE_TOPICS.get(t) for _, t, _ in x["logs"]}:
        return "atlas", None
    if any(a in API3 and i < li for a, _, i in x["logs"]):
        return "oracle_in_tx", "api3"
    for k in ("pyth", "chainlink"):
        if k in kinds:
            return "oracle_in_tx", k
    return "open", None


# ── цены ──

class Prices:
    def __init__(self, log):
        self.px, self.log = {}, log

    def _batch(self, coins, width):
        url = "https://coins.llama.fi/batchHistorical?coins=" + urllib.parse.quote(json.dumps(coins)) + f"&searchWidth={width}"
        for i in range(5):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
                    return json.loads(r.read()).get("coins", {})
            except Exception:                           # noqa: BLE001
                time.sleep(2 + 3 * i)
        return {}

    def fetch(self, keys_ts, width=900):
        """keys_ts: {(key, ts)} → self.px[(key, ts)]."""
        need = defaultdict(set)
        for k, ts in keys_ts:
            if (k, ts) not in self.px:
                need[k].add(ts)
        batch, n = {}, 0
        items = [(k, ts) for k, tss in need.items() for ts in sorted(tss)]
        for j, (k, ts) in enumerate(items):
            batch.setdefault(k, []).append(ts)
            n += 1
            if n >= 80 or j == len(items) - 1:
                got = self._batch(batch, width)
                for kk, tss in batch.items():
                    pr = got.get(kk, {}).get("prices", [])
                    for t in tss:
                        best = min(pr, key=lambda p: abs(p["timestamp"] - t), default=None)
                        self.px[(kk, t)] = best["price"] if best and abs(best["timestamp"] - t) <= width else None
                batch, n = {}, 0


def hour(ts):
    return ts // 3600 * 3600


def price_events(c, evs, P):
    keys = set()
    for e in evs:
        for k in ("coll", "debt"):
            if e.get(k):
                keys.add((f"{c.llama}:{e[k]}", hour(e["ts"])))
        keys.add((f"coingecko:{c.native_cg}", hour(e["ts"])))
    P.fetch(keys)
    miss = set()
    for e in evs:
        for k in ("coll", "debt"):
            if e.get(k) and P.px.get((f"{c.llama}:{e[k]}", hour(e["ts"]))) is None:
                cg = CG.get((e.get(f"{k}_sym") or "").upper())
                if cg:
                    miss.add((f"coingecko:{cg}", hour(e["ts"])))
    if miss:
        P.fetch(miss, width=3600)
    for e in evs:
        h = hour(e["ts"])
        vals = {}
        for k in ("coll", "debt"):
            if not e.get(k):
                vals[k] = None
                continue
            p = P.px.get((f"{c.llama}:{e[k]}", h))
            src = "llama"
            if p is None:
                cg = CG.get((e.get(f"{k}_sym") or "").upper())
                p = P.px.get((f"coingecko:{cg}", h)) if cg else None
                src = "cg"
            if p is None and "USD" in (e.get(f"{k}_sym") or "").upper():
                p, src = 1.0, "assumed"
            vals[k] = None if p is None else int(e[f"{k}_raw"]) / 10 ** e[f"{k}_dec"] * p
            e[f"{k}_px_src"] = src
        e["coll_usd"], e["debt_usd"] = vals["coll"], vals["debt"]
        e["premium_usd"] = (vals["coll"] - vals["debt"]) if vals["coll"] is not None and vals["debt"] is not None else None
        npx = P.px.get((f"coingecko:{c.native_cg}", h))
        e["fee_usd"] = e.get("fee_native", 0) * npx if npx is not None and e.get("fee_native") is not None else None
        if e.get("tip_gwei") is not None and npx is not None:
            e["tip_usd"] = min(e["tip_gwei"], e.get("eff_gwei") or 0) * 1e-9 * e.get("gas_used", 0) * npx


# ── прогон сети ──

def run_chain(cid, cfg, out, days, log_all, nodes=""):
    log = lambda m: log_all(f"[{cfg['name']}] {m}")    # noqa: E731
    c = Chain(cid, cfg, log)
    if nodes:                                           # Avalanche: архив отдаёт только api.avax.network, прочие —
        keep = nodes.split(",")                         # 400/429/502/«block not found» → пауза узла на событие
        c.call_nodes = [u for u in c.call_nodes if any(k in u for k in keep)] or c.call_nodes
        log(f"узлы вызовов: {c.call_nodes}")
    path = os.path.join(out, f"{cid}.json.gz")
    if os.path.exists(path):
        log("уже есть, пропуск")
        return
    t_start = time.time()
    hd = c.head()
    now = c.ts(hd)
    lo = c.block_at(now - days * 86400, hd)
    lo_ts = c.ts(lo) if lo > 1 else None
    log(f"head {hd:,}, от блока {lo:,} ({time.strftime('%F', time.gmtime(lo_ts)) if lo_ts else 'генезис'}), "
        f"узлы логов {[(u.split('//')[1][:28], w) for u, w in c.log_nodes]}, молодая/без истории {c.young}")
    lp = os.path.join(out, f"{cid}.logs.json.gz")
    if os.path.exists(lp):
        raw = json.load(gzip.open(lp, "rt"))
        logs, drops = raw["logs"], raw["drops"]
    else:
        logs, drops = c.scan(lo, hd)
        json.dump({"logs": logs, "drops": drops, "lo": lo, "hi": hd}, gzip.open(lp, "wt"))
    log(f"логов {len(logs)}, дропов {len(drops)} ({sum(b - a + 1 for a, b, _ in drops):,} блоков), {time.time() - t_start:.0f} с")
    # время блоков: опорные точки + интерполяция
    blocks = sorted({int(x["blockNumber"], 16) for x in logs})
    anchors = {}

    def anc(b):
        try:
            return b, c.ts(b)
        except Exception:                               # noqa: BLE001
            return b, None
    with ThreadPoolExecutor(max(4, min(24, 4 * len(c.call_nodes)))) as ex:
        for b, t in ex.map(anc, sorted(set(blocks[:: max(1, len(blocks) // 300)] + blocks[-1:] + [lo, hd]))):
            if t is not None:
                anchors[b] = t
    ak = sorted(anchors)
    log(f"опорных блоков {len(ak)}, {time.time() - t_start:.0f} с")

    def ts_of(b):
        import bisect
        i = bisect.bisect_left(ak, b)
        if i < len(ak) and ak[i] == b:
            return anchors[b]
        if i == 0 or i == len(ak):
            k = ak[0] if i == 0 else ak[-1]
            return int(anchors[k] + (b - k) * (c.bt or 1))
        a0, a1 = ak[i - 1], ak[i]
        return int(anchors[a0] + (anchors[a1] - anchors[a0]) * (b - a0) / (a1 - a0))
    evs = []

    def decode(lg):
        proto = PROTOCOLS[lg["topics"][0]]
        b = int(lg["blockNumber"], 16)
        e = {"chain": cid, "protocol": proto, "emitter": lg["address"].lower(), "block": b, "ts": ts_of(b),
             "tx": lg["transactionHash"], "log_index": int(lg["logIndex"], 16)}
        try:
            e.update(DEC[proto](c, lg))
            for k in ("coll", "debt"):
                e[f"{k}_dec"], e[f"{k}_sym"] = c.tok_meta(e[k])
            e["coll_raw"], e["debt_raw"] = str(e["coll_raw"]), str(e["debt_raw"])
        except Exception as ex:                         # noqa: BLE001
            e.update(coll=None, debt=None, decode_error=str(ex)[:100])
        return e

    def enrich(e):
        try:
            x = txr(c, e["tx"])
            seg, okind = segment(x, e["log_index"])
            e.update(tx_from=x["from"], tx_to=x["to"], sel=x["sel"], tx_index=x["index"], eff_gwei=round(x["eff_gwei"], 5),
                     tip_gwei=x["tip_gwei"], gas_used=x["gas_used"], fee_native=x["fee_native"], segment=seg,
                     oracle_kind=okind, liq_in_tx=sum(1 for a, t, i in x["logs"] if t in PROTOCOLS))
        except Exception as ex:                         # noqa: BLE001
            e.update(segment="unknown", tx_error=str(ex)[:100])
        return e
    nthr = max(4, min(24, 4 * len(c.call_nodes)))
    with ThreadPoolExecutor(nthr) as ex:
        evs = list(ex.map(decode, logs))
    log(f"декод {len(evs)}, ошибок {sum(1 for e in evs if e.get('decode_error'))}, {time.time() - t_start:.0f} с")
    P = Prices(log)
    price_events(c, evs, P)
    # tx/квитанция — только где премия ≥ $1 или не оценена (пыль считается, но не обогащается)
    todo = [e for e in evs if e.get("premium_usd") is None or e["premium_usd"] >= 1]
    for e in evs:
        if e not in todo:
            e["segment"] = "dust"
    log(f"обогащение tx: {len(todo)} из {len(evs)} (премия ≥ $1)")
    with ThreadPoolExecutor(nthr) as ex:
        for i, _ in enumerate(ex.map(enrich, todo)):
            if i and i % 250 == 0:
                log(f"обогащение {i}/{len(todo)}")
    price_events(c, todo, P)                            # комиссии tx в $ (цены уже в кэше)
    json.dump({"chain": cid, "name": c.name, "lo": lo, "hi": hd, "lo_ts": lo_ts, "hi_ts": now, "young": c.young,
               "drops": drops, "events": evs, "stats": dict(c.stats), "secs": time.time() - t_start},
              gzip.open(path, "wt"), default=str)
    tot = sum(e["premium_usd"] for e in evs if (e.get("premium_usd") or 0) > 0)
    log(f"✅ событий {len(evs)}, валовая премия ${tot:,.0f}, {time.time() - t_start:.0f} с")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chains", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--days", type=int, default=365)
    ap.add_argument("--only", default="")
    ap.add_argument("--parallel", type=int, default=8)
    ap.add_argument("--nodes", default="", help="подстроки URL узлов вызовов (только с --only одной сети)")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    cfg = {int(k): v for k, v in json.load(open(a.chains)).items()}
    only = {int(x) for x in a.only.split(",") if x}
    lk = threading.Lock()

    def log(m):
        with lk:
            print(f"[{time.strftime('%H:%M:%S', time.gmtime())}Z] {m}", file=sys.stderr, flush=True)

    todo = [(k, v) for k, v in cfg.items() if v.get("nodes") and (not only or k in only)]

    def safe(kv):
        try:
            run_chain(kv[0], kv[1], a.out, a.days, log, a.nodes)
        except Exception:                               # noqa: BLE001
            log(f"🔴 {kv[1]['name']}: {traceback.format_exc()[-600:]}")
    with ThreadPoolExecutor(a.parallel) as ex:
        list(ex.map(safe, todo))
    log("готово")


if __name__ == "__main__":
    sys.exit(main())
