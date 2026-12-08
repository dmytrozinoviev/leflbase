import time
from web3 import Web3
URLS=["https://base.drpc.org","https://base.blockpi.network/v1/rpc/public","https://1rpc.io/base"]
w3s=[Web3(Web3.HTTPProvider(u, request_kwargs={"timeout":30})) for u in URLS]
M=Web3.to_checksum_address("0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb")
ADDR_TOPIC="0x"+"0"*24+"df9af3cd11f9ccd73988e51415f25dfb3d0cd85b"
names={}
for s in ["SupplyCollateral(bytes32,address,address,uint256)",
          "WithdrawCollateral(bytes32,address,address,address,uint256)",
          "Borrow(bytes32,address,address,address,uint256,uint256)",
          "Repay(bytes32,address,address,uint256,uint256)",
          "Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)",
          "Supply(bytes32,address,address,uint256,uint256)",
          "Withdraw(bytes32,address,address,address,uint256,uint256)"]:
    h=Web3.keccak(text=s).hex(); names["0x"+h.replace("0x","")]=s.split("(")[0]
end=50575000; start=end-6*43200; step=9000
i=0; out=[]
blk=start
while blk<=end:
    to=min(blk+step-1,end)
    for topics in ([None,None,ADDR_TOPIC],[None,None,None,ADDR_TOPIC]):
        logs=None
        for k in range(9):
            w=w3s[(i+k)%len(w3s)]
            try:
                logs=w.eth.get_logs({"address":M,"fromBlock":blk,"toBlock":to,"topics":topics}); break
            except Exception:
                time.sleep(1.2)
        i+=1
        if logs is None:
            print("FAIL",blk,to); continue
        for lg in logs:
            t0="0x"+lg["topics"][0].hex().replace("0x","")
            mid=lg["topics"][1].hex().replace("0x","")[:16]
            out.append((lg["blockNumber"],names.get(t0,t0[:10]),mid))
    blk=to+1; time.sleep(0.2)
for bn,nm,mid in sorted(set(out)):
    print(bn,nm,mid)
print("total",len(set(out)))
