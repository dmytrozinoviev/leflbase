#!/usr/bin/env python3
"""BR14b разбор: реплей BR9 с MORPHO_V5_LEG_GAS_RACE=on против базы BR9e (тот же код, флаг off), событие к событию.

  BR14B_BASELINE=~/probes/br9e_20261005_1328/probe.jsonl python3 br14b_report.py probe.jsonl

Приёмка: (1) газ плана и чаевые за газ на крупных призах; (2) прибыль sim не теряется там, где гонки ставок нет;
(3) выигранные гонки при капитале полосы 0.005 / 0.1 / 0.3 ETH — модель BR13 Q4: наша ставка = 15% оценки / ETH /
газ плана (потолок 300 gwei), урезка 0.95 × баланс / лимит; would_take — берём при любой ставке, race_same_block —
если наша ставка выше ставки победителя, lost_late — нет. Соперники статичны. Только stdlib.
"""
import json
import os
import sys

PCT, TIP_MAX, MULT = 0.15, 300.0, 1.3


def load(path):
    out = {}
    for line in open(path):
        e = json.loads(line) if line.strip() else {}
        if e.get("k") == "ev" and e.get("in_perimeter"):
            out[e["tx"]] = e
    return out


new = load(sys.argv[1])
base = load(os.path.expanduser(os.environ.get("BR14B_BASELINE", "")))
both = [(base[t], new[t]) for t in new if t in base and "sim_usd" in base[t] and "sim_usd" in new[t]]


def gwei(e, eth, bal):
    if not e.get("est_usd") or not e.get("plan_gas") or not eth:
        return 0.0
    g = min(TIP_MAX, PCT * e["est_usd"] / eth * 1e18 / e["plan_gas"] / 1e9)
    if bal is not None:
        g = min(g, 0.95 * bal * 1e18 / (e["plan_gas"] * MULT) / 1e9)
    return max(0.0, g)


def wins(e, eth, bal):
    if e.get("cls") == "would_take":
        return True
    if e.get("cls") != "race_same_block" or (e.get("sim_usd") or 0) <= 0:
        return False
    return gwei(e, eth, bal) > (e.get("tip_gwei") or 0)


def q(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p * len(xs)))] if xs else float("nan")


print(f"BR14b — реплей с MORPHO_V5_LEG_GAS_RACE=on против BR9e. событий в периметре: новых {len(new)}, базы {len(base)}, "
      f"с sim в обоих {len(both)}")
ls = [n.get("leg_gas") for _b, n in both if n.get("leg_gas")]
print(f"второй проход: {len(ls)}, применён {sum(1 for x in ls if x['applied'])}, ноги стали меньше "
      f"{sum(1 for x in ls if x['legs_race'] < x['legs_base'])}; race_gwei p50 {q([x['race_gwei'] for x in ls], .5):.2f} "
      f"p90 {q([x['race_gwei'] for x in ls], .9):.1f} max {q([x['race_gwei'] for x in ls], 1):.1f}")

print("\n1. Газ и прибыль по призам (база → флаг)")
for lo, hi in ((0, 50), (50, 500), (500, 1e12)):
    rs = [(b, n) for b, n in both if lo <= (b.get("prem_usd") or 0) < hi]
    if not rs:
        continue
    print(f"  приз ${lo:,.0f}–{'∞' if hi > 1e11 else f'${hi:,.0f}'}: n={len(rs):3d}  газ p50 {q([b['sim_gas'] for b, _ in rs], .5) / 1e3:,.0f}k → "
          f"{q([n['sim_gas'] for _, n in rs], .5) / 1e3:,.0f}k  ног p50 {q([b.get('legs') or 0 for b, _ in rs], .5)} → "
          f"{q([n.get('legs') or 0 for _, n in rs], .5)}  sim ${sum(b['sim_usd'] for b, _ in rs):,.0f} → "
          f"${sum(n['sim_usd'] for _, n in rs):,.0f}  ставка p50 (без урезки) "
          f"{q([gwei(b, n.get('eth_usd'), None) for b, n in rs], .5):.1f} → {q([gwei(n, n.get('eth_usd'), None) for _, n in rs], .5):.1f} gwei")
rev_b = sum(1 for b, _ in both if b.get("cls") == "sim_revert")
rev_n = sum(1 for _, n in both if n.get("cls") == "sim_revert")
print(f"  sim_revert: {rev_b} → {rev_n}; итог sim ${sum(b['sim_usd'] for b, _ in both):,.0f} → ${sum(n['sim_usd'] for _, n in both):,.0f}")
worse = sorted(((n["sim_usd"] - b["sim_usd"], b, n) for b, n in both), key=lambda x: x[0])
print("  хуже всего (sim, флаг − база):")
for d, b, n in worse[:8]:
    if d >= -0.5:
        break
    print(f"    {b['bn']} {b['pair']:12s} приз ${b.get('prem_usd') or 0:,.0f}  ${b['sim_usd']:,.2f} → ${n['sim_usd']:,.2f} ({d:+,.2f})  "
          f"ног {b.get('legs')} → {n.get('legs')}  газ {b['sim_gas'] / 1e3:,.0f}k → {n['sim_gas'] / 1e3:,.0f}k  "
          f"race_gwei {(n.get('leg_gas') or {}).get('race_gwei')}  {b.get('cls')} → {n.get('cls')}")

print("\n2. Выигранные гонки (модель BR13 Q4; would_take — всегда, race_same_block — ставка выше победителя)")
for bal in (0.005, 0.1, 0.3, None):
    wb = [(b, n) for b, n in both if wins(b, n.get("eth_usd"), bal)]
    wn = [(b, n) for b, n in both if wins(n, n.get("eth_usd"), bal)]
    print(f"  полоса {'без урезки' if bal is None else f'{bal} ETH':>10}: база {len(wb):3d} побед ${sum(b['sim_usd'] for b, _ in wb) * (1 - PCT):>9,.0f}"
          f"  →  флаг {len(wn):3d} побед ${sum(n['sim_usd'] for _, n in wn) * (1 - PCT):>9,.0f}")
    gained = [(b, n) for b, n in both if wins(n, n.get("eth_usd"), bal) and not wins(b, n.get("eth_usd"), bal)]
    lost = [(b, n) for b, n in both if wins(b, n.get("eth_usd"), bal) and not wins(n, n.get("eth_usd"), bal)]
    if gained or lost:
        print(f"      +{len(gained)} (${sum(n['sim_usd'] for _, n in gained):,.0f}) / −{len(lost)} (${sum(b['sim_usd'] for b, _ in lost):,.0f})"
              + "".join(f"\n      + {b['bn']} {b['pair']} приз ${b.get('prem_usd') or 0:,.0f} победитель {b.get('tip_gwei') or 0:.1f} gwei: "
                        f"{gwei(b, n.get('eth_usd'), bal):.1f} → {gwei(n, n.get('eth_usd'), bal):.1f}" for b, n in
                        sorted(gained, key=lambda x: -(x[0].get('prem_usd') or 0))[:6]))
