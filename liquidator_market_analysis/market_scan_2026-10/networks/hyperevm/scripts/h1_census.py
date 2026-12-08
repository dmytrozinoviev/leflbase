#!/usr/bin/env python3
"""H1 — перепись рынков HyperEVM: что за пулы, какие оракулы, какой бонус ликвидации, жив ли Atlas (README §3, K1).

Скан фазы 1 (`999.json.gz`) дал эмиттеры и сегменты, но не имена и не оракулы. Здесь — конфигурация на latest:
  • Aave-форки (эмиттеры LiquidationCall): ADDRESSES_PROVIDER → getMarketId, getPriceOracle; по каждому резерву
    getConfiguration (LTV, LT, бонус) и источник цены getSourceOfAsset → description/decimals/aggregator, размер кода;
  • Morpho Blue: рынки из событий → idToMarketParams (lltv → LIF = min(1.15, 1/(0.3·lltv + 0.7))), market() сейчас,
    дерево оракула (BASE/QUOTE_FEED_1/2, BASE/QUOTE_VAULT) → description;
  • Atlas (to всех «atlas»-tx): размер кода и логи контракта по неделям за год (окно 10k блоков на выборку) —
    продолжает ли работать после января 2026.
Бонусы нужны для премии «по протоколу» (debt × (бонус − 1)): цена DefiLlama на час врёт в крах и на AVLT.

    python h1_census.py --chains ../chains.json --events ../out/999.json.gz --out h1_census.json
"""
import argparse
import gzip
import json
import os
import sys
import time
from collections import defaultdict

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from ms_scan import Chain, S, addr, words, pad  # noqa: E402

ATLAS = "0xd72d821da82964c0546a5501347a3959808e072f"
MORPHO = "0x68e37de8d93d3496ae143f2e900490f6280c57cd"


def try_call(c, to, sig, arg=""):
    try:
        return c.call(to, S(sig) + arg)
    except Exception as e:                              # noqa: BLE001
        return None if "revert" in str(e).lower() else f"ERR {str(e)[:60]}"


def as_str(h):
    if not h or not isinstance(h, str) or not h.startswith("0x") or len(h) < 130:
        return None
    try:
        n = int(h[66:130], 16)
        return bytes.fromhex(h[130:130 + 2 * n]).decode(errors="replace")
    except Exception:                                   # noqa: BLE001
        return None


def as_addr(h):
    return addr(h[:66]) if isinstance(h, str) and h.startswith("0x") and len(h) >= 66 else None


def codesize(c, a):
    try:
        return (len(c.rpc("eth_getCode", [a, "latest"])) - 2) // 2
    except Exception:                                   # noqa: BLE001
        return None


def feed(c, a, depth=0):
    """Источник цены: имя, decimals, ответ, агрегатор (Chainlink-прокси) — без глубокого обхода."""
    if not a or a == "0x" + "0" * 40:
        return None
    d = {"addr": a, "code": codesize(c, a), "description": as_str(try_call(c, a, "description()"))}
    for k in ("decimals()", "latestAnswer()"):
        r = try_call(c, a, k)
        d[k[:-2]] = int(r[:66], 16) if isinstance(r, str) and r.startswith("0x") and len(r) >= 66 else None
    ag = as_addr(try_call(c, a, "aggregator()"))
    if ag and depth < 2:
        d["aggregator"] = feed(c, ag, depth + 1)
    for k in ("api3ServerV1()", "pyth()", "priceFeed()", "oracle()", "source()", "underlyingFeed()"):
        r = as_addr(try_call(c, a, k))
        if r and r != "0x" + "0" * 40:
            d[k[:-2]] = r
    return d


def aave_pool(c, pool):
    out = {"pool": pool}
    prov = as_addr(try_call(c, pool, "ADDRESSES_PROVIDER()"))
    out["provider"] = prov
    if prov:
        out["market_id"] = as_str(try_call(c, prov, "getMarketId()"))
        out["oracle"] = as_addr(try_call(c, prov, "getPriceOracle()"))
    rl = try_call(c, pool, "getReservesList()")
    res = []
    if isinstance(rl, str) and rl.startswith("0x"):
        w = words(rl)
        n = int(w[1], 16)
        for a in [addr(x) for x in w[2:2 + n]]:
            cfg = try_call(c, pool, "getConfiguration(address)", pad(a))
            v = int(cfg[:66], 16) if isinstance(cfg, str) and cfg.startswith("0x") else 0
            dec, sym = c.tok_meta(a)
            r = {"asset": a, "sym": sym, "ltv": v & 0xFFFF, "lt": (v >> 16) & 0xFFFF, "bonus": (v >> 32) & 0xFFFF,
                 "active": bool(v >> 56 & 1), "frozen": bool(v >> 57 & 1)}
            if out.get("oracle"):
                src = as_addr(try_call(c, out["oracle"], "getSourceOfAsset(address)", pad(a)))
                r["source"] = feed(c, src)
            res.append(r)
    out["reserves"] = res
    return out


def lif(lltv):
    return min(1.15, 1 / (0.3 * lltv / 1e18 + 0.7))


def morpho_market(c, mid):
    p = words(c.call(MORPHO, S("idToMarketParams(bytes32)") + mid[2:]))
    loan, coll, orc, irm, lltv = addr(p[0]), addr(p[1]), addr(p[2]), addr(p[3]), int(p[4], 16)
    m = words(c.call(MORPHO, S("market(bytes32)") + mid[2:]))
    ld, ls = c.tok_meta(loan)
    cd, cs = c.tok_meta(coll)
    o = {"id": mid, "loan": loan, "loan_sym": ls, "coll": coll, "coll_sym": cs, "lltv": lltv / 1e18, "lif": lif(lltv),
         "supply_now": int(m[0], 16) / 10 ** ld, "borrow_now": int(m[2], 16) / 10 ** ld,
         "oracle": {"addr": orc, "code": codesize(c, orc)}}
    for k in ("BASE_FEED_1()", "BASE_FEED_2()", "QUOTE_FEED_1()", "QUOTE_FEED_2()", "BASE_VAULT()", "QUOTE_VAULT()"):
        a = as_addr(try_call(c, orc, k))
        if a and a != "0x" + "0" * 40:
            o["oracle"][k[:-2]] = feed(c, a) if "FEED" in k else {"addr": a, "sym": c.tok_meta(a)[1]}
    if len(o["oracle"]) == 2:                           # не MorphoChainlinkOracleV2 — хотя бы имя/цена
        o["oracle"]["self"] = feed(c, orc)
    return o


def atlas_activity(c, hd, lo, weeks=53, win=9999):
    out = []
    step = (hd - lo) // weeks
    for i in range(weeks + 1):
        b = min(hd - win, lo + i * step)
        try:
            lg = c.rpc("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(b + win), "address": ATLAS}],
                       nodes=[u for u, _ in c.log_nodes], tries=6, timeout=60)
            n = len(lg)
            topics = defaultdict(int)
            for x in lg:
                topics[x["topics"][0][:10] if x["topics"] else "-"] += 1
        except Exception as e:                          # noqa: BLE001
            n, topics = None, {"err": str(e)[:60]}
        out.append({"block": b, "ts": c.ts(b), "logs": n, "topics": dict(topics)})
        c.log(f"atlas {i}/{weeks}: блок {b:,} ({time.strftime('%F', time.gmtime(out[-1]['ts']))}) логов {n}")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chains", required=True)
    ap.add_argument("--events", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--nodes", default="sentio,stakely,publicnode,drpc",
                    help="подстроки URL узлов; hypurrscan (IPv6 без ответа — висит connect) и rpc.hyperliquid.xyz (SYN без ответа) — вон")
    ap.add_argument("--min-debt", type=float, default=1000, help="рынки Morpho с долгом событий ≥ $ за год")
    a = ap.parse_args()
    cfg = json.load(open(a.chains))["999"]

    def log(m):
        print(f"[{time.strftime('%H:%M:%S', time.gmtime())}Z] {m}", file=sys.stderr, flush=True)
    c = Chain(999, cfg, log)
    keep = a.nodes.split(",")
    c.call_nodes = [u for u in c.call_nodes if any(k in u for k in keep)]
    log(f"узлы: {c.call_nodes}")
    d = json.load(gzip.open(a.events))
    ev = d["events"]
    res = {"generated": time.strftime("%F %T UTC", time.gmtime()), "head": c.head()}

    pools = sorted({e["emitter"] for e in ev if e["protocol"] == "aave"})
    res["aave"] = []
    for p in pools:
        log(f"aave пул {p}")
        res["aave"].append(aave_pool(c, p))

    mdebt = defaultdict(float)
    for e in ev:
        if e["protocol"] == "morpho" and e["emitter"] == MORPHO:
            mdebt[e["market"]] += e.get("debt_usd") or 0
    mids = [m for m, v in sorted(mdebt.items(), key=lambda kv: -kv[1]) if v >= a.min_debt]
    log(f"morpho рынков с долгом событий ≥ ${a.min_debt:,.0f}: {len(mids)} из {len(mdebt)}")
    res["morpho"] = []
    for i, m in enumerate(mids):
        try:
            o = morpho_market(c, m)
            o["events_debt_usd"] = mdebt[m]
            res["morpho"].append(o)
        except Exception as e:                          # noqa: BLE001
            res["morpho"].append({"id": m, "error": str(e)[:100]})
        if i % 10 == 0:
            log(f"morpho {i}/{len(mids)}")

    res["atlas"] = {"addr": ATLAS, "code": codesize(c, ATLAS),
                    "weekly": atlas_activity(c, res["head"], d["lo"])}
    json.dump(res, open(a.out, "w"), indent=1)

    # stdout — короткая сводка (уходит в TG)
    print(f"H1 HyperEVM census {res['generated']}, head {res['head']:,}")
    for p in res["aave"]:
        print(f"aave {p['pool'][:10]} id={p.get('market_id')} резервов {len(p['reserves'])}")
        for r in p["reserves"]:
            s = r.get("source") or {}
            print(f"   {r['sym']:<10} LT {r['lt']/100:5.1f}% бонус {(r['bonus']-10000)/100 if r['bonus'] else 0:5.2f}%  "
                  f"источник {s.get('addr', '-')[:10]} «{s.get('description')}»")
    print(f"morpho рынков {len(res['morpho'])}:")
    for o in res["morpho"][:25]:
        if "error" in o:
            print("   ошибка", o["id"][:10], o["error"])
            continue
        f = [v.get("description") or v.get("sym") or v.get("addr", "")[:10]
             for k, v in o["oracle"].items() if isinstance(v, dict)]
        print(f"   {o['coll_sym']}/{o['loan_sym']} lltv {o['lltv']:.3f} LIF {o['lif']:.4f} долг сейчас {o['borrow_now']:,.0f} "
              f"событий ${o['events_debt_usd']:,.0f} оракул {f}")
    w = res["atlas"]["weekly"]
    print(f"atlas код {res['atlas']['code']} Б; логов по неделям:",
          " ".join(f"{time.strftime('%m.%d', time.gmtime(x['ts']))}:{x['logs']}" for x in w))


if __name__ == "__main__":
    main()
