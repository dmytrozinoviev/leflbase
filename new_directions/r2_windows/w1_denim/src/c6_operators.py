#!/usr/bin/env python3
"""R2 W1 С6 — список устойчивых арб-операторов Base для профиля и сравнения до/после Denim → c6_operators.json.

Оператор = группа контрактов с общими ключами (≥ 3 общих `from` в выборках S8): 31.10 `0x9ebd126f…` (H2) с 28.10
работает через `0x7c96c4e0…` теми же 44 ключами из 79 — по контракту это выглядело бы как «выпал».
В список идут: 13 контрактов H2 (`w2_growth/data/h2/h2_operators.json`) и контракты последних --days дней S8
с плюсом ≥ --pos из них, средним ≥ $--min-usd/сут и ≥ --min-n арб-tx в выборке (не LP, не агрегаторы).
Ключи — все `from` контрактов группы в выборках S8; c6_profile.py по ним ловит и новые контракты оператора.

    python c6_operators.py [--data-root ~/research/data/w1_s8] [--days 5] [--out src/c6_operators.json]
"""
import argparse
import collections
import glob
import gzip
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from s8_daily import NOT_SEARCHER  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
H2 = os.path.join(HERE, "../../w2_growth/data/h2/h2_operators.json")
MIN_SHARED = 3


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-root", default=os.path.expanduser("~/research/data/w1_s8"))
    ap.add_argument("--days", type=int, default=5)
    ap.add_argument("--pos", type=int, default=3)
    ap.add_argument("--min-usd", type=float, default=50)
    ap.add_argument("--min-n", type=int, default=30)
    ap.add_argument("--out", default=os.path.join(HERE, "c6_operators.json"))
    a = ap.parse_args()

    days = sorted(os.path.basename(d) for d in glob.glob(f"{a.data_root}/20??-??-??"))
    lp = json.load(open(f"{a.data_root}/lp_contracts_base.json"))
    lp = {k.lower() for k, v in lp.items() if v}
    per = {d: {k.lower(): v for k, v in json.load(open(f"{a.data_root}/{d}/contracts_base.json")).items()} for d in days}
    h2 = {o["a"].lower(): o for o in json.load(open(H2))}

    recent = days[-a.days:]
    pick = set(h2)
    for c in {c for d in recent for c in per[d]}:
        if c in lp or c in NOT_SEARCHER:
            continue
        nets = [per[d].get(c, {}).get("net", 0) for d in recent]
        n_s = sum(per[d].get(c, {}).get("n_s", 0) for d in recent)
        if sum(x > 0 for x in nets) >= a.pos and sum(nets) / len(recent) >= a.min_usd and n_s >= a.min_n:
            pick.add(c)

    keys, seen = collections.defaultdict(set), collections.defaultdict(list)
    for d in days:
        with gzip.open(f"{a.data_root}/{d}/txs_base.jsonl.gz", "rt") as fi:
            for ln in fi:
                r = json.loads(ln)
                if r["t"] in pick:
                    keys[r["t"]].add(r["f"])
                    if not seen[r["t"]] or seen[r["t"]][-1] != d:
                        seen[r["t"]].append(d)

    parent = {c: c for c in pick}                          # группы по общим ключам (union-find)

    def root(c):
        while parent[c] != c:
            parent[c] = parent[parent[c]]
            c = parent[c]
        return c

    cs = sorted(pick)
    for i, x in enumerate(cs):
        for y in cs[i + 1:]:
            if len(keys[x] & keys[y]) >= MIN_SHARED:
                parent[root(x)] = root(y)
    groups = collections.defaultdict(list)
    for c in cs:
        groups[root(c)].append(c)

    ops = []
    for g in groups.values():
        net = {d: round(sum(per[d].get(c, {}).get("net", 0) for c in g)) for d in days}
        arb = sum(per[d].get(c, {}).get("n_arb", 0) for c in g for d in recent)
        br = sum(per[d].get(c, {}).get("br", 0) * per[d].get(c, {}).get("n_arb", 0) for c in g for d in recent) / max(1, arb)
        g.sort(key=lambda c: seen[c][0] if seen[c] else "9")
        name = next((c for c in g if c in h2), g[0])[:10]
        ops.append({"op": name, "contracts": g, "h2": [c for c in g if c in h2],
                    "type": "backrun" if br >= 0.5 else "state", "br": round(br, 2),
                    "net_recent": round(sum(net[d] for d in recent) / len(recent)), "net_by_day": net,
                    "seen": {c: [seen[c][0], seen[c][-1]] if seen[c] else None for c in g},
                    "keys": sorted(set().union(*(keys[c] for c in g)))})
    ops.sort(key=lambda o: -o["net_recent"])
    json.dump({"days": days, "recent": recent, "criteria": vars(a) | {"min_shared_keys": MIN_SHARED}, "ops": ops},
              open(a.out, "w"), indent=1)

    print(f"операторов {len(ops)} (контрактов {len(pick)}: H2 {len(h2)} + новых {len(pick - set(h2))}); "
          f"дни {days[0]}…{days[-1]}, отбор по {recent[0]}…{recent[-1]}")
    print("оператор     тип     бэкран $/сут(посл.) ключей | контракты (первый…последний день в S8)")
    for o in ops:
        cs_s = ", ".join(f"{c[:10]}{'ᴴ' if c in h2 else ''} {o['seen'][c][0][5:]}…{o['seen'][c][1][5:]}" if o["seen"][c]
                         else c[:10] for c in o["contracts"])
        print(f"{o['op']:<12} {o['type']:<7} {o['br']:>5.2f} {o['net_recent']:>8} {len(o['keys']):>6} | {cs_s}")
    print("ᴴ — из H2 (13 устойчивых 22–28.10)")


if __name__ == "__main__":
    main()
