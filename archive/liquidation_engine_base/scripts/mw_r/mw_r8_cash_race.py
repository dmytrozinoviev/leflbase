#!/usr/bin/env python3
"""MW-R8 (12.10.2026): гонка «за кэшем» и событие 28.08 (MAMO) — по логам окна (mw_logs) и якорям R1.

A. Ликвидации с залогом USDC / EURC / cbETH / USDS / MAMO после 28.08 (кэш рынка залога ≈ 0 на часовых срезах): последний
   приток кэша (Mint / RepayBorrow / ReservesAdded) перед ликвидацией — блок и tx-индекс притока и победителя, разрыв,
   совпадает ли отправитель (победитель сам вливает кэш?), кто вливает; сколько ликвидаций в том же блоке, вплотную (Δidx ≤ 3).
B. Возможность: притоки кэша в mUSDC/mEURC после 09.09 по размеру и сколько блоков кэш держится ≥ $1k / $10k (по событиям).
C. 28.08: цена MAMO по якорям вокруг блока 50 516 000, ликвидации с MAMO (долг/залог), кэш и totalBorrows mUSDC до/после,
   резервы — признаки плохого долга.

    python mw_r8_cash_race.py
"""
import bisect
import gzip
import json
import os
from collections import Counter, defaultdict

from mw_common import HERE, anchors_path, chain, da, dw, ev_name, iter_logs, load_meta, ts_of

c = chain(gap=0.12)
meta = load_meta()
M = {m["m"]: m for m in meta["markets"]}
SYM = {M[m]["sym"]: m for m in M if M[m]["sym"] != "USDbC"}
A = {int(k): v for k, v in json.load(gzip.open(anchors_path(), "rt")).items()}
ab = sorted(A)
CUT = 50_516_000
FOCUS = {SYM[s] for s in ("USDC", "EURC", "cbETH", "USDS", "MAMO")}


def px(m, b):
    p = A[ab[max(0, bisect.bisect_right(ab, b) - 1)]][m][3]
    return (p or 0) / 10 ** (36 - M[m]["dec"])


inflow = defaultdict(list)                                # m → [(b, i, name, actor, tx, usd)]
outflow = defaultdict(list)
liqs = []
for l in iter_logs(names={"Mint", "RepayBorrow", "ReservesAdded", "Redeem", "Borrow", "LiquidateBorrow"}):
    n = ev_name(l)
    if n == "LiquidateBorrow":
        liqs.append(l)
        continue
    if l["a"] not in FOCUS:
        continue
    amt = dw(l, 2 if n == "RepayBorrow" else 1)
    usd = amt / 10 ** M[l["a"]]["dec"] * px(l["a"], l["b"])
    actor = da(l, 1) if n == "RepayBorrow" else da(l, 0)
    (inflow if n in ("Mint", "RepayBorrow", "ReservesAdded") else outflow)[l["a"]].append((l["b"], l["i"], n, actor, l["x"], usd))
r1 = {r["tx"]: r for r in json.load(gzip.open(os.path.join(HERE, "mw_r1_liqs.json.gz")))}

# ── A ─────────────────────────────────────────────────────────────────────────
print("MW-R8 — гонка «за кэшем» и 28.08\n")
print("A. ликвидации после 28.08 с залогом в рынке без постоянного кэша (USDC/EURC/cbETH/USDS/MAMO), долг не MAMO")
txi = {}


def tx_index(h):
    if h not in txi:
        r = c.rpc("eth_getTransactionByHash", [h], nonnull=True)
        txi[h] = (int(r["transactionIndex"], 16), r["from"].lower(), (r.get("to") or "").lower())
    return txi[h]


rows = []
for l in liqs:
    coll = da(l, 3)
    if coll not in FOCUS or l["b"] < CUT:
        continue
    r = r1.get(l["x"])
    if not r or r["debt"] == "MAMO" or not r["cash_ok"]:
        continue
    ev = inflow[coll]
    k = bisect.bisect_left(ev, (l["b"], l["i"])) - 1
    while k >= 0 and ev[k][4] == l["x"]:
        k -= 1
    if k < 0:
        continue
    e = ev[k]
    wi, wf, wt = tx_index(l["x"])
    gap_b = l["b"] - e[0]
    row = {"tx": l["x"], "b": l["b"], "coll": M[coll]["sym"], "debt": r["debt"], "prem": r["prem"], "gap_b": gap_b,
           "in_name": e[2], "in_actor": e[3], "in_usd": e[5], "liquidator": da(l, 0), "w_from": wf, "w_to": wt, "w_idx": wi}
    if gap_b == 0:
        ii, if_, it = tx_index(e[4])
        row.update(gap_idx=wi - ii, in_from=if_, same_sender=(if_ == wf))
    rows.append(row)
P = sum(r["prem"] for r in rows)
same = [r for r in rows if r["gap_b"] == 0]
print(f"   событий {len(rows)}, премия ${P:,.0f}; в том же блоке, что приток: {len(same)} (${sum(r['prem'] for r in same):,.0f})")
if same:
    gi = Counter(min(r["gap_idx"], 50) if r["gap_idx"] > 0 else r["gap_idx"] for r in same)
    print(f"   разрыв tx-индекса приток → победитель: Δ1 {gi[1]}, Δ2–3 {gi[2] + gi[3]}, Δ4–20 {sum(v for k, v in gi.items() if 4 <= k <= 20)}, "
          f">20 {sum(v for k, v in gi.items() if k > 20)}")
    print(f"   победитель сам влил кэш (тот же from): {sum(1 for r in same if r['same_sender'])} из {len(same)}")
    print("   кто вливает (тот же блок): " + ", ".join(f"{n} {a[:10]}×{v}" for (n, a), v in
                                                       Counter((r["in_name"], r["in_actor"]) for r in same).most_common(6)))
    print("   победители (тот же блок): " + ", ".join(f"{a[:10]}×{v}" for a, v in Counter(r["liquidator"] for r in same).most_common(6)))
print("   победители (все): " + ", ".join(f"{a[:10]}×{v} ${sum(r['prem'] for r in rows if r['liquidator'] == a):,.0f}"
                                         for a, v in Counter(r["liquidator"] for r in rows).most_common(6)))
for r in sorted(rows, key=lambda r: -r["prem"])[:8]:
    print(f"     ${r['prem']:6,.0f} {r['coll']}/{r['debt']} блок {r['b']} приток {r['in_name']} ${r['in_usd']:,.0f} за {r['gap_b']} бл."
          + (f" Δidx {r['gap_idx']} {'сам' if r['same_sender'] else ''}" if r["gap_b"] == 0 else "") + f" победитель {r['liquidator'][:10]}")

# ── B ─────────────────────────────────────────────────────────────────────────
print("\nB. притоки кэша после 09.09 (блок 50 990 000+) и сколько кэш держится")
for s in ("USDC", "EURC", "cbETH"):
    m = SYM[s]
    ins = [e for e in inflow[m] if e[0] >= 50_990_000]
    days = (52_510_722 - 50_990_000) * 2 / 86400
    by = Counter("≥$100k" if e[5] >= 1e5 else "$10k–100k" if e[5] >= 1e4 else "$1k–10k" if e[5] >= 1e3 else "<$1k" for e in ins)
    print(f"   {s:6s} притоков {len(ins)} ({len(ins) / days:.0f}/сут): " + ", ".join(f"{k} {v}" for k, v in by.most_common()))
    big = [e for e in ins if e[5] >= 1e3]
    outs = outflow[m]
    life = []
    for e in big:
        j = bisect.bisect_right(outs, (e[0], e[1], "~"))
        nxt = next((o for o in outs[j:j + 50] if o[5] >= e[5] * 0.5), None)
        if nxt:
            life.append(nxt[0] - e[0])
    if life:
        life.sort()
        print(f"      приток ≥ $1k → вывод ≥ половины: блоков p50 {life[len(life) // 2]}, p90 {life[int(.9 * len(life))]}, "
              f"в том же блоке {sum(1 for x in life if x == 0)} из {len(life)}")
    top = Counter((e[2], e[3]) for e in big).most_common(5)
    print("      кто вливает ≥ $1k: " + ", ".join(f"{n} {a[:10]}×{v}" for (n, a), v in top))

# ── C ─────────────────────────────────────────────────────────────────────────
print("\nC. 28.08 (блоки 50 500 000–50 540 000)")
mamo, usdc = SYM["MAMO"], SYM["USDC"]
for b in [x for x in ab if 50_490_000 <= x <= 50_545_000][::2]:
    a = A[b]
    print(f"   блок {b} ({__import__('datetime').datetime.utcfromtimestamp(ts_of(b)):%m-%d %H:%M}) MAMO ${px(mamo, b):.5f} "
          f"кэш mUSDC ${a[usdc][0] / 1e6:,.0f} долг mUSDC ${a[usdc][2] / 1e6:,.0f} кэш mMAMO {(a[mamo][0] or 0) / 1e18:,.0f} MAMO "
          f"долг mMAMO {(a[mamo][2] or 0) / 1e18:,.0f} MAMO")
ml = [r for r in r1.values() if 50_500_000 <= r["b"] <= 50_545_000 and ("MAMO" in (r["coll"], r["debt"]))]
print(f"   ликвидаций с MAMO в 50.50–50.545M: {len(ml)}; по парам: " + ", ".join(f"{k} {v}" for k, v in Counter(f"{r['coll']}/{r['debt']}" for r in ml).most_common(6)))
print("   ликвидаторы: " + ", ".join(f"{a[:10]}×{v}" for a, v in Counter(r["liquidator"] for r in ml).most_common(5)))
