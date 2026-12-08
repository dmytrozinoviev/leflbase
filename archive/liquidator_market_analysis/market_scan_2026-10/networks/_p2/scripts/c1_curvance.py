#!/usr/bin/env python3
"""C1 — Curvance (Monad) за --days: ликвидации, которых ms_scan не видит (свои события).

Разбор tx 11.10 (0x4fa05fb1…): флеш Morpho → погашение в cToken долга (лог 0x21afd5f3, слово 0 = погашено,
слово 2 = ликвидатор) → `Liquidated(uint256 shares, address liquidator, address account)` на cToken залога →
redeem базового актива → своп → прибыль на EOA. Капитал не нужен.

Премия события = залог (shares → активы по convertToAssets на latest) × цена − погашенный долг × цена (DefiLlama на
час события). Плюс: ликвидатор, индекс в блоке, газ; кто побеждает; по месяцам; 90 сут.

    python c1_curvance.py --chains ../chains.json --g1 out_143/g1.json --days 365 --out @DIR@/c1.json.gz
"""
import argparse
import gzip
import json
import time
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

from p2lib import S, addr, chain, h1, log, pad, words

LIQ = "0x6ee556dbce23a24ad3b539ee42191a2dd262b16ecb4d0ef20dbeb4bb5a9a2383"
REPAY = "0x21afd5f3"                                    # префикс topic0 погашения на cToken долга


def llama_hist(llama, keys_ts):
    """{(токен, час)} → цена; по часу пачками."""
    px = {}
    by = defaultdict(set)
    for t, h in keys_ts:
        by[h].add(t)
    for h, toks in by.items():
        ks = ",".join(f"{llama}:{t}" for t in toks)
        try:
            d = json.loads(urllib.request.urlopen(urllib.request.Request(
                f"https://coins.llama.fi/prices/historical/{h}/{ks}?searchWidth=4h",
                headers={"User-Agent": "radar-research"}), timeout=30).read())["coins"]
            for k, v in d.items():
                px[(k.split(":")[1].lower(), h)] = v["price"]
        except Exception as e:                          # noqa: BLE001
            log(f"llama {h}: {str(e)[:60]}")
    return px


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chains", required=True)
    ap.add_argument("--g1", required=True)
    ap.add_argument("--days", type=float, default=365)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    c = chain(a.chains, 143)
    g = json.load(open(a.g1))["curvance"]
    toks = {t["addr"]: t for m in g["managers"] for t in m["tokens"]}
    ad = sorted(toks)
    hd = c.head()
    lo = max(1, hd - int(a.days * 86400 / c.bt))
    win = min(w for _, w in c.log_nodes)
    rng = list(range(lo, hd + 1, win))
    log(f"Curvance: токенов {len(ad)}, блоки {lo:,}…{hd:,}, окон {len(rng)}")
    done = [0]

    def one(b):
        r = c.rpc("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(min(hd, b + win - 1)), "address": ad, "topics": [LIQ]}],
                  nodes=[u for u, _ in c.log_nodes], tries=12, timeout=60)
        done[0] += 1
        if done[0] % 500 == 0:
            log(f"getLogs {done[0]}/{len(rng)}")
        return r
    logs = []
    with ThreadPoolExecutor(4) as ex:
        for r in ex.map(one, rng):
            logs += r
    log(f"Liquidated: {len(logs)}")

    meta = {}

    def tmeta(t):
        if t not in meta:
            und = h1.as_addr(h1.try_call(c, t, "asset()"))
            dec, sym = c.tok_meta(und) if und else (18, "?")
            r = h1.try_call(c, t, "convertToAssets(uint256)", pad(hex(10 ** 18)))
            rate = int(r[:66], 16) / 1e18 if isinstance(r, str) and r.startswith("0x") and len(r) >= 66 else 1.0
            sdec = c.tok_meta(t)[0]
            meta[t] = {"und": und, "dec": dec, "sym": sym, "rate": rate, "sdec": sdec}
        return meta[t]

    def ev(x):
        w = words(x["data"])
        coll_t = x["address"].lower()
        o = {"tx": x["transactionHash"], "block": int(x["blockNumber"], 16), "idx": int(x["transactionIndex"], 16),
             "coll_t": coll_t, "shares": int(w[0], 16), "liquidator": addr(w[1]), "account": addr(w[2])}
        try:
            rc = c.rpc("eth_getTransactionReceipt", [o["tx"]], nonnull=True)
            tx = c.rpc("eth_getTransactionByHash", [o["tx"]], nonnull=True)
            o["ts"] = c.ts(o["block"])
        except Exception as e:                          # noqa: BLE001
            o["error"] = str(e)[:80]
            return o
        rep = [l for l in rc["logs"] if l["topics"] and l["topics"][0].startswith(REPAY) and l["address"].lower() in toks]
        if rep:
            o["debt_t"], o["repaid"] = rep[0]["address"].lower(), int(words(rep[0]["data"])[0], 16)
        o.update({"from": tx["from"].lower(), "to": (tx.get("to") or "").lower(), "gas": int(rc["gasUsed"], 16),
                  "egp": int(rc.get("effectiveGasPrice") or "0x0", 16), "n_liq_in_tx": sum(
                      1 for l in rc["logs"] if l["topics"] and l["topics"][0] == LIQ)})
        return o
    with ThreadPoolExecutor(6) as ex:
        rows = list(ex.map(ev, logs))
    for o in rows:
        if "error" in o:
            continue
        mc = tmeta(o["coll_t"])
        o["coll_sym"], o["coll_und"] = mc["sym"], mc["und"]
        o["coll_amt"] = o["shares"] / 10 ** mc["sdec"] * mc["rate"]
        if o.get("debt_t"):
            md = tmeta(o["debt_t"])
            o["debt_sym"], o["debt_und"], o["debt_amt"] = md["sym"], md["und"], o["repaid"] / 10 ** md["dec"]
    keys = set()
    for o in rows:
        if "ts" in o:
            h = o["ts"] // 3600 * 3600
            for k in ("coll_und", "debt_und"):
                if o.get(k):
                    keys.add((o[k], h))
    px = llama_hist("monad", keys)
    for o in rows:
        if "ts" not in o or not o.get("debt_und"):
            continue
        h = o["ts"] // 3600 * 3600
        pc, pd = px.get((o["coll_und"], h)), px.get((o["debt_und"], h))
        if pc is not None and pd is not None:
            o["coll_usd"], o["debt_usd"] = o["coll_amt"] * pc, o["debt_amt"] * pd
            o["premium_usd"] = o["coll_usd"] - o["debt_usd"]
    json.dump({"generated": time.strftime("%F %T UTC", time.gmtime()), "lo": lo, "hi": hd, "rows": rows}, gzip.open(a.out, "wt"))

    ok = [o for o in rows if o.get("premium_usd") is not None]
    sus = [o for o in ok if not (-0.25 <= o["premium_usd"] / max(1, o["debt_usd"]) <= 0.5)]
    ok = [o for o in ok if o not in sus]
    q90 = hd - int(90 * 86400 / c.bt)
    print(f"C1 Curvance (Monad) за {a.days:.0f} сут: Liquidated {len(rows)}, с оценкой $ {len(ok)} "
          f"(подозрительных {len(sus)}, без цены {len(rows) - len(ok) - len(sus)})")
    P = sum(o["premium_usd"] for o in ok)
    P90 = sum(o["premium_usd"] for o in ok if o["block"] >= q90)
    print(f"премия: всего ${P:,.0f}; 90 сут ${P90:,.0f} (≈ ${P90 / 3:,.0f}/мес); долг погашен ${sum(o['debt_usd'] for o in ok):,.0f}")
    bm = defaultdict(float)
    for o in ok:
        bm[time.strftime("%Y-%m", time.gmtime(o["ts"]))] += o["premium_usd"]
    print("по месяцам: " + ", ".join(f"{k} ${v:,.0f}" for k, v in sorted(bm.items())))
    bd = defaultdict(float)
    for o in ok:
        bd[time.strftime("%Y-%m-%d", time.gmtime(o["ts"]))] += o["premium_usd"]
    print(f"дней с премией {len(bd)}; топ-5: " + ", ".join(f"{k} ${v:,.0f}" for k, v in sorted(bd.items(), key=lambda kv: -kv[1])[:5]))
    w = Counter()
    for o in ok:
        w[o["liquidator"]] += o["premium_usd"]
    print("победители: " + ", ".join(f"{x[:10]} ${v:,.0f} ({v / max(1, P):.0%})" for x, v in w.most_common(8)))
    pr = Counter()
    for o in ok:
        pr[f"{o['coll_sym']}/{o.get('debt_sym')}"] += o["premium_usd"]
    print("пары: " + ", ".join(f"{k} ${v:,.0f}" for k, v in pr.most_common(8)))
    xs = sorted(o["premium_usd"] for o in ok)
    cut = [(-1e9, 10), (10, 100), (100, 1000), (1000, 1e4), (1e4, 1e9)]
    print("призы: " + ", ".join(f"[{lo_:,.0f}–{hi_:,.0f}) n={sum(1 for x in xs if lo_ <= x < hi_)} ${sum(x for x in xs if lo_ <= x < hi_):,.0f}"
                                 for lo_, hi_ in cut))
    print(f"индекс в блоке p50 {sorted(o['idx'] for o in ok)[len(ok) // 2] if ok else '-'}; ликвидаций в одной tx p50 "
          f"{sorted(o['n_liq_in_tx'] for o in ok)[len(ok) // 2] if ok else '-'}")
    print("крупные:")
    for o in sorted(ok, key=lambda o: -o["premium_usd"])[:12]:
        print(f"  {time.strftime('%Y-%m-%d %H:%M', time.gmtime(o['ts']))} ${o['premium_usd']:>8,.0f} долг ${o['debt_usd']:>10,.0f} "
              f"{o['coll_sym']}/{o.get('debt_sym')} {o['liquidator'][:10]} idx {o['idx']}")


if __name__ == "__main__":
    main()
