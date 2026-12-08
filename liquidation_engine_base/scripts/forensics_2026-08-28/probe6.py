from web3 import Web3
import datetime
W = Web3(Web3.HTTPProvider("https://base.drpc.org", request_kwargs={"timeout": 30}))
M = Web3.to_checksum_address("0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb")
B = Web3.to_checksum_address("0xDF9aF3Cd11f9cCd73988e51415f25DFb3D0cd85B")
MID = bytes.fromhex("73527ddd796e6d4f48387adaae36f6f3d49d606d7f2a15eb0c931416a58875d8")
ABI=[{"inputs":[{"name":"id","type":"bytes32"}],"name":"idToMarketParams","outputs":[
   {"name":"l","type":"address"},{"name":"c","type":"address"},{"name":"o","type":"address"},
   {"name":"i","type":"address"},{"name":"lltv","type":"uint256"}],"stateMutability":"view","type":"function"},
 {"inputs":[{"name":"id","type":"bytes32"},{"name":"u","type":"address"}],"name":"position","outputs":[
   {"name":"s","type":"uint256"},{"name":"bs","type":"uint128"},{"name":"c","type":"uint128"}],"stateMutability":"view","type":"function"},
 {"inputs":[{"name":"id","type":"bytes32"}],"name":"market","outputs":[
   {"name":"tsa","type":"uint128"},{"name":"tss","type":"uint128"},{"name":"tba","type":"uint128"},
   {"name":"tbs","type":"uint128"},{"name":"lu","type":"uint128"},{"name":"f","type":"uint128"}],"stateMutability":"view","type":"function"}]
ORACLE=[{"inputs":[],"name":"price","outputs":[{"name":"","type":"uint256"}],"stateMutability":"view","type":"function"}]
c=W.eth.contract(address=M,abi=ABI)
mp=c.functions.idToMarketParams(MID).call(); print("cbDOGE mkt lltv", mp[4]/1e18, "oracle", mp[2])
o=W.eth.contract(address=Web3.to_checksum_address(mp[2]),abi=ORACLE)
for blk in (50572466, 50570000, 50560000, "latest"):
    p=o.functions.price().call(block_identifier=blk)
    pos=c.functions.position(MID,B).call(block_identifier=blk)
    mk=c.functions.market(MID).call(block_identifier=blk)
    borrowed=pos[1]*mk[2]/mk[3] if mk[3] else 0
    hf=(pos[2]*p/1e36*(mp[4]/1e18)/1e6)/(borrowed/1e6) if borrowed else None
    print(blk, "coll_raw", pos[2], "debt", round(borrowed/1e6,2), "HF", round(hf,4))
