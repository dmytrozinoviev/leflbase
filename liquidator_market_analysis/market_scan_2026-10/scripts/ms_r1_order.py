"""Порядок в блоке победителя: ставки победителя и конкурентов (tx на контракты известных ликвидаторов)."""
import glob, gzip, json, sys, statistics as st
from collections import Counter
sys.path.insert(0, "/home/ubuntu/research/ms")
from ms_scan import Chain
run, cid, nodes = sys.argv[1], int(sys.argv[2]), sys.argv[3].split(",")
cfg = json.load(open("/home/ubuntu/research/ms/chains.json"))[str(cid)]
cfg["nodes"] += [{"url": u, "head": 1} for u in nodes if u.startswith("http")]
c = Chain(cid, cfg, lambda m: None)
c.call_nodes = [n["url"] for n in cfg["nodes"] if any(k in n["url"] for k in nodes)]
c.gap = 0.25
d = json.load(gzip.open(glob.glob(run + "/replay.json.gz")[0]))
rows = [o for o in d["rows"] if "error" not in o and o["dblk"] >= 1]
kto = {o["to"] for o in d["rows"] if o.get("to")}
kfrom = {o["from"] for o in d["rows"] if o.get("from")}
stat = Counter(); idx0 = Counter(); wpos = []
for o in sorted(rows, key=lambda o: -o["pp"]):
    N = o["block"]
    blk = c.rpc("eth_getBlockByNumber", [hex(N), True], nonnull=True)
    base = int(blk.get("baseFeePerGas") or "0x0", 16)
    rc = {r["transactionHash"]: r for r in c.rpc("eth_getBlockReceipts", [hex(N)], nonnull=True, timeout=30)}
    txs = blk["transactions"]
    def tip(t):
        mp = t.get("maxPriorityFeePerGas"); mf = t.get("maxFeePerGas")
        if mp: return min(int(mp, 16), int(mf, 16) - base)
        return int(t["gasPrice"], 16) - base
    liq = [t for t in txs if (t.get("to") or "").lower() in kto or t["from"].lower() in kfrom]
    win = [t for t in txs if t["hash"] == o["tx"]][0]
    others = [t for t in liq if t["hash"] != o["tx"]]
    hi = [t for t in others if tip(t) > tip(win)]
    t0 = txs[0]
    idx0[("liq" if t0 in liq else "other") + ("/ok" if rc[t0["hash"]]["status"] == "0x1" else "/rev")] += 1
    stat["events"] += 1
    stat["winner_max_tip"] += (not hi)
    stat["others_present"] += bool(others)
    stat["rival_higher_tip_lost"] += bool(hi)
    print(f"{o['pp']:>7.0f} N={N} Δ{o['dblk']} win idx {o['idx']} tip {tip(win)/1e9:.1f} gl {int(win['gas'],16)} | "
          f"соперники: " + ", ".join(f"i{int(t['transactionIndex'],16)} tip {tip(t)/1e9:.1f} {'ok' if rc[t['hash']]['status']=='0x1' else 'rev'} {t['from'][:8]}" for t in others[:6])
          + f" | idx0 {t0['from'][:8]}→{(t0.get('to') or '')[:8]} tip {tip(t0)/1e9:.1f}")
print(stat, idx0)
