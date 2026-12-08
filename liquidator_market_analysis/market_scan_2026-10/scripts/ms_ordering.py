#!/usr/bin/env python3
"""Фаза 1, п. 1.4 (README §12.1) — K2 по сети: решает ли ставка газа (обобщение HyperEVM H3 на --chain).

По выборке открытых ликвидаций сети (топ --top по долгу + --rand случайных; крах 10–11.10.2025 — не больше --crash):
  1. блок упорядочен по приоритетной цене (PGA) или по приходу (FCFS)? — доля блоков (> 1 tx), где эффективный
     приоритет не растёт с индексом; ранг приоритета победителя; приоритет победителя / медиана приоритета блока;
  2. конкуренты в N…N+--after: tx к известным контрактам-ликвидаторам сети (все tx.to событий) или с адресом
     заёмщика во входе — сколько, сколько ревертов и почём (цена проигрыша);
  3. полная комиссия победителя / премия (из скана; премия по протоколу — если есть bonus.json).

    python ms_ordering.py --chains chains.json --out out --chain 10 [--top 60 --rand 60] > report
Выход: <out>/ordering_<chain>.json.gz + сводка в stdout.
"""
import argparse
import gzip
import json
import os
import random
import statistics as st
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ms_scan import Chain  # noqa: E402
from ms_bonus import key  # noqa: E402

CRASH = (1760054400, 1760227200)                       # 10.10.2025 00:00 — 12.10.2025 00:00 UTC


def h(x):
    return int(x, 16) if isinstance(x, str) else (x or 0)


def prio(t, base):
    if t.get("maxPriorityFeePerGas") is not None:
        return max(0, min(h(t["maxPriorityFeePerGas"]), h(t["maxFeePerGas"]) - base))
    return max(0, h(t.get("gasPrice")) - base)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chains", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--chain", required=True)
    ap.add_argument("--top", type=int, default=60)
    ap.add_argument("--rand", type=int, default=60)
    ap.add_argument("--crash", type=int, default=20)
    ap.add_argument("--min-prem", type=float, default=20)
    ap.add_argument("--after", type=int, default=2)
    ap.add_argument("--nodes", default="", help="URL узлов через запятую вместо узлов из chains (Tenderly режет 429)")
    a = ap.parse_args()

    def log(m):
        print(f"[{time.strftime('%H:%M:%S', time.gmtime())}Z] {m}", file=sys.stderr, flush=True)
    cfg = json.load(open(a.chains))[a.chain]
    c = Chain(int(a.chain), cfg, log)
    if a.nodes:
        c.call_nodes = a.nodes.split(",")
    d = json.load(gzip.open(os.path.join(a.out, f"{a.chain}.json.gz"), "rt"))
    br = {}
    bp = os.path.join(a.out, "bonus.json")
    if os.path.exists(bp):
        br = json.load(open(bp)).get(a.chain, {})

    def prem(e):
        r = br.get(key(e)) if key(e) else None
        if r is not None and e.get("debt_usd") and e["protocol"] != "euler_v2":
            return e["debt_usd"] * r
        p, dbt = e.get("premium_usd") or 0, e.get("debt_usd") or 0
        if dbt > 0 and e.get("coll_usd") and not 0.85 <= e["coll_usd"] / dbt <= 1.35:   # чистка как в ms_report
            return dbt * 0.07                                                      # (Silo same-asset → $10^14)
        return p
    ev = [e for e in d["events"] if e.get("tx_to")]
    bots = {e["tx_to"] for e in ev}
    op = [e for e in ev if e.get("segment") == "open" and prem(e) >= a.min_prem]
    crash = sorted([e for e in op if CRASH[0] <= e["ts"] < CRASH[1]], key=lambda e: -prem(e))[:a.crash]
    rest = [e for e in op if not CRASH[0] <= e["ts"] < CRASH[1]]
    top = sorted(rest, key=lambda e: -prem(e))[:a.top]
    random.seed(7)
    pool = [e for e in rest if e not in top]
    sel = {e["tx"]: e for e in crash + top + random.sample(pool, min(a.rand, len(pool)))}
    log(f"[{d['name']}] событий {len(sel)} (крах {len(crash)}, топ {len(top)}), ботов {len(bots)}, узлы {c.call_nodes[:3]}")

    def block(n):
        return c.cached(("blk", n), lambda: c.rpc("eth_getBlockByNumber", [hex(n), True], nonnull=True))

    def block_rc(n):
        """Все квитанции блока одним запросом (на Base — сотни tx к ботам в блоке; по одной — сутки); None — узел не умеет."""
        def get():
            try:
                return {r["transactionHash"]: r for r in c.rpc("eth_getBlockReceipts", [hex(n)], nonnull=True, timeout=30)}
            except Exception:                           # noqa: BLE001
                return None
        return c.cached(("brc", n), get)

    def receipt(tx, n):
        m = block_rc(n)
        if m and tx in m:
            return m[tx]
        return c.cached(("rc", tx), lambda: c.rpc("eth_getTransactionReceipt", [tx], nonnull=True))

    def one(e):
        try:
            n = e["block"]
            b = block(n)
            base = h(b.get("baseFeePerGas"))
            txs = b["transactions"]
            pr = [prio(t, base) for t in txs]
            ordered = all(pr[i] >= pr[i + 1] for i in range(len(pr) - 1))
            # мягкая метрика: доля соседних пар со строго разным приоритетом, идущих по убыванию (PGA → ~1, FCFS → ~0.5)
            neq = [(pr[i], pr[i + 1]) for i in range(len(pr) - 1) if pr[i] != pr[i + 1]]
            desc = sum(x > y for x, y in neq) / len(neq) if neq else None
            wi = next((i for i, t in enumerate(txs) if t["hash"] == e["tx"]), None)
            wp = pr[wi] if wi is not None else None
            borrower = (e.get("borrower") or "")[2:]
            comp = []
            for k in range(0, a.after + 1):
                bb = b if k == 0 else block(n + k)
                for t in bb["transactions"]:
                    if t["hash"] == e["tx"]:
                        continue
                    to = (t.get("to") or "").lower()
                    inp = (t.get("input") or "").lower()
                    if to in bots or (borrower and borrower in inp):
                        r = receipt(t["hash"], n + k)
                        gu, eg = h(r.get("gasUsed")), h(r.get("effectiveGasPrice") or t.get("gasPrice"))
                        l1 = h(r.get("l1Fee")) if isinstance(r.get("l1Fee"), str) else 0
                        comp.append({"dblock": k, "to": to, "status": h(r.get("status")), "gas_used": gu,
                                     "fee_native": (gu * eg + l1) / 1e18})
            npx = e["fee_usd"] / e["fee_native"] if e.get("fee_usd") and e.get("fee_native") else None
            return {"tx": e["tx"], "ts": e["ts"], "prem": prem(e), "fee_usd": e.get("fee_usd"), "npx": npx,
                    "n_tx": len(txs), "ordered": ordered, "desc_pairs": desc, "winner_idx": wi,
                    "prio_rank": None if wp is None else sum(1 for p in pr if p > wp),
                    "prio_x_med": None if wp is None or not st.median(pr) else wp / st.median(pr),
                    "crash": CRASH[0] <= e["ts"] < CRASH[1], "competitors": comp}
        except Exception as ex:                         # noqa: BLE001
            return {"tx": e["tx"], "error": str(ex)[:120]}

    out = []
    with ThreadPoolExecutor(8) as ex:
        for i, r in enumerate(ex.map(one, sel.values())):
            out.append(r)
            if i % 10 == 0:
                log(f"{i}/{len(sel)}")
    json.dump(out, gzip.open(os.path.join(a.out, f"ordering_{a.chain}.json.gz"), "wt"))
    ok = [r for r in out if "error" not in r]
    print(f"\n### {d['name']} ({a.chain}): K2 — упорядочивание и цена проигрыша; событий {len(ok)} (ошибок {len(out) - len(ok)})")
    for lab, f in (("вне краха", lambda r: not r["crash"]), ("крах 10.10.2025", lambda r: r["crash"])):
        R = [r for r in ok if f(r)]
        if not R:
            continue
        multi = [r for r in R if r["n_tx"] > 1]
        comp = [x for r in R for x in r["competitors"]]
        rev = [x for x in comp if x["status"] == 0]
        fee = [r["fee_usd"] / r["prem"] for r in R if r.get("fee_usd") is not None and r["prem"] > 0]
        rev_usd = sum(x["fee_native"] * (r["npx"] or 0) for r in R for x in r["competitors"] if x["status"] == 0)
        xm = [r["prio_x_med"] for r in R if r["prio_x_med"] is not None]
        print(f"  [{lab}] событий {len(R)}, премия ${sum(r['prem'] for r in R):,.0f}; tx в блоке p50 "
              f"{st.median(r['n_tx'] for r in R)}; блоков >1 tx {len(multi)}, упорядочены по приоритету "
              f"{sum(r['ordered'] for r in multi)} ({sum(r['ordered'] for r in multi) / max(1, len(multi)):.0%})")
        dp = [r["desc_pairs"] for r in R if r.get("desc_pairs") is not None]
        print(f"    соседних пар по убыванию приоритета p50 {st.median(dp) if dp else 0:.0%} (PGA → 100%, FCFS → ~50%)")
        print(f"    победитель: индекс 0 — {sum(r['winner_idx'] == 0 for r in R)}, ранг приоритета 0 — "
              f"{sum(r['prio_rank'] == 0 for r in R)}; приоритет / медиана блока p50 "
              f"{st.median(xm) if xm else 0:.1f}×; полная комиссия / премия p50 {st.median(fee) if fee else 0:.1%}, "
              f"p90 {sorted(fee)[int(.9 * len(fee))] if fee else 0:.1%}")
        print(f"    конкуренты N…N+{a.after}: событий с конкурентами {sum(1 for r in R if r['competitors'])}, tx {len(comp)}, "
              f"ревертов {len(rev)} (${rev_usd:,.2f}, {rev_usd / max(1e-9, sum(r['prem'] for r in R)):.2%} премии); "
              f"газ реверта p50 {st.median([x['gas_used'] for x in rev]) if rev else 0:,.0f}; "
              f"кто ревертит {[(k[:10], v) for k, v in Counter(x['to'] for x in rev).most_common(4)]}")


if __name__ == "__main__":
    sys.exit(main())
