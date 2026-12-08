#!/usr/bin/env python3
"""Отчёт по скану A1 (`base_aave_market.py --json`): куда уходит премия Aave v3 Base и что достаётся не-Atlas.

    python3 liquidator_market_analysis/base/aave_v3/scripts/base_aave_report.py liquidator_market_analysis/base/aave_v3/data/a1_365d.json.gz
"""
import gzip
import json
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timezone


def load(p):
    op = gzip.open if p.endswith(".gz") else open
    with op(p, "rt") as f:
        return json.load(f)


def day(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


def main():
    d = load(sys.argv[1])
    ev = d["events"]
    t0, t1 = day(ev[0]["ts"]), day(ev[-1]["ts"])
    span = (ev[-1]["ts"] - ev[0]["ts"]) / 86400
    print(f"Aave v3 Base: {len(ev)} ликвидаций, {t0} … {t1} ({span:.0f} сут), блоки {d['from_block']}..{d['to_block']}, "
          f"дропов {len(d['drops'])}, без цены {sum(1 for e in ev if e.get('premium_n') is None)}")
    P = lambda e: e.get("premium_n") or 0.0  # noqa: E731

    # ── сегменты ──
    seg = defaultdict(lambda: [0, 0.0, 0.0])
    for e in ev:
        s = seg[e["segment"]]
        s[0] += 1; s[1] += e.get("debt_usd") or 0; s[2] += P(e)
    tot = sum(v[2] for v in seg.values()) or 1
    print("\n── сегменты (год) ──")
    for k, (n, dbt, pr) in sorted(seg.items(), key=lambda kv: -kv[1][2]):
        print(f"  {k:8} {n:>6} событий  долг ${dbt:>13,.0f}  премия ${pr:>11,.0f}  {pr / tot * 100:5.1f}%")

    # ── Atlas: бид/премия, маржа солвера (по tx: бид один на tx) ──
    tx = defaultdict(lambda: {"prem": 0.0, "bid_usd": 0.0, "gas_usd": 0.0, "ops": 0, "ts": 0, "liq": set()})
    for e in ev:
        if e["segment"] != "atlas":
            continue
        t = tx[e["tx"]]
        eth = e.get("eth_usd") or 0
        t["prem"] += P(e); t["bid_usd"] = e["bid_wei"] / 1e18 * eth; t["gas_usd"] = e["gas_eth"] * eth
        t["ops"] = e["n_solver_ops"]; t["ts"] = e["ts"]; t["liq"].add(e["liquidator"])
    ap = sum(t["prem"] for t in tx.values()); ab = sum(t["bid_usd"] for t in tx.values())
    ag = sum(t["gas_usd"] for t in tx.values())
    no_bid = [t for t in tx.values() if t["bid_usd"] == 0]
    print(f"\n── Atlas: {len(tx)} tx, премия ${ap:,.0f}, бид ${ab:,.0f} ({ab / (ap or 1) * 100:.1f}%), газ ${ag:,.0f}, "
          f"солверу до слиппеджа ${ap - ab - ag:,.0f} ({(ap - ab - ag) / (ap or 1) * 100:.1f}%) ──")
    print(f"  tx без бида (bypass/свои): {len(no_bid)}, премия ${sum(t['prem'] for t in no_bid):,.0f}")
    ops = [t["ops"] for t in tx.values() if t["ops"]]
    if ops:
        print(f"  solverOps в tx: медиана {statistics.median(ops)}, >1 в {sum(1 for o in ops if o > 1)} из {len(ops)}")
    liq = defaultdict(float)
    for e in ev:
        if e["segment"] == "atlas":
            liq[e["liquidator"]] += P(e)
    print("  ликвидаторы Atlas:", ", ".join(f"{a[:10]} ${v:,.0f}" for a, v in sorted(liq.items(), key=lambda kv: -kv[1])[:6]))

    # ── месяцы ──
    print("\n── месяц: премия atlas / open / доля open ──")
    mon = defaultdict(lambda: defaultdict(float))
    for e in ev:
        mon[day(e["ts"])[:7]][e["segment"]] += P(e)
    for m in sorted(mon):
        a, o = mon[m]["atlas"], mon[m]["open"] + mon[m]["oev_bot"]
        print(f"  {m}  atlas ${a:>10,.0f}   open ${o:>9,.0f}   {o / ((a + o) or 1) * 100:5.1f}%")

    # ── открытый сегмент ──
    op = [e for e in ev if e["segment"] != "atlas"]
    print(f"\n── открытый сегмент: {len(op)} событий, премия ${sum(P(e) for e in op):,.0f} ──")
    ctx = defaultdict(lambda: [0, 0.0])
    for e in op:
        if P(e) >= 1:
            c = ctx[e.get("ctx", "?")]
            c[0] += 1; c[1] += P(e)
    for k, (n, pr) in sorted(ctx.items(), key=lambda kv: -kv[1][1]):
        print(f"  контекст {k:18} {n:>5} событий ≥$1  премия ${pr:>10,.0f}")
    print("  размеры призов (open):")
    for lo, hi in [(0, 1), (1, 10), (10, 100), (100, 1000), (1000, 1e12)]:
        xs = [P(e) for e in op if lo <= P(e) < hi]
        print(f"    ${lo:>5}–{hi if hi < 1e12 else '∞'}: {len(xs):>6} событий  ${sum(xs):>10,.0f}")
    pairs = defaultdict(float)
    for e in op:
        pairs[f"{e['coll_symbol']}/{e['debt_symbol']}"] += P(e)
    print("  пары:", ", ".join(f"{p} ${v:,.0f}" for p, v in sorted(pairs.items(), key=lambda kv: -kv[1])[:8]))
    wl = defaultdict(lambda: [0, 0.0, []])
    for e in op:
        w = wl[e["liquidator"]]
        w[0] += 1; w[1] += P(e)
        if P(e) >= 10:
            w[2].append(e["prio_gwei"])
    print("  победители (open):")
    for a, (n, pr, pg) in sorted(wl.items(), key=lambda kv: -kv[1][1])[:10]:
        print(f"    {a}  {n:>5} событий  ${pr:>9,.0f}   prio p50 (≥$10) {statistics.median(pg) if pg else 0:.4f} gwei")
    # газ победителя относительно премии на призах ≥ $10
    g = [(e["gas_eth"] * (e.get("eth_usd") or 0)) / P(e) for e in op if P(e) >= 10]
    if g:
        print(f"  газ/премия у победителя (≥$10): p50 {statistics.median(g) * 100:.1f}%, p90 "
              f"{sorted(g)[int(len(g) * 0.9)] * 100:.1f}%")

    # ── концентрация по дням ──
    dd = defaultdict(lambda: defaultdict(float))
    for e in ev:
        dd[day(e["ts"])][e["segment"] != "atlas"] += P(e)
    top = sorted(dd.items(), key=lambda kv: -(kv[1][False] + kv[1][True]))[:8]
    allp = sum(v[False] + v[True] for v in dd.values()) or 1
    print(f"\n── топ-дни (доля года: {sum(v[False] + v[True] for _, v in top[:3]) / allp * 100:.0f}% в 3 днях) ──")
    for dname, v in top:
        print(f"  {dname}  atlas ${v[False]:>10,.0f}   open ${v[True]:>9,.0f}")
    big = sorted((e for e in op if P(e) >= 50), key=lambda e: -P(e))[:15]
    print("\n── крупнейшие открытые события ──")
    for e in big:
        print(f"  {day(e['ts'])} {e['coll_symbol']}/{e['debt_symbol']:6} премия ${P(e):>8,.0f} ctx {e.get('ctx', '?'):16} "
              f"{e['liquidator'][:10]} prio {e['prio_gwei']} gwei  tx {e['tx'][:12]}")


if __name__ == "__main__":
    main()
