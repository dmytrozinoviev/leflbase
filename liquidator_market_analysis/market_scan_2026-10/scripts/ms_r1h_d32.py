import json,urllib.request,gzip,sys,collections
def rpc(m,p):
    r=urllib.request.Request("https://rpc1.monad.xyz",json.dumps({"jsonrpc":"2.0","id":1,"method":m,"params":p}).encode(),{"Content-Type":"application/json","User-Agent":"curl/8"})
    return json.load(urllib.request.urlopen(r,timeout=20))["result"]
A="0xd32edf6642d917dbbe7b8bf8e5d6f5df6a9fff58"
d=json.load(gzip.open(sys.argv[1])); prop=d['prop']
res=collections.defaultdict(list)
for r in d['recs']:
    if r['prio_gwei']<500 or r.get('blk') is None: continue
    tb=prop.get(str(r['blk']-1)); dt=None if tb is None else round((r['t_send']-tb)*1000)
    b=rpc("eth_getBlockByNumber",[hex(r['blk']),True]); txs=b['transactions']
    d32=[i for i,t in enumerate(txs) if (t['to'] or '').lower()==A]
    above=sum(1 for i in d32 if i<r['idx']); below=len(d32)-above
    res[r['kind']].append((dt,r['idx'],above,below))
for k,v in res.items():
    v.sort(key=lambda x:(x[0] is None, x[0]))
    print(k,"(send ms after Proposed(blk-1), our idx, d32 above, d32 below)")
    for x in v: print("  ",x)
