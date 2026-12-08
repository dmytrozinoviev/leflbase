"""Flare Δ=0: состав блока N до ликвидации — кто двигал цену (FTSO Fast Updates?) и где стоят ставки."""
import glob, gzip, json, sys
from collections import Counter
sys.path.insert(0, "/home/ubuntu/research/ms")
from ms_scan import Chain
cfg = json.load(open("/home/ubuntu/research/ms/chains.json"))["14"]
cfg["nodes"].append({"url": "https://flare.public-rpc.com", "head": 1})
c = Chain(14, cfg, lambda m: None)
c.call_nodes = ["https://rpc.ankr.com/flare", "https://flare.public-rpc.com"]; c.gap = 0.3
d = json.load(gzip.open(glob.glob("/home/ubuntu/research/runs/r1_flare_morpho2_*/replay.json.gz")[0]))
rows = sorted([o for o in d["rows"] if "error" not in o], key=lambda o: -o["pp"])
kto = {o["to"] for o in d["rows"]}
pre_to = Counter(); sel = Counter()
for o in [r for r in rows if r["dblk"] == 0][:14] + [r for r in rows if r["dblk"] == 1][:6]:
    N = o["block"]
    blk = c.rpc("eth_getBlockByNumber", [hex(N), True], nonnull=True)
    base = int(blk["baseFeePerGas"], 16)
    rc = {r["transactionHash"]: r["status"] for r in c.rpc("eth_getBlockReceipts", [hex(N)], nonnull=True)}
    def tip(t):
        mp = t.get("maxPriorityFeePerGas")
        return (min(int(mp, 16), int(t["maxFeePerGas"], 16) - base) if mp else int(t["gasPrice"], 16) - base) / 1e9
    s = []
    for t in blk["transactions"]:
        i = int(t["transactionIndex"], 16)
        tag = "WIN" if t["hash"] == o["tx"] else ("liq" if (t.get("to") or "").lower() in kto else "")
        if i < o["idx"] and not tag:
            pre_to[(t.get("to") or "")[:10]] += 1; sel[t["input"][:10]] += 1
        s.append(f"i{i}:{(t.get('to') or '')[:8]}:{t['input'][:10]}:{tip(t):.0f}{'(' + tag + ('' if rc[t['hash']] == '0x1' else ' rev') + ')' if tag else ''}")
    print(f"${o['pp']:.0f} Δ{o['dblk']} N={N} ts={blk['timestamp']} | " + " ".join(s[:14]))
print("до победителя (не ликвидаторы), to:", pre_to.most_common(8)); print("селекторы:", sel.most_common(8))
