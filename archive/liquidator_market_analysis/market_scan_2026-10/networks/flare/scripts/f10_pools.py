import json, urllib.request
U = "https://flare-api.flare.network/ext/C/rpc"
def rpc(m, p):
    r = json.loads(urllib.request.urlopen(urllib.request.Request(U, json.dumps({"jsonrpc":"2.0","id":1,"method":m,"params":p}).encode(), {"content-type":"application/json","user-agent":"x"}), timeout=30).read())
    return r.get("result", r.get("error"))
def call(to, sel):
    r = rpc("eth_call", [{"to": to, "data": sel}, "latest"])
    return r if isinstance(r, str) else None
TOK = {"e7cd86e1":"USDT0","ad552a64":"FXRP","4c18ff3c":"stXRP","1d80c49b":"WFLR"}
CB = {"fa461e33":"uniswapV3SwapCallback","2c8958f6":"algebraSwapCallback","23a69e75":"pancakeV3SwapCallback","3a1c453c":"ramsesV2SwapCallback"}
pools = ["0x686f53f0950ef193c887527ec027e6a574a4dbe1","0xa4ce7dafc6fb5aceedd0070620b72ab8f09b0770","0x927485d88a66253c63af9163dca5f21c25a57393","0x9f6c46f190351275e47d7ad8d3f2c9487569211e","0x19228319d394d871e78e428286418c5df3b9d857"]
for p in pools:
    code = rpc("eth_getCode", [p, "latest"])
    t0, t1, fac, fee, sl = call(p,"0x0dfe1681"), call(p,"0xd21220a7"), call(p,"0xc45a0155"), call(p,"0xddca3f43"), call(p,"0x3850c7bd")
    nm = lambda x: TOK.get(x[-40:][:8], x[-40:][:8]) if x else None
    cbs = [n for s,n in CB.items() if s in code]
    print(f"{p[:10]} {nm(t0)}/{nm(t1)} factory {('0x'+fac[-40:]) if fac else None} fee {int(fee,16) if fee else None} code {len(code)//2}B slot0 {'ok '+str((len(sl)-2)//64)+' слов' if sl else 'нет'} callbacks {cbs}")
