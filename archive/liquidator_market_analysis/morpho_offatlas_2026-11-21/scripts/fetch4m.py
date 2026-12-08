"""Morpho Blue Liquidate на Base за окно UTC — по цепи. usage: liq_chain.py "2026-11-12 16:00" "2026-11-13 11:40" out.json"""
import json, sys, time, urllib.request
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor

URLS = ("https://mainnet.base.org", "https://base-rpc.publicnode.com", "https://base.drpc.org")
MORPHO = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"
T_LIQ = "0xa4946ede45d0c6f06a0f5ce92c9ad3b4751452d2fe0e25010783bcab57a67e41"
_n = [0]


def rpc(method, params):
    for i in range(12):
        _n[0] += 1
        url = URLS[_n[0] % len(URLS)]
        try:
            req = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
                                         {"content-type": "application/json", "user-agent": "Mozilla/5.0"})
            r = json.loads(urllib.request.urlopen(req, timeout=30).read())
            if "result" in r and r["result"] is not None:
                return r["result"]
        except Exception:
            pass
        time.sleep(0.5 * (i + 1))
    raise RuntimeError(f"rpc {method} {params} failed")


def bts(b):
    return int(rpc("eth_getBlockByNumber", [hex(b), False])["timestamp"], 16)


def blk_at(ts):
    hi = int(rpc("eth_blockNumber", []), 16)
    lo = hi - 4_000_000
    while lo < hi:
        m = (lo + hi) // 2
        if bts(m) < ts:
            lo = m + 1
        else:
            hi = m
    return lo


def ts_of(s):
    return int(datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc).timestamp())


lo, hi = blk_at(ts_of(sys.argv[1])), blk_at(ts_of(sys.argv[2]))
print("blocks", lo, hi, file=sys.stderr)
ranges = [(a, min(hi, a + 4999)) for a in range(lo, hi + 1, 5000)]


def gl(r):
    return rpc("eth_getLogs", [{"fromBlock": hex(r[0]), "toBlock": hex(r[1]), "address": MORPHO, "topics": [T_LIQ]}])


with ThreadPoolExecutor(6) as ex:
    logs = [l for part in ex.map(gl, ranges) for l in part]
print("logs", len(logs), file=sys.stderr)
txs = sorted({l["transactionHash"] for l in logs})


def txinfo(h):
    t = rpc("eth_getTransactionByHash", [h]); r = rpc("eth_getTransactionReceipt", [h])
    return h, {"from": t["from"], "to": t["to"], "sel": t["input"][:10], "idx": int(t["transactionIndex"], 16),
               "blk": int(t["blockNumber"], 16), "egp": int(r["effectiveGasPrice"], 16), "gas": int(r["gasUsed"], 16),
               "l1fee": int(r.get("l1Fee", "0x0"), 16)}


with ThreadPoolExecutor(8) as ex:
    TX = dict(ex.map(txinfo, txs))
blocks = sorted({l["blockNumber"] for l in logs})
with ThreadPoolExecutor(8) as ex:
    BT = dict(zip(blocks, ex.map(lambda b: bts(int(b, 16)), blocks)))
_mk = {}


def market(mid):
    if mid not in _mk:
        out = rpc("eth_call", [{"to": MORPHO, "data": "0x2c3c9157" + mid[2:]}, "latest"])[2:]
        w = [out[i:i + 64] for i in range(0, len(out), 64)]
        _mk[mid] = {"loan": "0x" + w[0][-40:], "coll": "0x" + w[1][-40:], "oracle": "0x" + w[2][-40:], "lltv": int(w[4], 16) / 1e18}
    return _mk[mid]


rows = []
for l in logs:
    d = l["data"][2:]
    w = [int(d[i:i + 64], 16) for i in range(0, len(d), 64)]
    mid = l["topics"][1]
    m = market(mid)
    lif = min(1.15, 1 / (0.3 * m["lltv"] + 0.7))
    rows.append({"tx": l["transactionHash"], "blk": int(l["blockNumber"], 16), "ts": BT[l["blockNumber"]], "market": mid,
                 "loan": m["loan"], "coll": m["coll"], "oracle": m["oracle"], "lltv": m["lltv"], "lif": lif,
                 "caller": "0x" + l["topics"][2][-40:], "borrower": "0x" + l["topics"][3][-40:],
                 "repaid": w[0], "seized": w[2], "bad": w[3], **TX[l["transactionHash"]]})
json.dump(rows, open(sys.argv[3], "w"))
print("rows", len(rows), file=sys.stderr)
