import json,sys,importlib.util
from concurrent.futures import ThreadPoolExecutor
spec=importlib.util.spec_from_file_location("x",sys.argv[0].replace("scan2.py","rpcmini.py"));X=importlib.util.module_from_spec(spec);spec.loader.exec_module(X)
from eth_abi import decode
from eth_utils import keccak
rpc,call,sel=X.rpc,X.call,X.sel
DAYS=int(sys.argv[1]);out=sys.argv[2]
hi=int(rpc("eth_blockNumber",[]),16);lo=hi-DAYS*43200
MORPHO="0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb";T_M="0xa4946ede45d0c6f06a0f5ce92c9ad3b4751452d2fe0e25010783bcab57a67e41"
COMP="0xfbb21d0380bee3312b33c4353c8936a0f13ef26c";T_W="0x"+keccak(text="LiquidateBorrow(address,address,uint256,address,uint256)").hex()
mk=[m.lower() for m in decode(["address[]"],bytes.fromhex(call(COMP,sel("getAllMarkets()"))[2:]))[0]]
fail=[]
def gl(a):
    r,addr,t=a
    try: return X.rpc("eth_getLogs",[{"fromBlock":hex(r[0]),"toBlock":hex(r[1]),"address":addr,"topics":[t]}])
    except Exception:
        if r[1]-r[0]>200:
            m=(r[0]+r[1])//2; return gl(((r[0],m),addr,t))+gl(((m+1,r[1]),addr,t))
        fail.append(r); return []
R=[(a,min(hi,a+1999)) for a in range(lo,hi+1,2000)]
with ThreadPoolExecutor(6) as ex:
    ml=[l for p in ex.map(gl,[(r,MORPHO,T_M) for r in R]) for l in p]
    print("morpho",len(ml),"fail",len(fail),file=sys.stderr,flush=True)
    json.dump({"lo":lo,"hi":hi,"markets":mk,"morpho":ml,"moonwell":[]},open(out,"w"))
    wl=[l for p in ex.map(gl,[(r,mk,T_W) for r in R]) for l in p]
    print("moonwell",len(wl),"fail total",len(fail),file=sys.stderr,flush=True)
json.dump({"lo":lo,"hi":hi,"markets":mk,"morpho":ml,"moonwell":wl,"fail":fail},open(out,"w"))
