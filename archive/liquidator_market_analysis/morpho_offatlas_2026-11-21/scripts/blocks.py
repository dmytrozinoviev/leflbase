"""Competition in key blocks: every metacall block with non-Atlas prize >= $500 plus 3 blocks after, and cbETH transmit blocks.
Lists all tx with tip >= 5 gwei or touching known liquidator contracts / our EOAs: status, liq count, tip, gas, limit."""
import json, sys, time, urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from enrich_rpc import rpc
E = json.load(open("enr.json")); A = json.load(open("ann.json"))
OURS = {"0x149bd31f2623ec49802946d668f848f66cd0d765", "0x16a8bf8ce317974ab660082e82283319321b91b2", "0x1c1370931b3e893e13e03f3a50907db7c5024a64",
        "0x1cd78507094ed8f16221d82f3c039641f3bb9e9e", "0x3f41272bb1776dc9dcd10b097321eeea8366cc0b", "0xa328cc6371b4417495eed2263aa56b4c436ed9d8",
        "0xedbd00e52545161e682f92bf1d0c81355f533c19"}
LIQ = "0xa4946ede45d0c6f06a0f5ce92c9ad3b4751452d2fe0e25010783bcab57a67e41"
libc = {t["to"] for t in E["tx"]} | {r["caller"] for r in A["rows"]}
per = defaultdict(float)
for t in E["tx"]:
    for d in (0, 1, 2, 3, 4, 5, 6):
        if t["off_atlas"] == d: per[t["blk"] - d] += t["prem"]
    if t["off_atlas"] is None and t["off_upd"] == 0: per[t["blk"]] += t["prem"]
blocks = sorted({b + k for b, p in per.items() if p >= 500 for k in range(0, 4)})
print("blocks", len(blocks), file=sys.stderr)
def get(b):
    return b, rpc("eth_getBlockByNumber", [hex(b), True]), rpc("eth_getBlockReceipts", [hex(b)])
with ThreadPoolExecutor(6) as ex: res = list(ex.map(get, blocks))
out = []
for b, B, R in res:
    base = int(B["baseFeePerGas"], 16) / 1e9
    for tx, rc in zip(B["transactions"], R):
        fr = tx["from"].lower(); to = (tx["to"] or "").lower()
        tip = int(tx.get("maxPriorityFeePerGas", tx["gasPrice"]), 16) / 1e9
        nl = sum(1 for l in rc["logs"] if l["topics"] and l["topics"][0] == LIQ)
        if not (tip >= 5 or to in libc or fr in OURS or nl): continue
        out.append({"blk": b, "idx": int(tx["transactionIndex"], 16), "from": fr, "to": to, "sel": tx["input"][:10], "tip": tip, "base": base,
                    "limit": int(tx["gas"], 16), "gas": int(rc["gasUsed"], 16), "ok": rc["status"] == "0x1", "nliq": nl, "ours": fr in OURS,
                    "known": to in libc, "seed": per.get(b, 0)})
json.dump({"blocks": blocks, "per": {str(k): v for k, v in per.items()}, "tx": out}, open("blocks.json", "w"))
print("tx", len(out), file=sys.stderr)
