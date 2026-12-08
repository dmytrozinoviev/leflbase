#!/usr/bin/env python3
"""A1 — перепись рынков Avalanche: пулы, оракулы, бонусы, признаки OEV (README §3, K1/K3/R5).

  • Aave V3 / V2 (эмиттеры LiquidationCall): провайдер → оракул; по резерву — LT, бонус, источник цены
    (getSourceOfAsset) → description, aggregator() → typeAndVersion (DualAggregator = Chainlink SVR), размер кода;
  • Compound-v2-форки (эмиттеры LiquidateBorrow с премией за год ≥ --min-year): cToken → comptroller → oracle,
    liquidationIncentiveMantissa, protocolSeizeShareMantissa (у cToken), getAllMarkets → symbol/underlying/CF,
    цена getUnderlyingPrice; у оракула — что удаётся (getFeed/feeds/aggregator);
  • Euler v2 — только vault: asset(), oracle(), name.
Только eth_call на latest (узел api.avax.network).

    python a1_census.py --chains ../../../data/chains.json --events ../data/43114.json.gz --a0 ../data/a0.json \
        --out ../data/a1_census.json > ../data/a1_census.txt
"""
import argparse
import gzip
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in ("../../../scripts", "../../hyperevm/scripts", "..", "../hyperevm"):    # локально / Hetzner ~/research/ms/avalanche
    sys.path.insert(0, os.path.join(HERE, _p))
from ms_scan import Chain, S, addr, pad, words  # noqa: E402
import h1_census as h1  # noqa: E402

ZERO = "0x" + "0" * 40


def u256(h):
    return int(h[:66], 16) if isinstance(h, str) and h.startswith("0x") and len(h) >= 66 else None


def feed(c, a, depth=0):
    d = h1.feed(c, a, depth)
    if not d:
        return d
    d["typeAndVersion"] = h1.as_str(h1.try_call(c, a, "typeAndVersion()"))
    ag = d.get("aggregator")
    if isinstance(ag, dict):
        ag["typeAndVersion"] = h1.as_str(h1.try_call(c, ag["addr"], "typeAndVersion()"))
        r = h1.try_call(c, ag["addr"], "latestRoundData()")
        if isinstance(r, str) and r.startswith("0x") and len(r) >= 2 + 64 * 5:
            ag["updatedAt"] = int(r[2 + 64 * 3:2 + 64 * 4], 16)
    # CAPO / адаптеры курса (sAVAX, ggAVAX …): источник базовой цены и курс
    for k in ("BASE_TO_USD_AGGREGATOR()", "RATIO_PROVIDER()", "ASSET_TO_USD_AGGREGATOR()"):
        r = h1.as_addr(h1.try_call(c, a, k))
        if r and r != ZERO:
            d[k[:-2]] = feed(c, r, depth + 1) if "AGGREGATOR" in k and depth < 2 else r
    return d


def aave_v2_pool(c, pool):
    out = {"pool": pool, "version": 2}
    prov = h1.as_addr(h1.try_call(c, pool, "getAddressesProvider()"))
    out["provider"] = prov
    out["oracle"] = h1.as_addr(h1.try_call(c, prov, "getPriceOracle()")) if prov else None
    rl = h1.try_call(c, pool, "getReservesList()")
    res = []
    if isinstance(rl, str) and rl.startswith("0x"):
        w = words(rl)
        for a in [addr(x) for x in w[2:2 + int(w[1], 16)]]:
            v = u256(h1.try_call(c, pool, "getConfiguration(address)", pad(a))) or 0
            dec, sym = c.tok_meta(a)
            r = {"asset": a, "sym": sym, "ltv": v & 0xFFFF, "lt": (v >> 16) & 0xFFFF, "bonus": (v >> 32) & 0xFFFF,
                 "active": bool(v >> 56 & 1), "frozen": bool(v >> 57 & 1)}
            if out["oracle"]:
                r["source"] = feed(c, h1.as_addr(h1.try_call(c, out["oracle"], "getSourceOfAsset(address)", pad(a))))
            res.append(r)
    out["reserves"] = res
    return out


def comp_v2(c, any_ctoken):
    comp = h1.as_addr(h1.try_call(c, any_ctoken, "comptroller()"))
    o = {"comptroller": comp, "code": h1.codesize(c, comp)}
    o["oracle"] = h1.as_addr(h1.try_call(c, comp, "oracle()"))
    o["incentive"] = (u256(h1.try_call(c, comp, "liquidationIncentiveMantissa()")) or 0) / 1e18
    o["close_factor"] = (u256(h1.try_call(c, comp, "closeFactorMantissa()")) or 0) / 1e18
    for k in ("liquidatorsWhitelistVerifier()", "liquidationWhitelist()", "admin()", "comptrollerImplementation()",
              "pauseGuardian()"):
        r = h1.as_addr(h1.try_call(c, comp, k))
        if r:
            o[k[:-2]] = r
    o["oracle_info"] = {"code": h1.codesize(c, o["oracle"]),
                        "typeAndVersion": h1.as_str(h1.try_call(c, o["oracle"], "typeAndVersion()"))}
    ml = h1.try_call(c, comp, "getAllMarkets()")
    mk = []
    if isinstance(ml, str) and ml.startswith("0x"):
        w = words(ml)
        for ct in [addr(x) for x in w[2:2 + int(w[1], 16)]]:
            m = {"ctoken": ct, "sym": c.tok_meta(ct)[1]}
            und = h1.as_addr(h1.try_call(c, ct, "underlying()"))
            m["underlying"] = und
            m["und_sym"] = c.tok_meta(und)[1] if und else "AVAX(native)"
            mw = h1.try_call(c, comp, "markets(address)", pad(ct))
            if isinstance(mw, str) and mw.startswith("0x") and len(mw) >= 130:
                m["listed"] = bool(int(mw[2:66], 16))
                m["cf"] = int(mw[66:130], 16) / 1e18
            m["seize_share"] = (u256(h1.try_call(c, ct, "protocolSeizeShareMantissa()")) or 0) / 1e18
            px = u256(h1.try_call(c, o["oracle"], "getUnderlyingPrice(address)", pad(ct)))
            m["price_raw"] = px
            m["borrows"] = u256(h1.try_call(c, ct, "totalBorrows()"))
            m["dec"] = c.tok_meta(und)[0] if und else 18
            if px and m["borrows"] is not None:
                m["borrows_usd"] = m["borrows"] * px / 1e36
            for k in ("getFeed(address)", "feeds(address)", "getPriceFeed(address)", "aggregators(address)"):
                f = h1.as_addr(h1.try_call(c, o["oracle"], k, pad(ct)))
                if not f or f == ZERO:
                    if und:
                        f = h1.as_addr(h1.try_call(c, o["oracle"], k, pad(und)))
                if f and f != ZERO:
                    m["feed"] = feed(c, f)
                    m["feed_via"] = k
                    break
            mk.append(m)
    o["markets"] = mk
    return o


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chains", required=True)
    ap.add_argument("--events", required=True)
    ap.add_argument("--a0", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--min-year", type=float, default=1000)
    a = ap.parse_args()
    cfg = json.load(open(a.chains))["43114"]

    def log(m):
        print(f"[{time.strftime('%H:%M:%S', time.gmtime())}Z] {m}", file=sys.stderr, flush=True)
    c = Chain(43114, cfg, log)
    # AV 08.11: AV_NODES (через запятую) — узлы вызовов вместо drpc/publicnode (общие с пробами ETH/BSC)
    c.call_nodes = os.environ["AV_NODES"].split(",") if os.environ.get("AV_NODES") else [u for u in c.call_nodes if "api.avax.network" in u or "publicnode" in u]
    rows = json.load(open(a.a0))["rows"]
    res = {"generated": time.strftime("%F %T UTC", time.gmtime()), "head": c.head(), "aave": [], "comp": [], "euler": []}
    for r in rows:
        if r["protocol"] != "aave":
            continue
        log(f"aave {r['emitter']}")
        p = h1.aave_pool(c, r["emitter"]) if h1.as_addr(h1.try_call(c, r["emitter"], "ADDRESSES_PROVIDER()")) \
            else aave_v2_pool(c, r["emitter"])
        if "version" not in p:
            p["version"] = 3
            for rr in p["reserves"]:     # перечитать источник с typeAndVersion
                if rr.get("source"):
                    rr["source"] = feed(c, rr["source"]["addr"])
        res["aave"].append(p)
    seen = set()
    for r in rows:
        if r["protocol"] != "compound_v2" or r["year"] < a.min_year:
            continue
        comp = h1.as_addr(h1.try_call(c, r["emitter"], "comptroller()"))
        if comp in seen:
            continue
        seen.add(comp)
        log(f"comp_v2 {r['emitter']} → comptroller {comp}")
        o = comp_v2(c, r["emitter"])
        o["year"] = sum(x["year"] for x in rows if x["protocol"] == "compound_v2"
                        and h1.as_addr(h1.try_call(c, x["emitter"], "comptroller()")) == comp)
        res["comp"].append(o)
    for r in rows:
        if r["protocol"] != "euler_v2" or r["year"] < a.min_year:
            continue
        v = r["emitter"]
        res["euler"].append({"vault": v, "name": h1.as_str(h1.try_call(c, v, "name()")),
                             "asset": h1.as_addr(h1.try_call(c, v, "asset()")),
                             "oracle": h1.as_addr(h1.try_call(c, v, "oracle()")), "year": r["year"]})
    json.dump(res, open(a.out, "w"), indent=1)

    print(f"A1 Avalanche census {res['generated']}, head {res['head']:,}")
    for p in res["aave"]:
        print(f"\nAave V{p['version']} {p['pool']} provider {p.get('provider')} oracle {p.get('oracle')}")
        for r in p["reserves"]:
            s = r.get("source") or {}
            ag = s.get("aggregator") or {}
            print(f"   {r['sym']:<9} LT {r['lt'] / 100:5.1f}% бонус {(r['bonus'] - 10000) / 100 if r['bonus'] else 0:5.2f}% "
                  f"{'FROZEN ' if r['frozen'] else ''}src {str(s.get('addr'))[:10]} «{s.get('description')}» "
                  f"tv=«{s.get('typeAndVersion')}» агр {str(ag.get('addr'))[:10]} «{ag.get('typeAndVersion')}» "
                  + (f"базовый «{(s.get('BASE_TO_USD_AGGREGATOR') or s.get('ASSET_TO_USD_AGGREGATOR') or {}).get('description')}»"
                     if isinstance(s.get('BASE_TO_USD_AGGREGATOR') or s.get('ASSET_TO_USD_AGGREGATOR'), dict) else ""))
    for o in res["comp"]:
        print(f"\nComp-v2 comptroller {o['comptroller']} (год ${o['year']:,.0f}) oracle {o['oracle']} "
              f"«{o['oracle_info'].get('typeAndVersion')}» код {o['oracle_info'].get('code')} Б; incentive {o['incentive']:.3f} "
              f"close {o['close_factor']:.2f}; " + ", ".join(f"{k}={o[k]}" for k in ("liquidatorsWhitelistVerifier",
                                                                                       "liquidationWhitelist", "admin") if k in o))
        for m in sorted(o["markets"], key=lambda m: -(m.get("borrows_usd") or 0)):
            f = m.get("feed") or {}
            ag = f.get("aggregator") or {}
            print(f"   {m['sym']:<10} {m['und_sym']:<12} CF {m.get('cf', 0):.2f} seize {m['seize_share']:.3f} "
                  f"долг ${(m.get('borrows_usd') or 0) / 1e6:7.2f}M  фид {str(f.get('addr'))[:10]} «{f.get('description')}» "
                  f"агр «{ag.get('typeAndVersion')}»")
    for e in res["euler"]:
        print(f"\nEuler {e['vault']} «{e['name']}» asset {e['asset']} oracle {e['oracle']} год ${e['year']:,.0f}")


if __name__ == "__main__":
    main()
