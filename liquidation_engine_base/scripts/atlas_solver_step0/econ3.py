import sys,json,collections; sys.path.insert(0,'.')
import rpc as R
R.RPCS=["https://base-mainnet.public.blastapi.io","https://base.gateway.tenderly.co","https://base-rpc.publicnode.com"]
rpc=R.rpc
STR="0x94e79da376f3bc5202c947c2466a329832d3e9af2f4e094a18c160868453273c"
MR="0x1c8af9222013876e762969f616bf76d9bd3a356e39ce598256dd515b6cb7f82b"
TR="0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
LIQ="0xa4946ede45d0c6f06a0f5ce92c9ad3b4751452d2fe0e25010783bcab57a67e41"
SWAPS={"0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67","0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822",
"0xb3e2773606abfd36b5bd91394b3a54d1398336c65005baf7bf7a05efeffaf75b","0x40e9cecb9f5f1f1c5b9c97dec2917b7ee92e57ba5563708daca94dd84ad7112f",
"0x19b47279256b2a23a1665c810c8d55a1758940ee09377d4f8d26497a3577dc83","0x8b3e96f2b889fa771c53c981b40daf005f63f637f1869f707052d15a3dd97140",
"0x2170c741c41531aec20e7c107c24eecfdd15e69c9bb0a8dd37b1840b9e0b207b"}
MORPHO="0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb"; WETH="0x4200000000000000000000000000000000000006"; USDC="0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
ETHUSD="0x71041dddad3595f9ced3dccfbe3d1f4b0a16bb70"
def call(to,data,blk): return rpc("eth_call",[{"to":to,"data":data},hex(blk)])
def w(h): h=h[2:]; return [int(h[i:i+64],16) for i in range(0,len(h),64)]
mp={}; dec={}
def market(id_):
    if id_ not in mp:
        r=w(call(MORPHO,"0x2c3c9157"+id_[2:],57256000)); mp[id_]=["0x%040x"%r[0],"0x%040x"%r[1],"0x%040x"%r[2],r[4]]
    return mp[id_]
def decimals(t):
    if t not in dec:
        try: dec[t]=w(call(t,"0x313ce567",57256000))[0]
        except Exception: dec[t]=18
    return dec[t]
L=[json.loads(x) for x in open(sys.argv[1])]
bytx=collections.defaultdict(list)
for l in L: bytx[l["transactionHash"]].append(l)
rows=[]
for h,ls in sorted(bytx.items(),key=lambda x:int(x[1][0]["blockNumber"],16)):
    blk=int(ls[0]["blockNumber"],16)
    s=[l for l in ls if l["topics"][0]==STR and w(l["data"])[3]==1]
    if not s: continue
    s=s[0]; solver="0x"+s["topics"][1][26:]; bid=w(s["data"])[1]
    if bid<10**15: continue
    if int(h,16)%int(sys.argv[3])!=int(sys.argv[4]): continue
    mw=w([l for l in ls if l["topics"][0]==MR][0]["data"]); gch=mw[1]+mw[2]
    eth=w(call(ETHUSD,"0x50d25bcd",blk))[0]/1e8
    px={USDC:1/1e6, WETH:eth/1e18}
    rc=rpc("eth_getTransactionReceipt",[h])
    net=collections.defaultdict(lambda:collections.defaultdict(int)); pools=set(); prem=0; notional=0; n=0; mk=collections.Counter()
    for lg in rc["logs"]:
        t0=lg["topics"][0]; tok=lg["address"].lower()
        if t0 in SWAPS: pools.add(tok if t0!="0x40e9cecb9f5f1f1c5b9c97dec2917b7ee92e57ba5563708daca94dd84ad7112f" else tok)
        if t0==TR and len(lg["topics"])==3:
            a="0x"+lg["topics"][1][26:]; b="0x"+lg["topics"][2][26:]; v=int(lg["data"],16); net[a][tok]-=v; net[b][tok]+=v
        elif t0==LIQ and tok==MORPHO:
            loan,coll,orc,lltv=market(lg["topics"][1]); d=w(lg["data"]); repaid,seized=d[0],d[2]
            price=w(call(orc,"0xa035b1fe",blk))[0]
            lp=px.get(loan)
            if lp is None: mk["?loan"]+=1; continue
            px[coll]=price/1e36*lp  # usd per coll raw unit
            prem+=seized*px[coll]-repaid*lp; notional+=repaid*lp; n+=1; mk[coll[:8]]+=1
    poolgain=0; unpriced=collections.Counter()
    for p in pools:
        for t,v in net[p].items():
            if t in px: poolgain+=v*px[t]
            elif v: unpriced[t[:8]]+=1
    # collateral that went to non-pool, non-solver contracts (inventory)
    inv=0
    for a,v in net.items():
        if a in pools or a in(MORPHO,solver): continue
        for t,x in v.items():
            if x>0 and t in px and t not in(USDC,WETH): inv+=x*px[t]
    r=dict(blk=blk,tx=h,solver=solver,n=n,mk=dict(mk),notional=notional,prem=prem,bid=bid/1e18*eth,gas=gch/1e18*eth,slip=poolgain,inv=inv,eth=eth,pools=len(pools),unpriced=dict(unpriced))
    r["net"]=prem-r["bid"]-r["gas"]-poolgain
    rows.append(r)
    print(f"{blk} {solver[:10]} n={n:2d} notl ${notional:>10,.0f} prem ${prem:>9,.0f} bid {100*r['bid']/max(prem,1):5.1f}% slip ${poolgain:>8,.0f} gas ${r['gas']:>4,.0f} NET ${r['net']:>8,.0f} ({100*r['net']/max(prem,1):5.1f}%) inv ${inv:>9,.0f} pools={len(pools)} {dict(mk)} {dict(unpriced) or ''}",flush=True)
json.dump(rows,open(sys.argv[2],"w"))
