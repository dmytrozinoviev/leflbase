import json, gzip, sys
sys.path.insert(0, "/home/ubuntu/research/ms")
from ms_scan import Chain, T
cfg = json.load(open("/home/ubuntu/research/ms/chains.json"))["1329"]
c = Chain(1329, cfg, lambda m: None)
PY = "0x2880ab155794e7179c9ee2e38200202908c17b43"
UPD = T("PriceFeedUpdate(bytes32,uint64,int64,uint64)")
ev = json.load(gzip.open("/home/ubuntu/research/ms/p2/out_1329/events.fixed.json.gz"))["events"]
op = [e for e in ev if e["segment"] == "open"]
n_self = 0
for e in sorted(op, key=lambda e: -(e.get("premium_usd") or 0)):
    rc = c.rpc("eth_getTransactionReceipt", [e["tx"]], nonnull=True)
    py = [l for l in rc["logs"] if l["address"].lower() == PY and l["topics"][0] == UPD]
    n_self += bool(py)
    print(f"{e['coll_sym']}/{e['debt_sym']} ${e.get('premium_usd') or 0:,.0f} ликв {e['liquidator'][:10]} "
          f"Pyth-апдейтов в той же tx: {len(py)}, idx {int(rc['transactionIndex'], 16)}")
print("самопуш Pyth в tx ликвидации:", n_self, "из", len(op))
