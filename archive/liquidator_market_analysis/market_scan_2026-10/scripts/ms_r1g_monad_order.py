#!/usr/bin/env python3
"""R1g (12.10): почему наша tx в b0+1 стоит низко (R1f: p50 индекс 14, ≤1 — 0%) — сортировка блока Monad по ставке
приоритета или по приходу. По блокам включения наших tx R1f: ставка (effective tip) каждой tx и её индекс; доля
пар «выше индексом и ниже ставкой» (инверсии) — 0% = строго по ставке; наша ставка против стоящих выше.

    python ms_r1g_monad_order.py r1f_send.json.gz > r1g_order.txt
"""
import gzip, json, sys, time, urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

US = ["https://rpc1.monad.xyz", "https://rpc3.monad.xyz", "https://rpc.monad.xyz"]


def rpc(m, p):
    for i in range(12):                                # 429 у официальных узлов — пауза и следующий узел
        try:
            u = US[i % len(US)]
            r = json.loads(urllib.request.urlopen(urllib.request.Request(u, json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode(),
                                                                        {"content-type": "application/json", "user-agent": "r1g"}), timeout=30).read())
            return r["result"]
        except Exception:                              # noqa: BLE001
            time.sleep(1 + i)
    raise RuntimeError(f"{m} {p}")


recs = [r for r in json.load(gzip.open(sys.argv[1]))["recs"] if r.get("blk")]
blocks = sorted({r["blk"] for r in recs})


def get(b):
    return b, rpc("eth_getBlockByNumber", [hex(b), True])


with ThreadPoolExecutor(2) as ex:
    B = dict(ex.map(get, blocks))
inv = tot = 0
above_tip, our_tip, ahead_lower, n = [], [], 0, 0
pos = Counter()
for r in recs:
    blk = B[r["blk"]]
    base = int(blk.get("baseFeePerGas", "0x0"), 16)

    def tip(t):
        if t.get("maxPriorityFeePerGas"):
            return min(int(t["maxPriorityFeePerGas"], 16), int(t["maxFeePerGas"], 16) - base) / 1e9
        return (int(t["gasPrice"], 16) - base) / 1e9
    txs = blk["transactions"]
    tips = [tip(t) for t in txs]
    for i in range(len(tips)):
        for j in range(i + 1, len(tips)):
            tot += 1
            inv += tips[i] < tips[j] - 1e-9
    me = r["idx"]
    our_tip.append(tips[me])
    above = tips[:me]
    above_tip += above
    ahead_lower += sum(1 for x in above if x < tips[me] - 1e-9)
    n += len(above)
    pos[(r["kind"], "выше нас ставка ≥ нашей" if all(x >= tips[me] - 1e-9 for x in above) else "есть выше с меньшей")] += 1
q = lambda l, p: sorted(l)[min(len(l) - 1, int(p * len(l)))]   # noqa: E731
print(f"R1g Monad: блоков {len(B)}, наших tx {len(recs)}")
print(f"инверсии ставки по всем парам в этих блоках (выше стоит меньшая ставка): {inv / tot:.1%} из {tot}")
print(f"наша ставка p50 {q(our_tip, .5):.2f} gwei; у стоящих выше нас: p10 {q(above_tip, .1):.2f} p50 {q(above_tip, .5):.2f} p90 {q(above_tip, .9):.2f} gwei")
print(f"стоящих выше нас с МЕНЬШЕЙ ставкой: {ahead_lower / max(1, n):.1%} из {n}")
print(f"по нашим tx: {dict(pos)}")
