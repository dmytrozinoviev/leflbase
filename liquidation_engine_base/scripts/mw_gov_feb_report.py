#!/usr/bin/env python3
"""Разбор mw_gov_feb_replay.py: вердикты по заёмщикам 15.02 против победителей."""
import json
import sys
from collections import Counter

rows = [json.loads(l) for l in open(sys.argv[1])]
meta = next((r for r in rows if r.get("kind") == "meta"), {})
rs = [r for r in rows if r.get("kind") not in ("meta", "cascade")]
for c in (r for r in rows if r.get("kind") == "cascade"):
    print(f"каскад {c['set']}: {c['n']} выстрелов, по отдельности ${c['est_alone']:,.0f} → каскадом ${c['est_cascade']:,.0f}")
    for x in c["rows"][:6]:
        print(f"   {x['borrower'][:10]} отдельно ${x['est_alone']:,.0f} → ${x['est']:,.0f} {x.get('why', '')}")
print(f"N={meta.get('block')} exec #{meta.get('exec_idx')} ликвидаций {meta.get('liqs')} заёмщиков {len(rs)} "
      f"пулов {meta.get('pools')} тиков {meta.get('ticks')} газ {meta.get('gas_gwei', 0):.4f} gwei")
print("вердикты:", dict(Counter(r["verdict"] for r in rs)))
print("no_route:", dict(Counter(r.get("reason", "") for r in rs if r["verdict"] == "no_route")))
pl = [r for r in rs if r["verdict"] == "plan"]
race = lambda r: "поздно" if r["w_dn"] <= 0 else "гонка N+1" if r["w_dn"] == 1 else "первыми"  # noqa: E731
for k, n in Counter(race(r) for r in pl).items():
    s = sum(max(0, r["est_usd"]) for r in pl if race(r) == k)
    print(f"план есть, {k}: {n}, est по рынку ≈ ${s:,.0f}")
print(f"премия по оракулу (кандидаты): ${sum(r.get('gross_oracle', 0) for r in rs):,.0f}")
for r in sorted(rs, key=lambda r: -(r.get("est_usd") or r.get("gross_oracle") or 0))[:15]:
    print(f"{r['borrower'][:10]} {r['verdict']:<13} {r.get('pair', ''):<14} lim={r.get('limit', '')} "
          f"est=${r.get('est_usd', 0):,.0f} oracle=${r.get('gross_oracle', 0):,.0f} {r.get('reason', '')} "
          f"winner {r['winner'][:8]} N+{r['w_dn']}#{r['w_idx']} sf {r['sf_prev_usd']}→{r['sf_n_usd']}")
