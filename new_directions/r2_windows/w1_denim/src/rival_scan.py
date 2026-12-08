"""All swaps where <contract> is the recipient (v3/Pancake/Slipstream Swap topic2) over the last H hours → tx list.

python rival_scan.py <contract> <hours> <out.jsonl>     read-only, free RPC rotation (b2_rivals.rpc)
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import b2_rivals as B   # noqa: E402

B.RPCS = ["https://base.gateway.tenderly.co", "https://gateway.tenderly.co/public/base"]   # topic-only getLogs ≤ 1000 blocks (21.11, from Mac)

SW = [B.T_SWAP_V3, B.T_SWAP_PCS]
C, H, OUT = sys.argv[1].lower(), float(sys.argv[2]), sys.argv[3]
head = int(B.rpc("eth_blockNumber", []), 16)
start = head - int(H * 3600 * 5)
topic = "0x" + "0" * 24 + C[2:]
seen = {}
step = 1000
b = start
while b <= head:
    to = min(head, b + step - 1)
    try:
        logs = B.rpc("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(to), "topics": [SW, None, topic]}])
    except RuntimeError as e:
        if step > 250:
            step //= 2
            continue
        raise
    for lg in logs:
        h = lg["transactionHash"]
        r = seen.setdefault(h, {"h": h, "b": int(lg["blockNumber"], 16), "idx": int(lg["transactionIndex"], 16), "pools": []})
        r["pools"].append(lg["address"].lower())
    b = to + 1
    print(f"{b - start}/{head - start} tx {len(seen)}", file=sys.stderr, flush=True)
with open(OUT, "w") as f:
    for r in sorted(seen.values(), key=lambda r: r["b"]):
        f.write(json.dumps(r) + "\n")
print("swaps-tx", len(seen))
