import json,sys,time,urllib.request
S=sys.argv[1]; D=json.load(open(S+"/m10.json")); mks=set(D["markets"])
T="0x298637f684da70674f26509b10f07ec2fbc77a335ab1e7d6215a4b2484d8bb52"
out=[];fail=[]
for a in range(D["lo"],D["hi"]+1,9000):
    b=min(D["hi"],a+8999)
    for i in range(8):
        try:
            r=json.loads(urllib.request.urlopen(urllib.request.Request("https://base.drpc.org",json.dumps({"jsonrpc":"2.0","id":1,"method":"eth_getLogs","params":[{"fromBlock":hex(a),"toBlock":hex(b),"topics":[T]}]}).encode(),{"content-type":"application/json","user-agent":"Mozilla/5.0"}),timeout=60).read())
            if "result" in r: out+=[l for l in r["result"] if l["address"].lower() in mks]; break
        except Exception as e: pass
        time.sleep(2*(i+1))
    else: fail.append((a,b))
print("moonwell",len(out),"fail",fail,flush=True)
D["moonwell"]=out; json.dump(D,open(S+"/all10.json","w"))
