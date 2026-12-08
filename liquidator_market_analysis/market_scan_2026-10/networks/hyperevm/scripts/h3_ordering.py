#!/usr/bin/env python3
"""H3 — упорядочивание и конкуренция на HyperEVM: решает ли ставка газа (README §3, K2/R3).

Скан показал: газ победителя растёт с призом (15 gwei на мелочи → 5 000 gwei на событиях > $10k), комиссия ≈ 10–15%
премии. Вопросы:
  1. Блок упорядочен по приоритетной цене (PGA) или по времени прихода? — доля блоков события, где эффективный
     приоритет (gasPrice − baseFee, для 1559 min(tip, maxFee − baseFee)) не растёт с индексом; ранг победителя.
  2. Сколько конкурентов и во что им обходится проигрыш: в блоках N…N+2 tx к известным контрактам-ликвидаторам
     (все tx.to событий датасета + Atlas) или с адресом заёмщика во входе; их квитанции — статус, газ, комиссия.
  3. Большие/малые блоки HyperEVM (dual block): газ-лимит блока события и газ победителя.
Выборка: открытые/atlas/oracle-события с долгом ≥ --min-debt; крах 10–11.10.2025 — только топ --crash-top по долгу.

    python h3_ordering.py --chains ../chains.json --events ../out/999.json.gz --out h3_ordering.json.gz
"""
import argparse
import gzip
import json
import os
import statistics as st
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from ms_scan import Chain  # noqa: E402

ATLAS = "0xd72d821da82964c0546a5501347a3959808e072f"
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
    ap.add_argument("--events", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--nodes", default="sentio,stakely,drpc",
                    help="подстроки URL узлов; hypurrscan (IPv6 без ответа — висит connect) и rpc.hyperliquid.xyz (SYN без ответа) — вон")
    ap.add_argument("--min-debt", type=float, default=500)
    ap.add_argument("--crash-top", type=int, default=60)
    ap.add_argument("--max", type=int, default=600)
    ap.add_argument("--after", type=int, default=2, help="блоков после N для конкурентов")
    a = ap.parse_args()
    cfg = json.load(open(a.chains))["999"]

    def log(m):
        print(f"[{time.strftime('%H:%M:%S', time.gmtime())}Z] {m}", file=sys.stderr, flush=True)
    c = Chain(999, cfg, log)
    keep = a.nodes.split(",")
    c.call_nodes = [u for u in c.call_nodes if any(k in u for k in keep)]
    log(f"узлы: {c.call_nodes}")
    ev = json.load(gzip.open(a.events))["events"]
    liq = [e for e in ev if e.get("segment") in ("open", "atlas", "oracle_in_tx") and e.get("tx_to")]
    bots = {e["tx_to"] for e in liq} | {ATLAS}
    pick = [e for e in liq if (e.get("debt_usd") or 0) >= a.min_debt]
    crash = sorted([e for e in pick if CRASH[0] <= e["ts"] < CRASH[1]], key=lambda e: -e["debt_usd"])[:a.crash_top]
    rest = [e for e in pick if not CRASH[0] <= e["ts"] < CRASH[1]]
    sel = {e["tx"]: e for e in sorted(crash + rest, key=lambda e: -e["debt_usd"])[:a.max]}
    log(f"событий {len(sel)} (крах {len(crash)}, прочие {len(rest)}), известных ботов {len(bots)}")

    def block(n):
        return c.cached(("blk", n), lambda: c.rpc("eth_getBlockByNumber", [hex(n), True], nonnull=True))

    def receipt(tx):
        return c.cached(("rc", tx), lambda: c.rpc("eth_getTransactionReceipt", [tx], nonnull=True))

    def one(e):
        try:
            n = e["block"]
            b = block(n)
            base = h(b.get("baseFeePerGas"))
            txs = b["transactions"]
            pr = [prio(t, base) for t in txs]
            ordered = all(pr[i] >= pr[i + 1] for i in range(len(pr) - 1))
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
                        r = receipt(t["hash"])
                        gu, eg = h(r.get("gasUsed")), h(r.get("effectiveGasPrice") or t.get("gasPrice"))
                        comp.append({"dblock": k, "idx": h(t["transactionIndex"]), "to": to, "from": t["from"].lower(),
                                     "status": h(r.get("status")), "gas_used": gu, "eff_gwei": eg / 1e9,
                                     "fee_native": gu * eg / 1e18, "by_borrower": bool(borrower and borrower in inp)})
            return {"tx": e["tx"], "block": n, "ts": e["ts"], "protocol": e["protocol"], "emitter": e["emitter"],
                    "segment": e["segment"], "debt_usd": e["debt_usd"], "premium_usd": e.get("premium_usd"),
                    "fee_usd": e.get("fee_usd"), "winner_to": e["tx_to"], "gas_limit": h(b["gasLimit"]),
                    "gas_used_block": h(b["gasUsed"]), "n_tx": len(txs), "base_gwei": base / 1e9,
                    "ordered_by_prio": ordered, "winner_idx": wi, "winner_prio_gwei": None if wp is None else wp / 1e9,
                    "winner_prio_rank": None if wp is None else sum(1 for p in pr if p > wp),
                    "max_prio_gwei": max(pr) / 1e9 if pr else 0, "competitors": comp}
        except Exception as ex:                         # noqa: BLE001
            return {"tx": e["tx"], "error": str(ex)[:120]}

    out = []
    with ThreadPoolExecutor(8) as ex:
        for i, r in enumerate(ex.map(one, sel.values())):
            out.append(r)
            if i % 50 == 0:
                log(f"{i}/{len(sel)}")
    json.dump(out, gzip.open(a.out, "wt"))

    ok = [r for r in out if "error" not in r]
    print(f"H3 HyperEVM упорядочивание и конкуренция: событий {len(ok)} (ошибок {len(out) - len(ok)})")
    for lab, f in (("все", lambda r: True), ("крах 10.10.2025", lambda r: CRASH[0] <= r["ts"] < CRASH[1]),
                   ("с 02.2026", lambda r: r["ts"] >= 1769904000)):
        R = [r for r in ok if f(r)]
        if not R:
            continue
        multi = [r for r in R if r["n_tx"] > 1]
        comp = [x for r in R for x in r["competitors"]]
        rev = [x for x in comp if x["status"] == 0]
        print(f"\n[{lab}] событий {len(R)}; блоков с >1 tx {len(multi)}, из них упорядочены по приоритету "
              f"{sum(r['ordered_by_prio'] for r in multi)} ({sum(r['ordered_by_prio'] for r in multi) / max(1, len(multi)):.0%})")
        print(f"  индекс победителя: 0 — {sum(r['winner_idx'] == 0 for r in R)}, ранг приоритета 0 — "
              f"{sum(r['winner_prio_rank'] == 0 for r in R)}; tx в блоке p50 {st.median(r['n_tx'] for r in R)}; "
              f"газ-лимит блоков {Counter(r['gas_limit'] for r in R).most_common(3)}")
        print(f"  конкурентов N…N+{a.after}: событий с конкурентами {sum(1 for r in R if r['competitors'])}, tx {len(comp)}, "
              f"ревертов {len(rev)}, комиссия ревертов Σ {sum(x['fee_native'] for x in rev):.3f} HYPE, "
              f"p50 {st.median([x['fee_native'] for x in rev]) if rev else 0:.4f}; газ реверта p50 "
              f"{st.median([x['gas_used'] for x in rev]) if rev else 0:,.0f}")
        lost = Counter(x["to"] for x in rev)
        print(f"  кто ревертит (to): {[(k[:10], v) for k, v in lost.most_common(6)]}")


if __name__ == "__main__":
    main()
