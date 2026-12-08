#!/usr/bin/env python3
"""A5 — выход из залога на Avalanche: сколько стоит продать изъятый залог сейчас (README §3, R4).

Залоги — резервы Aave V3 с LT > 0 (не замороженные) и рынки Benqi Core с CF > 0 (qiAVAX → WAVAX). Котировка
KyberSwap (агрегатор всех DEX Avalanche: LFJ, Uniswap V3, Pharaoh, Blackhole …) залог → USDC на $1k…$3M; цена
входа — DefiLlama current. Стоимость = 1 − выход / (кол-во × цена). Рядом — размер изъятого залога в событиях скана
(p50 / p90 / max). Это «сейчас»; в крах хуже (оценка снизу).

    python a5_exit.py --a1 a1_census.json --events ../out/43114.json.gz --out @DIR@/a5_exit.json
"""
import argparse
import gzip
import json
import time
import urllib.request
from collections import defaultdict

USDC = "0xb97ef9ef8734c71904d8002f8b6bc66dd9c48a6e"
WAVAX = "0xb31f66aa3c1e785363f0875a1b74e27b85fd66c7"
QIAVAX = "0x5c0401e81bc07ca70fad469b451682c0d747ef1c"
KYBER = "https://aggregator-api.kyberswap.com/avalanche/api/v1/routes?tokenIn={}&tokenOut={}&amountIn={}"
SIZES = (1e3, 1e4, 1e5, 5e5, 1e6, 3e6)
UA = {"User-Agent": "Mozilla/5.0 radar-research", "x-client-id": "radar-research"}
STABLE = ("USD", "DAI", "FRAX", "EURC", "GHO")


def get(url):
    return json.loads(urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30).read())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--a1", required=True)
    ap.add_argument("--events", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    a1 = json.load(open(a.a1))
    toks, dec = {}, {}
    for p in a1["aave"]:
        if p["pool"] != "0x794a61358d6845594f94dc1db02a252b5b4814ad":
            continue
        for r in p["reserves"]:
            if r["lt"] >= 100 and not r["frozen"]:
                toks.setdefault(r["asset"], r["sym"])
    for o in a1["comp"]:
        if o["comptroller"] != "0x486af39519b4dc9a7fccd318217352830e8ad9b4":
            continue
        for m in o["markets"]:
            if m.get("cf"):
                t = m["underlying"] or WAVAX
                toks.setdefault(t, m["und_sym"] if m["underlying"] else "WAVAX")
                dec[t] = m.get("dec", 18)
    ev = json.load(gzip.open(a.events))["events"]
    sz = defaultdict(list)
    for e in ev:
        t = WAVAX if e.get("market2") == QIAVAX else e.get("coll")
        if t in toks and e.get("coll_usd") and e.get("segment") == "open":
            sz[t].append(e["coll_usd"])
        elif e.get("market2") == QIAVAX and e.get("segment") == "open" and e.get("debt_usd"):
            sz[WAVAX].append(e["debt_usd"] * 1.1)          # «?» в скане: залог qiAVAX ≈ долг × 1.1
    keys = ",".join(f"avax:{t}" for t in toks)
    cg = get("https://coins.llama.fi/prices/current/" + keys)["coins"]
    px = {k.split(":")[1].lower(): v["price"] for k, v in cg.items()}
    for k, v in cg.items():
        dec.setdefault(k.split(":")[1].lower(), v.get("decimals", 18))
    out = {"generated": time.strftime("%F %T UTC", time.gmtime()), "tokens": []}
    print(f"A5 выход из залога Avalanche → USDC (KyberSwap), {out['generated']}")
    print(f"{'залог':<12}{'цена $':>10}  " + "".join(f"{'$' + format(s, ',.0f'):>12}" for s in SIZES)
          + "   изъято в событиях (open, год) p50/p90/max")
    for t, sym in sorted(toks.items(), key=lambda kv: -sum(sz.get(kv[0], [0]))):
        p = px.get(t)
        row = {"token": t, "sym": sym, "price": p, "quotes": {}}
        cells = []
        for s in SIZES:
            if not p or t == USDC:
                cells.append(f"{'—':>12}")
                continue
            amt = int(s / p * 10 ** dec.get(t, 18))
            try:
                d = get(KYBER.format(t, USDC, amt))["data"]["routeSummary"]
                outv = int(d["amountOut"]) / 1e6
                cost = 1 - outv / s
                row["quotes"][str(int(s))] = {"out_usd": outv, "cost": cost}
                cells.append(f"{cost:>11.1%} ")
            except Exception as e:                      # noqa: BLE001
                row["quotes"][str(int(s))] = {"error": str(e)[:80]}
                cells.append(f"{'нет':>12}")
            time.sleep(1.2)
        v = sorted(sz.get(t, []))
        q = (f"${v[len(v) // 2]:,.0f} / ${v[int(.9 * len(v))]:,.0f} / ${v[-1]:,.0f} (n={len(v)})") if v else "—"
        row["seized"] = {"n": len(v), "p50": v[len(v) // 2] if v else None, "p90": v[int(.9 * len(v))] if v else None,
                         "max": v[-1] if v else None}
        out["tokens"].append(row)
        print(f"{sym[:11]:<12}{(p or 0):>10.4g}  " + "".join(cells) + "   " + q, flush=True)
    json.dump(out, open(a.out, "w"), indent=1)


if __name__ == "__main__":
    main()
