import sys,json; sys.path.insert(0,'.')
import rpc as R
R.RPCS=["https://base-mainnet.public.blastapi.io","https://base-rpc.publicnode.com","https://base.gateway.tenderly.co"]
from vq import quote,w
LIQ="0xa4946ede45d0c6f06a0f5ce92c9ad3b4751452d2fe0e25010783bcab57a67e41"
MORPHO="0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb"
USDC="0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"; WETH="0x4200000000000000000000000000000000000006"; CB="0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf"
ETHUSD="0x71041dddad3595f9ced3dccfbe3d1f4b0a16bb70"; BTCUSD="0x64c911996d3c6ac71f9b455b1e8e7266bcbd848f"
pools=json.load(open("pools.json"))
rows=[a for a in json.load(open("econ_all.json")) if a["n"] and a["prem"]-a["bid"]-a["gas"]>100]; K=6
out=[]
for i,r in enumerate(rows):
    if not r["n"] or i%int(sys.argv[1])!=int(sys.argv[2]): continue
    left=r["prem"]-r["bid"]-r["gas"]
    rc=R.rpc("eth_getTransactionReceipt",[r["tx"]])
    seized={}
    for l in rc["logs"]:
        if l["topics"][0]==LIQ and l["address"].lower()==MORPHO:
            d=R.rpc("eth_call",[{"to":MORPHO,"data":"0x2c3c9157"+l["topics"][1][2:]},"latest"])[2:]
            coll="0x"+d[88:128]; seized[coll]=seized.get(coll,0)+w(l["data"])[2]
    blk=r["blk"]-1
    eth=w(R.rpc("eth_call",[{"to":ETHUSD,"data":"0x50d25bcd"},hex(blk)]))[0]/1e8
    btc=w(R.rpc("eth_call",[{"to":BTCUSD,"data":"0x50d25bcd"},hex(blk)]))[0]/1e8
    val={USDC:1/1e6,WETH:eth/1e18,CB:btc/1e8}
    proceeds=0; ok=True
    for coll,amt in seized.items():
        P=pools.get(coll,[])[:4]
        if coll==USDC: proceeds+=amt/1e6; continue
        if not P: ok=False; break
        alloc=[0]*len(P); cur=[0]*len(P); chunk=amt//K
        for k in range(K):
            c=chunk if k<K-1 else amt-chunk*(K-1)
            best=-1;bj=0
            for j,(pa,otok,dex,tvl) in enumerate(P):
                try: o=quote(pa,coll,alloc[j]+c,blk)
                except Exception: o=0
                gain=(o-cur[j])*val[otok]
                if gain>best: best=gain;bj=j;bo=o
            alloc[bj]+=c; cur[bj]=bo
        proceeds+=sum(cur[j]*val[P[j][1]] for j in range(len(P)))*(1-0.0005)
    if not ok: print(r["blk"],"no pools",list(seized)); continue
    margin=proceeds-r["notional"]-r["gas"]*1.3
    ours=margin-r["bid"]*1.002
    res=dict(blk=r["blk"],solver=r["solver"],mk=r["mk"],notional=r["notional"],prem=r["prem"],bid=r["bid"],left=left,proceeds=proceeds,our_slip=r["notional"]+r["prem"]-proceeds,ours=ours)
    out.append(res)
    print(f"{r['blk']} {r['solver'][:10]} {list(r['mk'])} notl ${r['notional']/1e3:,.0f}k prem ${r['prem']:,.0f} left ${left:,.0f} our-slip {100*res['our_slip']/max(r['notional'],1):.2f}% => ours ${ours:,.0f}",flush=True)
json.dump(out,open(f"cf_{sys.argv[2]}.json","w"))
