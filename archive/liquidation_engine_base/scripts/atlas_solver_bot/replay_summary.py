"""Summary of replay_night.py output (ATLAS-SOLVER review 14.11.2026): wins/profit by margin, losses to gas cap,
capacity gap to the winner, top rounds.   python3 replay_summary.py OUT.json"""
import json, sys, collections

R = [r for r in json.load(open(sys.argv[1])) if "blk" in r]
skips = collections.Counter((r.get("skip") or "decided").split(" (")[0] for r in R)
dec = [r for r in R if "cap" in r]
print(f"ATLAS replay: metacalls {len(R)}, с ёмкостью {len(dec)}; причины: {dict(skips)}")
print(f"ошибок RPC: {sum(1 for r in json.load(open(sys.argv[1])) if 'error' in r)}")
for m in (0.0, 0.01, 0.02, 0.03, 0.05):
    wins, prof = 0, 0.0
    for r in dec:
        wb = (r.get("win") or {}).get("bid", 0)
        bid = r["cap"] * (1 - m) - r["gas_eth"]
        pu = (r["cap"] - bid - r["gas_eth"]) * r["eth"]
        if bid > wb and pu >= 10:
            wins += 1; prof += pu
    print(f"маржа {m:.0%}: побед {wins}, профит ${prof:,.0f}")
mx = sum(r.get("max_profit_usd", 0) for r in dec)
print(f"потолок (ставка = победитель+0.2%, та же ёмкость): ${mx:,.0f}")
og = [r for r in R if "over_gas" in json.dumps(r.get("markets", []))]
print(f"раундов, где маршрут отброшен капом газа 5.6M: {len(og)}")
gaps = sorted(((r["win"]["bid"] - r["cap"]) / r["cap"] for r in dec if r.get("win") and r["win"]["bid"] > 0.05), key=float)
if gaps:
    q = lambda p: gaps[min(len(gaps) - 1, int(p * len(gaps)))]
    print(f"разрыв (ставка победителя − наша ёмкость)/ёмкость, раунды >0.05 ETH: n={len(gaps)} "
          f"p10 {q(.1):+.1%} p50 {q(.5):+.1%} p90 {q(.9):+.1%}; ёмкость ≥ победителя: {sum(g < 0 for g in gaps)}")
by = collections.defaultdict(lambda: [0, 0.0])
for r in dec:
    if r.get("we_win"):
        by[r["win"]["solver"][:10]][0] += 1; by[r["win"]["solver"][:10]][1] += r["our_profit_usd"]
print("у кого выигрываем (маржа 2%):", {k: (v[0], round(v[1])) for k, v in by.items()})
print("\nтоп-15 раундов по ставке победителя:")
for r in sorted(dec, key=lambda r: -(r.get("win") or {}).get("bid", 0))[:15]:
    w = r.get("win") or {}
    print(f"{r['blk']} {r['coll']:>5} n={r['n']:2d} победитель {w.get('solver', '-')[:10]} {w.get('bid', 0):7.2f} | "
          f"наша ёмк. {r['cap']:7.2f} ставка {r['bid']:7.2f} {'WIN $%.0f' % r['our_profit_usd'] if r.get('we_win') else 'lose'}"
          f" (max ${r.get('max_profit_usd', 0):,.0f})")
