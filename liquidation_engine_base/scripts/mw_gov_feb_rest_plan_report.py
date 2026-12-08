#!/usr/bin/env python3
"""Разбор `mw_gov_feb_rest_plan.py`: план остатка после каждой ликвидации — MW-REST против как было."""
from __future__ import annotations

import json
import sys

MIN_SF = 5.0


def main(path: str) -> None:
    rows = [json.loads(l) for l in open(path)]
    under = [r for r in rows if (r["sf_usd"] or 0) > 0]
    print(f"событий (заёмщик × блок ликвидации) {len(rows)}, остаток под водой {len(under)}")
    for key, name in (("plan", "MW-REST (пара и пыль по плану)"), ("oracle", "как было (оракул)")):
        print(f"\n{name}:")
        for title, keep in (("следующая чужая ≥ +2 (были бы первыми)", lambda d: d is not None and d >= 2),
                            ("следующая чужая +1 (гонка)", lambda d: d == 1),
                            ("следующей нет до конца окна (лежит)", lambda d: d is None)):
            xs = [r for r in under if keep(r["next_dn"])]
            ok = [r for r in xs if r[key].get("verdict") == "plan" and r[key]["dust_value"] >= MIN_SF
                  and r[key]["est_usd"] > 0]
            print(f"  {title}: событий {len(xs)}, выстрел {len(ok)}, ${sum(r[key]['est_usd'] for r in ok):,.0f}")
        v: dict = {}
        for r in under:
            k = r[key].get("verdict")
            if k == "plan" and r[key]["dust_value"] < MIN_SF:
                k = "пыль SF"
            v[k] = v.get(k, 0) + 1
        print("  исходы: " + ", ".join(f"{k}={c}" for k, c in sorted(v.items())))
    print("\nтоп-12 по плану MW-REST (остаток после ликвидации в B, наш выстрел в B+1):")
    for r in sorted(under, key=lambda r: -(r["plan"].get("est_usd") or 0))[:12]:
        p, o = r["plan"], r["oracle"]
        print(f"  {r['borrower'][:10]} B=N+{r['dn']} след.чужая={'+' + str(r['next_dn']) if r['next_dn'] else '—'} "
              f"MW-REST {p.get('pair', p.get('verdict'))} ${p.get('est_usd', 0):,.0f} | было "
              f"{o.get('pair', o.get('verdict'))} ${o.get('est_usd', 0):,.0f} (пыль {o.get('dust_value', 0):,.1f})")


if __name__ == "__main__":
    main(sys.argv[1])
