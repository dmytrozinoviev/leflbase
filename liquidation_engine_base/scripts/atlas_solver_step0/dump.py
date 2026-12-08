import sys,json,collections; sys.path.insert(0,'.')
import rpc as R
R.RPCS=["https://base-mainnet.public.blastapi.io","https://base.gateway.tenderly.co"]
TR="0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
WD="0x7fcf532c15f0a6db0bd6d0e038bea71d30d808c7d98cb3bf7268a95bf5081b65"
L=[json.loads(x) for x in open("logs.jsonl")]
blk=int(sys.argv[1]); h=[l for l in L if int(l["blockNumber"],16)==blk][0]["transactionHash"]
rc=R.rpc("eth_getTransactionReceipt",[h])
net=collections.defaultdict(lambda:collections.defaultdict(int))
for lg in rc["logs"]:
    t0=lg["topics"][0]; tok=lg["address"].lower()[:8]
    if t0==TR and len(lg["topics"])==3:
        a="0x"+lg["topics"][1][26:]; b="0x"+lg["topics"][2][26:]; v=int(lg["data"],16); net[a][tok]-=v; net[b][tok]+=v
    elif t0==WD: net["0x"+lg["topics"][1][26:]]["W>E"]+=int(lg["data"],16)
for a,v in net.items():
    s={k:x for k,x in v.items() if x}
    if s:
        code=R.rpc("eth_getCode",[a,hex(blk)]); d=int(R.rpc("eth_getBalance",[a,hex(blk)]),16)-int(R.rpc("eth_getBalance",[a,hex(blk-1)]),16)
        print(a,"code",len(code)//2-1,"dETH",d/1e18,s)
