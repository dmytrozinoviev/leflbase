import sys,json; sys.path.insert(0,'.')
from quote import q,w,R,CB,WETH,ETHUSD,BTCUSD
LIQ="0xa4946ede45d0c6f06a0f5ce92c9ad3b4751452d2fe0e25010783bcab57a67e41"
f=sys.argv[1] if len(sys.argv)>1 else "econ2.json"
rows=json.load(open(f)); tot=dict(prem=0,left=0,ours=0,won=0,n=0)
for r in rows:
    if r["mk"].get("0xcbb7c0",0)==0 or len(r["mk"])!=1: continue
    rc=R.rpc("eth_getTransactionReceipt",[r["tx"]])
    seized=sum(w(l["data"])[2] for l in rc["logs"] if l["topics"][0]==LIQ)
    blk=r["blk"]-1
    eth=w(R.rpc("eth_call",[{"to":ETHUSD,"data":"0x50d25bcd"},hex(blk)]))[0]/1e8
    # best of: all to WETH/500, or 70/30 split WETH500/WETH3000
    best=None
    for fr in (1.0,0.85,0.7):
        a1=int(seized*fr); a2=seized-a1
        o=q(CB,WETH,a1,500,blk)+(q(CB,WETH,a2,3000,blk) if a2 else 0)
        best=max(best or 0,o)
    proceeds=best/1e18*eth*(1-0.0007)  # WETH->USDC for repay part ~0.05% + fee approx
    coll_oracle=r["notional"]+r["prem"]
    slip=coll_oracle-proceeds
    ours=r["prem"]-slip-r["gas"]-r["bid"]*1.002
    tot["prem"]+=r["prem"]; tot["left"]+=r["prem"]-r["bid"]-r["gas"]; tot["n"]+=1
    if ours>0: tot["ours"]+=ours; tot["won"]+=1
    print(f"{r['blk']} {r['solver'][:10]} notl ${r['notional']/1e3:>6,.0f}k prem ${r['prem']:>8,.0f} winner-left ${r['prem']-r['bid']:>7,.0f} our-slip ${slip:>7,.0f} ({100*slip/r['notional']:.2f}% notl) => OUR PROFIT if outbid ${ours:>8,.0f}")
print({k:round(v) for k,v in tot.items()})
