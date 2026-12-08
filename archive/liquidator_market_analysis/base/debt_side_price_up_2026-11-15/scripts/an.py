import json, sys, collections, importlib.util
sys.argv=[sys.argv[0],"1",sys.argv[1]] if False else sys.argv
spec=importlib.util.spec_from_file_location("x", sys.argv[0].replace("an.py","rpcmini.py")); X=importlib.util.module_from_spec(spec); spec.loader.exec_module(X)
from eth_abi import decode
D=json.load(open(sys.argv[1]))
rpc,call,sel=X.rpc,X.call,X.sel
MORPHO="0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"
STABLE={'USDC','USDT','DAI','USDbC','EURC','GHO','USDS','sUSDS','sUSDe','USDe','XSGD','VCHF','MXNB','jEUR','sUSDX','USDX','COPS','wUSDM','USDz','EURe','eUSD','USR','crvUSD','LUSD','USD+','wUSD+','msUSD'}
ETHF={'WETH','cbETH','wstETH','weETH','rETH','ezETH','wrsETH','wsuperOETHb','yoETH','superOETHb','rsETH'}
BTCF={'cbBTC','LBTC','tBTC','WBTC'}
def fam(s):
    if s in STABLE or 'USD' in s.upper(): return 'STABLE'
    if s in ETHF: return 'ETH'
    if s in BTCF: return 'BTC'
    return 'OTHER:'+s
symc={}
def sym(a):
    if a not in symc:
        try: symc[a]=decode(["string"],bytes.fromhex(call(a,sel("symbol()"))[2:]))[0]
        except Exception: symc[a]="?"
        try: symc[a+"d"]=int(call(a,sel("decimals()")),16)
        except Exception: symc[a+"d"]=18
    return symc[a]
# rough current USD prices via Morpho API assets
import urllib.request
def px_api(addrs):
    q='{ assets(first: 500, where:{chainId_in:[8453], address_in:%s}) { items { address price { usd } } } }'%json.dumps(list(addrs))
    r=json.load(urllib.request.urlopen(urllib.request.Request('https://blue-api.morpho.org/graphql',data=json.dumps({'query':q}).encode(),headers={'content-type':'application/json'})))
    return {i['address'].lower():((i['price'] or {}).get('usd') or 0) for i in r['data']['assets']['items']}
# ---- Morpho
mp={}
for l in D["morpho"]:
    i=l["topics"][1]
    if i not in mp:
        r=decode(["address","address","address","address","uint256"],bytes.fromhex(call(MORPHO,"0x2c3c9157"+i[2:])[2:]))
        mp[i]=(r[0].lower(),r[1].lower(),r[4])
tok=set(); [tok.update([v[0],v[1]]) for v in mp.values()]
P=px_api(tok)
agg=collections.defaultdict(lambda:[0,0.0,0.0,0.0]); rows=[]
for l in D["morpho"]:
    loan,coll,lltv=mp[l["topics"][1]]
    w=decode(["uint256"]*5,bytes.fromhex(l["data"][2:]))
    ls,cs=sym(loan),sym(coll)
    rep=w[0]/10**symc[loan+"d"]*P.get(loan,0); sz=w[2]/10**symc[coll+"d"]*P.get(coll,0)
    lif=min(1.15,1/(0.3*lltv/1e18+0.7)); prem=rep*(lif-1)
    k=("morpho",fam(cs),fam(ls)); a=agg[k]; a[0]+=1;a[1]+=rep;a[2]+=prem
    rows.append(("morpho",int(l["blockNumber"],16),cs,ls,rep,prem,l["transactionHash"]))
# ---- Moonwell
COMP="0xfbb21d0380bee3312b33c4353c8936a0f13ef26c"
und={}
for m in D["markets"]:
    m=m.lower()
    try: u=("0x"+call(m,sel("underlying()"))[-40:]).lower()
    except Exception: u="0x4200000000000000000000000000000000000006"
    und[m]=u
ORA=("0x"+call(COMP,sel("oracle()"))[-40:]).lower()
mpx={}; er={}
for m,u in und.items():
    sym(u); 
    try: mpx[m]=int(call(ORA,sel("getUnderlyingPrice(address)")+"0"*24+m[2:]),16)/10**(36-symc[u+"d"])
    except Exception: mpx[m]=0
    try: er[m]=int(call(m,sel("exchangeRateStored()")),16)
    except Exception: er[m]=0
for l in D["moonwell"]:
    bm=l["address"].lower(); w=decode(["address","address","uint256","address","uint256"],bytes.fromhex(l["data"][2:]))
    cm=w[3].lower(); ls,cs=symc[und[bm]],symc[und[cm]]
    rep=w[2]/10**symc[und[bm]+"d"]*mpx[bm]
    sz=w[4]*er[cm]/1e18/10**symc[und[cm]+"d"]*mpx[cm]
    prem=sz-rep
    k=("moonwell",fam(cs),fam(ls)); a=agg[k]; a[0]+=1;a[1]+=rep;a[2]+=prem
    rows.append(("moonwell",int(l["blockNumber"],16),cs,ls,rep,prem,l["transactionHash"]))
json.dump(rows,open(sys.argv[1].replace(".json","_rows.json"),"w"))
print("blocks",D["lo"],D["hi"])
for k,v in sorted(agg.items(),key=lambda x:(x[0][0],-x[1][2])):
    print(f"{k[0]:8} coll={k[1]:14} debt={k[2]:14} n={v[0]:5} repaid ${v[1]:13,.0f} premium≈${v[2]:11,.0f}")
