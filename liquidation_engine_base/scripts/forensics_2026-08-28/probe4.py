from web3 import Web3
W = Web3(Web3.HTTPProvider("https://base.drpc.org", request_kwargs={"timeout": 25}))
O = Web3.to_checksum_address("0x35D87a743D1F2f7CaFb42D855dC1c5Df857Ce45f")
abi=[{"inputs":[],"name":n,"outputs":[{"name":"","type":"address"}],"stateMutability":"view","type":"function"}
     for n in ("BASE_FEED_1","BASE_FEED_2","QUOTE_FEED_1","QUOTE_FEED_2")]
c=W.eth.contract(address=O,abi=abi)
feeds={}
for n in ("BASE_FEED_1","BASE_FEED_2","QUOTE_FEED_1","QUOTE_FEED_2"):
    try: feeds[n]=getattr(c.functions,n)().call()
    except Exception as e: feeds[n]="ERR "+str(e)[:60]
print(feeds)
agg_abi=[{"inputs":[],"name":"description","outputs":[{"name":"","type":"string"}],"stateMutability":"view","type":"function"},
         {"inputs":[],"name":"aggregator","outputs":[{"name":"","type":"address"}],"stateMutability":"view","type":"function"},
         {"inputs":[],"name":"latestRoundData","outputs":[{"name":"r","type":"uint80"},{"name":"a","type":"int256"},{"name":"s","type":"uint256"},{"name":"u","type":"uint256"},{"name":"ar","type":"uint80"}],"stateMutability":"view","type":"function"}]
for n,a in feeds.items():
    if isinstance(a,str) and a.startswith("0x") and int(a,16)!=0:
        f=W.eth.contract(address=Web3.to_checksum_address(a),abi=agg_abi)
        try:
            print(n,a,f.functions.description().call(),f.functions.latestRoundData().call(), "aggr=",f.functions.aggregator().call())
        except Exception as e: print(n,a,"ERR",str(e)[:80])
