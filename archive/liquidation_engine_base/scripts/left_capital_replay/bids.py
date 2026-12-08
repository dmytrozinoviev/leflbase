import json,urllib.request,re,collections
RPC="https://base.gateway.tenderly.co"
def rpc(m,p):
    r=urllib.request.Request(RPC,data=json.dumps({"jsonrpc":"2.0","id":1,"method":m,"params":p}).encode(),headers={"Content-Type":"application/json","User-Agent":"curl/8"})
    return json.load(urllib.request.urlopen(r,timeout=30))["result"]
STR="0x94e79da376f3bc5202c947c2466a329832d3e9af2f4e094a18c160868453273c"
prem=collections.defaultdict(float); mk={}
for l in open(__import__("sys").argv[1]):
    if "MORPHO_MISSED" in l and "ATLAS" in l:
        m=re.search(r"\] (\S+) 0x\w+ repaid≈\$[\d,]+ premium≈\$([0-9,.]+).*solver=(0x\w+) block=(\d+)",l)
        if m: prem[(m.group(4),m.group(3))]+=float(m.group(2).replace(",","")); mk[m.group(4)]=m.group(1)
ETH=1900; tot_p=tot_b=tot_g=0; by=collections.defaultdict(lambda:[0,0,0])
for (blk,solver) in sorted(prem):
    b=rpc("eth_getBlockByNumber",[hex(int(blk)),True]); rcs=rpc("eth_getBlockReceipts",[hex(int(blk))])
    bid=0; gas=0
    for t,rc in zip(b["transactions"],rcs):
        if (t["to"] or "").lower().startswith("0x8ad1ae9d") or (t["to"] or "").lower().startswith("0x583dcfef"):
            for lg in rc["logs"]:
                if lg["topics"] and lg["topics"][0]==STR:
                    d=lg["data"][2:]; w=[int(d[i:i+64],16) for i in range(0,len(d),64)]
                    if w[3]==1: bid+=w[1]
            gas+=int(rc["gasUsed"],16)*int(rc["effectiveGasPrice"],16)
    p=prem[(blk,solver)]; bu=bid/1e18*ETH; gu=gas/1e18*ETH
    tot_p+=p; tot_b+=bu; tot_g+=gu; by[solver][0]+=p; by[solver][1]+=bu; by[solver][2]+=gu
    if p>3000: print(blk,mk[blk],solver,f"prem ${p:,.0f} bid ${bu:,.0f} ({100*bu/p:.1f}%) left ${p-bu:,.0f} ({100*(p-bu)/p:.1f}%) gas ${gu:.0f}")
print(f"TOTAL prem ${tot_p:,.0f} bid ${tot_b:,.0f} ({100*tot_b/tot_p:.1f}%) left ${tot_p-tot_b:,.0f} gas ${tot_g:,.0f}")
for s,v in by.items(): print(" solver",s,f"prem ${v[0]:,.0f} left ${v[0]-v[1]:,.0f} ({100*(v[0]-v[1])/max(v[0],1):.1f}%)")
