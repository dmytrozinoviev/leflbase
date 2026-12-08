import sys,json; sys.path.insert(0,'.')
import rpc as R
R.RPCS=["https://base-rpc.publicnode.com","https://base.drpc.org"]
EP="0x583dcfef0d240dc80753f0f0b26513fee27d9b77"
STR="0x94e79da376f3bc5202c947c2466a329832d3e9af2f4e094a18c160868453273c"
MR="0x1c8af9222013876e762969f616bf76d9bd3a356e39ce598256dd515b6cb7f82b"
a,b0,tag=int(sys.argv[1]),int(sys.argv[2]),sys.argv[3]
out=open(f"logs_{tag}.jsonl","w"); n=0; step=10000; b=a
while b<=b0:
    e=min(b+step-1,b0)
    try: L=R.rpc("eth_getLogs",[{"address":EP,"fromBlock":hex(b),"toBlock":hex(e),"topics":[[STR,MR]]}])
    except Exception as ex:
        if step>1000: step//=2; continue
        raise
    for l in L: out.write(json.dumps(l)+"\n"); n+=1
    out.flush(); b=e+1
print(tag,"done",n)
