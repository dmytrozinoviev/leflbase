import json,urllib.request,time,concurrent.futures as cf
RPCS=["https://mainnet.base.org","https://base.drpc.org","https://base-rpc.publicnode.com"]
def call(m,p,i=0):
    for a in range(6):
        u=RPCS[(i+a)%len(RPCS)]
        try:
            r=urllib.request.Request(u,data=json.dumps({"jsonrpc":"2.0","id":1,"method":m,"params":p}).encode(),headers={"Content-Type":"application/json","User-Agent":"rpc-client"})
            d=json.load(urllib.request.urlopen(r,timeout=30))
            if 'result' in d and d['result'] is not None: return d['result']
        except Exception as e: pass
        time.sleep(1+a)
    raise RuntimeError(m)
E=json.load(open('events.json'))
blks=sorted({e['blk'] for e in E if e['pr']>=3})
try: out=json.load(open('blocks.json'))
except: out={}
def job(ib):
    i,b=ib
    if str(b) in out: return
    h=hex(b);B=call("eth_getBlockByNumber",[h,True],i);R=call("eth_getBlockReceipts",[h],i)
    M="0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb"
    txs={t['hash']:t for t in B['transactions']}
    keep=[]
    for r in R:
        if any(l['address'].lower()==M and len(l['topics'])==4 for l in r['logs']):
            t=txs[r['transactionHash']]
            keep.append(dict(h=r['transactionHash'],idx=int(r['transactionIndex'],16),frm=t['from'],to=t['to'],gas=int(t['gas'],16),used=int(r['gasUsed'],16),
              mpf=int(t.get('maxPriorityFeePerGas',t.get('gasPrice','0x0')),16),mf=int(t.get('maxFeePerGas',t.get('gasPrice','0x0')),16),eff=int(r['effectiveGasPrice'],16),st=r['status'],
              borrowers=[l['topics'][3][-40:] for l in r['logs'] if l['address'].lower()==M and len(l['topics'])==4]))
    out[str(b)]=dict(base=int(B['baseFeePerGas'],16),ts=int(B['timestamp'],16),ntx=len(txs),liq=keep)
with cf.ThreadPoolExecutor(6) as ex: list(ex.map(job,enumerate(blks)))
json.dump(out,open('blocks.json','w'));print(len(out),len(blks))
