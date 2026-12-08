import json,urllib.request,re,sys,concurrent.futures as cf
RPC="https://base.gateway.tenderly.co"
def rpc(m,p):
    for _ in range(4):
        try:
            r=urllib.request.Request(RPC,data=json.dumps({"jsonrpc":"2.0","id":1,"method":m,"params":p}).encode(),headers={"Content-Type":"application/json","User-Agent":"curl/8"})
            return json.load(urllib.request.urlopen(r,timeout=40))["result"]
        except Exception as e: err=e
    raise err
LIQ="0xa4946ede45d0c6f06a0f5ce92c9ad3b4751452d2fe0e25010783bcab57a67e41"
prem={}
for l in open("na_all.txt"):
    m=re.search(r"\] (\S+) (0x\w+) repaid≈\$[\d,]+ premium≈\$([0-9,.]+) by (0x\w+).*block=(\d+)",l)
    mk,b,p,by,blk=m.groups(); prem[(int(blk),b.lower())]=(float(p.replace(",","")),mk)
blocks=sorted({k[0] for k in prem})
def one(blk):
    b=rpc("eth_getBlockByNumber",[hex(blk),True]); rcs=rpc("eth_getBlockReceipts",[hex(blk)])
    out=[]
    for i,(t,rc) in enumerate(zip(b["transactions"],rcs)):
        bs=["0x"+l["topics"][3][-40:] for l in rc["logs"] if l["topics"] and l["topics"][0]==LIQ]
        if not bs or (t["to"] or "").lower().startswith("0x583dcfef"): continue
        tip=int(t.get("maxPriorityFeePerGas",t["gasPrice"]),16)/1e9
        for x in bs:
            k=(blk,x[:10].lower())
            if k in prem: out.append({"blk":blk,"ts":int(b["timestamp"],16),"idx":i,"tip":tip,"gas_tx":int(rc["gasUsed"],16),"n_tx":len(bs),"prize":prem[k][0],"mk":prem[k][1],"by":t["to"][:10]})
    return out
rows=[]
with cf.ThreadPoolExecutor(6) as ex:
    for r in ex.map(one,blocks): rows+=r
json.dump(rows,open("na_rows.json","w"))
print("targets",len(rows),"prize",round(sum(r["prize"] for r in rows)))
