import json,urllib.request,time
RPCS=["https://base.gateway.tenderly.co","https://base.drpc.org","https://mainnet.base.org"]
def rpc(m,p,i=0):
    for k in range(6):
        u=RPCS[(i+k)%len(RPCS)]
        try:
            r=urllib.request.Request(u,data=json.dumps({"jsonrpc":"2.0","id":1,"method":m,"params":p}).encode(),headers={"Content-Type":"application/json","User-Agent":"curl/8"})
            j=json.load(urllib.request.urlopen(r,timeout=60))
            if "result" in j: return j["result"]
            err=j
        except Exception as e: err=e
        time.sleep(0.5)
    raise RuntimeError(f"{m} {err}")
