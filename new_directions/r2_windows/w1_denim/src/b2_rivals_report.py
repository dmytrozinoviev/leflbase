"""final: fix px=None rows (refetch WETH flow), split atomic (≥2 swaps) vs one-leg, per-rival economics."""
import json,collections,sys,urllib.request,statistics as st
P=sys.argv[1]
R=[json.loads(l) for l in open(P)]
pxs=[r["eth_usd"] for r in R if r["eth_usd"]]; PX=st.median(pxs)
sys.path.insert(0, __import__("os").path.dirname(__import__("os").path.abspath(__file__))); import b2_rivals
def rc(h):
    return b2_rivals.rpc("eth_getTransactionReceipt",[h])
def _old(h):
    d=json.load(urllib.request.urlopen(urllib.request.Request("https://base.drpc.org",json.dumps({"jsonrpc":"2.0","id":1,"method":"eth_getTransactionReceipt","params":[h]}).encode(),{"content-type":"application/json","user-agent":"curl/8"}),timeout=20))
    return d["result"]
SW=("0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67","0x19b47279256b2a23a1665c810c8d55a1758940ee09377d4f8d26497a3577dc83")
WETH="0x4200000000000000000000000000000000000006"; USDC="0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
for r in R:
    x=rc(r["h"]); hold={r["to"].lower(),r["from"].lower()}
    fl=collections.Counter(); nsw=0
    for lg in x["logs"]:
        t=lg["topics"]
        if not t: continue
        if t[0] in SW or t[0].startswith("0xd78ad95f") or t[0].startswith("0x40e9cecb"): nsw+=1   # v3/pcs/v2/v4-ish swaps
        if t[0].startswith("0xddf252ad") and len(t)==3:
            fr,to,v="0x"+t[1][-40:],"0x"+t[2][-40:],int(lg["data"],16)
            if to in hold: fl[lg["address"].lower()]+=v
            if fr in hold: fl[lg["address"].lower()]-=v
    px=r["eth_usd"] or PX
    r["gross_usd"]=fl[WETH]/1e18*px+fl[USDC]/1e6
    r["cost_usd"]=r["cost_eth"]*px; r["tip_usd"]=r["tip_usd"] if r["eth_usd"] else r["tip_usd"]  # tip_usd 0 when px None
    if not r["eth_usd"]: r["tip_usd"]=r["gas"]*r["tip_gwei"]*1e9/1e18*px
    r["net_usd"]=r["gross_usd"]-r["cost_usd"]; r["nswap"]=nsw
    nz={k:v for k,v in fl.items() if v}
    r["flow"]={k:str(v) for k,v in nz.items()}
    r["cls"]="atomic" if nz and all(v>0 for v in nz.values()) else ("one-leg" if any(v<0 for v in nz.values()) and any(v>0 for v in nz.values()) else "no-flow")
json.dump(R,open(P.replace(".jsonl","_final.json"),"w"))
def q(a,p): a=sorted(a); return a[int(p*(len(a)-1))] if a else 0
print("ETH px median",round(PX))
for cls in ("atomic","one-leg","no-flow"):
    V=[r for r in R if r["cls"]==cls]
    print(f"\n== {cls}: {len(V)} tx")
    g=collections.defaultdict(list)
    for r in V: g[r["to"][:10]].append(r)
    print("rival       n  keys Δ1  tip_gwei p25/p50/p90   gas_p50  gross$ p50/p90/sum   tip$ sum  cost$ sum  net$ sum  tip/gross")
    for k,v in sorted(g.items(),key=lambda x:-len(x[1]))[:8]:
        G=[r["gross_usd"] for r in v]; T=sum(r["tip_usd"] for r in v); C=sum(r["cost_usd"] for r in v)
        print("%-10s %3d %4d %3d  %.2f/%.2f/%.2f  %7d  %.3f/%.3f/%.2f  %7.2f  %7.2f  %7.2f  %s"%(k,len(v),len({r['from'] for r in v}),sum(r['idx']-r['trig_idx']==1 for r in v),q([r['tip_gwei'] for r in v],.25),q([r['tip_gwei'] for r in v],.5),q([r['tip_gwei'] for r in v],.9),q([r['gas'] for r in v],.5),q(G,.5),q(G,.9),sum(G),T,C,sum(G)-C,("%.0f%%"%(T/sum(G)*100)) if sum(G)>0 else "-"))
    if V:
        G=[r["gross_usd"] for r in V]
        print("ALL gross sum %.2f, tip %.2f, cost %.2f, net %.2f; gross/tx p50 %.3f p90 %.3f; trig$ p50 %.0f"%(sum(G),sum(r['tip_usd'] for r in V),sum(r['cost_usd'] for r in V),sum(G)-sum(r['cost_usd'] for r in V),q(G,.5),q(G,.9),q([r['trig_usd'] for r in V],.5)))
