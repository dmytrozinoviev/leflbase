import time, datetime
from web3 import Web3
URLS=["https://base.drpc.org","https://base.blockpi.network/v1/rpc/public","https://1rpc.io/base"]
w3s=[Web3(Web3.HTTPProvider(u, request_kwargs={"timeout":30})) for u in URLS]
M=Web3.to_checksum_address("0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb")
h=Web3.keccak(text="Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)").hex()
LIQ="0x"+h.replace("0x","")
start=50565000   # ~12:00 UTC
end=50576500
step=9000
i=0; rows=[]
blk=start
while blk<=end:
    to=min(blk+step-1,end); logs=None
    for k in range(9):
        w=w3s[(i+k)%len(w3s)]
        try:
            logs=w.eth.get_logs({"address":M,"fromBlock":blk,"toBlock":to,"topics":[LIQ]}); break
        except Exception: time.sleep(1.2)
    i+=1
    if logs is None: print("FAIL",blk,to); logs=[]
    for lg in logs:
        d=bytes(lg["data"]); v=[int.from_bytes(d[j*32:(j+1)*32],"big") for j in range(len(d)//32)]
        rows.append((lg["blockNumber"],
                     lg["topics"][1].hex().replace("0x","")[:12],
                     "0x"+lg["topics"][2].hex().replace("0x","")[-40:],
                     "0x"+lg["topics"][3].hex().replace("0x","")[-40:],
                     v[0], v[2]))
    blk=to+1; time.sleep(0.2)
tsc={}
for bn,mid,caller,borrower,repaid,seized in sorted(rows):
    if bn not in tsc:
        for k in range(6):
            try: tsc[bn]=w3s[k%3].eth.get_block(bn)["timestamp"]; break
            except Exception: time.sleep(1)
    t=datetime.datetime.utcfromtimestamp(tsc.get(bn,0)).strftime("%m-%d %H:%M:%S")
    print(f"{bn} {t} mkt={mid} caller={caller[:10]} borrower={borrower[:10]} repaid_raw={repaid} seized_raw={seized}")
print("total liquidations", len(rows))
