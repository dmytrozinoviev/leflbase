#!/usr/bin/env python3
"""MW-R4 (12.10.2026): книга заёмщиков Moonwell Base — сколько их, распределение по HF и размеру, цена обновления.

1. Блок деплоя (бинпоиск getAllMarkets на архиве) → все Borrow с деплоя до начала окна mw_logs (Tenderly, окна 1000,
   чекпоинт) + Borrow из mw_logs → mw_r4_borrowers.json.gz (все когда-либо бравшие).
   Ponder Moonwell для Base позиций не индексирует (accountMarkets = 0, проверено 12.10).
2. Снимок на голове (Multicall3): getAssetsIn + getAccountSnapshot по всем рынкам + getAccountLiquidity → HF =
   Σ залог·CF·цена / Σ долг·цена (только по рынкам из getAssetsIn); сверка знака с getAccountLiquidity (правило M2).
3. Распределение: долг > 0 по корзинам размера и HF; ближние (HF < 1.1) — по классу залога.
4. Цена обновления: подвызовов на заёмщика, eth_call на полный проход, время CPU на расчёт HF (process_time).

    python mw_r4_book.py [--skip-scan]
"""
import gzip
import json
import os
import sys
import time
from collections import Counter, defaultdict

from mw_common import (CMP, EV, HERE, ORA, S, call, chain, da, iter_logs, load_meta, logs_meta, mc, p32, scan_logs, u,
                       word)

c = chain(gap=0.12)
meta = load_meta()
M = {m["m"]: m for m in meta["markets"]}
mk = list(M)
LG = logs_meta()

# ── 1. заёмщики ───────────────────────────────────────────────────────────────
t0 = time.time()
lo, hi = 1, LG["lo"] - 1
while hi - lo > 1:
    mid = (lo + hi) // 2
    try:
        r = call(c, CMP, S("getAllMarkets()"), mid, tries=4)
        n = word(r, 1) if r and len(r) > 66 else 0
    except Exception:                                   # noqa: BLE001 — контракта ещё нет
        n = 0
    if n > 0:
        hi = mid
    else:
        lo = mid
deploy = hi
print(f"MW-R4 — книга заёмщиков Moonwell Base; первый блок с рынками: {deploy} (≈ {(LG['lo'] - deploy) * 2 / 86400:.0f} сут до окна)")
path = os.path.join(HERE, "mw_r4_borrow_logs.jsonl.gz")
if "--skip-scan" not in sys.argv:
    n, missing = scan_logs(c, deploy, LG["lo"] - 1, mk, [EV["Borrow"]], path, threads=6, progress_every=1000)
    print(f"Borrow с деплоя до окна: логов {n}, потерянных окон {len(missing)} (время {(time.time() - t0) / 3600:.1f} ч)")
borrowers = set()
for line in gzip.open(path, "rt"):
    borrowers.add(da(json.loads(line), 0))
old = len(borrowers)
for l in iter_logs(names={"Borrow"}):
    borrowers.add(da(l, 0))
print(f"заёмщиков когда-либо: {len(borrowers)} (до окна {old}, + окно {len(borrowers) - old})")
json.dump(sorted(borrowers), gzip.open(os.path.join(HERE, "mw_r4_borrowers.json.gz"), "wt"))

# ── 2. снимок на голове ───────────────────────────────────────────────────────
head = int(c.rpc("eth_blockNumber", []), 16) - 5
px = {}
cf = {}
r = mc(c, [(ORA, S("getUnderlyingPrice(address)") + p32(m)) for m in mk] +
       [(CMP, S("markets(address)") + p32(m)) for m in mk], head)
for i, m in enumerate(mk):
    px[m] = u(r[i]) or 0                                  # Compound v2: USD = кол-во (наим. ед.) × цена / 1e36
    cf[m] = (u(r[len(mk) + i], 1) or 0) / 1e18
acc = sorted(borrowers)
PER = 2 + len(mk)
t_calls = time.time()
rows = []
cpu = 0.0
B = max(1, 180 // PER)
for i in range(0, len(acc), B):
    part = acc[i:i + B]
    calls = []
    for a in part:
        calls.append((CMP, S("getAssetsIn(address)") + p32(a)))
        calls.append((CMP, S("getAccountLiquidity(address)") + p32(a)))
        calls += [(m, S("getAccountSnapshot(address)") + p32(a)) for m in mk]
    try:
        res = mc(c, calls, head, chunk=len(calls))
    except Exception as e:                              # noqa: BLE001
        print(f"пачка {i} потеряна: {str(e)[:80]}", file=sys.stderr, flush=True)
        continue
    t_cpu = time.process_time()
    for j, a in enumerate(part):
        x = res[j * PER:(j + 1) * PER]
        if x[0] is None or x[1] is None:
            continue
        n_in = u(x[0], 1) or 0
        ins = {"0x" + x[0][32 * (2 + k) + 12: 32 * (3 + k)].hex() for k in range(n_in)}
        liq, sf = u(x[1], 1), u(x[1], 2)
        coll = debt = 0.0
        coll_by = defaultdict(float)
        for k, m in enumerate(mk):
            s = x[2 + k]
            if s is None:
                continue
            bal, bor, exr = u(s, 1), u(s, 2), u(s, 3)
            if bor:
                debt += bor * px[m] / 1e36
            if bal and m in ins:
                v = bal * exr / 1e18 * px[m] / 1e36
                coll += v * cf[m]
                coll_by[M[m]["sym"]] += v
        if debt <= 0:
            continue
        hf = coll / debt if debt else float("inf")
        rows.append({"a": a, "debt": debt, "coll_adj": coll, "hf": hf, "sf": sf / 1e18, "liq": liq / 1e18,
                     "top_coll": max(coll_by, key=coll_by.get) if coll_by else None})
    cpu += time.process_time() - t_cpu
    if (i // B) % 100 == 0:
        print(f"снимок {i}/{len(acc)}", file=sys.stderr, flush=True)
el = time.time() - t_calls
print(f"\nснимок на блоке {head}: заёмщиков с долгом > 0: {len(rows)} из {len(acc)}; eth_call {len(acc) // B + 1} "
      f"({PER} подвызовов на адрес), {el:.0f} с; CPU расчёта HF {cpu * 1000 / max(1, len(acc)):.3f} мс/адрес")
mism = sum(1 for r in rows if (r["hf"] < 1) != (r["sf"] > 0) and abs(r["hf"] - 1) > 1e-4)
print(f"сверка с getAccountLiquidity: знак HF<1 ⇔ shortfall>0 расходится у {mism} из {len(rows)} (вне ±1e-4)")

SZ = ((0, 10), (10, 100), (100, 1e3), (1e3, 1e4), (1e4, 1e5), (1e5, 1e6), (1e6, 1e12))
HF = ((0, 1), (1, 1.02), (1.02, 1.05), (1.05, 1.1), (1.1, 1.25), (1.25, 1.5), (1.5, 1e18))
print("\nдолг по корзинам (адресов / Σ долг $):")
for a_, b_ in SZ:
    rr = [r for r in rows if a_ <= r["debt"] < b_]
    print(f"  ${a_:>9,.0f}–{b_:<12,.0f} {len(rr):6d}  ${sum(r['debt'] for r in rr):14,.0f}")
print("HF по корзинам (адресов / Σ долг $ / из них долг ≥ $100):")
for a_, b_ in HF:
    rr = [r for r in rows if a_ <= r["hf"] < b_]
    print(f"  HF {a_:4.2f}–{min(b_, 99):<5.2f} {len(rr):6d}  ${sum(r['debt'] for r in rr):14,.0f}  {sum(1 for r in rr if r['debt'] >= 100):6d}")
near = [r for r in rows if r["hf"] < 1.1 and r["debt"] >= 100]
print(f"\nближние (HF < 1.1, долг ≥ $100): {len(near)}, Σ долг ${sum(r['debt'] for r in near):,.0f}; по главному залогу: "
      + ", ".join(f"{k} {v}" for k, v in Counter(r["top_coll"] for r in near).most_common(8)))
print("  уже HF < 1 (долг ≥ $100): " + "; ".join(f"{r['a'][:10]} долг ${r['debt']:,.0f} HF {r['hf']:.3f} залог {r['top_coll']}"
                                              for r in sorted([r for r in rows if r['hf'] < 1 and r['debt'] >= 100], key=lambda r: -r['debt'])[:8]))
hot = [r for r in rows if r["hf"] < 1.05]
warm = [r for r in rows if 1.05 <= r["hf"] < 1.25]
print(f"\nцена обновления: hot (HF<1.05) {len(hot)} адр. → {len(hot) * PER / 180:.1f} eth_call на проход; "
      f"warm (1.05–1.25) {len(warm)} → {len(warm) * PER / 180:.1f}; вся книга {len(rows)} → {len(rows) * PER / 180:.0f}. "
      f"Пример: hot каждый блок (2 с) = {len(hot) * PER / 180 / 2:.2f} eth_call/с; warm раз в 30 с = {len(warm) * PER / 180 / 30:.2f}/с; "
      f"CPU HF ≈ {cpu * 1000 / max(1, len(acc)) * (len(hot) / 2 + len(warm) / 30):.1f} мс/с (Hetzner)")
json.dump(rows, gzip.open(os.path.join(HERE, "mw_r4_book.json.gz"), "wt"))
