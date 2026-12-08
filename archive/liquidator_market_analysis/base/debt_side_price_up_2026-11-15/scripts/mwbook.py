import json,gzip,sys,importlib.util,collections
spec=importlib.util.spec_from_file_location("x",sys.argv[0].replace("mwbook.py","rpcmini.py"));X=importlib.util.module_from_spec(spec);spec.loader.exec_module(X)
from eth_abi import decode, encode
rpc,call,sel=X.rpc,X.call,X.sel
MC="0xcA11bde05977b3631167028862bE2a173976CA11"
COMP="0xfbb21d0380bee3312b33c4353c8936a0f13ef26c"
def mc(calls):
    data=sel("tryAggregate(bool,(address,bytes)[])")+encode(["bool","(address,bytes)[]"],[False,[(t,bytes.fromhex(d[2:])) for t,d in calls]]).hex()
    r=decode(["(bool,bytes)[]"],bytes.fromhex(call(MC,data)[2:]))[0]
    return [b if ok else None for ok,b in r]
seed=json.load(gzip.open(sys.argv[1]))
accs=["0x"+a for a in seed["live"]]
mk=[m.lower() for m in decode(["address[]"],bytes.fromhex(call(COMP,sel("getAllMarkets()"))[2:]))[0]]
ORA=("0x"+call(COMP,sel("oracle()"))[-40:]).lower()
info={}
for m in mk:
    try: u=("0x"+call(m,sel("underlying()"))[-40:]).lower()
    except Exception: u=None
    s=decode(["string"],bytes.fromhex(call(m,sel("symbol()"))[2:]))[0]
    px=int(call(ORA,sel("getUnderlyingPrice(address)")+"0"*24+m[2:]),16)
    cf=decode(["bool","uint256"],bytes.fromhex(call(COMP,sel("markets(address)")+"0"*24+m[2:])[2:66*2+2]))[1]
    info[m]=dict(sym=s,px=px,cf=cf)
STABLE=lambda s: any(x in s.upper() for x in ("USD","DAI","EURC","GHO"))
res=[]
for i in range(0,len(accs),150):
    ch=accs[i:i+150]
    calls=[]
    for a in ch:
        for m in mk: calls.append((m,sel("getAccountSnapshot(address)")+"0"*24+a[2:]))
    out=mc(calls)
    for j,a in enumerate(ch):
        coll=collections.Counter();debt=collections.Counter()
        for k,m in enumerate(mk):
            b=out[j*len(mk)+k]
            if not b: continue
            e,bal,bor,ex=decode(["uint256"]*4,b)
            I=info[m]
            if bal: coll[m]=bal*ex/1e18*I["px"]/1e36  # USD
            if bor: debt[m]=bor*I["px"]/1e36
        res.append((a,dict(coll),dict(debt)))
    print(i,file=sys.stderr)
json.dump({"info":info,"res":res},open(sys.argv[2],"w"))
