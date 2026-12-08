#!/usr/bin/env python3
"""MW-R3 (12.10.2026): гонка в блоке перехода по классам (из mw_r2_events) — где стоит победитель и кто проиграл.

Для каждого события Δ0 (переход в том же блоке) и выборки Δ1: блоки N−1, N, N+1 целиком (eth_getBlockByNumber + квитанции):
  - индекс победителя в N, число tx в N, приоритет победителя (effectiveGasPrice − baseFee) и его перцентиль в блоке;
  - реверты в N−1 / N / N+1 tx на контракты ликвидаторов Moonwell (все `liquidator` из LiquidateBorrow окна + обёртки):
    в N до победителя / после (проиграл гонку), в N−1 (рано), в N+1 (поздно).
Номер флешблока по истории не восстановить (границ нет в блоке) — только индекс.

    python mw_r3_race.py [n_событий]
"""
import gzip
import json
import os
import statistics
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

from mw_common import HERE, S, chain, da, iter_logs, load_meta

c = chain(gap=0.12)
meta = load_meta()
WR = {m["feed"] for m in meta["markets"] if m["wrapper"]}
evs = json.load(gzip.open(os.path.join(HERE, "mw_r2_events.json.gz")))
if len(sys.argv) > 1:                                     # дымовой тест: первые n событий
    evs = evs[:int(sys.argv[1])]
BOTS = set(WR)
for l in iter_logs(names={"LiquidateBorrow"}):
    BOTS.add(da(l, 0))
for e in json.load(gzip.open("/home/ubuntu/research/ms/out/8453.json.gz"))["events"]:   # ликвидаторы Compound v2 за год
    if e["protocol"] == "compound_v2" and e.get("liquidator"):
        BOTS.add(e["liquidator"].lower())
SEL = {S("liquidateBorrow(address,uint256,address)"), S("updatePriceEarlyAndLiquidate(address,uint256,address,address)")}
print(f"MW-R3 — гонка в блоке перехода; событий Δ0: {len(evs)}; адресов-ликвидаторов (контракты + обёртки) {len(BOTS)}\n")


def block_full(b):
    blk = c.rpc("eth_getBlockByNumber", [hex(b), True], nonnull=True, timeout=30)
    rc = c.rpc("eth_getBlockReceipts", [hex(b)], nonnull=True, timeout=30)
    st = {r["transactionHash"]: r for r in rc}
    base = int(blk.get("baseFeePerGas", "0x0"), 16)
    txs = []
    for t in blk["transactions"]:
        r = st.get(t["hash"], {})
        eg = int(r.get("effectiveGasPrice", "0x0"), 16)
        txs.append({"h": t["hash"], "i": int(t["transactionIndex"], 16), "to": (t.get("to") or "").lower(),
                    "from": t["from"].lower(), "ok": r.get("status") == "0x1", "prio": max(0, eg - base),
                    "sel": (t.get("input") or "")[:10],
                    "gas": int(r.get("gasUsed", "0x0"), 16)})
    return {"base": base, "txs": txs}


def one(e):
    try:
        N = e["block"]
        bN = block_full(N)
        w = next((t for t in bN["txs"] if t["h"] == e["tx"]), None)
        if not w:
            return {**e, "err": "tx победителя не найдена"}
        pr = sorted(t["prio"] for t in bN["txs"] if t["i"] > 0)
        pct = sum(1 for p in pr if p < w["prio"]) / max(1, len(pr))
        bot_to = lambda t: t["to"] in BOTS or t["sel"] in SEL  # noqa: E731
        rev = {"N_before": [t["i"] for t in bN["txs"] if not t["ok"] and bot_to(t) and t["i"] < w["i"]],
               "N_after": [t["i"] for t in bN["txs"] if not t["ok"] and bot_to(t) and t["i"] > w["i"]]}
        for d, k in ((-1, "N-1"), (1, "N+1")):
            bb = block_full(N + d)
            rev[k] = [t["i"] for t in bb["txs"] if not t["ok"] and bot_to(t)]
        return {**e, "w_idx": w["i"], "n_tx": len(bN["txs"]), "w_prio_gwei": w["prio"] / 1e9, "w_pct": pct,
                "med_prio_gwei": (statistics.median(pr) / 1e9) if pr else 0, "w_to": w["to"], "w_from": w["from"],
                "w_gas": w["gas"], "rev": rev}
    except Exception as ex:                             # noqa: BLE001
        return {**e, "err": str(ex)[:120]}


res = []
with ThreadPoolExecutor(3) as ex:
    for k, o in enumerate(ex.map(one, evs)):
        res.append(o)
        if k % 25 == 0:
            print(f"{k}/{len(evs)}", file=sys.stderr, flush=True)
ok = [r for r in res if "err" not in r]
print(f"обработано {len(ok)}, ошибок {len(res) - len(ok)}\n")


def q(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p * len(xs)))] if xs else None


by = defaultdict(list)
for r in ok:
    by[r["cls"]].append(r)
for k, rr in sorted(by.items(), key=lambda kv: -sum(r["pp"] for r in kv[1])):
    P = sum(r["pp"] for r in rr)
    idx = [r["w_idx"] for r in rr]
    print(f"── {k}: {len(rr)} соб, ${P:,.0f}")
    pos = [r["w_idx"] / max(1, r["n_tx"]) for r in rr]
    print(f"   позиция победителя в блоке (индекс / число tx ≈ флешблок прихода) p10/p50/p90 "
          f"{q(pos, .1):.0%}/{q(pos, .5):.0%}/{q(pos, .9):.0%}")
    print(f"   индекс победителя p10/p50/p90 {q(idx, .1)}/{q(idx, .5)}/{q(idx, .9)}; ≤3: {sum(i <= 3 for i in idx)}, "
          f"≤10: {sum(i <= 10 for i in idx)}; tx в блоке p50 {q([r['n_tx'] for r in rr], .5)}")
    print(f"   приоритет победителя p50 {q([r['w_prio_gwei'] for r in rr], .5):.4f} gwei (медиана блока "
          f"{q([r['med_prio_gwei'] for r in rr], .5):.4f}); перцентиль в блоке p50 {q([r['w_pct'] for r in rr], .5):.0%}")
    rv = Counter()
    for r in rr:
        for kk, v in r["rev"].items():
            rv[kk] += len(v)
    print(f"   реверты ботов: в N до победителя {rv['N_before']}, в N после {rv['N_after']}, в N−1 {rv['N-1']}, в N+1 {rv['N+1']}"
          f" (на событие: {sum(rv.values()) / len(rr):.1f})")
    win = Counter(r["liquidator"] for r in rr)
    print(f"   победители: " + ", ".join(f"{a[:10]}×{n}" for a, n in win.most_common(4)))
    big = sorted(rr, key=lambda r: -r["pp"])[:5]
    for r in big:
        print(f"     ${r['pp']:6,.0f} {r['coll']}/{r['debt']} idx {r['w_idx']}/{r['n_tx']} prio {r['w_prio_gwei']:.4f} gwei "
              f"(медиана {r['med_prio_gwei']:.4f}) реверты N:{len(r['rev']['N_before'])}+{len(r['rev']['N_after'])} "
              f"N+1:{len(r['rev']['N+1'])} победитель {r['liquidator'][:10]}")
    print()
json.dump(res, gzip.open(os.path.join(HERE, "mw_r3_race.json.gz"), "wt"))
