import json
from concurrent.futures import ThreadPoolExecutor
from enrich_rpc import rpc
LO,HI=59964122,60234122
K={'KEY_1':'0x1c1370931b3e893e13e03f3a50907db7c5024a64','KEY_2':'0x3f41272bb1776dc9dcd10b097321eeea8366cc0b','KEY_3':'0xedbd00e52545161e682f92bf1d0c81355f533c19','KEY_4':'0x1cd78507094ed8f16221d82f3c039641f3bb9e9e','KEY_5':'0x16a8bf8ce317974ab660082e82283319321b91b2','KEY_6':'0xa328cc6371b4417495eed2263aa56b4c436ed9d8','KEY_10':'0x149bd31f2623ec49802946d668f848f66cd0d765'}
LIQ="0xa4946ede45d0c6f06a0f5ce92c9ad3b4751452d2fe0e25010783bcab57a67e41"
nc=lambda a,b:int(rpc('eth_getTransactionCount',[a,hex(b)]),16)
def find(job):
    k,a,n=job  # block where nonce becomes n+1
    lo,hi=LO,HI
    while lo<hi:
        m=(lo+hi)//2
        if nc(a,m)>n: hi=m
        else: lo=m+1
    B=rpc('eth_getBlockByNumber',[hex(lo),True])
    tx=[t for t in B['transactions'] if t['from'].lower()==a and int(t['nonce'],16)==n]
    if not tx: return (k,n,lo,None)
    t=tx[0]; r=rpc('eth_getTransactionReceipt',[t['hash']])
    return (k,n,lo,{'hash':t['hash'],'idx':int(t['transactionIndex'],16),'to':t['to'],'tip':int(t.get('maxPriorityFeePerGas',t['gasPrice']),16)/1e9,
      'limit':int(t['gas'],16),'gas':int(r['gasUsed'],16),'fee_eth':(int(r['gasUsed'],16)*int(r['effectiveGasPrice'],16)+int(r.get('l1Fee','0x0'),16))/1e18,
      'status':r['status'],'nliq':sum(1 for l in r['logs'] if l['topics'] and l['topics'][0]==LIQ),'value':int(t['value'],16)/1e18,'ts':int(B['timestamp'],16),'input':t['input'][:10]})
jobs=[]
for k,a in K.items():
    n0,n1=nc(a,LO),nc(a,HI)
    jobs+= [(k,a,n) for n in range(n0,n1)]
with ThreadPoolExecutor(8) as ex: R=list(ex.map(find,jobs))
json.dump(R,open('ours.json','w'))
print(len(R))
