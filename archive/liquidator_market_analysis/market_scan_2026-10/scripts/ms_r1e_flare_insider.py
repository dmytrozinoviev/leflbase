#!/usr/bin/env python3
"""R1e (11.10): бэкран fast update на Flare — мемпул или инсайд? Совпадают ли ликвидаторы с отправителями submitAndPass.

1) для событий класса «Δ0 бэкран»: отправители submitAndPass перед победителем в блоке N; победитель — среди них?
2) отправители submitAndPass за --hours (выборка блоков) против всех EOA ликвидаторов R1 (победители + реверты).
3) фандинг: откуда пришли первые FLR на EOA победителей (общий источник с провайдерами?) — первая входящая tx не ищется
   без индексатора; печатаем nonce и баланс для справки.
"""
import gzip, json, random, sys, time
from collections import Counter
sys.path.insert(0, "/home/ubuntu/research/ms")
from ms_scan import Chain
SUB = "0x2ca6571daa15ce734bbd0bf27d5c9d16787fc33f"
cfg = json.load(open("/home/ubuntu/research/ms/chains.json"))["14"]
cfg["nodes"].append({"url": "https://flare.public-rpc.com", "head": 1})
c = Chain(14, cfg, lambda m: None)
c.call_nodes = ["https://rpc.ankr.com/flare", "https://flare.public-rpc.com", "https://flare-api.flare.network/ext/C/rpc"]
c.gap = 0.2
cls = json.load(gzip.open(sys.argv[1]))
rep = json.load(gzip.open(sys.argv[2]))["rows"]
liq_eoa = {o["from"] for o in rep} | {x for o in rep for x in o.get("rev_n", []) + o.get("rev_n1", [])}
liq_to = {o["to"] for o in rep}
bk = [o for o in cls if o["cls"].startswith("Δ0 бэкран")]
print(f"1) события «бэкран» {len(bk)}:")
same = 0
for o in sorted(bk, key=lambda o: -o["pp"]):
    b = c.rpc("eth_getBlockByNumber", [hex(o["block"]), True], nonnull=True)
    subs = [t for t in b["transactions"] if (t.get("to") or "").lower() == SUB and int(t["transactionIndex"], 16) < o["idx"]]
    snd = {t["from"].lower() for t in subs}
    hit = o["from"] in snd
    same += hit
    if o["pp"] >= 20:
        print(f"   ${o['pp']:>6,.0f} победитель {o['from'][:10]} idx {o['idx']}; submitAndPass перед ним {len(subs)} от {len(snd)} адресов; победитель среди них: {hit}")
print(f"   победитель = отправитель апдейта в том же блоке: {same}/{len(bk)}")
hd = c.head()
samp = random.Random(1).sample(range(hd - int(float(sys.argv[3]) * 3600 / c.bt), hd), int(sys.argv[4]))
senders = Counter()
for n in samp:
    b = c.rpc("eth_getBlockByNumber", [hex(n), True], nonnull=True)
    for t in b["transactions"]:
        if (t.get("to") or "").lower() == SUB:
            senders[t["from"].lower()] += 1
print(f"\n2) отправителей Submission в выборке {len(samp)} блоков за {sys.argv[3]} ч: {len(senders)}")
inter = liq_eoa & set(senders)
print(f"   EOA ликвидаторов R1 (победители+реверты): {len(liq_eoa)}; пересечение с отправителями Submission: {len(inter)} {sorted(x[:10] for x in inter)}")
win = Counter(o["from"] for o in cls)
print("\n3) крупные победители: nonce / баланс FLR")
for x, _ in win.most_common(6):
    nn = int(c.rpc("eth_getTransactionCount", [x, "latest"]), 16)
    bal = int(c.rpc("eth_getBalance", [x, "latest"]), 16) / 1e18
    print(f"   {x} nonce {nn:,} баланс {bal:,.0f} FLR; среди Submission: {x in senders}")
