"""BR20-1b (15.10.2026): доля не-Atlas, взятая бэкраном триггера (победитель в 1–3 tx за транзакцией-триггером).
Вход: rows.jsonl отчёта BR20-1 (Hetzner ~/research/runs/br20_nonatlas_triggers_20261013_0752/). Только чтение.
    python3 br20_backrun_share.py rows.jsonl
"""
import json, collections, sys
rows = [json.loads(l) for l in open(sys.argv[1])]
P = lambda r: r.get("prem") or 0
tot = sum(P(r) for r in rows)
print("keys", sorted(rows[0].keys()))
def bucket(r):
    g = r.get("gap_tx")
    if g is None: return "z) нет триггера"
    if g <= 3: return "a) 1–3 tx за триггером (бэкран)"
    if g <= 30: return "b) 4–30 tx"
    if g <= 300: return "c) 31–300 tx"
    return "d) >300 tx"
agg = collections.defaultdict(lambda: [0, 0.0])
for r in rows:
    k = (r["cls"], bucket(r)); agg[k][0] += 1; agg[k][1] += P(r)
print(f"всего n={len(rows)} ${tot:,.0f}")
for k in sorted(agg): print(f"{k[0]:15s} {k[1]:35s} n={agg[k][0]:4d} ${agg[k][1]:>9,.0f}")
bk = [r for r in rows if r.get("gap_tx") is not None and r["gap_tx"] <= 3]
s = sum(P(r) for r in bk)
print(f"\nБЭКРАН (gap<=3): n={len(bk)} ${s:,.0f} = {100*s/tot:.0f}% от не-Atlas")
for cls in ("transmit", "atlas_unlock", "svr_cutoff"):
    x = [r for r in bk if r["cls"] == cls]; print(f"   {cls:13s} n={len(x):4d} ${sum(P(r) for r in x):>9,.0f}")
c = collections.Counter(); p = collections.Counter()
for r in bk:
    k = (r["cls"], (r.get("comp") or "")[:10]); c[k] += 1; p[k] += P(r)
print("\nкто бэкранит (топ по премии):")
for k, v in p.most_common(12): print("  ", k[0], k[1], c[k], f"${v:,.0f}")
days = collections.Counter(); dp = collections.Counter()
for r in bk: days[r["ts"][:10]] += 1; dp[r["ts"][:10]] += P(r)
print("\nпо дням:", [(d, days[d], round(dp[d])) for d in sorted(dp, key=lambda d: -dp[d])[:6]])
