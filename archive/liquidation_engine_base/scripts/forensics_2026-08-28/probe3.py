from web3 import Web3
W = Web3(Web3.HTTPProvider("https://base.drpc.org", request_kwargs={"timeout": 25}))
M = Web3.to_checksum_address("0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb")
MID = bytes.fromhex("d7520ad198b497b6eb75bc690268f4597630dbc12e305e9d4105843bab36e41d")
B = Web3.to_checksum_address("0xDF9aF3Cd11f9cCd73988e51415f25DFb3D0cd85B")
ABI=[{"inputs":[{"name":"id","type":"bytes32"},{"name":"u","type":"address"}],"name":"position","outputs":[
   {"name":"s","type":"uint256"},{"name":"bs","type":"uint128"},{"name":"c","type":"uint128"}],"stateMutability":"view","type":"function"},
 {"inputs":[{"name":"id","type":"bytes32"}],"name":"market","outputs":[
   {"name":"tsa","type":"uint128"},{"name":"tss","type":"uint128"},
   {"name":"tba","type":"uint128"},{"name":"tbs","type":"uint128"},
   {"name":"lu","type":"uint128"},{"name":"fee","type":"uint128"}],"stateMutability":"view","type":"function"}]
ORACLE=[{"inputs":[],"name":"price","outputs":[{"name":"","type":"uint256"}],"stateMutability":"view","type":"function"}]
c = W.eth.contract(address=M, abi=ABI)
o = W.eth.contract(address=Web3.to_checksum_address("0x35D87a743D1F2f7CaFb42D855dC1c5Df857Ce45f"), abi=ORACLE)
LLTV=0.625
base=50572467
for back in [0,1,2,3,5,10,30,60,150,300,900,1800,3600,7200,14400,28800,43200]:
    blk=base-back
    try:
        p=o.functions.price().call(block_identifier=blk)
        pos=c.functions.position(MID,B).call(block_identifier=blk)
        mk=c.functions.market(MID).call(block_identifier=blk)
        borrowed=pos[1]*mk[2]/mk[3] if mk[3] else 0
        px=p/1e36*10**6/10**6
        coll=pos[2]/1e6; debt=borrowed/1e6
        hf=(pos[2]*p/1e36*LLTV/1e6)/debt if debt else None
        ts=W.eth.get_block(blk)["timestamp"]
        import datetime
        print(f"blk={blk} -{back:6d} {datetime.datetime.utcfromtimestamp(ts):%H:%M:%S} px={px:.6f} coll={coll:,.0f} debt={debt:,.0f} HF={hf:.4f}")
    except Exception as e:
        print(blk,"ERR",str(e)[:100])
