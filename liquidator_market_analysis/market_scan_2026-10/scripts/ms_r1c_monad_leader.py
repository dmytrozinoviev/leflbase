#!/usr/bin/env python3
"""R1c (11.10): зависит ли победа на Monad от лидера блока.

A. Гонки ликвидаций (реплей R1): лидер (miner) блока N × победитель.
B. Реакция на апдейты Chainlink: блоки b0 с AnswerUpdated агрегаторов Neverland за --days (выборка --sample) →
   блок b0+1 целиком; отправители на индексах 1..--top против базы (случайные блоки) — кто реагирует на transmit;
   для реагирующих: кто первый в b0+1 в зависимости от лидера b0+1 (если первым всегда один и тот же — скорость не
   зависит от лидера; если по лидерам разный — решает расположение лидера).

    python ms_r1c_monad_leader.py --chains chains.json --replay r1_neverland.json.gz --days 7 --sample 1500 --out @DIR@/r1c.json.gz
"""
import argparse
import gzip
import json
import random
import statistics as st
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

from ms_scan import T, Chain

AGG = ["0x14ef5938cb0d1164516dd71fc656a8294570ca7e", "0x2a347b30e1da22ec136142cda88bec59fdb6e9d3",
       "0x3d21e2e680e2a60b440da427820aee2391375eb7", "0x7a0ec994daec8dc342c101e9bd5337a14fb39001",
       "0xc6d6f57efe5ce2769af0e0d8708477e4819f92d0", "0xdb749d445b34a2730490550ac8f3084b3ab0cf4a",
       "0xfeccbf9c82ff5231073580334dc605740309ebce", "0xff41ec24809387bdc239c2bb64299c3324f67ac6"]
ANSWER = T("AnswerUpdated(int256,uint256,uint256)")


def log(m):
    print(f"[{time.strftime('%H:%M:%S', time.gmtime())}Z] {m}", file=sys.stderr, flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chains", required=True)
    ap.add_argument("--replay", required=True)
    ap.add_argument("--days", type=float, default=7)
    ap.add_argument("--sample", type=int, default=1500)
    ap.add_argument("--top", type=int, default=5)
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    cfg = json.load(open(a.chains))["143"]
    c = Chain(143, cfg, log)
    c.call_nodes = [n["url"] for n in cfg["nodes"] if any(k in n["url"] for k in ("rpc1.monad", "rpc2.monad", "sentio", "originstake"))]
    logn = [u for u in c.call_nodes if "rpc1" in u or "rpc2" in u]

    def blk(n):
        return c.rpc("eth_getBlockByNumber", [hex(n), True], nonnull=True, timeout=30)

    # ── A: гонки ликвидаций ──
    rows = [o for o in json.load(gzip.open(a.replay))["rows"] if "error" not in o and o["dblk"] >= 1]
    with ThreadPoolExecutor(a.threads) as ex:
        bl = dict(zip([o["block"] for o in rows], ex.map(lambda o: blk(o["block"])["miner"].lower(), rows)))
    print("A. Гонки ликвидаций Neverland (Δ≥1): лидер блока N × победитель")
    lw = defaultdict(list)
    for o in rows:
        lw[bl[o["block"]]].append(o)
    print(f"  гонок {len(rows)}, разных лидеров {len(lw)}; лидеров с ≥2 гонками {sum(1 for v in lw.values() if len(v) > 1)}")
    for L, r in sorted(lw.items(), key=lambda kv: -len(kv[1])):
        if len(r) > 1:
            print(f"  лидер {L[:10]}: " + ", ".join(f"{o['from'][:10]} ${o['pp']:.0f}" for o in r))

    # ── A2: полный состав каждой гонки — все tx ботов в блоке N (победитель, реверты, ранний выход без реверта) ──
    blocks = {}
    with ThreadPoolExecutor(a.threads) as ex:
        for o, b in zip(rows, ex.map(lambda o: blk(o["block"]), rows)):
            blocks[o["block"]] = b
    kto = {o["to"] for o in rows}
    part = Counter()
    for o in rows:
        for t in blocks[o["block"]]["transactions"]:
            if 1 <= int(t["transactionIndex"], 16) <= 12:
                part[t["from"].lower()] += 1
    bots = {f for f, n in part.items() if n >= 4} | {o["from"] for o in rows}
    base = int(blocks[rows[0]["block"]].get("baseFeePerGas") or "0x0", 16)

    def tip(t):
        mp = t.get("maxPriorityFeePerGas")
        b = int(blocks_of[t["hash"]].get("baseFeePerGas") or "0x0", 16)
        return (min(int(mp, 16), int(t["maxFeePerGas"], 16) - b) if mp else int(t["gasPrice"], 16) - b) / 1e9
    blocks_of = {t["hash"]: blocks[o["block"]] for o in rows for t in blocks[o["block"]]["transactions"]}
    races = []
    for o in rows:
        seq = [(int(t["transactionIndex"], 16), t["from"].lower(), tip(t)) for t in blocks[o["block"]]["transactions"]
               if t["from"].lower() in bots and int(t["transactionIndex"], 16) >= 1]
        seq.sort()
        seen, order = set(), []
        for i, f, tp in seq:
            if f not in seen:
                seen.add(f)
                order.append((i, f, tp))
        races.append((o, order))
    print(f"\nA2. Состав гонок: ботов (≥4 появлений на индексах 1–12 в блоках гонок + победители) {len(bots)}")
    for o, order in sorted(races, key=lambda r: -r[0]["pp"])[:12]:
        print(f"  ${o['pp']:>6,.0f} лидер {bl[o['block']][:10]}: " + " → ".join(f"{f[:8]}({tp:.0f})" for i, f, tp in order[:7]))
    # попарный порядок
    pw = defaultdict(lambda: [0, 0])
    inv = tot = 0
    for o, order in races:
        fs = [f for _, f, _ in order]
        tps = [tp for _, _, tp in order]
        for x in range(len(fs)):
            for y in range(x + 1, len(fs)):
                A, B = sorted((fs[x], fs[y]))
                pw[(A, B)][0 if fs[x] == A else 1] += 1
                tot += 1
                inv += tps[x] < tps[y]
    print(f"  пар (раньше/позже) {tot}; из них раньше стоит бот с МЕНЬШЕЙ ставкой: {inv / max(1, tot):.0%} "
          f"(если бы блок сортировался по ставке — 0%)")
    st_pairs = [(A, B, v) for (A, B), v in pw.items() if sum(v) >= 4]
    print(f"  пар ботов, встретившихся ≥4 раз: {len(st_pairs)}")
    cons = []
    for A, B, (x, y) in sorted(st_pairs, key=lambda z: -sum(z[2])):
        p = max(x, y) / (x + y)
        cons.append(p)
        print(f"    {A[:10]} раньше {B[:10]}: {x}/{x + y}")
    if cons:
        print(f"  устойчивость порядка (доля встреч, где пара стоит «как обычно»): p50 {st.median(cons):.0%}, "
              f"min {min(cons):.0%} — 100% = жёсткая иерархия скорости, 50% = лотерея")
    rank = defaultdict(list)
    for o, order in races:
        for k, (_, f, _) in enumerate(order):
            rank[f].append(k + 1)
    print("  место бота в гонке (1 = первый среди ботов): " + ", ".join(
        f"{f[:10]} p50 {st.median(v):.0f} ({len(v)} гонок, первым {sum(1 for x in v if x == 1)})"
        for f, v in sorted(rank.items(), key=lambda kv: -len(kv[1]))[:10]))
    if a.sample <= 0:
        return

    # ── B: реакция на transmit ──
    hd = c.head()
    lo = hd - int(a.days * 86400 / c.bt)
    tx_blocks = set()
    win = 10000
    for b in range(lo, hd, win):
        for x in c.rpc("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(min(hd, b + win - 1)), "address": AGG,
                                        "topics": [ANSWER]}], nodes=logn, tries=8, timeout=60):
            tx_blocks.add(int(x["blockNumber"], 16))
    log(f"transmit-блоков за {a.days} сут: {len(tx_blocks)}")
    random.seed(1)
    samp = sorted(random.sample(sorted(tx_blocks), min(a.sample, len(tx_blocks))))
    base = sorted(random.sample(range(lo, hd), min(a.sample, len(tx_blocks))))

    def get(n):
        try:
            b = blk(n)
            return n, b["miner"].lower(), [(int(t["transactionIndex"], 16), t["from"].lower(), (t.get("to") or "").lower()) for t in b["transactions"]]
        except Exception as e:                          # noqa: BLE001
            return n, None, str(e)[:80]
    with ThreadPoolExecutor(a.threads) as ex:
        R = list(ex.map(get, [n + 1 for n in samp]))
        log("b0+1 готовы")
        B = list(ex.map(get, base))
    R = [r for r in R if r[1]]
    B = [r for r in B if r[1]]
    json.dump({"tx_blocks": len(tx_blocks), "R": R, "B": B, "A": [(o["block"], bl[o["block"]], o["from"], o["pp"]) for o in rows]},
              gzip.open(a.out, "wt"))

    def top_senders(S):
        cnt = Counter()
        for _, _, txs in S:
            for i, f, _ in txs:
                if 1 <= i <= a.top:
                    cnt[f] += 1
        return cnt
    cr, cb = top_senders(R), top_senders(B)
    print(f"\nB. Реакция на апдейты Chainlink: transmit-блоков за {a.days:.0f} сут {len(tx_blocks)} "
          f"({len(tx_blocks) / a.days:.0f}/сут), выборка b0+1 {len(R)}, база {len(B)}")
    i0 = Counter(t[0][1] for _, _, t in R if t)
    print("  индекс 0 в b0+1: " + ", ".join(f"{f[:10]} {v / len(R):.0%}" for f, v in i0.most_common(3)))
    print(f"  отправители на индексах 1..{a.top} в b0+1 (доля блоков) против случайных блоков:")
    react = []
    for f, n in cr.most_common(25):
        r, b = n / len(R), cb.get(f, 0) / len(B)
        tag = "реагирует" if r >= 0.02 and r > 3 * b else ""
        if tag:
            react.append(f)
        print(f"    {f[:12]} b0+1 {r:6.1%}  база {b:6.1%}  ×{r / b if b else float('inf'):5.1f} {tag}")
    if not react:
        return
    # кто первый из реагирующих в b0+1, по лидерам
    first = []
    for n, L, txs in R:
        rs = [(i, f) for i, f, _ in txs if f in react and i >= 1]
        if rs:
            first.append((L, min(rs)[1], min(rs)[0]))
    g = Counter(f for _, f, _ in first)
    print(f"\n  блоков b0+1 с реагирующим ботом: {len(first)} из {len(R)}; первый среди реагирующих (всего): " +
          ", ".join(f"{f[:10]} {v / len(first):.0%}" for f, v in g.most_common(6)))
    byL = defaultdict(Counter)
    for L, f, _ in first:
        byL[L][f] += 1
    big = [(L, cc) for L, cc in byL.items() if sum(cc.values()) >= 8]
    print(f"  лидеров с ≥8 такими блоками: {len(big)} (всего лидеров {len(byL)})")
    top1 = g.most_common(1)[0][0]
    shares = []
    for L, cc in sorted(big, key=lambda x: -sum(x[1].values())):
        n = sum(cc.values())
        shares.append(cc.get(top1, 0) / n)
        print(f"    лидер {L[:10]} блоков {n:>3}: " + ", ".join(f"{f[:10]} {v / n:.0%}" for f, v in cc.most_common(4)))
    if shares:
        print(f"  доля общего лидера гонки {top1[:10]} по лидерам блока: min {min(shares):.0%} p50 {st.median(shares):.0%} max {max(shares):.0%} "
              f"(в целом {g[top1] / len(first):.0%})")
    # доля попадания в b0+1 по ботам
    pres = Counter(f for _, _, txs in R for f in {f for i, f, _ in txs if f in react})
    print("  в скольких b0+1 бот присутствует вообще: " + ", ".join(f"{f[:10]} {v / len(R):.0%}" for f, v in pres.most_common(8)))


if __name__ == "__main__":
    main()
