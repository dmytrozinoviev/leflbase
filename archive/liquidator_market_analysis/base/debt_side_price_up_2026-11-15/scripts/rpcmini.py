import json, sys, time, urllib.request
from concurrent.futures import ThreadPoolExecutor
from eth_abi import decode
from eth_utils import keccak
URLS = ("https://mainnet.base.org", "https://base-rpc.publicnode.com", "https://base.drpc.org")
_n=[0]
def rpc(method, params):
    for i in range(15):
        _n[0]+=1; url=URLS[_n[0]%len(URLS)]
        try:
            req=urllib.request.Request(url, json.dumps({"jsonrpc":"2.0","id":1,"method":method,"params":params}).encode(),{"content-type":"application/json","user-agent":"Mozilla/5.0"})
            r=json.loads(urllib.request.urlopen(req,timeout=30).read())
            if "result" in r and r["result"] is not None: return r["result"]
        except Exception: pass
        time.sleep(0.4*(i+1))
    raise RuntimeError(method)
def call(to,data): return rpc("eth_call",[{"to":to,"data":data},"latest"])
def sel(s): return "0x"+keccak(text=s)[:4].hex()
