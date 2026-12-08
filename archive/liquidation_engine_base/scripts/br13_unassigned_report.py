#!/usr/bin/env python3
"""BR13 разбор: ликвидации Morpho периметра ВНЕ окон раундов [transmit, N*+5] — кто, когда, сколько.

Вход — probe.jsonl пробника с строками `k=liq_u` (с 07.10 разбор; прогон `br13u_*`). Только stdlib.
До 26.08 у фидов периметра (кроме AAVE) Dual-раундов нет — ликвидации того времени «вне окон» по определению.

    python3 scripts/br13_unassigned_report.py ~/probes/br13u_<время>/probe.jsonl
"""
import json, sys, time, collections

U = [json.loads(l) for l in open(sys.argv[1]) if '"liq_u"' in l]
U = [u for u in U if u.get("k") == "liq_u"]
print(f"вне окон: {len(U)} событий, ${sum(u['prem_usd'] or 0 for u in U):,.0f}")


def lag(u):
    ls = [p["lag_blk"] for p in (u.get("prev") or [])]
    return min(ls) if ls else None


def bucket(v):
    if v is None:
        return "нет раунда фида"
    for lim, name in ((10, "≤10 бл (≤20 с)"), (30, "11–30 бл (≤1 мин)"), (150, "31–150 бл (≤5 мин)"),
                      (1800, "≤1 ч"), (43200, "≤1 сут")):
        if v <= lim:
            return name
    return "> 1 сут"


seg = collections.defaultdict(lambda: [0, 0.0])
for u in U:
    k = ("atlas" if u["atlas"] else "open", bucket(lag(u)))
    seg[k][0] += 1
    seg[k][1] += u["prem_usd"] or 0
print("\nсегмент × отставание от N* последнего раунда фида: событий / премия")
for k in sorted(seg, key=lambda k: -seg[k][1]):
    print(f"  {k[0]:5s} {k[1]:22s} {seg[k][0]:4d}  ${seg[k][1]:10,.0f}")

pairs = collections.defaultdict(lambda: [0, 0.0, 0.0])
for u in U:
    p = pairs[(u["pair"], "atlas" if u["atlas"] else "open")]
    p[0] += 1
    p[1] += u["prem_usd"] or 0
print("\nпо парам (≥ $100): пара, сегмент, событий, премия")
for k, v in sorted(pairs.items(), key=lambda kv: -kv[1][1]):
    if v[1] >= 100:
        print(f"  {k[0]:16s} {k[1]:5s} {v[0]:4d} ${v[1]:10,.0f}")

days = collections.defaultdict(lambda: [0, 0.0])
for u in U:
    if not u["atlas"]:
        d = days[u["blk"] // 43200]
        d[0] += 1
        d[1] += u["prem_usd"] or 0

who = collections.defaultdict(lambda: [0, 0.0, []])
for u in U:
    if not u["atlas"]:
        w = who[u["from"]]
        w[0] += 1
        w[1] += u["prem_usd"] or 0
        w[2].append(u["tip_gwei"] or 0)
print("\nоткрытые вне окон — топ отправителей: событий, премия, ставка p50/max gwei")
for a, w in sorted(who.items(), key=lambda kv: -kv[1][1])[:10]:
    t = sorted(w[2])
    print(f"  {a[:12]} {w[0]:4d} ${w[1]:9,.0f}  {t[len(t) // 2]:.4g}/{t[-1]:.4g}")

print("\nоткрытые вне окон ≥ $50: блок, пара, премия, отставание бл (раунд, разлочен), ставка, idx, отправитель")
for u in sorted(U, key=lambda u: u["blk"]):
    if not u["atlas"] and (u["prem_usd"] or 0) >= 50:
        pv = ", ".join(f"{'+'.join(p['assets'])} r{p['round']} {p['lag_blk']:+d}{' U' if p['unlocked'] else ''}"
                       for p in (u.get("prev") or []))
        print(f"  {u['blk']} {u['pair']:14s} ${u['prem_usd']:8,.0f} [{pv}] tip {u['tip_gwei']:.4g} idx {u['idx']} "
              f"{u['from'][:10]} bad_debt={u['bad_debt']}")
