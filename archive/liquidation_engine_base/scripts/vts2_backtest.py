"""VTS2 бэктест (07.11) по probe.jsonl пробы ALS: одна пачка V6 на топ-K целей раунда Atlas, условие validity tx на долг
цели №rank (не взята Atlas и не взята конкурентом со ставкой ≥ нашей), ставка min(pct × призы / 1.1M, баланс / лимит − 4·base).
usage: vts2_backtest.py probe.jsonl"""
import json, sys, time, calendar
from collections import defaultdict
rows = [json.loads(l) for l in open(sys.argv[1]) if l.strip()]
rows = [r for r in rows if r.get("status") == 1]
for r in rows: r["P"] = max(0.0, r["prem_usd"] or 0.0)
den = calendar.timegm(time.strptime("2026-11-05 18:00", "%Y-%m-%d %H:%M"))
by = defaultdict(list)
for r in rows: by[r["block"]].append(r)
rounds, seen = [], set()
for bn in sorted(by):
    rs = by[bn]; at = [r for r in rs if r["atlas"]]
    if not at: continue
    late = [r for b in range(bn + 1, bn + 3) for r in by.get(b, []) if not r["atlas"]]
    pos = defaultdict(list)
    for r in rs + late:
        if (r["borrower"], r["market"]) in seen: continue
        pos[(r["borrower"], r["market"])].append(r)
    for k in pos: seen.add(k)
    ranked = sorted(pos.values(), key=lambda v: -sum(r["P"] for r in v))
    rounds.append(dict(ts=at[0]["ts"], eth=at[0]["eth"], base=at[0]["base_gwei"], ranked=ranked, late={id(r) for r in late}))

def first(v): return min(v, key=lambda r: (r["block"], r["idx"]))
def sim(K, rank, S, pct, bal, limit, a=0, b=1e18, keep=0.95):
    net = 0.0; inc = sent = 0; won_n = 0; log = []
    for x in rounds:
        if not (a <= x["ts"] < b): continue
        top = x["ranked"][:K]
        if len(top) < rank: continue
        Psum = sum(sum(r["P"] for r in v) for v in top)
        if sum(r["P"] for r in top[rank - 1]) < S: continue
        sent += 1
        tip = max(0.0, min(pct * Psum / x["eth"] / 1.1e6 * 1e9, bal * 1e18 / limit / 1e9 - 4 * x["base"]))
        f = first(top[rank - 1])
        # условие на цель №rank: её не взял Atlas и не взял конкурент со ставкой выше нашей (раньше нас за metacall)
        if f["atlas"] or (id(f) not in x["late"] and f["tip_gwei"] >= tip):
            continue
        inc += 1
        won = [v for v in top if not first(v)["atlas"] and (id(first(v)) in x["late"] or tip > first(v)["tip_gwei"])]
        g = keep * sum(sum(r["P"] for r in v) for v in won) - (1.0e6 + 0.15e6 * len(won)) * (x["base"] + tip) * 1e-9 * x["eth"]
        net += g; won_n += len(won)
        log.append(f"{time.strftime('%m-%d %H:%M', time.gmtime(x['ts']))} {len(won)}×${sum(sum(r['P'] for r in v) for v in won):,.0f}@{tip:.0f}gw={g:+,.0f}")
    return net, sent, inc, won_n, log
for label, a, b in (("до Denim", 0, den), ("после Denim", den, 1e18)):
    print(f"===== {label}")
    for bal, limit in ((0.10, 2.5e6), (0.15, 2.5e6)):
        for K in (3, 5, 10):
            for rank in (1, 2, 3):
                for S in (500,):
                    net, sent, inc, won, log = sim(K, rank, S, 0.35, bal, limit, a, b)
                    print(f"  бал {bal:.2f} K={K:<2} условие на №{rank}: ${net:>8,.0f} поставлено {sent:3} включено {inc:2} целей {won:2}  " + "; ".join(log[:4]))
print("===== после Denim, больше баланса")
for bal in (0.2, 0.3, 0.4, 0.6):
    for K in (5, 10):
        for rank in (1, 2, 3, 4):
            for pct in (0.35, 0.5):
                net, sent, inc, won, log = sim(K, rank, 500, pct, bal, 2.5e6, den, 1e18)
                if net: print(f"  бал {bal:.2f} K={K:<2} №{rank} pct {pct}: ${net:>7,.0f} поставлено {sent} включено {inc} целей {won}  " + "; ".join(log[:3]))
