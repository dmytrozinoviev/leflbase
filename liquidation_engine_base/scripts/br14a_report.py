#!/usr/bin/env python3
"""BR14a разбор: probe.jsonl `br14a_gas_probe.py` → report.txt. Только stdlib.

Разложение разрыва «наш лимит / газ победителя» на три множителя (см. пробник):
  лимит/факт (запас ×MULT), модель/факт (делитель ставки), наш факт / победитель (маршрут).
"""
import collections
import json
import sys

rows = [json.loads(line) for line in open(sys.argv[1]) if line.strip()]
meta = next((r for r in rows if r["k"] == "meta"), {})
EV = [r for r in rows if r["k"] == "ev" and "rpc_fail" not in r]
OK = [r for r in EV if r["sim_ok"]]
ALLW = [r for r in rows if r["k"] in ("ev", "liq") and "rpc_fail" not in r and r.get("w_status") == 1]


def q(xs, p):
    xs = sorted(x for x in xs if x is not None)
    return xs[min(len(xs) - 1, int(p * len(xs)))] if xs else float("nan")


def k(x):
    return f"{x / 1e3:,.0f}k"


def line(title, rs):
    if not rs:
        return f"  {title:22s} n=0"
    return (f"  {title:22s} n={len(rs):3d}  план {k(q([r['plan_gas'] for r in rs], .5)):>6}  "
            f"факт {k(q([r['our_used'] for r in rs], .5)):>6}  лимит {k(q([r['limit'] for r in rs], .5)):>6}  "
            f"лимит/факт {q([r['limit'] / r['our_used'] for r in rs], .5):.2f} (p90 "
            f"{q([r['limit'] / r['our_used'] for r in rs], .9):.2f})  план/факт "
            f"{q([r['plan_gas'] / r['our_used'] for r in rs], .5):.2f} [{q([r['plan_gas'] / r['our_used'] for r in rs], .1):.2f}…"
            f"{q([r['plan_gas'] / r['our_used'] for r in rs], .9):.2f}]")


print(f"BR14a — газ планов v5 против победителей. br9e событий {meta.get('ev')}, br13 ликвидаций {meta.get('liq')}, "
      f"MULT {meta.get('mult')}, rpc {meta.get('rpc')} (сбоев {meta.get('rpc_fail')}), {meta.get('sec')} с")
fails = [r for r in rows if "rpc_fail" in r]
print(f"сбоев RPC по строкам: {len(fails)} (вне разбора, не нули)\n")

print("1. Наш газ: модель (делитель ставки), факт исполнения (зонд + 21k + calldata), лимит (резерв полосы)")
by_legs = collections.defaultdict(list)
for r in OK:
    by_legs[min(r["legs"] or 0, 4)].append(r)
for n in sorted(by_legs):
    print(line(f"ног {n}{'+' if n == 4 else ''}", by_legs[n]))
print(line("все", OK))
by_pair = collections.defaultdict(list)
for r in OK:
    by_pair[r["pair"]].append(r)
for p, rs in sorted(by_pair.items(), key=lambda x: -len(x[1]))[:8]:
    print(line(p, rs))
print(f"  calldata: наш p50 {q([r['our_cd'] for r in OK], .5):.0f} Б ({k(q([r['our_intr'] for r in OK], .5))} с 21k), "
      f"победителя p50 {q([r['w_cd'] for r in OK if 'w_cd' in r], .5):.0f} Б")

print("\n2. Та же ликвидация: наш факт / факт победителя (gasUsed квитанции)")
pairs = [r for r in OK if r.get("w_used") and r.get("w_status") == 1]


def cmp(title, rs):
    if not rs:
        print(f"  {title:24s} n=0")
        return
    rr = [r["our_used"] / r["w_used"] for r in rs]
    ll = [r["limit"] / r["w_used"] for r in rs]
    print(f"  {title:24s} n={len(rs):3d}  наш/их p50 {q(rr, .5):.2f} [p10 {q(rr, .1):.2f} p90 {q(rr, .9):.2f}]  "
          f"лимит/их p50 {q(ll, .5):.2f}  хопов у нас p50 {q([r['hops'] for r in rs], .5)}  "
          f"обменов у них p50 {q([r['w_swaps'] for r in rs], .5)}  их газ p50 {k(q([r['w_used'] for r in rs], .5))}")


cmp("все", pairs)
cmp("лидер 0x0d35bdf9", [r for r in pairs if r["leader"]])
cmp("приз ≥ $500", [r for r in pairs if (r["prem_usd"] or 0) >= 500])
cmp("приз $50–500", [r for r in pairs if 50 <= (r["prem_usd"] or 0) < 500])
cmp("приз < $50", [r for r in pairs if (r["prem_usd"] or 0) < 50])
pp =collections.defaultdict(list)
for r in pairs:
    pp[r["pair"]].append(r)
for p, rs in sorted(pp.items(), key=lambda x: -len(x[1]))[:8]:
    cmp(p, rs)
print("  ноги×хопы у нас против обменов у победителя (n):")
grid = collections.Counter((r["legs"], r["hops"], r["w_swaps"]) for r in pairs)
for (lg, hp, ws), n in grid.most_common(12):
    print(f"    ног {lg} хопов {hp} ↔ обменов {ws}: {n}")

print("\n3. Победители (все не-Atlas, br9e + br13 26.08–07.10): газ по числу обменов и по адресу")
sw = collections.defaultdict(list)
for r in ALLW:
    sw[min(r["w_swaps"], 5)].append(r)
for n in sorted(sw):
    rs = sw[n]
    print(f"  обменов {n}{'+' if n == 5 else ''}: n={len(rs):3d}  газ p50 {k(q([r['w_used'] for r in rs], .5))} "
          f"[p10 {k(q([r['w_used'] for r in rs], .1))} p90 {k(q([r['w_used'] for r in rs], .9))}]  "
          f"флеш {sum(1 for r in rs if r['w_flash'])}  премия ${sum(r['prem_usd'] or 0 for r in rs):,.0f}")
who = collections.defaultdict(list)
for r in ALLW:
    who[r["w_from"]].append(r)
print("  крупнейшие по премии адреса:")
for a, rs in sorted(who.items(), key=lambda x: -sum(r["prem_usd"] or 0 for r in x[1]))[:10]:
    print(f"    {a[:12]} n={len(rs):3d} премия ${sum(r['prem_usd'] or 0 for r in rs):>8,.0f}  газ p50 "
          f"{k(q([r['w_used'] for r in rs], .5)):>6} лимит p50 {k(q([r['w_limit'] for r in rs], .5)):>6} "
          f"(лимит/факт {q([r['w_limit'] / r['w_used'] for r in rs], .5):.2f})  обменов p50 "
          f"{q([r['w_swaps'] for r in rs], .5)}  чаевые p50 {q([r['tip_gwei'] or 0 for r in rs], .5):.2f} gwei  "
          f"→ {rs[0]['w_to'][:10]} {rs[0]['w_sel']}")

print("\n4. Лидер 0x0d35bdf9 — по каждой ликвидации")
for r in sorted([r for r in ALLW if r["leader"]], key=lambda r: -(r["prem_usd"] or 0)):
    ours = (f"наш план: ног {r['legs']} хопов {r['hops']} {'/'.join(r['venues'])} факт {k(r['our_used'])} "
            f"лимит {k(r['limit'])}" if r["k"] == "ev" else "нашего плана нет (вне окна BR9e)")
    print(f"  {r['bn']} {r['pair']:12s} ${r['prem_usd'] or 0:>7,.0f} газ {k(r['w_used']):>6} (лимит {k(r['w_limit'])}) "
          f"обменов {r['w_swaps']} {r['w_sw']} пулов {r['w_pools']} флеш {r['w_flash']} чаевые {r['tip_gwei'] or 0:.1f} "
          f"| {ours}")

print("\n5. Итог: потолок чаевых при урезке под баланс = 0.95 × баланс / лимит (на 0.005 ETH полосы)")
if pairs:
    lim = q([r["limit"] for r in pairs], .5)
    used = q([r["our_used"] for r in pairs], .5)
    win = q([r["w_used"] for r in pairs], .5)
    big = [r for r in pairs if (r["prem_usd"] or 0) >= 500]
    for title, g in (("сейчас (лимит = план × MULT)", lim), ("лимит = наш факт × 1.1", used * 1.1),
                     ("лимит = газ победителя × 1.1", win * 1.1)):
        print(f"  {title:32s} газ {k(g):>6} → {0.95 * 0.005e18 / g / 1e9:6.2f} gwei")
    print(f"  разложение (медианы по событиям): лимит/факт {q([r['limit'] / r['our_used'] for r in pairs], .5):.2f} × "
          f"факт/их {q([r['our_used'] / r['w_used'] for r in pairs], .5):.2f} = лимит/их "
          f"{q([r['limit'] / r['w_used'] for r in pairs], .5):.2f}; призы ≥ $500 (n={len(big)}): лимит/их "
          f"{q([r['limit'] / r['w_used'] for r in big], .5):.2f}, чаевые победителей p50 {q([r['tip_gwei'] for r in big], .5):.1f} gwei")
