#!/usr/bin/env python3
"""R1c: устройство оракула wsNET/USDG: пара, оракул пары (TWAP?), индекс sNET, NET-токен, резервы пары."""
import json, sys
sys.path.insert(0, ".")
from r1_census import call, code_size, token
from r1b_selectors import selectors, names, code

O = "0xcde9599059f8ae6d6b9f33a0af7877827ec75f16"
W = "0x63c12667638f2ae6fc6ae09b43d98ec84a8586ea"
r = {}
r["oracle"] = {k: call(O, k + "()", types=[t]) for k, t in
               [("pair", "address"), ("pairOracle", "address"), ("netIsToken0", "bool"), ("sNet", "address"), ("treasury", "address"), ("price", "uint256")]}
r["wsNET"] = {"sNet": call(W, "sNet()", types=["address"]), "sNetIndex": call(W, "sNetIndex()", types=["uint256"]),
              "wsToSNet_1": call(W, "wsToSNet(uint256)", hex(10 ** 18)[2:].rjust(64, "0"), ["uint256"])}
P, PO, S = r["oracle"]["pair"], r["oracle"]["pairOracle"], r["wsNET"]["sNet"]
r["pair"] = {"addr": P, "code": code_size(P), "token0": call(P, "token0()", types=["address"]), "token1": call(P, "token1()", types=["address"]),
             "getReserves": call(P, "getReserves()", types=["uint112", "uint112", "uint32"]),
             "slot0": call(P, "slot0()", types=["uint160", "int24", "uint16", "uint16", "uint16", "uint8", "bool"]),
             "fee": call(P, "fee()", types=["uint24"]), "liquidity": call(P, "liquidity()", types=["uint128"]),
             "factory": call(P, "factory()", types=["address"]), "stable": call(P, "stable()", types=["bool"])}
for k in ("token0", "token1"):
    if r["pair"][k]:
        r["pair"][k + "_meta"] = token(r["pair"][k])
c = code(PO); s = selectors(c)
r["pairOracle"] = {"addr": PO, "size": len(c), "selectors": names(s)}
for g, t in [("PERIOD", "uint256"), ("period", "uint256"), ("windowSize", "uint256"), ("blockTimestampLast", "uint32"),
             ("price0Average", "uint224"), ("price1Average", "uint224"), ("owner", "address"), ("pair", "address"), ("granularity", "uint8")]:
    v = call(PO, g + "()", types=[t])
    if v is not None:
        r["pairOracle"][g] = v
r["sNet"] = token(S)
for g, t in [("index", "uint256"), ("circulatingSupply", "uint256"), ("staking", "address")]:
    r["sNet"][g] = call(S, g + "()", types=[t])
print(json.dumps(r, indent=1, default=str))
json.dump(r, open("r1c_oracle.json", "w"), indent=1, default=str)
