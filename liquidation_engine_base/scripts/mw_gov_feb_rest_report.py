#!/usr/bin/env python3
"""Разбор `mw_gov_feb_rest.py`: повторные ликвидации 15.02 по разрыву от предыдущей и остаток позиций."""
from __future__ import annotations

import json
import sys


def main(path: str) -> None:
    rows = [json.loads(l) for l in open(path)]
    liq = [r for r in rows if r["kind"] == "liq"]
    first = [r for r in liq if r["k"] == 1]
    rep = [r for r in liq if r["k"] > 1]
    pm = lambda xs: sum(max(0.0, r["prem_market"]) for r in xs)  # noqa: E731
    print(f"ликвидаций {len(liq)}, заёмщиков {len(first)}; премия по рынку: первые ${pm(first):,.0f}, "
          f"повторные ({len(rep)}) ${pm(rep):,.0f}")
    print("\nповторные по разрыву от предыдущей ликвидации того же заёмщика:")
    for name, keep in (("0 (тот же блок — недостижимо)", lambda g: g == 0), ("1 (гонка)", lambda g: g == 1),
                       ("2…15 (первыми при выстреле в блок после ликвидации)", lambda g: 2 <= g <= 15),
                       ("≥16 (первыми даже с SF раз в 30 с)", lambda g: g >= 16)):
        xs = [r for r in rep if keep(r["gap"])]
        print(f"  {name}: {len(xs)}, ${pm(xs):,.0f}")
    cut = [r for r in rep if r["dust_cut"]]
    print(f"\nфильтр пыли SF по премии оракула отрезал бы повторных: {len(cut)}, по рынку ${pm(cut):,.0f}")
    print("\nпо залогу (повторные, разрыв ≥ 2):")
    agg: dict = {}
    for r in rep:
        if r["gap"] >= 2:
            a = agg.setdefault(r["coll"], [0, 0.0])
            a[0] += 1
            a[1] += max(0.0, r["prem_market"])
    for c, (k, v) in sorted(agg.items(), key=lambda kv: -kv[1][1]):
        print(f"  {c}: {k}, ${v:,.0f}")
    print("\nтоп-10 повторных по премии:")
    for r in sorted(rep, key=lambda r: -r["prem_market"])[:10]:
        print(f"  {r['borrower'][:10]} k={r['k']} N+{r['dn']} gap={r['gap']} {r['coll']}/{r['loan']} "
              f"рынок ${r['prem_market']:,.0f} оракул ${r['prem_oracle']:,.2f} {r['liquidator'][:8]}")
    for lag in sorted({r["lag"] for r in rows if r["kind"] == "rest"}):
        rs = [r for r in rows if r["kind"] == "rest" and r["lag"] == lag]
        under = [r for r in rs if (r["sf_usd"] or 0) > 0]
        coll = sum(sum(r["coll_market"].values()) for r in under)
        print(f"\nостаток на N+{lag}: под водой {len(under)}/{len(rs)}, их залог по рынку ${coll:,.0f}, "
              f"долг ${sum(r['debt_usd'] for r in under):,.0f}")
        for r in sorted(under, key=lambda r: -sum(r["coll_market"].values()))[:8]:
            top = ", ".join(f"{k} ${v:,.0f}" for k, v in sorted(r["coll_market"].items(), key=lambda kv: -kv[1])[:3])
            print(f"  {r['borrower'][:10]} sf ${r['sf_usd']:,.0f} долг ${r['debt_usd']:,.0f} залог: {top}")


if __name__ == "__main__":
    main(sys.argv[1])
