import json,sys,urllib.request
RPC='https://flare-api.flare.network/ext/C/rpc'
def call(m,p):
    r=urllib.request.Request(RPC,json.dumps({'jsonrpc':'2.0','id':1,'method':m,'params':p}).encode(),{'Content-Type':'application/json'})
    return json.load(urllib.request.urlopen(r,timeout=20))['result']
for b in map(int,sys.argv[1:]):
    blk=call('eth_getBlockByNumber',[hex(b),True]); base=int(blk['baseFeePerGas'],16)
    print('block',b,'ts',int(blk['timestamp'],16),'base gwei',base/1e9,'ntx',len(blk['transactions']))
    for t in blk['transactions']:
        tip=min(int(t.get('maxPriorityFeePerGas',t['gasPrice']),16), int(t.get('maxFeePerGas',t['gasPrice']),16)-base)
        rc=call('eth_getTransactionReceipt',[t['hash']])
        print('  ',int(t['transactionIndex'],16),t['from'][:10],(t['to'] or '')[:10],t['input'][:10],'tip',round(tip/1e9,1),'st',rc['status'],'gas',int(rc['gasUsed'],16))
