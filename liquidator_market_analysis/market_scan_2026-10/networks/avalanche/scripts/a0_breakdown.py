#!/usr/bin/env python3
"""A0 — шаг A по данным скана Avalanche (README §2): кто, сколько, когда.

Премия по протоколу = долг · ставка из контракта (`data/bonus.json` родителя, ms_bonus.py), иначе — чистка DefiLlama
(premium_usd). Только сегмент open. Разрез: эмиттер (пул/рынок) → события, год / 90 сут, победители, лидер,
месяцы, топ-дни; пары залог/долг; кто побеждает за 90 сут (по всем протоколам вместе).

    python a0_breakdown.py --events ../data/43114.json.gz --bonus ../../../data/bonus.json --out ../data/a0.json
"""
import argparse
import gzip
import json
import os
import sys
import time
from collections import Counter, defaultdict

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../../scripts"))
from ms_bonus import key  # noqa: E402

NAMES = {   # эмиттеры Avalanche (ручная разметка по адресам; проверяется в A1)
    "0x794a61358d6845594f94dc1db02a252b5b4814ad": "Aave V3",
    "0x4f01aed16d97e3ab5ab2b501154dc9bb0f1a5a2c": "Aave V2",
}


def mon(ts):
    return time.strftime("%Y-%m", time.gmtime(ts))


def day(ts):
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--events", required=True)
    ap.add_argument("--bonus", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    d = json.load(gzip.open(a.events))
    br = json.load(open(a.bonus)).get(str(d["chain"]), {})
    hi = d["hi_ts"]
    q90 = hi - 90 * 86400
    seg = Counter(e.get("segment") for e in d["events"])
    ev = []
    for e in d["events"]:
        k = key(e)
        r = br.get(k) if k else None
        pp, src = e.get("premium_usd") or 0, "llama"
        if r is not None and e.get("debt_usd"):
            pp, src = e["debt_usd"] * r, "proto"
            if e["protocol"] == "euler_v2" and e.get("premium_usd") is not None:
                pp = min(max(e["premium_usd"], 0), pp)
        e["pp"], e["src"] = pp, src
        if e.get("segment") == "open" and pp > 0:
            ev.append(e)
    print(f"A0 Avalanche: события {len(d['events'])}, сегменты {dict(seg)}; окно {day(d['lo_ts'])} … {day(hi)}")
    print(f"open с премией > 0: {len(ev)}, премия по протоколу ${sum(e['pp'] for e in ev):,.0f} "
          f"(из них по ставке контракта {sum(e['pp'] for e in ev if e['src'] == 'proto') / max(1, sum(e['pp'] for e in ev)):.0%})")

    groups = defaultdict(list)
    for e in ev:
        groups[(e["protocol"], e["emitter"])].append(e)
    rows = []
    for (p, em), g in groups.items():
        tot = sum(e["pp"] for e in g)
        g90 = [e for e in g if e["ts"] >= q90]
        w = Counter()
        for e in g:
            w[e["liquidator"]] += e["pp"]
        w90 = Counter()
        for e in g90:
            w90[e["liquidator"]] += e["pp"]
        bd = defaultdict(float)
        for e in g:
            bd[day(e["ts"])] += e["pp"]
        bm = defaultdict(float)
        for e in g:
            bm[mon(e["ts"])] += e["pp"]
        pairs = Counter()
        for e in g90:
            pairs[f"{e.get('coll_sym')}/{e.get('debt_sym')}"] += e["pp"]
        rows.append({"protocol": p, "emitter": em, "name": NAMES.get(em, ""), "n": len(g), "n90": len(g90),
                     "year": tot, "q90": sum(e["pp"] for e in g90), "llama": sum(e["pp"] for e in g if e["src"] == "llama") / tot,
                     "winners": len(w), "lead": w.most_common(1)[0][1] / tot, "winners90": len(w90),
                     "lead90": (w90.most_common(1)[0][1] / max(1e-9, sum(w90.values()))) if w90 else 0,
                     "lead90_addr": w90.most_common(1)[0][0] if w90 else None,
                     "top3": sum(sorted(bd.values(), reverse=True)[:3]) / tot, "months": dict(sorted(bm.items())),
                     "pairs90": pairs.most_common(6), "market2": Counter(e.get("market2") for e in g).most_common(3)})
    rows.sort(key=lambda r: -r["year"])
    print(f"\n{'протокол':12} {'эмиттер':44} {'имя':8} {'событ.':>6} {'90д':>5} {'год $':>10} {'90д $':>9} "
          f"{'/мес 90д':>9} {'llama':>6} {'поб.':>5} {'лид.':>5} {'поб90':>5} {'лид90':>6} {'топ3дн':>6}")
    for r in rows:
        if r["year"] < 300:
            continue
        print(f"{r['protocol']:12} {r['emitter']:44} {r['name']:8} {r['n']:>6} {r['n90']:>5} {r['year']:>10,.0f} "
              f"{r['q90']:>9,.0f} {r['q90'] / 3:>9,.0f} {r['llama']:>6.0%} {r['winners']:>5} {r['lead']:>5.0%} "
              f"{r['winners90']:>5} {r['lead90']:>6.0%} {r['top3']:>6.0%}")
        if r["q90"] >= 1000:
            print("     90д пары: " + ", ".join(f"{p} ${v:,.0f}" for p, v in r["pairs90"]))
    # по месяцам, всё вместе и по протоколам
    allm = sorted({m for r in rows for m in r["months"]})
    print("\nпо месяцам (по протоколу, $):")
    print(f"{'':22}" + "".join(f"{m[2:]:>9}" for m in allm))
    byp = defaultdict(lambda: defaultdict(float))
    for r in rows:
        nm = r["name"] or r["protocol"]
        for m, v in r["months"].items():
            byp[nm][m] += v
    for nm, mm in sorted(byp.items(), key=lambda kv: -sum(kv[1].values())):
        if sum(mm.values()) < 1000:
            continue
        print(f"{nm[:21]:22}" + "".join(f"{mm.get(m, 0) / 1e3:>8.1f}k" for m in allm))
    # 90 сут: дни, победители по всей сети
    ev90 = [e for e in ev if e["ts"] >= q90]
    bd = defaultdict(float)
    for e in ev90:
        bd[day(e["ts"])] += e["pp"]
    tot90 = sum(bd.values())
    print(f"\n90 сут: премия ${tot90:,.0f} (≈ ${tot90 / 3:,.0f}/мес), дней с премией {len(bd)}, "
          f"топ-5 дней: " + ", ".join(f"{k} ${v:,.0f}" for k, v in sorted(bd.items(), key=lambda kv: -kv[1])[:5]))
    w = defaultdict(lambda: defaultdict(float))
    for e in ev90:
        w[e["liquidator"]][(NAMES.get(e["emitter"]) or e["protocol"])] += e["pp"]
    print("победители 90 сут (вся сеть):")
    for x, dd in sorted(w.items(), key=lambda kv: -sum(kv[1].values()))[:12]:
        s = sum(dd.values())
        print(f"  {x} ${s:>8,.0f} {s / tot90:5.1%}  " + ", ".join(f"{k} ${v:,.0f}" for k, v in dd.items()))
    # размер призов 90 сут
    xs = sorted(e["pp"] for e in ev90)
    if xs:
        cut = [(0, 10), (10, 100), (100, 1000), (1000, 1e4), (1e4, 1e9)]
        print("призы 90 сут: " + ", ".join(
            f"[{lo:,.0f}–{hi_:,.0f}) n={sum(1 for x in xs if lo <= x < hi_)} ${sum(x for x in xs if lo <= x < hi_):,.0f}"
            for lo, hi_ in cut))
    json.dump({"rows": rows, "q90_days": dict(bd)}, open(a.out, "w"), indent=1, default=str)


if __name__ == "__main__":
    main()
