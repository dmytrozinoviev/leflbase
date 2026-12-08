import json, gzip, sys, statistics as st
sys.path.insert(0, "/home/ubuntu/research/ms")
from ms_scan import Chain, T
cfg = json.load(open("/home/ubuntu/research/ms/chains.json"))["1329"]
c = Chain(1329, cfg, lambda m: None)
PY = "0x2880ab155794e7179c9ee2e38200202908c17b43"
UPD = T("PriceFeedUpdate(bytes32,uint64,int64,uint64)")
SEI = "0x53614f1cb0c031d4af66c04cb9c756234adad0e1cee85303795091499a4084eb"
ev = json.load(gzip.open("/home/ubuntu/research/ms/p2/out_1329/events.fixed.json.gz"))["events"]
for e in sorted([e for e in ev if e["segment"] == "open"], key=lambda e: -(e.get("premium_usd") or 0))[:3]:
    N = e["block"]; ups = []
    for b in range(N - 3000, N + 1, 1000):
        ups += c.rpc("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(min(N, b + 999)), "address": PY, "topics": [UPD, SEI]}])
    ups = [(int(x["blockNumber"], 16), int(x["transactionIndex"], 16), x["transactionHash"]) for x in ups]
    last = [u for u in ups if u[0] < N or (u[0] == N and u[1] < 99)]
    gaps = [b - a for (a, _, _), (b, _, _) in zip(ups, ups[1:])]
    print(f"{e['coll_sym']}/{e['debt_sym']} ${e.get('premium_usd'):,.0f} N={N}: апдейтов SEI/USD за 3000 бл {len(ups)}, "
          f"интервал p50 {st.median(gaps) if gaps else '-'} бл; последний до ликвидации Δ={N - last[-1][0] if last else None} бл")
    if last:
        t = c.rpc("eth_getTransactionByHash", [last[-1][2]], nonnull=True)
        print(f"   отправитель апдейта {t['from']} → {t['to']}")
h = c.head(); ups = []
for b in range(h - 3000, h, 1000):
    ups += c.rpc("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(b + 999), "address": PY, "topics": [UPD, SEI]}])
print(f"сейчас: апдейтов SEI/USD за 3000 блоков ({3000 * 0.46 / 60:.0f} мин): {len(ups)}")
