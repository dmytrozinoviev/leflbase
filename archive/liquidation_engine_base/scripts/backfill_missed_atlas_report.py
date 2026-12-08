"""BR5 — разбор jsonl `backfill_missed_atlas.py` (только stdlib: раннер зовёт системный python3).

    python3 scripts/backfill_missed_atlas_report.py probe.jsonl

Печатает: исходы по цепи (atlas / open / no_log / rpc_fail), переходы старой метки, премию
`estimated_profit_usd` по переходам, открытое/Atlas по неделям ПОСЛЕ бэкфилла и топ ложных «промахов».
"""
from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict
from datetime import datetime


def main(path: str) -> None:
    rows, meta = [], {}
    for line in open(path):
        r = json.loads(line)
        if r.get("k") == "row":
            rows.append(r)
        elif r.get("k") == "meta":
            meta = r
    print(f"== BR5 бэкфилл is_atlas: строк с меткой ≠ 1 — {len(rows)}, RPC {meta.get('rpc_calls')}, "
          f"UPDATE в backfill.sql — {meta.get('sql_updates')}")
    st = Counter(r["status"] for r in rows)
    prem = defaultdict(float)
    for r in rows:
        prem[r["status"]] += r.get("prem") or 0.0
    print("\n== исход по цепи: строк / премия (оценка движка), $")
    for k in ("atlas", "open", "no_log", "rpc_fail", "unknown"):
        if st.get(k):
            print(f"  {k:9} {st[k]:5}  ${prem[k]:>10,.0f}")

    tr = Counter((r["old"], r["new"]) for r in rows)
    print("\n== переход метки (старое → по цепи)")
    for (o, n), c in sorted(tr.items(), key=lambda x: -x[1]):
        print(f"  {o!s:>4} → {n!s:<4} {c:5}")

    print("\n== по неделям ПОСЛЕ бэкфилла (строки, бывшие ≠ 1): open / atlas / не установлено, $")
    wk = defaultdict(lambda: [0.0, 0.0, 0.0, 0, 0, 0])
    for r in rows:
        try:
            d = datetime.fromisoformat(r["ts"][:19])
        except Exception:
            continue
        k = d.strftime("%G-W%V")
        i = {"open": 0, "atlas": 1}.get(r["status"], 2)
        wk[k][i] += r.get("prem") or 0.0
        wk[k][i + 3] += 1
    for k in sorted(wk):
        v = wk[k]
        print(f"  {k}  open {v[3]:4} ${v[0]:>9,.0f}   atlas {v[4]:4} ${v[1]:>9,.0f}   "
              f"? {v[5]:3} ${v[2]:>7,.0f}")

    fx = [r for r in rows if r["status"] == "atlas"]
    fx.sort(key=lambda r: -(r.get("prem") or 0))
    print(f"\n== топ-10 ложных «промахов» (было ≠ 1, по цепи Atlas): {len(fx)}")
    for r in fx[:10]:
        print(f"  {r['ts'][:16]}  {r['pair']:<16} ${(r.get('prem') or 0):>8,.0f}  "
              f"{r['borrower'][:10]}  router={str(r.get('router'))[:10]}")
    pairs = defaultdict(lambda: [0, 0.0])
    for r in rows:
        if r["status"] == "open":
            pairs[(r["pair"], r.get("filter") or "")][0] += 1
            pairs[(r["pair"], r.get("filter") or "")][1] += r.get("prem") or 0.0
    print("\n== открытые по цепи — пары (топ-10 по премии)")
    for (p, f), v in sorted(pairs.items(), key=lambda x: -x[1][1])[:10]:
        print(f"  {p:<18} {v[0]:4}  ${v[1]:>9,.0f}  {f}")
    bad = [r for r in rows if r["status"] in ("rpc_fail", "no_log")]
    if bad:
        print(f"\n== не установлено ({len(bad)}), первые 5:")
        for r in bad[:5]:
            print(f"  id={r['id']} block={r['block']} {r['status']} {r.get('err', '')}")


if __name__ == "__main__":
    main(sys.argv[1])
