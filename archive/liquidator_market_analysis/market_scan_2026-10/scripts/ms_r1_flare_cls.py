"""Flare: класс каждой ликвидации — бэкран FastUpdater в том же блоке / верх блока (время, проценты) / N+1; комиссии в $."""
import glob, gzip, json, sys, statistics as st
from collections import defaultdict, Counter
sys.path.insert(0, "/home/ubuntu/research/ms")
from ms_scan import Chain, S
cfg = json.load(open("/home/ubuntu/research/ms/chains.json"))["14"]
cfg["nodes"].append({"url": "https://flare.public-rpc.com", "head": 1})
c = Chain(14, cfg, lambda m: None)
c.call_nodes = ["https://rpc.ankr.com/flare", "https://flare.public-rpc.com"]; c.gap = 0.3
REG = "0xaD67FE66660Fb8dFE9d6b1b4240d8650e30F6019"
def name_addr(n):
    data = S("getContractAddressByName(string)") + "0" * 62 + "20" + hex(len(n))[2:].rjust(64, "0") + n.encode().hex().ljust(64, "0")
    return "0x" + c.rpc("eth_call", [{"to": REG, "data": data}, "latest"])[-40:]
FU = {name_addr("FastUpdater").lower(), name_addr("Submission").lower()}
print("FastUpdater/Submission =", FU, "submitAndPass", S("submitAndPass(bytes)"))
run = glob.glob("/home/ubuntu/research/runs/r1_flare_morpho2_*")[0]
d = json.load(gzip.open(run + "/replay.json.gz"))
ev = {e["tx"]: e for e in json.load(gzip.open("/home/ubuntu/research/ms/out/14.json.gz"))["events"]}
fl = [e["coll_usd"] / (int(e["coll_raw"]) / 1e18) for e in ev.values() if e.get("coll_sym") == "WFLR" and e.get("coll_usd") and int(e["coll_raw"]) > 1e18]
FLR = st.median(fl); print(f"FLR ≈ ${FLR:.4f} (медиана по событиям WFLR)")
rows = [o for o in d["rows"] if "error" not in o]
agg = defaultdict(lambda: [0, 0.0, 0.0, Counter()]); out = []
for o in rows:
    N = o["block"]
    blk = c.rpc("eth_getBlockByNumber", [hex(N), True], nonnull=True)
    before = [t for t in blk["transactions"] if int(t["transactionIndex"], 16) < o["idx"]]
    fu_before = any((t.get("to") or "").lower() in FU for t in before)
    if o["dblk"] == 0:
        k = "Δ0 бэкран fast update в блоке" if fu_before else "Δ0 верх блока (время/проценты)"
    elif o["dblk"] == 1:
        k = "Δ1 следующий блок"
    else:
        k = "Δ≥2"
    fee = o["fee_nat"] * FLR
    a = agg[k]; a[0] += 1; a[1] += o["pp"]; a[2] += fee; a[3][o["from"][:10]] += o["pp"]
    o["cls"], o["fee_usd"] = k, fee; out.append(o)
P = sum(o["pp"] for o in rows)
print(f"\nвсего {len(rows)} событий ${P:,.0f}")
for k, (n, pp, fee, w) in sorted(agg.items(), key=lambda kv: -kv[1][1]):
    tw = ", ".join(f"{x} {v / pp:.0%}" for x, v in w.most_common(3))
    print(f"  {k:<32} {n:>3} соб ${pp:>8,.0f} {pp / P:5.1%} | комиссия победителей ${fee:,.0f} ({fee / pp:.1%} премии) | {tw}")
print("\nкрупные с классом:")
for o in sorted(out, key=lambda o: -o["pp"])[:15]:
    print(f"  ${o['pp']:>6,.0f} {o.get('coll_sym')}/{o.get('debt_sym')} {o['cls']:<32} {o['from'][:10]} idx {o['idx']} tip {o['tip'] / 1e9:,.0f} gwei fee ${o['fee_usd']:,.1f}")
json.dump(out, gzip.open(run + "/cls.json.gz", "wt"))
