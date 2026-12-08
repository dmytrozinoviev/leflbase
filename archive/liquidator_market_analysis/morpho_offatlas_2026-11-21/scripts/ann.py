"""raw.json -> ann.json: symbols, oracle premium $, gas $, atlas flag + bids per metacall."""
import json, sys, time, urllib.request
from concurrent.futures import ThreadPoolExecutor
URLS = ("https://base-rpc.publicnode.com", "https://base.drpc.org", "https://mainnet.base.org", "https://base.gateway.tenderly.co")
_n = [0]
def rpc(m, p):
    for i in range(16):
        _n[0] += 1; u = URLS[_n[0] % len(URLS)]
        try:
            r = json.loads(urllib.request.urlopen(urllib.request.Request(u, json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode(), {"content-type": "application/json", "user-agent": "Mozilla/5.0"}), timeout=30).read())
            if r.get("result") is not None: return r["result"]
            if "error" in r and "revert" in json.dumps(r["error"]).lower(): return None
        except Exception: pass
        time.sleep(0.3 * (i + 1))
    raise RuntimeError(m)
def w(h): h = h[2:]; return [int(h[i:i + 64], 16) for i in range(0, len(h), 64)]
ATLAS_EP = "0x583dcfef0d240dc80753f0f0b26513fee27d9b77"
STR = "0x94e79da376f3bc5202c947c2466a329832d3e9af2f4e094a18c160868453273c"
ETHUSD = "0x71041dddad3595f9ced3dccfbe3d1f4b0a16bb70"
EURUSD = "0xc91d87e81faf8d2b6f7dbcb8f3cb6f5e04e5dc61"
rows = json.load(open(sys.argv[1]))
toks = sorted({r["coll"] for r in rows} | {r["loan"] for r in rows})
def meta(t):
    s = rpc("eth_call", [{"to": t, "data": "0x95d89b41"}, "latest"]); d = rpc("eth_call", [{"to": t, "data": "0x313ce567"}, "latest"])
    try:
        b = bytes.fromhex(s[2:]); sym = b[64:64 + int.from_bytes(b[32:64], "big")].decode() if len(b) > 64 else b.rstrip(b"\0").decode()
    except Exception: sym = t[:8]
    return t, {"sym": sym, "dec": int(d, 16) if d else 18}
with ThreadPoolExecutor(10) as ex: M = dict(ex.map(meta, toks))
blks = sorted({r["blk"] for r in rows})
mid = blks[len(blks) // 2]
eth = int(rpc("eth_call", [{"to": ETHUSD, "data": "0x50d25bcd"}, hex(mid)]), 16) / 1e8
eur = rpc("eth_call", [{"to": EURUSD, "data": "0x50d25bcd"}, hex(mid)])
eur = int(eur, 16) / 1e8 if eur and len(eur) > 2 and 0.9 < int(eur, 16) / 1e8 < 1.5 else 1.16
LOANUSD = {"0x833589fcd6edb6e08f4c7c32d4f71b54bda02913": 1.0, "0x60a3e35cc302bfa44cb288bc5a4f316fdb1adb42": eur,
           "0x4200000000000000000000000000000000000006": eth}
pairs = sorted({(r["oracle"], r["blk"]) for r in rows})
def px(p):
    o, b = p
    v = rpc("eth_call", [{"to": o, "data": "0xa035b1fe"}, hex(b)])
    return p, (int(v, 16) if v and len(v) > 2 else None)
with ThreadPoolExecutor(12) as ex: PX = dict(ex.map(px, pairs))
# atlas bids per metacall tx
atx = sorted({r["tx"] for r in rows if r["sel"] == "0x4317ca01" or (r["to"] or "").lower() == ATLAS_EP})
def bids(h):
    rc = rpc("eth_getTransactionReceipt", [h])
    out = []
    for l in rc["logs"]:
        if l["topics"][0] == STR and l["address"].lower() == ATLAS_EP:
            d = w(l["data"]); out.append({"solver": "0x" + l["topics"][1][26:], "bid_eth": d[1] / 1e18, "ok": bool(d[3])})
    return h, out
with ThreadPoolExecutor(10) as ex: BIDS = dict(ex.map(bids, atx))
for r in rows:
    lm, cm = M[r["loan"]], M[r["coll"]]
    r["lsym"], r["csym"] = lm["sym"], cm["sym"]
    r["atlas"] = r["tx"] in BIDS
    lu = LOANUSD.get(r["loan"])
    p = PX[(r["oracle"], r["blk"])]
    r["repaid_usd"] = r["repaid"] / 10 ** lm["dec"] * lu if lu else None
    if p and lu:
        seized_loan = r["seized"] * p / 1e36
        r["seized_usd"] = seized_loan / 10 ** lm["dec"] * lu
        r["prem"] = r["seized_usd"] - r["repaid_usd"]
    else:
        r["seized_usd"] = None; r["prem"] = (r["repaid_usd"] or 0) * (r["lif"] - 1)
    r["gas_usd"] = (r["gas"] * r["egp"] + r["l1fee"]) / 1e18 * eth
json.dump({"rows": rows, "bids": BIDS, "eth": eth, "eur": eur, "meta": M}, open(sys.argv[2], "w"))
print("eth", eth, "eur", eur, "atlas tx", len(BIDS), "rows", len(rows), file=sys.stderr)
print({t: v["sym"] for t, v in M.items()}, file=sys.stderr)
