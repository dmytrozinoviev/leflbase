#!/usr/bin/env python3
"""G6 (14.10): Gnosis — как берут лидеры года: в блоке transmit (бэкран из мемпула) или в следующем (по блоку).

Вход — события R1y (`networks/gnosis/data/r1y_aave.json.gz`, 204 ликвидации Aave V3 ≥ $5 за 365 сут, b0 — первый блок,
после которого позиция ликвидируема). Для каждого: логи AnswerUpdated (OCR1 и OCR2, любой адрес) в b0 и в N — индекс
transmit, цена; индекс и ставка ликвидации; кто стоял в N выше ликвидации. Только чтение.

    python ms_g6_gnosis_leaders.py > networks/gnosis/data/g6_leaders.txt
"""
import gzip, json, sys, time, urllib.request
from collections import Counter, defaultdict

U = "https://rpc.gnosischain.com"
# AnswerUpdated — у OCR1 (AccessControlledOffchainAggregator 3.0.0, фиды Gnosis до перехода) и у OCR2; лог
# NewTransmission у них разный (0xf6a97944… / 0xc797025f…) — первый прогон искал только OCR2 и нашёл 0 / 204
TRANSMIT_TOPIC = "0x0559884fd3a460db3073b7fc896cc77986f16e378210ded43186175bf646fc5f"
GWEI = 10 ** 9


def rpc(m, p):
    for i in range(4):
        try:
            r = urllib.request.Request(U, json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode(),
                                       {"Content-Type": "application/json", "User-Agent": "g6"})
            d = json.load(urllib.request.urlopen(r, timeout=30))
            if "error" in d:
                raise RuntimeError(d["error"])
            return d["result"]
        except Exception:                               # noqa: BLE001
            if i == 3:
                raise
            time.sleep(1 + i)


def price(tx, base):
    if int(tx.get("type", "0x0"), 16) >= 2:
        return min(int(tx["maxFeePerGas"], 16), base + int(tx["maxPriorityFeePerGas"], 16))
    return int(tx["gasPrice"], 16)


def q(v, p):
    v = sorted(v)
    return v[min(len(v) - 1, int(p * len(v)))] if v else float("nan")


blk_cache = {}


def block(n):
    if n not in blk_cache:
        blk_cache[n] = rpc("eth_getBlockByNumber", [hex(n), True])
    return blk_cache[n]


def transmits(n):
    return [(int(l["transactionIndex"], 16), l["address"].lower()) for l in
            rpc("eth_getLogs", [{"fromBlock": hex(n), "toBlock": hex(n), "topics": [TRANSMIT_TOPIC]}])]


def main():
    rows = json.load(gzip.open(sys.argv[1] if len(sys.argv) > 1 else "networks/gnosis/data/r1y_aave.json.gz"))["rows"]
    out = []
    for i, r in enumerate(rows):
        N, b0 = r["block"], r["b0"]
        tb0 = transmits(b0) if b0 != N else []
        tN = transmits(N)
        b = block(N)
        base = int(b["baseFeePerGas"], 16)
        txs = b["transactions"]
        li = r["idx"]
        o = {"tx": r["tx"], "N": N, "b0": b0, "d": r["dblk"], "liq": r["liquidator"], "from": r["from"], "pp": r["pp"],
             "cause": r.get("cause"), "idx": li, "ntx": len(txs), "liq_price": price(txs[li], base),
             "client": bytes.fromhex(b["extraData"][2:]).decode("latin1")[:20],
             "tb0": tb0, "tN": tN,
             "above": [[(t.get("to") or "").lower(), price(t, base)] for t in txs[:li]]}
        if b0 != N and tb0:
            bb = block(b0)
            o["b0_ntx"] = len(bb["transactions"])
            o["tb0_price"] = price(bb["transactions"][tb0[-1][0]], int(bb["baseFeePerGas"], 16))
        if tN:
            before = [x for x in tN if x[0] < li]
            o["tN_before"] = before
            if before:
                o["tN_price"] = price(txs[before[-1][0]], base)
        out.append(o)
        if i % 25 == 0:
            print(f"{i}/{len(rows)}", file=sys.stderr, flush=True)
    json.dump(out, gzip.open("networks/gnosis/data/g6_leaders.json.gz", "wt"))

    tot = sum(o["pp"] for o in out)
    print(f"G6 Gnosis: как брали ликвидации Aave V3 за год (R1y, {len(out)} событий, премия ${tot:,.0f})\n")
    print("Δ = N − b0; «transmit в b0» — в блоке, где позиция стала ликвидируемой, был лог AnswerUpdated (transmit):")
    for d in sorted({min(o["d"], 3) for o in out}):
        sub = [o for o in out if min(o["d"], 3) == d]
        lbl = f"Δ={d}" if d < 3 else "Δ≥3"
        w = sum(1 for o in sub if (o["tb0"] if o["d"] else o.get("tN_before")))
        print(f"  {lbl:<4} событий {len(sub):>3}  премия ${sum(o['pp'] for o in sub):>8,.0f} ({sum(o['pp'] for o in sub) / tot:5.1%})  "
              f"transmit в b0 (Δ=0: выше ликвидации в том же блоке) {w}/{len(sub)}")
    one = [o for o in out if o["d"] == 1]
    print(f"\nΔ=1 (взяли в следующем блоке, n={len(one)}):")
    print(f"  индекс ликвидации в N: p50 {q([o['idx'] for o in one], .5)}, 0 — {sum(1 for o in one if o['idx'] == 0) / len(one):.0%}, ≤2 — {sum(1 for o in one if o['idx'] <= 2) / len(one):.0%}")
    lp = [o["liq_price"] / GWEI for o in one]
    print(f"  цена газа ликвидации, gwei: p10 {q(lp, .1):.1f} p50 {q(lp, .5):.1f} p90 {q(lp, .9):.1f}")
    tp = [o["tb0_price"] / GWEI for o in one if "tb0_price" in o]
    if tp:
        print(f"  цена transmit в b0, gwei (потолок бэкрана): p10 {q(tp, .1):.3f} p50 {q(tp, .5):.3f} p90 {q(tp, .9):.3f}")
    tb = [(o["tb0"][-1][0], o["b0_ntx"]) for o in one if o["tb0"]]
    if tb:
        print(f"  индекс transmit в b0: p50 {q([a for a, _ in tb], .5)}; tx в b0 p50 {q([b for _, b in tb], .5)}")
    print(f"  клиент блока N: {dict(Counter(o['client'].split('/')[0].split(' v')[0] for o in one).most_common(4))}")
    print("\nΔ=0 (взяли в том же блоке, где позиция стала ликвидируемой):")
    for o in sorted([o for o in out if o["d"] == 0], key=lambda o: -o["pp"]):
        tb = o.get("tN_before") or []
        print(f"  {o['N']} ${o['pp']:>7,.0f} {o['liq'][:10]} idx {o['idx']:>3}/{o['ntx']:<3} transmit выше: "
              f"{[x[0] for x in tb] or '—'} цена ликв {o['liq_price'] / GWEI:.3f} gwei"
              + (f", transmit {o['tN_price'] / GWEI:.3f}" if "tN_price" in o else "") + f"  {o['client']}")

    print("\nлидеры: событий, премия, Δ (0 / 1 / ≥2), idx p50, цена p50 gwei")
    by = defaultdict(list)
    for o in out:
        by[o["from"]].append(o)
    for k, v in sorted(by.items(), key=lambda kv: -sum(o["pp"] for o in kv[1]))[:8]:
        dd = Counter(min(o["d"], 2) for o in v)
        print(f"  {k[:10]} {len(v):>3} ${sum(o['pp'] for o in v):>8,.0f}  Δ {dd.get(0, 0)}/{dd.get(1, 0)}/{dd.get(2, 0)}  "
              f"idx {q([o['idx'] for o in v], .5)}  {q([o['liq_price'] / GWEI for o in v], .5):.0f}")
    # Δ≥1, причина цена, transmit в b0: кто стоял бы ниже бэкрана — сколько премии без гонки в N
    cand = [o for o in out if o["d"] >= 1 and o["tb0"]]
    print(f"\nбэкран transmit в b0 (Δ≥1 и transmit в b0): событий {len(cand)}, премия ${sum(o['pp'] for o in cand):,.0f} "
          f"({sum(o['pp'] for o in cand) / tot:.0%}) — в блоке b0 за transmit никто не взял (иначе было бы Δ=0)")


if __name__ == "__main__":
    main()
