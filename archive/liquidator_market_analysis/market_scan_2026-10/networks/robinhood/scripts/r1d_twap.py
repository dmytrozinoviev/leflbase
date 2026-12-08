#!/usr/bin/env python3
"""R1d: параметры TWAP-оракула пары (окна, последний checkpoint), стейкинг NET (селекторы, warmup), Morpho-эмиттер
(селекторы — тот же Morpho Blue?), и разбор квитанций 3 крупных ликвидаций: что победитель делает с залогом."""
import json, sys
sys.path.insert(0, ".")
from r1_census import call, rpc, code_size
from r1b_selectors import selectors, names, code

PO = "0x929631b33f4070d6f54477fba3fd27566567daca"
ST = "0xb078cc304a0b264c5f3680dc0488954accd02e87"
M = "0x9d53d5e3bd5e8d4cbfa6db1ca238aea02e651010"
r = {"twap": {g: call(PO, g + "()", types=[t]) for g, t in
              [("twapMinWindow", "uint256"), ("twapMaxWindow", "uint256"), ("lastCheckpointAt", "uint256"),
               ("priceScale", "uint256"), ("twapNetUsdg", "uint256")]}}
r["twap"]["head_ts"] = int(rpc("eth_getBlockByNumber", ["latest", False])["timestamp"], 16)
for i in range(4):
    r["twap"][f"obs{i}"] = call(PO, "observations(uint256)", hex(i)[2:].rjust(64, "0"), None)
for name, a in (("staking", ST), ("morpho", M)):
    c = code(a)
    r[name] = {"size": len(c), "selectors": names(selectors(c))}
for g, t in [("warmupPeriod", "uint256"), ("epoch", "(uint256,uint256,uint256,uint256)"), ("NET", "address"), ("sNET", "address"),
             ("OHM", "address"), ("distributor", "address")]:
    v = call(ST, g + "()", types=[t])
    if v is not None:
        r["staking"][g] = v
# ликвидации: квитанции
TXS = sys.argv[1:]
T_TR = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
SYM = {"0x63c12667638f2ae6fc6ae09b43d98ec84a8586ea": "wsNET", "0xb773ec2c326b7f98a5a83fc098825492f020a4c7": "sNET",
       "0xca9c78dd337a67f6e0077f65f5e9218719d30edf": "NET", "0x5fc5360d0400a0fd4f2af552add042d716f1d168": "USDG"}
DEC = {"wsNET": 18, "sNET": 9, "NET": 9, "USDG": 6}
r["txs"] = []
for h in TXS:
    rc = rpc("eth_getTransactionReceipt", [h]); tx = rpc("eth_getTransactionByHash", [h])
    lines = []
    for lg in rc["logs"]:
        a = lg["address"].lower(); t0 = lg["topics"][0] if lg["topics"] else ""
        if t0 == T_TR and len(lg["topics"]) == 3:
            s = SYM.get(a, a[:10]); amt = int(lg["data"], 16) / 10 ** DEC.get(s, 18)
            lines.append(f"Transfer {s} {amt:,.4f} {lg['topics'][1][-40:][:8]}→{lg['topics'][2][-40:][:8]}")
        else:
            lines.append(f"log {a[:10]} {t0[:10]}")
    r["txs"].append({"tx": h, "from": tx["from"], "to": tx["to"], "input4": tx["input"][:10], "gasUsed": int(rc["gasUsed"], 16),
                     "idx": int(rc["transactionIndex"], 16), "logs": lines})
print(json.dumps(r, indent=1, default=str))
json.dump(r, open("r1d_twap.json", "w"), indent=1, default=str)
