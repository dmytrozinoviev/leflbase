#!/usr/bin/env python3
"""G1 — перепись рынков сети (K1 оракул/OEV, K3 доступ, R5 адаптер): Aave-пулы (+форки), Morpho, Euler v2, Comet,
Curvance (Monad, вне скана — его событий ms_scan не декодирует).

  • Aave-пул (каждый эмиттер LiquidationCall за год): провайдер → marketId → оракул; по резерву LT/бонус/заморожен и
    дерево источника цены до агрегатора (typeAndVersion: DualAggregator = Chainlink SVR, OCR2 = обычный Chainlink;
    Pyth/API3/RedStone/Chronicle — по признакам);
  • Morpho (рынки с долгом событий ≥ --min-debt за год): параметры, LIF, долг сейчас, фиды оракула;
  • Euler v2 / Comet — имя, актив, оракул (коротко);
  • Curvance: реестр → менеджеры → токены (долг сейчас) и перепись topic0 их логов за --days сут с именами событий
    (openchain) — найти событие ликвидации и сколько их.

    python g1_census.py --chains ../chains.json --chain 143 --events ../out/143.fixed.json.gz --out @DIR@/g1.json
"""
import argparse
import gzip
import json
import time
import urllib.request
from collections import Counter, defaultdict

from p2lib import NET, ZERO, S, addr, chain, h1, label, log, kind, words


def euler_vault(c, v):
    o = {"vault": v, "name": h1.as_str(h1.try_call(c, v, "name()"))}
    a = h1.as_addr(h1.try_call(c, v, "asset()"))
    o["asset"], o["asset_sym"] = a, (c.tok_meta(a)[1] if a else None)
    o["oracle"] = h1.as_addr(h1.try_call(c, v, "oracle()"))
    r = h1.try_call(c, v, "totalBorrows()")
    o["borrows_raw"] = int(r[:66], 16) if isinstance(r, str) and r.startswith("0x") and len(r) >= 66 else None
    return o


def topic_names(topics):
    out = {}
    for i in range(0, len(topics), 20):
        q = ",".join(topics[i:i + 20])
        try:
            d = json.loads(urllib.request.urlopen(urllib.request.Request(
                f"https://api.openchain.xyz/signature-database/v1/lookup?event={q}&filter=true",
                headers={"User-Agent": "radar-research"}), timeout=30).read())
            for t, v in (d.get("result", {}).get("event") or {}).items():
                if v:
                    out[t] = v[0]["name"]
        except Exception as e:                          # noqa: BLE001
            log(f"openchain: {str(e)[:60]}")
    return out


def curvance(c, reg, days):
    o = {"registry": reg}
    r = h1.try_call(c, reg, "marketManagers()")
    mgrs = []
    if isinstance(r, str) and r.startswith("0x") and len(r) > 130:
        w = words(r)
        mgrs = [addr(x) for x in w[2:2 + int(w[1], 16)]]
    o["managers"] = []
    toks = []
    for m in mgrs:
        mm = {"addr": m}
        r = h1.try_call(c, m, "queryTokensListed()")
        ts = []
        if isinstance(r, str) and r.startswith("0x") and len(r) > 130:
            w = words(r)
            ts = [addr(x) for x in w[2:2 + int(w[1], 16)]]
        mm["tokens"] = []
        for t in ts:
            a = h1.as_addr(h1.try_call(c, t, "asset()"))
            dec, sym = c.tok_meta(a) if a else (18, "?")
            r = h1.try_call(c, t, "marketOutstandingDebt()")
            debt = int(r[:66], 16) / 10 ** dec if isinstance(r, str) and r.startswith("0x") and len(r) >= 66 else None
            mm["tokens"].append({"addr": t, "symbol": c.tok_meta(t)[1], "asset": a, "asset_sym": sym, "debt": debt})
            toks.append(t)
        for k in ("oracleManager()", "centralRegistry()", "liquidationManager()", "dynamicLiquidationFee()"):
            x = h1.as_addr(h1.try_call(c, m, k))
            if x and x != ZERO:
                mm[k[:-2]] = x
        o["managers"].append(mm)
    for k in ("oracleManager()", "protocolMessagingHub()", "daoAddress()"):
        x = h1.as_addr(h1.try_call(c, reg, k))
        if x and x != ZERO:
            o[k[:-2]] = x
    # перепись topic0 логов менеджеров и токенов
    hd = c.head()
    lo = hd - int(days * 86400 / c.bt)
    cnt, per = Counter(), defaultdict(Counter)
    win = min(w for _, w in c.log_nodes)
    for b in range(lo, hd, win):
        try:
            lg = c.rpc("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(min(hd, b + win - 1)), "address": mgrs + toks}],
                       nodes=[u for u, _ in c.log_nodes], tries=8, timeout=60)
        except Exception as e:                          # noqa: BLE001
            log(f"curvance logs {b:,}: {str(e)[:60]}")
            continue
        for x in lg:
            t = x["topics"][0] if x["topics"] else "-"
            cnt[t] += 1
            per[t][x["address"].lower()] += 1
    names = topic_names([t for t in cnt if t != "-"])
    o["topics"] = [{"topic": t, "name": names.get(t), "n": n, "by": dict(per[t].most_common(5))} for t, n in cnt.most_common()]
    o["topic_window"] = {"lo": lo, "hi": hd, "days": days}
    return o


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chains", required=True)
    ap.add_argument("--chain", type=int, required=True)
    ap.add_argument("--events", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--min-debt", type=float, default=1000)
    ap.add_argument("--curvance-days", type=float, default=7)
    a = ap.parse_args()
    c = chain(a.chains, a.chain)
    net = NET[a.chain]
    ev = json.load(gzip.open(a.events))["events"]
    res = {"generated": time.strftime("%F %T UTC", time.gmtime()), "chain": a.chain, "head": c.head()}

    by_em = Counter((e["protocol"], e["emitter"]) for e in ev)
    res["aave"] = []
    for (p, em), n in by_em.most_common():
        if p != "aave":
            continue
        log(f"aave пул {em} ({n} событий)")
        o = h1.aave_pool(c, em)
        o["events"] = n
        res["aave"].append(o)

    res["morpho"] = []
    if net["morpho"]:
        md = defaultdict(float)
        for e in ev:
            if e["protocol"] == "morpho" and e["emitter"] == net["morpho"]:
                md[e.get("market")] += e.get("debt_usd") or 0
        mids = [m for m, v in sorted(md.items(), key=lambda kv: -kv[1]) if v >= a.min_debt and str(m).startswith("0x") and len(m) == 66]
        if not mids:
            mids = morpho_ids_from_logs(c, net["morpho"], ev, a.min_debt)
        log(f"morpho рынков: {len(mids)}")
        for m in mids:
            try:
                o = h1.morpho_market(c, m)
                o["events_debt_usd"] = md.get(m)
                res["morpho"].append(o)
            except Exception as e:                      # noqa: BLE001
                res["morpho"].append({"id": m, "error": str(e)[:100]})

    res["euler"] = [euler_vault(c, em) for (p, em), n in by_em.items() if p == "euler_v2"]
    res["comet"] = [{"addr": em, "events": n, "base": c.tok_meta(h1.as_addr(h1.try_call(c, em, "baseToken()")) or ZERO)[1]}
                    for (p, em), n in by_em.items() if p == "comet"]
    if net.get("curvance_registry"):
        log("curvance")
        res["curvance"] = curvance(c, net["curvance_registry"], a.curvance_days)
    json.dump(res, open(a.out, "w"), indent=1, default=str)

    # ── сводка (stdout → TG) ──
    print(f"G1 перепись {net['name']} ({a.chain}), {res['generated']}, head {res['head']:,}")
    for p in res["aave"]:
        ks = Counter(kind(r.get("source")) for r in p["reserves"] if r["lt"] and not r["frozen"])
        print(f"\nAave-пул {p['pool']} id={p.get('market_id')!r} событий {p['events']} оракул {p.get('oracle')} "
              f"резервов {len(p['reserves'])}; источники живых залогов: {dict(ks)}")
        for r in p["reserves"][:20]:
            fl = "заморожен" if r["frozen"] else ("" if r["active"] else "неактивен")
            print(f"   {r['sym'][:14]:<14} LT {r['lt'] / 100:5.1f}% бонус {(r['bonus'] - 10000) / 100 if r['bonus'] else 0:5.2f}% "
                  f"{fl:9} {label(r.get('source'))[:110]}")
        if len(p["reserves"]) > 20:
            print(f"   … ещё {len(p['reserves']) - 20} резервов")
    if res["morpho"]:
        print(f"\nMorpho {net['morpho']}: рынков с долгом событий ≥ ${a.min_debt:,.0f}: {len(res['morpho'])}")
        for o in res["morpho"]:
            if "error" in o:
                print(f"   {o['id'][:10]} ошибка {o['error']}")
                continue
            fs = [label(v) for k, v in o["oracle"].items() if isinstance(v, dict) and "addr" in v]
            print(f"   {o['coll_sym']}/{o['loan_sym']} LLTV {o['lltv']:.3f} LIF {o['lif']:.3f} долг сейчас {o['borrow_now']:,.0f} "
                  f"событий ${o.get('events_debt_usd') or 0:,.0f}; оракул {'; '.join(fs)[:150]}")
    for v in res["euler"]:
        print(f"Euler {v['vault'][:10]} «{v['name']}» {v['asset_sym']} оракул {v['oracle']}")
    for v in res["comet"]:
        print(f"Comet {v['addr'][:10]} база {v['base']} событий {v['events']}")
    cv = res.get("curvance")
    if cv:
        print(f"\nCurvance реестр {cv['registry'][:10]}: менеджеров {len(cv['managers'])}")
        for m in cv["managers"]:
            tot = [t for t in m["tokens"] if t["debt"]]
            print(f"  менеджер {m['addr'][:10]} токенов {len(m['tokens'])}, с долгом: "
                  + ", ".join(f"{t['asset_sym']} {t['debt']:,.0f}" for t in tot)
                  + f"; {', '.join(f'{k}={v[:10]}' for k, v in m.items() if k not in ('addr', 'tokens'))}")
        print(f"  события за {cv['topic_window']['days']:.0f} сут (topic0 → имя → число):")
        for t in cv["topics"][:25]:
            print(f"    {t['topic'][:10]} {str(t['name'])[:70]:<70} {t['n']}")


def morpho_ids_from_logs(c, morpho, ev, min_debt):
    """id рынков Morpho по tx событий скана (Liquidate: topic1 = id)."""
    from ms_scan import PROTOCOLS
    lt = [t for t, p in PROTOCOLS.items() if p == "morpho"][0]
    md = defaultdict(float)
    for e in ev:
        if e["protocol"] != "morpho" or e["emitter"] != morpho:
            continue
        try:
            r = c.rpc("eth_getTransactionReceipt", [e["tx"]], nonnull=True)
        except Exception:                               # noqa: BLE001
            continue
        for x in r["logs"]:
            if x["address"].lower() == morpho and x["topics"] and x["topics"][0] == lt and int(x["logIndex"], 16) == e["log_index"]:
                md[x["topics"][1]] += e.get("debt_usd") or 0
    return [m for m, v in sorted(md.items(), key=lambda kv: -kv[1]) if v >= min_debt]


if __name__ == "__main__":
    main()
