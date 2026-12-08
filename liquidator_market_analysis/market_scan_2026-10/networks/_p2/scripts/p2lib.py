"""Общее для фазы 2 «пакетом на сеть» (Monad / Mantle / Gnosis, 11.10): конфиг сетей, семейства активов, источники цены.

Переиспользует ms_scan (Chain) и функции HyperEVM H1/H4 (aave_pool, morpho_market, morpho_book) — их глобальные
константы (MORPHO, feed, fam, shocked) подменяются на сетевые.
Локально: networks/_p2/scripts; на Hetzner: ~/research/ms/p2 (ms_scan в .., h1/h4 в ../hyperevm).
"""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in ("../../../scripts", "../../hyperevm/scripts", "..", "../hyperevm"):
    sys.path.insert(0, os.path.join(HERE, _p))
from ms_scan import Chain, S, T, addr, pad, words  # noqa: E402,F401
import h1_census as h1  # noqa: E402
import h4_book as h4  # noqa: E402

ZERO = "0x" + "0" * 40
STABLE = ("USD", "DAI", "EUR", "GHO", "FRAX", "RTW", "REALT", "XAUT")   # подстроки символа → не волатильный (RealT — недвижимость)

NET = {
    143: {"name": "Monad", "llama": "monad", "main": "MON", "morpho": "0xd5d960e8c380b724a48ac59e2dff1b2cb4a1eaee",
          "curvance_registry": "0x1310f352f1389969ece6741671c4b919523912ff"},
    5000: {"name": "Mantle", "llama": "mantle", "main": "ETH", "morpho": None},
    100: {"name": "Gnosis", "llama": "xdai", "main": "GNO", "morpho": None},
    1329: {"name": "Sei", "llama": "sei", "main": "SEI", "morpho": None},     # узлы хранят ~35 сут, старых логов нет (11.10)
}


def log(m):
    print(f"[{time.strftime('%H:%M:%S', time.gmtime())}Z] {m}", file=sys.stderr, flush=True)


def chain(path, cid, nodes=""):
    cfg = json.load(open(path))[str(cid)]
    c = Chain(cid, cfg, log)
    if nodes:
        keep = nodes.split(",")
        c.call_nodes = [u for u in c.call_nodes if any(k in u for k in keep)] or c.call_nodes
    if NET[cid]["morpho"]:
        h1.MORPHO = h4.MORPHO = NET[cid]["morpho"]
    h1.feed = feed2                                     # aave_pool / morpho_market ходят в источник глубже (адаптеры Aave)
    main = NET[cid]["main"]

    def fam(sym):
        s = (sym or "").upper()
        if any(k in s for k in STABLE):
            return "STABLE"
        if main in s:
            return main
        for k in ("BTC", "ETH", "MNT", "MON", "GNO", "SEI"):
            if k in s:
                return k
        return "OTHER"

    def shocked(sym, s, scen):
        f = fam(sym)
        if f == "STABLE":
            return 1.0
        if scen == "A":
            return 1 - s if f == main else 1.0
        return 1 - s
    h4.fam, h4.shocked = fam, shocked
    c.fam = fam
    return c


# ── источник цены: дерево адаптеров до агрегатора ──

SUBS = ("aggregator()", "ASSET_TO_USD_AGGREGATOR()", "BASE_TO_USD_AGGREGATOR()", "RATIO_PROVIDER()", "ASSET_TO_PEG()",
        "PEG_TO_BASE()", "source()", "underlyingFeed()", "priceFeed()", "oracle()", "BASE_FEED_1()", "BASE_FEED_2()",
        "QUOTE_FEED_1()", "QUOTE_FEED_2()")
LEAF = ("pyth()", "api3ServerV1()")
PYTH_ID = ("priceId()", "PRICE_ID()", "priceFeedId()", "feedId()", "priceID()")


_FEEDS = {}


def _probe(c, a):
    """Все геттеры адреса одним eth_call через Multicall3 (было ~20 eth_call на адрес → 429 и охлаждение узлов)."""
    sigs = ["description()", "typeAndVersion()", "latestAnswer()", "decimals()"] + list(SUBS) + list(LEAF) + list(PYTH_ID)
    try:
        res = h4.mcall(c, [(a, S(s)) for s in sigs])
    except Exception as e:                              # noqa: BLE001
        log(f"multicall {a[:10]}: {str(e)[:60]}")
        res = [None] * len(sigs)
    return {s: ("0x" + r.hex() if r else None) for s, r in zip(sigs, res)}


def feed2(c, a, depth=0):
    if not a or a == ZERO:
        return None
    if (a, depth) in _FEEDS:                            # один и тот же фид у многих резервов/пулов
        return _FEEDS[(a, depth)]
    code = h1.codesize(c, a)
    d = {"addr": a, "code": code}
    if not code:
        return d
    p = _probe(c, a)
    d["description"], d["tv"] = h1.as_str(p["description()"]), h1.as_str(p["typeAndVersion()"])
    for k in ("latestAnswer()", "decimals()"):
        r = p[k]
        d[k[:-2]] = int(r[:66], 16) if r and len(r) >= 66 else None
    for k in SUBS:
        x = h1.as_addr(p[k]) if p[k] and len(p[k]) == 66 else None
        if x and x not in (ZERO, a):
            d[k[:-2]] = feed2(c, x, depth + 1) if depth < 3 else {"addr": x}
    for k in LEAF:
        x = h1.as_addr(p[k]) if p[k] and len(p[k]) == 66 else None
        if x and x != ZERO:
            d[k[:-2]] = {"addr": x}
            if k == "pyth()":
                for pk in PYTH_ID:
                    if p[pk] and len(p[pk]) >= 66:
                        d["pyth_id"] = p[pk][:66]
                        break
    _FEEDS[(a, depth)] = d
    return d


def walk(d):
    if not isinstance(d, dict):
        return
    yield d
    for v in d.values():
        if isinstance(v, dict):
            yield from walk(v)


def kind(d):
    """Род источника по дереву: SVR (DualAggregator) / chainlink / pyth / api3 / redstone / chronicle / ?"""
    ks = set()
    for x in walk(d):
        tv, ds = (x.get("tv") or ""), (x.get("description") or "")
        if "DualAggregator" in tv:
            ks.add("SVR")
        elif "OCR2" in tv or "OffchainAggregator" in tv:
            ks.add("chainlink")
        if "pyth" in x:
            ks.add("pyth")
        if "api3ServerV1" in x:
            ks.add("api3")
        if "redstone" in (tv + ds).lower():
            ks.add("redstone")
        if "chronicle" in (tv + ds).lower():
            ks.add("chronicle")
        if "edge" in (tv + ds).lower() or "chaos" in (tv + ds).lower():
            ks.add("edge")
    return "+".join(sorted(ks)) or "?"


def addrs(d):
    """Адреса дерева, которые сами пишут логи обновления цены (без общих контрактов Pyth/API3)."""
    out, pyth = set(), []
    for x in walk(d):
        if "addr" in x and x.get("code"):
            out.add(x["addr"].lower())
        if "pyth" in x:
            pyth.append((x["pyth"]["addr"].lower(), x.get("pyth_id")))
    return out, pyth


def label(d):
    if not d:
        return "-"
    leaf = [x for x in walk(d) if x.get("tv") or x.get("description")]
    x = leaf[-1] if leaf else d
    return f"{kind(d)} «{x.get('description') or ''}» {x.get('tv') or ''}".strip()
