"""Per-tx detail (key, nonce, tip, gas, profit) for a rival's txs in a block window from rival_scan output.

python rival_window.py <scan.jsonl> <contract> <from_block> <to_block> <out.jsonl>
"""
import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import b2_rivals as B   # noqa: E402

URLS = ["https://base.gateway.tenderly.co", "https://gateway.tenderly.co/public/base"]   # batch ≤ 5 (25 → 429), drpc batch 400
import time


def batch(calls):
    if len(calls) > 5:
        return batch(calls[:5]) + batch(calls[5:])
    for k, u in enumerate(URLS * 4):
        time.sleep(0.15 * k)
        try:
            body = json.dumps([{"jsonrpc": "2.0", "id": i, "method": m, "params": p} for i, (m, p) in enumerate(calls)]).encode()
            d = json.load(urllib.request.urlopen(urllib.request.Request(u, body, {"content-type": "application/json",
                                                                              "user-agent": "curl/8"}), timeout=30))
            d = sorted(d, key=lambda x: x["id"])
            if all(x.get("result") is not None for x in d):
                return [x["result"] for x in d]
        except Exception:   # noqa: BLE001
            pass
    raise RuntimeError("batch failed")


scan, C, b0, b1, OUT = sys.argv[1], sys.argv[2].lower(), int(sys.argv[3]), int(sys.argv[4]), sys.argv[5]
rows = [json.loads(l) for l in open(scan)]
rows = [r for r in rows if b0 <= r["b"] <= b1]
bf_cache = {}
out = open(OUT, "w")
for i in range(0, len(rows), 25):
    ch = rows[i:i + 25]
    txs = batch([("eth_getTransactionByHash", [r["h"]]) for r in ch])
    rcs = batch([("eth_getTransactionReceipt", [r["h"]]) for r in ch])
    need = sorted({r["b"] for r in ch} - set(bf_cache))
    if need:
        for b, blk in zip(need, batch([("eth_getBlockByNumber", [hex(b), False]) for b in need])):
            bf_cache[b] = int(blk["baseFeePerGas"], 16)
    for r, tx, rc in zip(ch, txs, rcs):
        hold = {C, tx["from"].lower()}
        fl = {}
        for lg in rc["logs"]:
            t = lg["topics"]
            if t and t[0] == B.T_TRANSFER and len(t) == 3:
                fr, to, v = "0x" + t[1][-40:], "0x" + t[2][-40:], int(lg["data"], 16)
                tok = lg["address"].lower()
                if to in hold:
                    fl[tok] = fl.get(tok, 0) + v
                if fr in hold:
                    fl[tok] = fl.get(tok, 0) - v
        egp, gas = int(rc["effectiveGasPrice"], 16), int(rc["gasUsed"], 16)
        out.write(json.dumps({**r, "from": tx["from"].lower(), "nonce": int(tx["nonce"], 16), "gas_limit": int(tx["gas"], 16),
                              "gas": gas, "tip_gwei": (egp - bf_cache[r["b"]]) / 1e9, "max_fee": int(tx.get("maxFeePerGas", "0x0"), 16) / 1e9,
                              "l1": int(rc.get("l1Fee", "0x0"), 16), "cost_wei": gas * egp + int(rc.get("l1Fee", "0x0"), 16),
                              "flow": {k: str(v) for k, v in fl.items() if v}, "inp5": tx["input"][:12],
                              "n_tx_block": None}) + "\n")
    print(i, len(rows), file=sys.stderr, flush=True)
