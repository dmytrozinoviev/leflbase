import json, gzip, sys
sys.path.insert(0, "/home/ubuntu/research/ms")
from ms_scan import Chain
cfg = json.load(open("/home/ubuntu/research/ms/chains.json"))["1329"]
c = Chain(1329, cfg, lambda m: None)
API3 = "0x709944a48caf83535e43471680fda4905fb3920a"
ev = json.load(gzip.open("/home/ubuntu/research/ms/p2/out_1329/events.fixed.json.gz"))["events"]
for e in sorted([e for e in ev if e["segment"] == "open"], key=lambda e: -(e.get("premium_usd") or 0)):
    rc = c.rpc("eth_getTransactionReceipt", [e["tx"]], nonnull=True)
    a3 = [l["topics"][0][:10] for l in rc["logs"] if l["address"].lower() == API3]
    N = e["block"]; prev = []
    for b in range(N - 40, N + 1):
        for x in c.rpc("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(b), "address": API3}]) if b > N - 3 else []:
            prev.append((N - b, int(x["transactionIndex"], 16), x["topics"][0][:10]))
    print(f"{e['coll_sym']}/{e['debt_sym']} ${e.get('premium_usd') or 0:,.0f} idx {int(rc['transactionIndex'], 16)}: логи API3 в tx ликвидации {a3}; "
          f"в N−2..N: {prev}")
