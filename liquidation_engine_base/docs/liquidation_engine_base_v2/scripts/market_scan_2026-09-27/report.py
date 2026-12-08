import json, os, collections
S = os.path.dirname(os.path.abspath(__file__))
d = json.load(open(f"{S}/liq30d.json")); e = json.load(open(f"{S}/enrich.json"))
tx, market, mt_und, meta = e["txinfo"], e["market"], e["mt_und"], e["meta"]
ATLAS = "0x583dcfef0d240dc80753f0f0b26513fee27d9b77"
ETH=2690.31; BTC=84520.0
P = {"USDC":1,"USDbC":1,"EURC":1.08,"USDe":1,"USDS":1,"DAI":1,"USDT":1,"GHO":1,"sUSDS":1.05,"USD₮0":1,
     "WETH":ETH,"cbETH":ETH*1.1,"wstETH":ETH*1.22,"weETH":ETH*1.07,"ezETH":ETH*1.05,"wrsETH":ETH*1.05,"rETH":ETH*1.14,
     "cbBTC":BTC,"tBTC":BTC,"LBTC":BTC,"WBTC":BTC,"cbXRP":1.52,"cbDOGE":0.0967,"cbADA":0.2537,"SOL":122.1,"AAVE":155.1,"AERO":0.9,"WELL":0.02,"VIRTUAL":1.0}
def lif(lltv): return min(1.15, 1/(0.3*lltv+0.7)) - 1
rows=[]; unpriced=collections.Counter()
for l in d["logs"]:
    t = tx.get(l["tx"]) or {}
    atlas = (t.get("to") or "").lower()==ATLAS or t.get("sel")=="0x4317ca01"
    p=l["p"]; data=l["data"][2:]; w=[int(data[i:i+64],16) for i in range(0,len(data),64)]
    debt_usd=prem=None; pair="?"
    if p=="morpho":
        m=market.get(l["topics"][1]); 
        if m:
            lo=meta.get(m["loan"].lower(),{}); co=meta.get(m["coll"].lower(),{})
            pair=f'{co.get("sym")}/{lo.get("sym")}'; px=P.get(lo.get("sym"))
            if px: debt_usd=w[0]/10**lo["dec"]*px; prem=debt_usd*lif(m["lltv"])
            else: unpriced[lo.get("sym")]+=1
    elif p=="aave":
        co=meta.get("0x"+l["topics"][1][26:],{}); de=meta.get("0x"+l["topics"][2][26:],{})
        pair=f'{co.get("sym")}/{de.get("sym")}'; px=P.get(de.get("sym"))
        if px: debt_usd=w[0]/10**de["dec"]*px; prem=debt_usd*0.06
        else: unpriced[de.get("sym")]+=1
    elif p=="compoundv2":
        u=mt_und.get(l["addr"]); de=meta.get((u or "").lower(),{"sym":"ETH","dec":18}) if u else {"sym":"WETH","dec":18}
        pair=f'?/{de.get("sym")}'; px=P.get(de.get("sym"))
        if px: debt_usd=w[2]/10**de["dec"]*px; prem=debt_usd*0.08
        else: unpriced[de.get("sym")]+=1
    elif p=="comet":
        debt_usd=w[1]/1e8; prem=debt_usd*0.05; pair="comet"
    rows.append(dict(p=p,pair=pair,atlas=atlas,debt=debt_usd or 0,prem=prem or 0,to=(t.get("to") or ""),tip=t.get("tip",0)/1e9,bn=l["bn"],tx=l["tx"]))
json.dump(rows, open(f"{S}/rows.json","w"))
print("unpriced", unpriced.most_common(10))
agg=collections.defaultdict(lambda:[0,0,0.0,0.0])
for r in rows:
    k=(r["p"],"ATLAS" if r["atlas"] else "open"); a=agg[k]; a[0]+=1; a[2]+=r["debt"]; a[3]+=r["prem"]
print("\n== протокол × Atlas (30д): n, debt$, premium$")
for k,v in sorted(agg.items(), key=lambda x:-x[1][3]): print(f"{k[0]:11} {k[1]:6} n={v[0]:4} debt=${v[2]:>12,.0f} prem=${v[3]:>10,.0f}")
pp=collections.defaultdict(lambda:[0,0.0,0.0])
for r in rows:
    k=(r["p"],r["pair"],r["atlas"]); pp[k][0]+=1; pp[k][2]+=r["prem"]
print("\n== топ пар по премии")
for k,v in sorted(pp.items(), key=lambda x:-x[1][2])[:25]: print(f"{k[0]:10} {k[1]:22} atlas={int(k[2])} n={v[0]:4} prem=${v[2]:>10,.0f}")
print("\n== топ не-Atlas ликвидаторов (tx.to), по премии")
lq=collections.defaultdict(lambda:[0,0.0,[]])
for r in rows:
    if r["atlas"]: continue
    k=(r["to"][:10],r["p"]); lq[k][0]+=1; lq[k][1]+=r["prem"]; lq[k][2].append(r["tip"])
for k,v in sorted(lq.items(), key=lambda x:-x[1][1])[:15]:
    t=sorted(v[2]); print(f"{k[0]} {k[1]:10} n={v[0]:4} prem=${v[1]:>9,.0f} tip_med={t[len(t)//2]:.4f} tip_max={t[-1]:.2f}")
print("\n== день × премия (open / atlas)")
dd=collections.defaultdict(lambda:[0.0,0.0])
h=d["head"]
for r in rows: day=(h-r["bn"])*2//86400; dd[day][1 if r["atlas"] else 0]+=r["prem"]
for k in sorted(dd): print(f"-{k:2}d open=${dd[k][0]:>9,.0f} atlas=${dd[k][1]:>9,.0f}")
