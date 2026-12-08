#!/usr/bin/env python3
"""MW-R1 (12.10.2026): кэш рынков Moonwell Base во времени — есть ли чем выкупить изъятый mToken залога.

Compound v2: ликвидатор получает mToken залога; флеш вернуть можно только после redeem, а redeem при нехватке кэша
возвращает TOKEN_INSUFFICIENT_CASH (без реверта). Значит, ликвидация флешем возможна, только если кэш рынка залога
≥ изымаемого (за вычетом protocolSeizeShare 3%).

1. Якоря раз в час (Multicall3 на архивном блоке): getCash, exchangeRateStored, totalBorrows, getUnderlyingPrice ×21.
   → mw_anchors.json.gz (переиспользуют R5).
2. Кэш между якорями — точно по событиям (Mint/RepayBorrow/ReservesAdded +, Redeem/Borrow/ReservesReduced −);
   расхождение с следующим якорем печатается (прямые переводы токена в mToken событий не дают).
3. Доля времени (по блокам) с кэшем ≥ $1k / $10k / $50k / $100k по рынкам; эпизоды «кэш ≥ $10k»: длительность и кто
   их закрыл (Borrow / Redeem чьим адресом).
4. Каждая ликвидация окна (LiquidateBorrow из логов): кэш рынка залога прямо перед ней (до её лога) против изъятого.
5. Потоки mUSDC/mEURC/mcbETH: топ адресов по Mint/Redeem/Borrow/Repay.
6. Ponder Moonwell (дневные снимки, ~400 сут): доля дней с ликвидностью ≥ порогов — длинная история.

    python mw_r1_cash.py
"""
import bisect
import gzip
import json
import os
import sys
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

from mw_common import (ORA, S, anchors_path, chain, da, dw, ev_name, iter_logs, load_meta, logs_meta, mc, p32, u)

c = chain(gap=0.12)
meta = load_meta()
M = {m["m"]: m for m in meta["markets"]}
LG = logs_meta()
lo, hi = LG["lo"], LG["hi"]
print(f"MW-R1 — кэш рынков Moonwell Base, окно {lo}..{hi} ({(hi - lo) * 2 / 86400:.1f} сут), логов {LG['n_logs']}, "
      f"потерянных окон логов {len(LG['missing_windows'])}\n")

# ── 1. якоря ──────────────────────────────────────────────────────────────────
STEP = 1800                                              # 1 ч
ap = anchors_path()
if os.path.exists(ap):
    anchors = {int(k): v for k, v in json.load(gzip.open(ap, "rt")).items()}
else:
    anchors = {}
mk = list(M)
calls = []
for m in mk:
    calls += [(m, S("getCash()")), (m, S("exchangeRateStored()")), (m, S("totalBorrows()")),
              (ORA, S("getUnderlyingPrice(address)") + p32(m))]
todo = [b for b in range(lo, hi + 1, STEP) if b not in anchors]


def one(b):
    for _ in range(3):
        try:
            r = mc(c, calls, b, chunk=len(calls))
            return b, {m: [u(r[4 * i]), u(r[4 * i + 1]), u(r[4 * i + 2]), u(r[4 * i + 3])] for i, m in enumerate(mk)}
        except Exception as e:                          # noqa: BLE001
            err = str(e)[:100]
    print(f"якорь {b} потерян: {err}", file=sys.stderr, flush=True)
    return b, None


with ThreadPoolExecutor(3) as ex:
    for k, (b, v) in enumerate(ex.map(one, todo)):
        if v:
            anchors[b] = v
        if k % 200 == 0:
            print(f"якоря {k}/{len(todo)}", file=sys.stderr, flush=True)
json.dump({str(k): v for k, v in anchors.items()}, gzip.open(ap, "wt"))
ab = sorted(anchors)
print(f"якорей {len(ab)} (шаг 1 ч), пропусков {len(range(lo, hi + 1, STEP)) - len(ab)}")


def px_usd(m, b):
    """Цена базового актива в USD на ближайшем якоре ≤ b (getUnderlyingPrice / 10^(36−dec))."""
    a = anchors[ab[max(0, _idx(b))]]
    p = a[m][3]
    return p / 10 ** (36 - M[m]["dec"]) if p else 0.0


def _idx(b):
    return bisect.bisect_right(ab, b) - 1


# ── 2. реконструкция кэша по событиям ─────────────────────────────────────────
SIGN = {"Mint": (1, 1), "RepayBorrow": (1, 2), "ReservesAdded": (1, 1),
        "Redeem": (-1, 1), "Borrow": (-1, 1), "ReservesReduced": (-1, 1)}
per = defaultdict(list)                                  # m → [(b, i, delta, name, actor)]
txs = defaultdict(set)                                   # (m, tx) → {Mint, Redeem}
liqs = []
for l in iter_logs(names=set(SIGN) | {"LiquidateBorrow"}, addrs=set(M)):
    n = ev_name(l)
    if l["a"] in M and n in SIGN:
        s, w = SIGN[n]
        actor = da(l, 1) if n == "RepayBorrow" else da(l, 0)
        per[l["a"]].append((l["b"], l["i"], s * dw(l, w), n, actor))
        if n in ("Mint", "Redeem"):
            txs[(l["a"], l["x"])].add(n)
    elif l["a"] in M and n == "LiquidateBorrow":
        liqs.append(l)

drift = defaultdict(list)
series = {}                                              # m → [(b, i, cash_after)], i = −1 — якорь (после блока b)
for m in mk:
    evs = sorted(per[m])
    eb = [e[0] for e in evs]
    out = []
    for k, b0 in enumerate(ab):
        cash = anchors[b0][m][0]
        if cash is None:
            continue
        b1 = ab[k + 1] if k + 1 < len(ab) else hi
        out.append((b0, -1, cash))
        j0, j1 = bisect.bisect_right(eb, b0), bisect.bisect_right(eb, b1)
        for e in evs[j0:j1]:
            cash += e[2]
            if e[0] < b1 or k + 1 == len(ab):
                out.append((e[0], e[1], cash))
        if k + 1 < len(ab) and anchors[b1][m][0] is not None:
            drift[m].append(anchors[b1][m][0] - cash)
    series[m] = out

print("\nсверка реконструкции с якорями (|расхождение| > 0 — переводы без событий / проценты резерва):")
for m in mk:
    d = drift[m]
    bad = [x for x in d if x != 0]
    if not d:
        continue
    dec = M[m]["dec"]
    mx = max((abs(x) for x in d), default=0) / 10 ** dec
    print(f"  {M[m]['sym']:8s} интервалов {len(d):5d}, с расхождением {len(bad):4d}, max |Δ| {mx:,.4f} ед.")


# ── 3. доля времени с кэшем ≥ порога ──────────────────────────────────────────
TH = (1_000, 10_000, 50_000, 100_000)


def cash_at(m, b, i=10 ** 9):
    """Кэш рынка m в блоке b до лога с индексом i (i = 10^9 — после блока)."""
    s = series[m]
    k = bisect.bisect_right(s, (b, i - 1, float("inf"))) - 1
    return s[k][2] if k >= 0 else None


print("\nдоля времени (по блокам) с кэшем ≥ порога, USD по цене оракула:")
print(f"  {'рынок':8s} {'кэш сейчас $':>14s} {'p50 $':>12s} " + " ".join(f"≥${t // 1000}k".rjust(8) for t in TH))
FOCUS = []
for m in mk:
    s = series[m]
    if not s:
        continue
    dec = M[m]["dec"]
    dur = defaultdict(int)
    vals = []
    for k in range(len(s)):
        b, _, cash = s[k]
        b_next = s[k + 1][0] if k + 1 < len(s) else hi + 1
        span = max(0, b_next - b)
        usd = cash / 10 ** dec * px_usd(m, b)
        vals.append((usd, span))
        for t in TH:
            if usd >= t:
                dur[t] += span
    tot = hi + 1 - s[0][0]
    vs = sorted(vals)
    acc, p50 = 0, 0
    for v, sp in vs:
        acc += sp
        if acc >= tot / 2:
            p50 = v
            break
    now = s[-1][2] / 10 ** dec * px_usd(m, hi)
    print(f"  {M[m]['sym']:8s} {now:14,.0f} {p50:12,.0f} " + " ".join(f"{dur[t] / tot:8.1%}" for t in TH))

# эпизоды «кэш ≥ $10k» для залогов с дефицитом кэша
print("\nэпизоды «кэш ≥ $10k» (USDC, EURC, cbETH, USDS, MAMO): сколько, длительность, кто закрыл")
for m in mk:
    if M[m]["sym"] not in ("USDC", "EURC", "cbETH", "USDS", "MAMO"):
        continue
    s = series[m]
    dec = M[m]["dec"]
    evidx = {(e[0], e[1]): e for e in per[m]}
    eps, start = [], None
    for k, (b, i, cash) in enumerate(s):
        usd = cash / 10 ** dec * px_usd(m, b)
        if usd >= 10_000 and start is None:
            start = (b, i)
        elif usd < 10_000 and start is not None:
            e = evidx.get((b, i))
            eps.append((start, (b, i), e))
            start = None
    if start is not None:
        eps.append((start, None, None))
    zero = [e for e in eps if e[1] and e[1][0] == e[0][0]]
    eps = [e for e in eps if not (e[1] and e[1][0] == e[0][0])]
    durs = sorted((e[1][0] - e[0][0]) if e[1] else hi - e[0][0] for e in eps)
    closer = Counter((e[2][3], e[2][4]) for e in eps if e[2])
    if not eps:
        print(f"  {M[m]['sym']:6s} эпизодов 0 (внутри блока: {len(zero)})")
        continue
    q = lambda p: durs[min(len(durs) - 1, int(p * len(durs)))]  # noqa: E731
    print(f"  {M[m]['sym']:6s} эпизодов {len(eps):4d}; длительность блоков p50 {q(.5)} p90 {q(.9)} max {durs[-1]} "
          f"(1 блок = 2 с); всего {sum(durs) * 2 / 3600:,.1f} ч; ещё {len(zero)} — внутри одного блока")
    for (n, a), v in closer.most_common(6):
        print(f"      закрыл {n:8s} {a}  ×{v}")

# ── 4. ликвидации окна: кэш залога перед ликвидацией ─────────────────────────
print("\nликвидации окна (LiquidateBorrow): хватало ли кэша рынка залога на выкуп изъятого")
rows = []
for l in liqs:
    debt_m, coll_m = l["a"], da(l, 3)
    if coll_m not in M:
        continue
    repay, seize = dw(l, 2), dw(l, 4)
    a = anchors[ab[max(0, _idx(l["b"]))]]
    exr = a[coll_m][1] or 0
    share = M[coll_m].get("protocolSeizeShare", 0.03) or 0.03
    seized_und = seize * exr // 10 ** 18
    to_liq = int(seized_und * (1 - share))
    cash = cash_at(coll_m, l["b"], l["i"])
    pc, pd = px_usd(coll_m, l["b"]), px_usd(debt_m, l["b"])
    seized_usd = to_liq / 10 ** M[coll_m]["dec"] * pc
    repay_usd = repay / 10 ** M[debt_m]["dec"] * pd
    rows.append({"b": l["b"], "tx": l["x"], "liquidator": da(l, 0), "borrower": da(l, 1), "coll": M[coll_m]["sym"],
                 "debt": M[debt_m]["sym"], "repay_usd": repay_usd, "prem": seized_usd - repay_usd,
                 "cash_ok": cash is not None and cash >= to_liq, "cash_usd": (cash or 0) / 10 ** M[coll_m]["dec"] * pc,
                 "need_usd": seized_usd, "via_wrapper": da(l, 0) in {x["feed"] for x in meta["markets"] if x["wrapper"]}})
P = sum(r["prem"] for r in rows)
print(f"  событий {len(rows)}, премия ${P:,.0f} (по нашим якорям; R1 скана — $21.3k за 90 сут, ≥ $1)")
by = defaultdict(lambda: [0, 0.0, 0, 0.0])
for r in rows:
    k = by[r["coll"]]
    k[0] += 1
    k[1] += r["prem"]
    if r["cash_ok"]:
        k[2] += 1
        k[3] += r["prem"]
print(f"  {'залог':8s} {'соб':>5s} {'премия $':>10s} {'кэш был: соб':>13s} {'премия $':>10s} {'доля':>6s}")
for s_, (n, p, n2, p2) in sorted(by.items(), key=lambda kv: -kv[1][1]):
    print(f"  {s_:8s} {n:5d} {p:10,.0f} {n2:13d} {p2:10,.0f} {p2 / p if p else 0:6.0%}")
okp = sum(r["prem"] for r in rows if r["cash_ok"])
print(f"  ИТОГО: кэш хватал на {okp / P if P else 0:.0%} премии")
print("  крупные с залогом без кэша (≥ $100):")
for r in sorted(rows, key=lambda r: -r["prem"]):
    if r["prem"] < 100:
        break
    if not r["cash_ok"]:
        print(f"    ${r['prem']:7,.0f} {r['coll']}/{r['debt']} блок {r['b']} кэш ${r['cash_usd']:,.0f} нужно ${r['need_usd']:,.0f} "
              f"ликвидатор {r['liquidator'][:10]}{' (обёртка)' if r['via_wrapper'] else ''}")
json.dump(rows, gzip.open(os.path.join(os.path.dirname(anchors_path()), "mw_r1_liqs.json.gz"), "wt"))

# ── 5. потоки ─────────────────────────────────────────────────────────────────
print("\nпотоки (окно): топ адресов по объёму, USD")
for m in mk:
    if M[m]["sym"] not in ("USDC", "EURC", "cbETH"):
        continue
    dec = M[m]["dec"]
    vol = defaultdict(lambda: defaultdict(float))
    num = defaultdict(Counter)
    for b, i, d, n, a in per[m]:
        vol[n][a] += abs(d) / 10 ** dec * px_usd(m, b)
        num[n][a] += 1
    both = sum(1 for (mm, x), v in txs.items() if mm == m and len(v) == 2)
    alltx = sum(1 for (mm, x) in txs if mm == m)
    print(f"  {M[m]['sym']}: tx с Mint/Redeem {alltx}, из них Mint и Redeem в одной tx {both} ({both / max(alltx, 1):.0%})")
    print(f"  {M[m]['sym']}: " + ", ".join(f"{n} ${sum(v.values()):,.0f} ({len(v)} адр.)" for n, v in vol.items()))
    for n in ("Mint", "Redeem", "Borrow", "RepayBorrow"):
        top = sorted(vol[n].items(), key=lambda kv: -kv[1])[:4]
        print(f"    {n:12s} " + "; ".join(f"{a} ${v:,.0f} ×{num[n][a]}" for a, v in top))

# ── 6. Ponder: дневная история ────────────────────────────────────────────────
print("\nPonder Moonwell (ponder.moonwell.fi, дневные снимки totalLiquidity = кэш):")
for m in mk:
    if M[m]["sym"] not in ("USDC", "EURC", "cbETH", "AERO", "cbXRP", "cbBTC", "WETH"):
        continue
    q = {"query": '{ marketDailySnapshots(where:{chainId:8453, marketAddress:"%s"}, orderBy:"timestamp", '
                  'orderDirection:"desc", limit:1000) { items { totalLiquidityUSD totalBorrowsUSD totalSuppliesUSD timestamp } } }' % m}
    try:
        req = urllib.request.Request("https://ponder.moonwell.fi", json.dumps(q).encode(),
                                     {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
        it = json.loads(urllib.request.urlopen(req, timeout=60).read())["data"]["marketDailySnapshots"]["items"]
    except Exception as e:                              # noqa: BLE001
        print(f"  {M[m]['sym']}: ошибка {str(e)[:80]}")
        continue
    liq = [x["totalLiquidityUSD"] for x in it]
    n = len(liq)
    f = lambda t: sum(1 for v in liq if v >= t) / n if n else 0  # noqa: E731
    last90 = liq[:90]
    f90 = lambda t: sum(1 for v in last90 if v >= t) / len(last90) if last90 else 0  # noqa: E731
    print(f"  {M[m]['sym']:6s} дней {n:4d}: ≥$1k {f(1e3):5.0%} ≥$10k {f(1e4):5.0%} ≥$50k {f(5e4):5.0%} | "
          f"последние 90: ≥$1k {f90(1e3):5.0%} ≥$10k {f90(1e4):5.0%} | supply сейчас ${it[0]['totalSuppliesUSD']:,.0f}" if it else "")
