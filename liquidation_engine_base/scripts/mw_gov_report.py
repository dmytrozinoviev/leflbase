"""MW-GOV §0: разбор mw_gov_probe.py — сколько премии разлочивают исполнения governance Moonwell и кто её берёт.

    mw_gov_report.py probe.jsonl
"""
from __future__ import annotations

import json
import sys
import time
from collections import Counter, defaultdict


def main(path: str) -> None:
    rows = [json.loads(x) for x in open(path) if x.strip()]
    ex = [r for r in rows if r["kind"] == "executed"]
    qd = [r for r in rows if r["kind"] == "queued"]
    if not ex:
        print("исполнений нет")
        return
    span = (max(r["ts"] for r in ex) - min(r["ts"] for r in ex)) / 86400 or 1
    print(f"MW-GOV §0: исполнений {len(ex)} (очередей {len(qd)}) за ≈{span:.0f} сут")
    cut = [r for r in ex if any(c["new"] < c["old"] for c in r["cf"])]
    with_liq = [r for r in ex if r["liqs"]]
    print(f"  со снижением CF: {len(cut)}; с ликвидациями в +30 блоков: {len(with_liq)}")
    tot = Counter()
    cnt = Counter()
    by_liq = Counter()
    by_month = defaultdict(Counter)
    for r in ex:
        m = time.strftime("%Y-%m", time.gmtime(r["ts"]))
        for x in r["liqs"]:
            tot[x["where"]] += x["premium_usd"]
            cnt[x["where"]] += 1
            by_month[m][x["where"]] += x["premium_usd"]
            if x["where"] in ("exec_tx", "same_block"):
                by_liq[x["liquidator"]] += x["premium_usd"]
    print(f"  премия: в tx исполнения ${tot['exec_tx']:,.0f} ({cnt['exec_tx']}), в том же блоке "
          f"${tot['same_block']:,.0f} ({cnt['same_block']}), позже ≤30 бл. ${tot['later']:,.0f} ({cnt['later']})")
    print(f"  в месяц (tx исполнения + тот же блок): ${(tot['exec_tx'] + tot['same_block']) / span * 30:,.0f}")
    print("  по месяцам (exec_tx / same_block / later):")
    for m in sorted(by_month):
        c = by_month[m]
        print(f"    {m}: ${c['exec_tx']:,.0f} / ${c['same_block']:,.0f} / ${c['later']:,.0f}")
    print("  кто брал (exec_tx + same_block):")
    for a, v in by_liq.most_common(6):
        print(f"    {a[:12]} ${v:,.0f}")
    execs = Counter(r["from"][:12] + ("(напрямую)" if r["direct"] else "(контракт)") for r in with_liq)
    print("  кто исполнял предложения с ликвидациями: " + ", ".join(f"{k}×{v}" for k, v in execs.most_common(5)))
    print("  исполнения с премией ≥ $10:")
    for r in sorted(ex, key=lambda r: r["block"]):
        p = sum(x["premium_usd"] for x in r["liqs"] if x["where"] != "later")
        if p < 10:
            continue
        cfs = ", ".join(f"{c['m'][:8]} {c['old']:.2f}→{c['new']:.2f}" for c in r["cf"]) or "CF нет"
        fns = Counter(c["fn"] for c in r["calls"])
        print(f"    {time.strftime('%m-%d %H:%M', time.gmtime(r['ts']))} блок {r['block']} #{r['tx_index']} "
              f"prio {r['prio_gwei']:.2f} gwei газ {r['gas_used'] / 1e6:.2f}M: ${p:,.0f} ({len(r['liqs'])} ликв.) | {cfs} | "
              + ", ".join(f"{k}×{v}" for k, v in fns.most_common(4)))


if __name__ == "__main__":
    main(sys.argv[1])
