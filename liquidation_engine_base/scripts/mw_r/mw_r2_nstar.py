#!/usr/bin/env python3
"""MW-R2 (12.10.2026): правило N* по классам фидов Moonwell Base + переразметка событий «в том же блоке».

A. Раунды (AnswerUpdated агрегаторов из mw_logs): для выборки раундов каждого агрегатора и каждого рынка на нём —
   T  — блок transmit (лог AnswerUpdated), U — updatedAt из лога;
   R  — первый блок ≥ T, где сменился roundId сырого прокси (для Dual — разлок Atlas или cutoff);
   P  — первый блок ≥ T, где сменилась цена оракула Moonwell getUnderlyingPrice(mToken) — то, что видит Comptroller;
   платный разлок — лог PriceUpdatedEarlyAndLiquidated обёртки рынка в [T, P].
   Классы: OCR2 в обёртке, Dual (SVR) в обёртке (WETH/cbBTC/cbXRP), композит на сыром Dual (LST, LBTC).
   Проверяются правила: OCR2-обёртка P = первый блок с ts ≥ U + 10; Dual-обёртка P = max(R, первый блок ts ≥ U + 10);
   композит P = R.
B. Переразметка: события R1-скана с Δ = 0 (mw_check) — сменилась ли цена залога/долга между N−1 и N, каким классом
   фида; платный разлок в блоке N до ликвидации (чужой) — отдельный класс «за чужим разлоком».

    python mw_r2_nstar.py [раундов_на_агрегатор=40]
"""
import gzip
import json
import os
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

from mw_common import (EV, HERE, ORA, agg_at_block, agg_history, iter_rounds, S, call, chain, da, dw, iter_logs, load_meta, logs_meta, mc, p32, ts_of, u, word)

K = int(sys.argv[1]) if len(sys.argv) > 1 else 40
WIN = 24                                                  # окно поиска смены, блоков (48 с)
RUN = "/home/ubuntu/research/runs/r1_base_moonwell_20261012_0839"
c = chain(gap=0.12)
meta = load_meta()
M = {m["m"]: m for m in meta["markets"]}
BY_SYM = {m["sym"]: m for m in meta["markets"]}
LG = logs_meta()
ETH_PROXY = BY_SYM["WETH"]["proxy"]
BTC_PROXY = BY_SYM["cbBTC"]["proxy"]
COMPOSITE_BASE = {"cbETH": ETH_PROXY, "wstETH": ETH_PROXY, "rETH": ETH_PROXY, "weETH": ETH_PROXY, "wrsETH": ETH_PROXY,
                  "LBTC": BTC_PROXY}


HIST = agg_history()                                      # proxy → [(agg, from, to, typeAndVersion)]


def cls_of(m, agg_type):
    dual = (agg_type or "").startswith("DualAggregator")
    if M[m]["sym"] in COMPOSITE_BASE:
        return "композит на сыром Dual" if dual else "композит на OCR2"
    if M[m]["wrapper"]:
        return "Dual (SVR) в обёртке" if dual else "OCR2 в обёртке"
    return "прочее"


proxy_of = {m: (COMPOSITE_BASE.get(M[m]["sym"]) or M[m]["proxy"]) for m in M}
markets_of_proxy = defaultdict(list)
for m in M:
    if proxy_of[m] and M[m]["sym"] != "USDbC":
        markets_of_proxy[proxy_of[m]].append(m)
agg_info = {}                                             # agg → (proxy, typeAndVersion)
for m in M:
    if M[m].get("aggregator"):
        agg_info.setdefault(M[m]["aggregator"], (M[m]["proxy"], M[m].get("agg_type")))
for px_, spans in HIST.items():
    for a, f, t, tv in spans:
        agg_info[a] = (px_, tv)
wrapper_of = {M[m]["feed"]: m for m in M if M[m]["wrapper"]}


def side_cls(m, b):
    a, tv = agg_at_block(HIST, proxy_of[m], b) if HIST else (None, M[m].get("agg_type"))
    if tv is None:
        tv = agg_info.get(a, (None, M[m].get("agg_type")))[1]
    return cls_of(m, tv)


rounds = defaultdict(list)                                # agg → [(T, roundId, U, log_index)]
for l in iter_rounds():
    rounds[l["a"]].append((l["b"], int(l["t"][2], 16), dw(l, 0), l["i"]))
early = defaultdict(list)                                 # wrapper → [(b, i, borrower, mColl, mLoan, tx)]
for l in iter_logs(names={"PriceUpdatedEarlyAndLiquidated"}):
    early[l["a"]].append((l["b"], l["i"], "0x" + l["t"][1][-40:], da(l, 1), da(l, 2), l["x"]))


def price(m, b):
    r = call(c, ORA, S("getUnderlyingPrice(address)") + p32(m), b)
    return word(r, 0)


def rid(proxy, b):
    return word(call(c, proxy, S("latestRoundData()"), b), 0)


def first_change(f, T, pre):
    """Первый b в [T, T+WIN], где f(b) != pre; бинарный поиск (смена держится до следующего раунда)."""
    if f(T + WIN) == pre:
        return None
    lo_, hi_ = T - 1, T + WIN                             # f(lo_) == pre, f(hi_) != pre
    while hi_ - lo_ > 1:
        mid = (lo_ + hi_) // 2
        if f(mid) == pre:
            lo_ = mid
        else:
            hi_ = mid
    return hi_


# ── A. раунды ─────────────────────────────────────────────────────────────────
jobs = []
for a, rs in rounds.items():
    if a not in agg_info or not markets_of_proxy.get(agg_info[a][0]):
        continue
    rs.sort()
    iso = [r for k, r in enumerate(rs) if (k == 0 or r[0] - rs[k - 1][0] > WIN + 4) and
           (k + 1 == len(rs) or rs[k + 1][0] - r[0] > WIN + 4)]
    step = max(1, len(iso) // K)
    for r in iso[::-1][::step][:K]:
        jobs.append((a, r))
print(f"MW-R2 — правило N* по классам фидов; окно {LG['lo']}..{LG['hi']}, раундов в логах: "
      + ", ".join(f"{M[markets_of_proxy[agg_info[a][0]][0]]['sym']}-агр.{a[:6]}({(agg_info[a][1] or '?')[:4]}) {len(v)}"
                  for a, v in rounds.items() if a in agg_info and markets_of_proxy.get(agg_info[a][0])))
print(f"выборка: {len(jobs)} раундов (≤ {K} на агрегатор, изолированных: соседний раунд дальше {WIN + 4} блоков)\n")
rcache = {}


def one(job):
    a, (T, rnd, U, li) = job
    out = []
    try:
        proxy, tv = agg_info[a]
        if (proxy, T) not in rcache:
            pre_r = rid(proxy, T - 1)
            rcache[(proxy, T)] = first_change(lambda b: rid(proxy, b), T, pre_r)
        R = rcache[(proxy, T)]
        for m in markets_of_proxy[proxy]:
            pre = price(m, T - 1)
            P = first_change(lambda b: price(m, b), T, pre)
            w = M[m]["feed"] if M[m]["wrapper"] else None
            paid = [e for e in early.get(w, []) if T <= e[0] <= (P or T + WIN)] if w else []
            out.append({"agg": a, "m": m, "sym": M[m]["sym"], "cls": cls_of(m, tv), "T": T, "U": U, "R": R, "P": P,
                        "tsT": ts_of(T), "paid": [(e[0], e[5]) for e in paid]})
    except Exception as e:                              # noqa: BLE001
        out.append({"agg": a, "err": str(e)[:120], "T": T})
    return out


res = []
with ThreadPoolExecutor(3) as ex:
    for k, o in enumerate(ex.map(one, jobs)):
        res += o
        if k % 50 == 0:
            print(f"раунды {k}/{len(jobs)} calls={c.stats['calls']}", file=sys.stderr, flush=True)
ok = [r for r in res if "err" not in r]
print(f"обработано {len(ok)} пар (раунд × рынок), ошибок {len(res) - len(ok)}\n")


def first_ts_ge(t):
    from mw_common import block_of
    b = block_of(t)
    return b if ts_of(b) >= t else b + 1


def q(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p * len(xs)))] if xs else None


for cl in ("OCR2 в обёртке", "Dual (SVR) в обёртке", "композит на сыром Dual", "композит на OCR2"):
    rr = [r for r in ok if r["cls"] == cl]
    if not rr:
        continue
    print(f"── {cl}: {len(rr)} пар, рынки {sorted({r['sym'] for r in rr})}")
    u_lag = Counter(r["U"] - r["tsT"] for r in rr)
    print(f"   updatedAt − ts(transmit-блока): {dict(u_lag.most_common(5))}")
    rT = Counter((r["R"] - r["T"]) if r["R"] is not None else "нет" for r in rr)
    pT = Counter((r["P"] - r["T"]) if r["P"] is not None else "нет" for r in rr)
    print(f"   R − T (сырой прокси сменил раунд), блоков: {dict(sorted(rT.items(), key=lambda kv: str(kv[0])))}")
    print(f"   P − T (сменилась цена Moonwell), блоков:   {dict(sorted(pT.items(), key=lambda kv: str(kv[0])))}")
    tsP = Counter((ts_of(r["P"]) - r["U"]) if r["P"] is not None else "нет" for r in rr)
    print(f"   ts(P) − updatedAt, с:                      {dict(sorted(tsP.items(), key=lambda kv: str(kv[0])))}")
    paid = [r for r in rr if r["paid"]]
    print(f"   платный разлок в [T, P]: {len(paid)} из {len(rr)}")
    hit, miss = 0, []
    for r in rr:
        if r["P"] is None or r["paid"]:
            continue
        if cl == "OCR2 в обёртке":
            pred = first_ts_ge(r["U"] + 10)
        elif cl == "Dual (SVR) в обёртке":
            pred = max(r["R"] or 0, first_ts_ge(r["U"] + 10))
        elif cl.startswith("композит"):
            pred = r["R"]
        else:
            pred = None
        if pred == r["P"]:
            hit += 1
        else:
            miss.append((r["sym"], r["T"], r["P"] - r["T"], (pred or 0) - r["T"], (r["R"] or 0) - r["T"]))
    n = sum(1 for r in rr if r["P"] is not None and not r["paid"])
    print(f"   правило {'ts ≥ U+10' if cl.startswith('OCR2') else 'max(R, ts ≥ U+10)' if cl.startswith('Dual') else 'P = R'}: "
          f"совпало {hit} из {n}" + (f"; промахи (sym, T, P−T, прогноз−T, R−T): {miss[:6]}" if miss else ""))
    if cl.startswith("Dual"):
        early_r = [r for r in rr if r["R"] is not None and ts_of(r["R"]) < r["U"] + 10]
        print(f"   Dual: прокси сменился раньше U+10 (разлок Atlas) в {len(early_r)} из {len(rr)}; "
              f"у них P−R: {dict(Counter((r['P'] or 0) - r['R'] for r in early_r).most_common(6))}")
    print()
json.dump(ok, gzip.open(os.path.join(HERE, "mw_r2_rounds.json.gz"), "wt"))

# ── B. переразметка событий Δ0 ────────────────────────────────────────────────
chk = {r["tx"]: r for r in json.load(gzip.open(RUN + "/mw_check.json.gz"))}
chk2 = {r["tx"]: r for r in json.load(gzip.open(RUN + "/mw_check2.json.gz")) if "err2" not in r}
ev = {e["tx"]: e for e in json.load(gzip.open("/home/ubuntu/research/ms/out/8453.json.gz"))["events"]
      if e["protocol"] == "compound_v2"}
liq_logs = {}
for l in iter_logs(names={"LiquidateBorrow"}):
    liq_logs.setdefault(l["x"], l)

out = []


def relabel(r):
    e = ev.get(r["tx"])
    if not e:
        return None
    N = r["block"]
    coll_m, debt_m = e["market2"], e["emitter"]
    lg = liq_logs.get(r["tx"])
    li = lg["i"] if lg else 10 ** 9
    via_w = bool(lg) and da(lg, 0) in wrapper_of
    cs = [(ORA, S("getUnderlyingPrice(address)") + p32(coll_m)), (ORA, S("getUnderlyingPrice(address)") + p32(debt_m))]
    a0, a1 = mc(c, cs, N - 1), mc(c, cs, N)
    ch_c, ch_d = u(a0[0]) != u(a1[0]), u(a0[1]) != u(a1[1])
    other_paid = []
    for side_m in (coll_m, debt_m):
        w = M.get(side_m, {}).get("feed") if M.get(side_m, {}).get("wrapper") else None
        for x in early.get(w, []):
            if x[0] == N and x[1] < li and x[5] != r["tx"]:
                other_paid.append((M[side_m]["sym"], x[5]))
    if via_w:
        k = "платный разлок (победитель через обёртку)"
    elif other_paid:
        k = "за чужим платным разлоком в том же блоке"
    elif ch_c or ch_d:
        sides = [side_cls(m_, N) for m_, ch in ((coll_m, ch_c), (debt_m, ch_d)) if ch and m_ in M]
        k = "цена сменилась: " + " + ".join(sorted(set(sides)))
    else:
        k = "цена не менялась (проценты / действия заёмщика)"
    da_ = chk2.get(r["tx"], {}).get("da")
    return {"tx": r["tx"], "block": N, "pp": r["pp"], "coll": r["coll"], "debt": r["debt"], "cls_old": r["cls"],
            "cls": k, "ch_coll": ch_c, "ch_debt": ch_d, "via_wrapper": via_w, "other_paid": other_paid,
            "da": da_, "dblk": r["dblk"], "debt_usd": r["debt_usd"],
            "liquidator": da(lg, 0) if lg else e.get("liquidator"), "log_index": li}


todo = [r for r in chk.values() if r["dblk"] == 0]
with ThreadPoolExecutor(3) as ex:
    for o in ex.map(relabel, todo):
        if o:
            out.append(o)
P_all = sum(r["pp"] for r in chk.values())
print(f"── B. переразметка событий Δ0 скана R1 ({len(out)} из {len(todo)}; премия всех событий ${P_all:,.0f})")
agg = defaultdict(lambda: [0, 0.0, Counter()])
for o in out:
    agg[o["cls"]][0] += 1
    agg[o["cls"]][1] += o["pp"]
    agg[o["cls"]][2][o["cls_old"].split(" (")[0][:40]] += 1
for k, (n, p, old) in sorted(agg.items(), key=lambda kv: -kv[1][1]):
    print(f"  {k:62s} соб {n:4d} ${p:8,.0f} {p / P_all:6.1%}   (было: {dict(old)})")
print("\n  крупные (≥ $200):")
for o in sorted(out, key=lambda o: -o["pp"]):
    if o["pp"] < 200:
        break
    print(f"   ${o['pp']:6,.0f} {o['coll']}/{o['debt']} блок {o['block']} → {o['cls']}"
          + (f" чужой разлок {o['other_paid'][0][0]}" if o["other_paid"] else ""))
json.dump(out, gzip.open(os.path.join(HERE, "mw_r2_events.json.gz"), "wt"))
