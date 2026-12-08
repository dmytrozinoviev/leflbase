import json, time, sys, requests
from eth_utils import keccak
import os; URL = os.environ['U']
def t(sig): return "0x" + keccak(text=sig).hex()
TOP = {
 t("LiquidationCall(address,address,address,uint256,uint256,address,bool)"): "aave",
 t("LiquidateBorrow(address,address,uint256,address,uint256)"): "compoundv2",
 t("AbsorbDebt(address,address,uint256,uint256)"): "comet",
 t("Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)"): "morpho",
 t("Liquidate(address,address,address,uint256,uint256)"): "euler",
}
s = requests.Session()
def rpc(m, p):
    for i in range(6):
        try:
            r = s.post(URL, json={"jsonrpc":"2.0","id":1,"method":m,"params":p}, timeout=30).json()
            if "error" in r: raise Exception(r["error"])
            return r["result"]
        except Exception as e:
            time.sleep(1.5*(i+1)); err=e
    raise err
head = int(rpc("eth_blockNumber", []), 16)
days = float(sys.argv[1]) if len(sys.argv) > 1 else 30
start = head - int(days*86400/2)
out = []
b = start
while b <= head:
    e = min(b+7999, head)
    logs = rpc("eth_getLogs", [{"fromBlock":hex(b),"toBlock":hex(e),"topics":[list(TOP)]}])
    for l in logs:
        out.append({"p":TOP[l["topics"][0]],"addr":l["address"],"topics":l["topics"],"data":l["data"],"bn":int(l["blockNumber"],16),"tx":l["transactionHash"],"li":int(l["logIndex"],16)})
    b = e+1
    print(b, len(out), file=sys.stderr, flush=True)
json.dump({"head":head,"start":start,"logs":out}, open(sys.argv[2],"w"))
print("done", len(out))
