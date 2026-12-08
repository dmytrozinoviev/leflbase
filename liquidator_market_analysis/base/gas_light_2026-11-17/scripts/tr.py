import json,urllib.request,sys
EPS=["https://base.drpc.org","https://mainnet.base.org","https://base-mainnet.public.blastapi.io","https://base.gateway.tenderly.co"]
def rpc(url,m,p):
    r=urllib.request.Request(url,data=json.dumps({"jsonrpc":"2.0","id":1,"method":m,"params":p}).encode(),headers={"Content-Type":"application/json","User-Agent":"curl/8"})
    return json.load(urllib.request.urlopen(r,timeout=60))
h=sys.argv[1]
for u in EPS:
    try:
        j=rpc(u,"debug_traceTransaction",[h,{"tracer":"callTracer"}])
        if "result" in j:
            json.dump(j["result"],open(h[:10]+".json","w")); print("ok",u); break
        print(u,j.get("error"))
    except Exception as e: print(u,e)
