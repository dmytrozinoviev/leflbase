#!/usr/bin/env python3
"""MW-R5 (12.10.2026): платный ранний разлок Moonwell (updatePriceEarlyAndLiquidate) и «добивание» после него.

(а) Экономика каждого PriceUpdatedEarlyAndLiquidated окна: ликвидатору = liquidatorFee mToken залога (погашение + 30%
    излишка по ценам Chainlink), протоколу — остальное. Считаем бонус ликвидатора = стоимость liquidatorFee − погашение,
    газ (gasUsed × effectiveGasPrice + l1Fee), на сколько секунд раньше бесплатного разлока (updatedAt + 10) вошли,
    кто платит (tx.from / to), хватало ли кэша залога на redeem (из R1). Минимальный долг, при котором путь в плюсе.
(б) После каждого платного разлока цена залога открыта всем: какие ДРУГИЕ заёмщики в этом же блоке впервые получили
    shortfall (getAccountLiquidity в N−1 и N), сколько их долга, кто и когда их взял (LiquidateBorrow N…N+30).
    Кандидаты: книга R4 (долг ≥ $10 сейчас) ∪ активные в окне (Borrow/Repay); без R4 — только активные в окне.

    python mw_r5_paid.py [--neighbors]
"""
import bisect
import gzip
import json
import os
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

from mw_common import (CMP, EV, HERE, S, agg_at_block, agg_history, anchors_path, iter_rounds, chain, da, dw, iter_logs, load_meta, mc, p32, ts_of, u)

c = chain(gap=0.12)
meta = load_meta()
M = {m["m"]: m for m in meta["markets"]}
W2M = {m["feed"]: m["m"] for m in meta["markets"] if m["wrapper"] and m["sym"] != "USDbC"}
anchors = {int(k): v for k, v in json.load(gzip.open(anchors_path(), "rt")).items()}
ab = sorted(anchors)
WETH_M = next(m for m in M if M[m]["sym"] == "WETH")


def anc(b):
    return anchors[ab[max(0, bisect.bisect_right(ab, b) - 1)]]


def px(m, b):
    p = anc(b)[m][3]
    return p / 10 ** (36 - M[m]["dec"]) if p else 0.0


paid, liqs, rounds = [], [], defaultdict(list)
borrowers_window = set()
HIST = agg_history()
proxy_of_w = {m["feed"]: m["proxy"] for m in meta["markets"] if m["wrapper"]}
cur_agg = {m["feed"]: m.get("aggregator") for m in meta["markets"] if m["wrapper"]}
for l in iter_rounds():
    rounds[l["a"]].append((l["b"], dw(l, 0)))
for l in iter_logs(names={"PriceUpdatedEarlyAndLiquidated", "LiquidateBorrow", "Borrow", "RepayBorrow"}):
    if l["t"][0] == EV["PriceUpdatedEarlyAndLiquidated"]:
        paid.append(l)
    elif l["t"][0] == EV["LiquidateBorrow"]:
        liqs.append(l)
    elif l["t"][0] == EV["Borrow"]:
        borrowers_window.add(da(l, 0))
    else:
        borrowers_window.add(da(l, 1))
r1 = {}
p1 = os.path.join(HERE, "mw_r1_liqs.json.gz")
if os.path.exists(p1):
    r1 = {r["tx"]: r for r in json.load(gzip.open(p1))}
print(f"MW-R5 — платный ранний разлок Moonwell; событий PriceUpdatedEarlyAndLiquidated в окне: {len(paid)}\n")


def one(l):
    w = l["a"]
    N = l["b"]
    borrower = "0x" + l["t"][1][-40:]
    repay, mcoll, mloan, prot, liqf = dw(l, 0), da(l, 1), da(l, 2), dw(l, 3), dw(l, 4)
    a = anc(N)
    exr = a[mcoll][1] or 0
    liq_und = liqf * exr / 1e18 / 10 ** M[mcoll]["dec"]
    prot_und = prot * exr / 1e18 / 10 ** M[mcoll]["dec"]
    liq_usd = liq_und * px(mcoll, N)
    prot_usd = prot_und * px(mcoll, N)
    repay_usd = repay / 10 ** M[mloan]["dec"] * px(mloan, N)
    rc = c.rpc("eth_getTransactionReceipt", [l["x"]], nonnull=True)
    tx = c.rpc("eth_getTransactionByHash", [l["x"]], nonnull=True)
    gas_eth = (int(rc["gasUsed"], 16) * int(rc.get("effectiveGasPrice", "0x0"), 16) + int(rc.get("l1Fee", "0x0") or "0x0", 16)) / 1e18
    gas_usd = gas_eth * px(WETH_M, N)
    ag = agg_at_block(HIST, proxy_of_w.get(w), N)[0] if HIST else cur_agg.get(w)
    rs = sorted(rounds.get(ag, []))
    k = bisect.bisect_right(rs, (N, 10 ** 30)) - 1
    lead = (rs[k][1] + 10 - ts_of(N)) if k >= 0 else None      # > 0 — на столько секунд раньше бесплатного разлока
    return {"tx": l["x"], "block": N, "wrapper_sym": M[W2M[w]]["sym"] if w in W2M else w, "coll": M[mcoll]["sym"],
            "debt": M[mloan]["sym"], "borrower": borrower, "repay_usd": repay_usd, "liq_usd": liq_usd, "prot_usd": prot_usd,
            "bonus_usd": liq_usd - repay_usd, "gas_usd": gas_usd, "lead_s": lead, "from": tx["from"].lower(),
            "to": (tx.get("to") or "").lower(), "tx_index": int(rc["transactionIndex"], 16), "gas": int(rc["gasUsed"], 16),
            "cash_ok": r1.get(l["x"], {}).get("cash_ok"), "mcoll": mcoll, "mloan": mloan}


with ThreadPoolExecutor(3) as ex:
    rows = [r for r in ex.map(one, paid)]
rows.sort(key=lambda r: -r["bonus_usd"])
B = sum(r["bonus_usd"] for r in rows)
G = sum(r["gas_usd"] for r in rows)
Pr = sum(r["prot_usd"] for r in rows)
R = sum(r["repay_usd"] for r in rows)
print(f"(а) событий {len(rows)}: погашено ${R:,.0f}, бонус ликвидаторов ${B:,.0f} ({B / R if R else 0:.2%} погашения), "
      f"протоколу ${Pr:,.0f}, газ ${G:,.2f}")
print(f"    бонус / погашение p50 {sorted(r['bonus_usd'] / r['repay_usd'] for r in rows if r['repay_usd'])[len(rows) // 2]:.2%}"
      if rows else "")
lead = Counter(r["lead_s"] for r in rows)
print(f"    на сколько секунд раньше бесплатного разлока (updatedAt+10 − ts блока): {dict(sorted(lead.items(), key=lambda kv: str(kv[0])))}")
print(f"    кэш залога на redeem был: {sum(1 for r in rows if r['cash_ok'])}, не было: {sum(1 for r in rows if r['cash_ok'] is False)}, "
      f"неизвестно: {sum(1 for r in rows if r['cash_ok'] is None)}")
print("    по обёртке (залогу):", dict(Counter(r["wrapper_sym"] for r in rows)))
print("    кто платит (tx.to):", ", ".join(f"{a[:10]}×{n}" for a, n in Counter(r["to"] for r in rows).most_common(5)))
print(f"    индекс tx в блоке p50 {sorted(r['tx_index'] for r in rows)[len(rows) // 2] if rows else None}, "
      f"газ p50 {sorted(r['gas'] for r in rows)[len(rows) // 2] if rows else None}")
for sw in (0.0005, 0.003):
    net = [r["bonus_usd"] - r["gas_usd"] - sw * r["liq_usd"] for r in rows]
    print(f"    при стоимости свопа {sw:.2%}: в плюсе {sum(1 for x in net if x > 0)} из {len(rows)}, сумма ${sum(net):,.0f}")
print("    крупные:")
for r in rows[:10]:
    print(f"      бонус ${r['bonus_usd']:7,.1f} погашено ${r['repay_usd']:9,.0f} протоколу ${r['prot_usd']:7,.1f} газ ${r['gas_usd']:.3f} "
          f"{r['coll']}/{r['debt']} раньше на {r['lead_s']} с idx {r['tx_index']} to {r['to'][:10]} кэш {r['cash_ok']}")
json.dump(rows, gzip.open(os.path.join(HERE, "mw_r5_paid.json.gz"), "wt"))

if "--neighbors" not in sys.argv:
    sys.exit(0)

# ── (б) добивание ─────────────────────────────────────────────────────────────
# Кандидаты (13.10, ускорение ×10+): долг в блоке окна N был только у тех, у кого он есть сейчас, или кто гасил / был
# ликвидирован в окне (RepayBorrow — и при ликвидации) — borrowers_window. Без событий в окне долг в токенах только рос
# процентами, поэтому «сейчас < $10» ⇒ в окне пыль. Книга R4 (долг ≥ $10, вкл. плохой долг) ∪ активные в окне.
p4 = os.path.join(HERE, "mw_r4_book.json.gz")
if os.path.exists(p4):
    cand = {x["a"] for x in json.load(gzip.open(p4)) if x["debt"] >= 10} | borrowers_window
    src = "книга R4 (долг ≥ $10) ∪ активные в окне"
else:
    cand = borrowers_window
    src = "активные в окне (Borrow/Repay) — без R4"
cand = sorted(cand)
print(f"\n(б) добивание после платного разлока; кандидатов {len(cand)} ({src})", flush=True)
liq_by_b = defaultdict(list)
for l in liqs:
    liq_by_b[da(l, 1)].append((l["b"], da(l, 0), l["x"]))


def shortfalls(b):
    calls = [(CMP, S("getAccountLiquidity(address)") + p32(a)) for a in cand]
    r = mc(c, calls, b, chunk=150)
    return {a: (u(x, 2) or 0) for a, x in zip(cand, r) if x is not None}


def nb(r):
    N = r["block"]
    s0, s1 = shortfalls(N - 1), shortfalls(N)
    new = [a for a in cand if s1.get(a, 0) > 0 and s0.get(a, 0) == 0 and a != r["borrower"]]
    taken = []
    for a in new:
        hit = [x for x in liq_by_b.get(a, []) if N <= x[0] <= N + 30]
        taken.append((a, s1[a] / 1e18, hit[0] if hit else None))
    print(f"   [прогресс] блок {N} готов", file=sys.stderr, flush=True)
    return r, new, taken


tot = Counter()
with ThreadPoolExecutor(3) as ex:
    res = list(ex.map(nb, sorted(rows, key=lambda r: r["block"])))
for r, new, taken in res:
    N = r["block"]
    same = sum(1 for t in taken if t[2] and t[2][0] == N)
    later = sum(1 for t in taken if t[2] and t[2][0] > N)
    tot["events"] += 1
    tot["new"] += len(new)
    tot["same"] += same
    tot["later"] += later
    tot["shortfall_usd"] += sum(t[1] for t in taken)
    if new:
        print(f"   блок {N} разлок {r['wrapper_sym']}: новых shortfall {len(new)} (Σ ${sum(t[1] for t in taken):,.0f}), "
              f"взяты в N {same}, позже ≤30 бл. {later}; " +
              "; ".join(f"{t[0][:10]} ${t[1]:,.0f} → {('блок +' + str(t[2][0] - N) + ' ' + t[2][1][:10]) if t[2] else 'не взят'}"
                        for t in sorted(taken, key=lambda t: -t[1])[:4]))
print(f"   ИТОГО: разлоков {tot['events']}, соседей с новым shortfall {tot['new']} (Σ shortfall ${tot['shortfall_usd']:,.0f}), "
      f"взяты в том же блоке {tot['same']}, позже {tot['later']}")
