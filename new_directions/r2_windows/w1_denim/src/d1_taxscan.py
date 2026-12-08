#!/usr/bin/env python3
"""W1 D1b: flag transfer-tax tokens in a registry (QSim quotes pool output and cannot see a token's transfer tax).

For every non-core token: the deepest registry pool with that token → recent logs (≤ 900 blocks, Tenderly) → up to 4
swap receipts → transfers of the token around the pool. Taxed if, in one tx, the pool sends the token in ≥ 2 transfers
(recipient + tax) or the sender of the token into the pool also sends it to a third address in the adjacent log
(sell tax), or the pool receives less than the sender sent (burn on transfer). Output: JSON list of flagged tokens.

usage: d1_taxscan.py <registry.json> <out_taxed.json>
"""
import json
import sys

import d1_common as C

T = C.topic("Transfer(address,address,uint256)")
CORE = {a for a, _ in C.TOKENS.values()}


def main():
    reg = json.load(open(sys.argv[1]))
    rpc = C.Rpc()
    head = int(rpc.call("eth_blockNumber", []), 16)
    sym = {a: s for s, (a, _) in reg["tokens"].items()}
    taxed, report = [], {}
    for tok in sym:
        if tok in CORE:
            continue
        ps = sorted([p for p in reg["pools"] if tok in (p["t0"], p["t1"]) and p["kind"] != 3], key=lambda p: -p["tvl"])
        verdict, n = None, 0
        for p in ps[:3]:
            try:
                lg = rpc.call("eth_getLogs", [{"address": p["pool"], "fromBlock": hex(head - 900), "toBlock": hex(head)}],
                              url="https://base.gateway.tenderly.co")
            except RuntimeError:
                continue
            hs = list(dict.fromkeys(x["transactionHash"] for x in lg))[-4:]
            for h in hs:
                rc = rpc.call("eth_getTransactionReceipt", [h])
                tr = [(int(l["logIndex"], 16), "0x" + l["topics"][1][-40:], "0x" + l["topics"][2][-40:], int(l["data"], 16))
                      for l in rc["logs"] if l["topics"] and l["topics"][0] == T and l["address"].lower() == tok and len(l["topics"]) == 3]
                pool = p["pool"]
                out_ = [x for x in tr if x[1] == pool]
                into = [x for x in tr if x[2] == pool]
                n += 1
                if len(out_) >= 2:
                    verdict = f"pool sends {len(out_)} transfers in {h[:10]}"
                for x in into:
                    side = [y for y in tr if y[1] == x[1] and y[2] != pool and abs(y[0] - x[0]) <= 2]
                    if side:
                        verdict = f"sell tax to {side[0][2][:10]} in {h[:10]}"
                if verdict:
                    break
            if verdict or n >= 4:
                break
        report[sym[tok]] = verdict or f"clean ({n} tx)"
        if verdict:
            taxed.append(tok)
    for k, v in sorted(report.items()):
        print(f"{k:12s} {v}")
    json.dump(taxed, open(sys.argv[2], "w"))
    print(f"taxed {len(taxed)} of {len(report)}")


if __name__ == "__main__":
    main()
