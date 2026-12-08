import time, datetime
from web3 import Web3
URLS=["https://base.drpc.org","https://base.blockpi.network/v1/rpc/public","https://1rpc.io/base"]
w3s=[Web3(Web3.HTTPProvider(u, request_kwargs={"timeout":30})) for u in URLS]
M = Web3.to_checksum_address("0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb")
MID = "0xd7520ad198b497b6eb75bc690268f4597630dbc12e305e9d4105843bab36e41d"
B = "0xdf9af3cd11f9ccd73988e51415f25dfb3d0cd85b"
names={}
for s in ["SupplyCollateral(bytes32,address,address,uint256)",
          "WithdrawCollateral(bytes32,address,address,address,uint256)",
          "Borrow(bytes32,address,address,address,uint256,uint256)",
          "Repay(bytes32,address,address,uint256,uint256)",
          "Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)"]:
    h=Web3.keccak(text=s).hex(); names["0x"+h.replace("0x","")]=s.split("(")[0]
end=50572470; start=end-7*43200; step=9000
i=0; found=[]
blk=start
while blk<=end:
    to=min(blk+step-1,end); ok=False
    for k in range(9):
        w=w3s[(i+k)%len(w3s)]
        try:
            logs=w.eth.get_logs({"address":M,"fromBlock":blk,"toBlock":to,"topics":[None,MID]}); ok=True; break
        except Exception as e:
            time.sleep(1.5)
    i+=1
    if not ok:
        print("FAIL chunk", blk, to); logs=[]
    for lg in logs:
        t0=lg["topics"][0].hex(); t0="0x"+t0.replace("0x","")
        tops=["0x"+t.hex().replace("0x","")[-40:] for t in lg["topics"][2:]]
        if B in tops:
            data=bytes(lg["data"]); vals=[int.from_bytes(data[j*32:(j+1)*32],"big") for j in range(len(data)//32)]
            found.append((lg["blockNumber"], names.get(t0,t0[:10]), vals))
    blk=to+1; time.sleep(0.3)
for bn,nm,vals in found:
    print(bn, nm, vals)
print("total events", len(found), "range", start, end)
