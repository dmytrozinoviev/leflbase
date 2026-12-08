#!/usr/bin/env python3
"""H2 — премия HyperEVM «по протоколу» (долг × (бонус − 1)) и экономика гонки (README §2.4, §5).

Бонусы — из H1 (Aave-форки: бонус резерва залога; Morpho: LIF рынка; рынок без H1 → медианный LIF). Цена DefiLlama
нужна только для долга (стейблы/HYPE/BTC/ETH — надёжно). Плюс по H3: комиссия победителя + реверты проигравших
в N…N+2 против премии тех же событий.

    python h2_protocol_premium.py data/999.json.gz data/runs/hyperevm_h1_*/h1_census.json data/runs/hyperevm_h3_*/h3_ordering.json.gz
"""
import gzip
import json
import statistics as st
import sys
import time
from collections import defaultdict

ev = json.load(gzip.open(sys.argv[1]))["events"]
h1 = json.load(open(sys.argv[2]))
h3 = json.load(gzip.open(sys.argv[3]))
NAMES = {p["pool"]: p.get("market_id") for p in h1["aave"]}
NAMES["0x68e37de8d93d3496ae143f2e900490f6280c57cd"] = "Morpho"
bonus = {(p["pool"], r["asset"]): r["bonus"] / 1e4 - 1 for p in h1["aave"] for r in p["reserves"] if r["bonus"]}
lif = {m["id"]: m["lif"] - 1 for m in h1["morpho"] if "lif" in m}
lif_med = st.median(lif.values())
px = [e["fee_usd"] / e["fee_native"] for e in ev if e.get("fee_native") and e.get("fee_usd")]


def prem(e):
    d = e.get("debt_usd") or 0
    if e["protocol"] == "morpho":
        return d * lif.get(e.get("market"), lif_med)
    b = bonus.get((e["emitter"], e.get("coll")))
    return d * b if b is not None else (e.get("premium_usd") or 0)


for e in ev:
    e["prem_proto"] = prem(e)

print(f"H2 премия по протоколу (долг × бонус), HyperEVM 365 сут; цена HYPE по комиссиям p50 ${st.median(px):.1f}")
rows = defaultdict(lambda: defaultdict(float))
for e in ev:
    if e.get("segment") == "dust":
        continue
    k = NAMES.get(e["emitter"], e["emitter"][:10])
    m = time.strftime("%Y-%m", time.gmtime(e["ts"]))
    rows[k][(m, e["segment"])] += e["prem_proto"]
for k, r in sorted(rows.items(), key=lambda kv: -sum(kv[1].values())):
    tot = sum(r.values())
    if tot < 1000:
        continue
    seg = defaultdict(float)
    for (m, s), v in r.items():
        seg[s] += v
    print(f"\n{k}: год ${tot:,.0f} — open ${seg['open']:,.0f}, atlas ${seg['atlas']:,.0f}, oracle_in_tx ${seg['oracle_in_tx']:,.0f}")
    for m in sorted({m for m, _ in r}):
        t = sum(v for (mm, s), v in r.items() if mm == m)
        o = r.get((m, "open"), 0) + r.get((m, "oracle_in_tx"), 0)
        print(f"   {m}  всего ${t:>10,.0f}  открыто ${o:>10,.0f}")

# экономика гонки по событиям H3
byt = {e["tx"]: e for e in ev}
hp = st.median(px)
print("\nЭкономика гонки (события H3): премия по протоколу vs комиссия победителя и реверты проигравших в N…N+2")
for lab, f in (("крах 10–11.10.2025", lambda r: 1760054400 <= r["ts"] < 1760227200),
               ("прочие до 02.2026", lambda r: not 1760054400 <= r["ts"] < 1760227200 and r["ts"] < 1769904000),
               ("с 02.2026", lambda r: r["ts"] >= 1769904000)):
    R = [r for r in h3 if "error" not in r and f(r)]
    P = sum(byt[r["tx"]]["prem_proto"] for r in R)
    W = sum(byt[r["tx"]].get("fee_usd") or 0 for r in R)
    L = sum(x["fee_native"] for r in R for x in r["competitors"] if x["status"] == 0) * hp
    nrev = [sum(1 for x in r["competitors"] if x["status"] == 0) for r in R]
    print(f"  [{lab}] событий {len(R)}: премия ${P:,.0f}; газ победителей ${W:,.0f} ({W / P:.1%}); реверты проигравших "
          f"${L:,.0f} ({L / P:.1%}); ревертов на событие p50 {st.median(nrev)}, max {max(nrev)}")
json.dump({e["tx"]: e["prem_proto"] for e in ev}, gzip.open("data/h2_prem_proto.json.gz", "wt"))
