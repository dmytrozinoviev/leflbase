import gzip,json,sys,urllib.request,collections
d=json.load(gzip.open(sys.argv[1]))
def rpc(m,p):
    r=urllib.request.Request("https://rpc1.monad.xyz",json.dumps({"jsonrpc":"2.0","id":1,"method":m,"params":p}).encode(),{"Content-Type":"application/json","User-Agent":"curl/8"})
    return json.load(urllib.request.urlopen(r,timeout=20))["result"]
G=1e9
rows=[r for r in d['recs'] if r['kind']=='T' and r.get('blk')==r['b0']+1]
above=collections.Counter(); topsel=collections.Counter(); out=[]
for r in rows:
    if r['prio_gwei'] < 100: continue
    b=rpc("eth_getBlockByNumber",[hex(r['blk']),True]); base=int(b.get('baseFeePerGas','0x0'),16)
    txs=b['transactions']
    def pr(t):
        if 'maxPriorityFeePerGas' in t: return min(int(t['maxPriorityFeePerGas'],16), int(t['maxFeePerGas'],16)-base)/G
        return (int(t['gasPrice'],16)-base)/G
    ab=[(i,t['to'],t['input'][:10],round(pr(t),1),int(t['gas'],16)) for i,t in enumerate(txs[:r['idx']])]
    out.append((r['prio_gwei'],r['idx'],ab))
    for i,to,sel,p,g in ab:
        above[(to,sel)]+=1
        if p<r['prio_gwei']: topsel['lower_prio_above']+=1
        else: topsel['higher_or_eq_above']+=1
for p,i,ab in out[:25]: print(p,i,ab[:4])
print(topsel); 
for k,v in above.most_common(12): print(v,k)
