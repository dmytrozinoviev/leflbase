import json, os, sys, collections, requests, time
S = os.path.dirname(__file__)
U = os.environ["U"]; s = requests.Session()
d = json.load(open(f"{S}/liq30d.json"))
logs = d["logs"]
from concurrent.futures import ThreadPoolExecutor
def one(c):
    m,p=c
    for k in range(8):
        try:
            r=requests.post(U,json={"jsonrpc":"2.0","id":1,"method":m,"params":p},timeout=20).json()
            if "result" in r: return r["result"]
            if "error" in r and "revert" in str(r["error"]).lower(): return None
        except Exception: pass
        time.sleep(0.5*(k+1))
    return None
def batch(calls):
    with ThreadPoolExecutor(8) as ex: out=list(ex.map(one, calls))
    print("batch", len(calls), "none", sum(x is None for x in out), file=sys.stderr, flush=True)
    return out
txs = sorted({l["tx"] for l in logs})
res = batch([("eth_getTransactionByHash",[h]) for h in txs])
txinfo = {h:{"to":(r or {}).get("to"),"from":(r or {}).get("from"),"sel":((r or {}).get("input") or "")[:10],
             "tip":int((r or {}).get("maxPriorityFeePerGas") or (r or {}).get("gasPrice") or "0x0",16)} for h,r in zip(txs,res)}
# token meta
def call(to, data): return ("eth_call",[{"to":to,"data":data},"latest"])
addrs=set()
mor=[l for l in logs if l["p"]=="morpho"]
mids = sorted({l["topics"][1] for l in mor})
MORPHO="0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"
mp = batch([call(MORPHO, "0x2c3c9157"+m[2:]) for m in mids])  # idToMarketParams(bytes32)
market = {}
for m, r in zip(mids, mp):
    if not r or len(r) < 2+64*5: continue
    w = [r[2+64*i:2+64*(i+1)] for i in range(5)]
    market[m] = {"loan":"0x"+w[0][24:], "coll":"0x"+w[1][24:], "lltv":int(w[4],16)/1e18}
    addrs |= {market[m]["loan"], market[m]["coll"]}
aave=[l for l in logs if l["p"]=="aave"]
for l in aave: addrs |= {"0x"+l["topics"][1][26:], "0x"+l["topics"][2][26:]}
cv2=[l for l in logs if l["p"]=="compoundv2"]
mtoks = sorted({l["addr"] for l in cv2})
und = batch([call(a,"0x6f307dc3") for a in mtoks])  # underlying()
mt_und = {a:("0x"+r[26:] if r and len(r)>=66 else None) for a,r in zip(mtoks,und)}
addrs |= {v for v in mt_und.values() if v}
addrs = sorted(a.lower() for a in addrs)
sy = batch([call(a,"0x95d89b41") for a in addrs]); de = batch([call(a,"0x313ce567") for a in addrs])
def dsym(r):
    try:
        b=bytes.fromhex(r[2:]); 
        if len(b)>=96: n=int.from_bytes(b[32:64],"big"); return b[64:64+n].decode(errors="ignore")
        return b.rstrip(b"\0").decode(errors="ignore")
    except: return "?"
meta = {a:{"sym":dsym(x), "dec":int(y,16) if y and y!="0x" else 18} for a,x,y in zip(addrs,sy,de)}
json.dump({"txinfo":txinfo,"market":market,"mt_und":mt_und,"meta":meta}, open(f"{S}/enrich.json","w"))
print(len(txs), "txs;", collections.Counter(m["sym"] for m in meta.values()).most_common(60))
