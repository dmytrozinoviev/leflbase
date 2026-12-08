import sys,json; sys.path.insert(0,'.')
import rpc as R
R.RPCS=["https://base-mainnet.public.blastapi.io","https://base.gateway.tenderly.co"]
Q="0x3d4e44eb1374240ce5f1b871ab261cd16335b76a"
CB="0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf"; USDC="0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"; WETH="0x4200000000000000000000000000000000000006"
def w(h): h=h[2:]; return [int(h[i:i+64],16) for i in range(0,len(h),64)]
def q(tin,tout,amt,fee,blk):
    d="0xc6a5026a"+tin[2:].rjust(64,"0")+tout[2:].rjust(64,"0")+hex(amt)[2:].rjust(64,"0")+hex(fee)[2:].rjust(64,"0")+"0"*64
    return w(R.rpc("eth_call",[{"to":Q,"data":d},hex(blk)]))[0]
ETHUSD="0x71041dddad3595f9ced3dccfbe3d1f4b0a16bb70"; BTCUSD="0x64c911996d3c6ac71f9b455b1e8e7266bcbd848f"
for pool in ("0xfbb6eed8e7aa03b138556eedaf5d271a5e1e43ef","0x7aea2e8a3843516afa07293a10ac8e49906dabd1","0x8c7080564b5a792a33ef2fd473fba6364d5495e5"):
    print(pool[:10],"fee",w(R.rpc("eth_call",[{"to":pool,"data":"0xddca3f43"},"latest"]))[0])
for blk in (57183904,57196210,57165591):
    eth=w(R.rpc("eth_call",[{"to":ETHUSD,"data":"0x50d25bcd"},hex(blk)]))[0]/1e8
    btc=w(R.rpc("eth_call",[{"to":BTCUSD,"data":"0x50d25bcd"},hex(blk)]))[0]/1e8
    print("blk",blk,"ETH",eth,"BTC",btc)
    for btcs in (1,4,8,16,32):
        a=btcs*10**8; out=[]
        for (t,fee) in ((USDC,500),(WETH,500),(WETH,3000)):
            try:
                o=q(CB,t,a,fee,blk); usd=o/1e6 if t==USDC else o/1e18*eth
                out.append(f"{t[:6]}/{fee}: {100*(1-usd/(btcs*btc)):.2f}%")
            except Exception as e: out.append(f"{t[:6]}/{fee}: err")
        print(f"  {btcs:>3} BTC (${btcs*btc/1e3:,.0f}k)  slip vs BTC/USD feed:", " | ".join(out))
