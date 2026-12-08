#!/usr/bin/env python3
"""R1 класс блока (12.10; Polygon Aave, Base Moonwell): класс каждой ликвидации реплея — бэкран transmit Chainlink в том же блоке или нет.

Для каждого события из runs/r1_polygon_aave_*/replay.json.gz берёт блок N целиком и ищет ближайшую tx перед победителем
с селектором OCR2 `transmit` (0xb1dc65a4) / OCR1 (0xc9807539) / forwarder `forward` (0x6fadcf72). Печатает: доля премии
за бэкраном, разрыв индексов transmit → победитель, совпадает ли цена газа победителя с ценой transmit (бэкран по цене
газа), сколько ревертов между transmit и победителем, адрес transmit (агрегатор).

    python ms_r1_poly_cls.py [run_dir] [chain] [chains.json] [url,url]   # по умолчанию последний r1_polygon_aave_*, 137,
                                                                       # chains_u.json, узлы Tenderly
"""
import glob
import gzip
import json
import statistics as st
import sys
from collections import Counter, defaultdict

sys.path.insert(0, "/home/ubuntu/research/ms")
from ms_scan import Chain  # noqa: E402

SEL = {"0xb1dc65a4": "ocr2", "0xc9807539": "ocr1", "0x6fadcf72": "fwd"}
CH = sys.argv[2] if len(sys.argv) > 2 else "137"
cfg = json.load(open(sys.argv[3] if len(sys.argv) > 3 else "/home/ubuntu/research/ms/chains_u.json"))[CH]
c = Chain(int(CH), cfg, lambda m: None)
c.call_nodes = sys.argv[4].split(",") if len(sys.argv) > 4 else [n["url"] for n in cfg["nodes"] if "tenderly" in n["url"]]
c.gap = 0.3

run = sys.argv[1] if len(sys.argv) > 1 else sorted(glob.glob("/home/ubuntu/research/runs/r1_polygon_aave_*"))[-1]
rows = [o for o in json.load(gzip.open(run + "/replay.json.gz"))["rows"] if "error" not in o]

agg = defaultdict(lambda: [0, 0.0])
gaps, same_gp, agg_to, out = [], [], Counter(), []
prev = Counter()                                       # что стоит прямо перед победителем: (to, селектор) → премия
for o in rows:
    blk = c.rpc("eth_getBlockByNumber", [hex(o["block"]), True], nonnull=True)
    txs = blk["transactions"]
    win = txs[o["idx"]]
    tr = [t for t in txs[:o["idx"]] if (t.get("input") or "")[:10] in SEL]
    if o["idx"] > 0:
        p = txs[o["idx"] - 1]
        prev[((p.get("to") or "")[:10], (p.get("input") or "")[:10])] += o["pp"]
    if o["dblk"] != 0:
        k = f"Δ{o['dblk']}"
    elif tr:
        k = "Δ0 после transmit в том же блоке"
    else:
        k = "Δ0 без transmit перед победителем"
    a = agg[k]
    a[0] += 1
    a[1] += o["pp"]
    rec = {"tx": o["tx"], "block": o["block"], "pp": o["pp"], "cls": k, "idx": o["idx"], "ntx": len(txs)}
    if tr:
        t = tr[-1]
        ti = int(t["transactionIndex"], 16)
        gp_t, gp_w = int(t["gasPrice"], 16), int(win["gasPrice"], 16)
        between = sum(1 for i in o.get("rev_idx", []) if ti < i < o["idx"])
        rec.update(t_idx=ti, gap=o["idx"] - ti, gp_t=gp_t, gp_w=gp_w, same_gp=gp_t == gp_w, rev_between=between,
                   agg=t["to"], n_transmit=len(tr))
        gaps.append(o["idx"] - ti)
        same_gp.append((gp_t == gp_w, o["pp"]))
        agg_to[t["to"][:10]] += o["pp"]
    out.append(rec)

P = sum(o["pp"] for o in rows)
print(f"{c.name} — класс ликвидаций реплея {run.rsplit('/', 1)[-1]}: событий {len(rows)}, премия ${P:,.0f}\n")
for k, (n, pp) in sorted(agg.items(), key=lambda kv: -kv[1][1]):
    print(f"  {k:36s} событий {n:4d}  премия ${pp:9,.0f}  {pp / P:6.1%}")
if gaps:
    print(f"\nразрыв индексов transmit → победитель: p10 {sorted(gaps)[len(gaps) // 10]}  p50 {st.median(gaps):.0f}"
          f"  p90 {sorted(gaps)[9 * len(gaps) // 10]}  =1: {sum(g == 1 for g in gaps)}/{len(gaps)}")
    pp_same = sum(pp for s, pp in same_gp if s)
    print(f"цена газа победителя = цене transmit: {sum(s for s, _ in same_gp)}/{len(same_gp)} событий,"
          f" {pp_same / sum(pp for _, pp in same_gp):.0%} премии")
    rb = [r["rev_between"] for r in out if "rev_between" in r]
    print(f"ревертов между transmit и победителем: p50 {st.median(rb):.0f}, max {max(rb)}")
    print("агрегаторы transmit (по премии):", ", ".join(f"{a} ${v:,.0f}" for a, v in agg_to.most_common(6)))
print("\nпрямо перед победителем (to, селектор) по премии:", ", ".join(f"{k[0]} {k[1]} ${v:,.0f}" for k, v in prev.most_common(8)))
print("\nкрупные:")
for r in sorted(out, key=lambda r: -r["pp"])[:15]:
    extra = (f"transmit idx {r['t_idx']} → win {r['idx']} (Δidx {r['gap']}), gp T {r['gp_t'] / 1e9:.1f} / W "
             f"{r['gp_w'] / 1e9:.1f} gwei, ревертов между {r['rev_between']}") if "t_idx" in r else f"win idx {r['idx']}"
    print(f"  ${r['pp']:7,.0f} {r['cls'][:12]:12s} {extra}  /{r['ntx']}")
json.dump(out, gzip.open(run + "/cls.json.gz", "wt"))
