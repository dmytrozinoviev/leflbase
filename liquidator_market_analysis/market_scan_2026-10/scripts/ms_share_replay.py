#!/usr/bin/env python3
"""Реплей доли (ИТОГ §6 шаг 1, 11.10): по каждой открытой ликвидации за --days сут — с какого блока позиция стала
ликвидируемой (по архивному состоянию цепи) и через сколько блоков её взял победитель.

Для события в блоке N: L(b) = «позиция ликвидируема в состоянии после блока b» —
  Aave V3 (и форки): getUserAccountData(user).healthFactor < 1e18;
  Morpho Blue: borrowed(с начислением процентов на ts блока) > collateral × price / 1e36 × lltv;
  Compound v2 и форки (Moonwell): Comptroller.getAccountLiquidity(user).shortfall > 0 («hf» = 1 + (liq − shortfall) / долг события);
  Comet: isLiquidatable(user) (причину перехода не определяем — «?»).
b0 — начало непрерывного отрезка L = true, заканчивающегося на N−1 (линейно 8 блоков назад, затем экспонента +
бинарный поиск). Δ = N − b0: 0 — позиция стала ликвидируемой в самом блоке N (бэкран апдейта, без мемпула не взять);
1 — взяли в следующем блоке; больше — возможность стояла Δ блоков.
Причина перехода в b0: «цена» (изменилась стоимость залога/долга или цена оракула) / «проценты» (только начисление).
Плюс квитанция победителя (индекс, ставка) и реверты в блоках N, N+1 на контракты известных ликвидаторов.

Доля при нашей задержке d блоков сверх минимума сети F (min Δ по событиям, обычно 1): мы ставим в b0+F+d;
N > b0+F+d — победитель был медленнее нас (берём), N = b0+F+d — гонка в одном блоке (порядок по приоритету),
N < — опоздали.

    python ms_share_replay.py --chains chains.json --chain 143 --events p2/out_143/events.fixed.json.gz \
        --bonus out/bonus.json --emitters 0x80f00661b13cc5f6ccd3885be7b4c9c67545d585 \
        --nodes rpc1.monad,rpc2.monad,sentio,originstake --out @DIR@/replay.json.gz
"""
import argparse
import gzip
import json
import statistics as st
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

from ms_bonus import key
from ms_scan import S, Chain

GUAD = S("getUserAccountData(address)")
POS = S("position(bytes32,address)")
MKT = S("market(bytes32)")
MPAR = S("idToMarketParams(bytes32)")
PRICE = S("price()")
RATE = S("borrowRateView((address,address,address,address,uint256),(uint128,uint128,uint128,uint128,uint128,uint128))")
CMPT = S("comptroller()")
GAL = S("getAccountLiquidity(address)")
ISLIQ = S("isLiquidatable(address)")
WAD = 10 ** 18


def log(m):
    print(f"[{time.strftime('%H:%M:%S', time.gmtime())}Z] {m}", file=sys.stderr, flush=True)


def w(h, i):
    return int(h[2 + 64 * i: 66 + 64 * i], 16)


def p32(x):
    return x[2:].lower().rjust(64, "0") if isinstance(x, str) else hex(x)[2:].rjust(64, "0")


class State:
    """L(b) для одного события; кэш по блоку."""

    def __init__(self, c, e, mparams):
        self.c, self.e, self.mp = c, e, mparams
        self.memo = {}

    def call(self, to, data, b):
        return self.c.rpc("eth_call", [{"to": to, "data": data}, hex(b)], tries=8, timeout=20)

    def at(self, b):
        """→ (ликвидируема, отпечаток цены, hf)."""
        if b in self.memo:
            return self.memo[b]
        e = self.e
        if e["protocol"] == "aave":
            r = self.call(e["emitter"], GUAD + p32(e["borrower"]), b)
            coll, debt, hf = w(r, 0), w(r, 1), w(r, 5)
            out = (debt > 0 and hf < WAD, (coll, debt), hf / WAD)
        elif e["protocol"] == "compound_v2":
            r = self.call(self.mp["comptroller"], GAL + p32(e["borrower"]), b)
            liq, sf = w(r, 1), w(r, 2)
            out = (sf > 0, (liq, sf), 1 + (liq - sf) / 1e18 / max(e.get("debt_usd") or 1, 1))
        elif e["protocol"] == "comet":
            out = (w(self.call(e["emitter"], ISLIQ + p32(e["borrower"]), b), 0) == 1, None, None)
        else:
            M, mid, mp = e["emitter"], e["market"], self.mp
            pos = self.call(M, POS + p32(mid) + p32(e["borrower"]), b)
            mk = self.call(M, MKT + p32(mid), b)
            px = w(self.call(mp["oracle"], PRICE, b), 0)
            shares, coll = w(pos, 1), w(pos, 2)
            m = [w(mk, i) for i in range(6)]            # tsa, tss, tba, tbs, lastUpdate, fee
            tba, tbs, last = m[2], m[3], m[4]
            ts = self.c.ts(b)
            if ts > last and tba:
                arg = "".join(p32(x) for x in (mp["loan"], mp["coll"], mp["oracle"], mp["irm"], mp["lltv"])) + "".join(p32(x) for x in m)
                rate = w(self.call(mp["irm"], RATE + arg, b), 0)
                x = rate * (ts - last)
                tba += tba * (x + x * x // (2 * WAD) + x * x // WAD * x // (6 * WAD)) // WAD
            borrowed = -(-shares * (tba + 1) // (tbs + 10 ** 6)) if shares else 0     # toAssetsUp (виртуальные доли Morpho)
            maxb = coll * px // 10 ** 36 * mp["lltv"] // WAD
            out = (borrowed > 0 and maxb < borrowed, px, maxb / borrowed if borrowed else None)
        self.memo[b] = out
        return out


def find_b0(s, N, lin, max_back):
    """Начало отрезка L=true, заканчивающегося на N−1. None → в N−1 позиция ещё не ликвидируема (Δ=0)."""
    if not s.at(N - 1)[0]:
        return N, 0
    good = N - 1
    for k in range(2, lin + 1):                         # у пола важна точность до блока
        if not s.at(N - k)[0]:
            return good, 0
        good = N - k
    step, bad = lin, None
    while step <= max_back:
        b = N - 1 - step
        if not s.at(b)[0]:
            bad = b
            break
        good, step = b, step * 2
    if bad is None:
        return good, 1                                  # ликвидируема дольше окна поиска
    while good - bad > 1:
        mid = (good + bad) // 2
        if s.at(mid)[0]:
            good = mid
        else:
            bad = mid
    return good, 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chains", required=True)
    ap.add_argument("--chain", type=int, required=True)
    ap.add_argument("--events", required=True)
    ap.add_argument("--bonus", required=True)
    ap.add_argument("--emitters", required=True, help="эмиттеры через запятую (пул Aave / Morpho)")
    ap.add_argument("--nodes", default="", help="подстроки URL архивных узлов")
    ap.add_argument("--add-nodes", default="", help="доп. URL узлов (нет в chains.json)")
    ap.add_argument("--days", type=float, default=90)
    ap.add_argument("--min", type=float, default=1, help="премия по протоколу, $")
    ap.add_argument("--lin", type=int, default=8)
    ap.add_argument("--max-back-h", type=float, default=48)
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--receipts", type=int, default=1, help="реверты конкурентов в N, N+1 (eth_getBlockReceipts)")
    ap.add_argument("--pace", type=float, default=0, help="пауза между запросами к узлу, с (0 — из chains.json)")
    ap.add_argument("--limit", type=int, default=0, help="только первые N событий (проба)")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    cfg = json.load(open(a.chains))[str(a.chain)]
    cfg["nodes"] += [{"url": u, "head": 1, "lat_ms": 500} for u in a.add_nodes.split(",") if u]
    c = Chain(a.chain, cfg, log)
    if a.pace:
        c.gap = a.pace
    if a.nodes:
        keep = a.nodes.split(",")
        c.call_nodes = [n["url"] for n in cfg["nodes"] if any(k in n["url"] for k in keep)]
    log(f"{c.name}: узлы {c.call_nodes}")
    max_back = int(a.max_back_h * 3600 / c.bt)

    d = json.load(gzip.open(a.events))
    br = json.load(open(a.bonus)).get(str(a.chain), {})
    em = {x.lower() for x in a.emitters.split(",")}
    lo_ts = d["hi_ts"] - a.days * 86400
    ev = []
    for e in d["events"]:
        if e["emitter"].lower() not in em or e["ts"] < lo_ts or e.get("segment") not in ("open", "oracle_in_tx"):
            continue
        r = br.get(key(e)) if key(e) else None
        e["pp"] = e["debt_usd"] * r if r is not None and e.get("debt_usd") else (e.get("premium_usd") or 0)
        if e["pp"] >= a.min:
            ev.append(e)
    ev.sort(key=lambda e: (e["block"], e["log_index"]))
    if a.limit:
        ev = sorted(ev, key=lambda e: -e["pp"])[:a.limit]
    log(f"событий ≥ ${a.min}: {len(ev)}, премия ${sum(e['pp'] for e in ev):,.0f}; окно поиска {max_back} блоков")

    mparams = {}
    for e in ev:
        if e["protocol"] == "compound_v2" and e["emitter"] not in mparams:
            r = c.rpc("eth_call", [{"to": e["emitter"], "data": CMPT}, "latest"])
            mparams[e["emitter"]] = {"comptroller": "0x" + r[26:66]}
        if e["protocol"] == "morpho" and e["market"] not in mparams:
            r = c.rpc("eth_call", [{"to": e["emitter"], "data": MPAR + p32(e["market"])}, "latest"])
            mparams[e["market"]] = {"loan": "0x" + r[26:66], "coll": "0x" + r[90:130], "oracle": "0x" + r[154:194],
                                    "irm": "0x" + r[218:258], "lltv": w(r, 4)}

    def one(e):
        N = e["block"]
        o = {k: e.get(k) for k in ("tx", "block", "ts", "pp", "protocol", "liquidator", "borrower", "coll_sym", "debt_sym",
                                   "debt_usd", "market")}
        try:
            rc = c.rpc("eth_getTransactionReceipt", [e["tx"]], nonnull=True)
            tx = c.rpc("eth_getTransactionByHash", [e["tx"]], nonnull=True)
            blk = c.rpc("eth_getBlockByNumber", [hex(N), False], nonnull=True)
            base = int(blk.get("baseFeePerGas") or "0x0", 16)
            egp = int(rc.get("effectiveGasPrice") or tx.get("gasPrice") or "0x0", 16)
            o.update({"idx": int(rc["transactionIndex"], 16), "ntx": len(blk["transactions"]), "from": tx["from"].lower(),
                      "to": (tx.get("to") or "").lower(), "base": base, "egp": egp, "gas": int(rc["gasUsed"], 16),
                      "glimit": int(tx["gas"], 16), "tip": egp - base})
            o["fee_nat"] = egp * (o["glimit"] if a.chain == 143 else o["gas"]) / 1e18   # Monad списывает газ по лимиту
            s = State(c, e, mparams.get(e.get("market")) or mparams.get(e["emitter"]))
            b0, beyond = find_b0(s, N, a.lin, max_back)
            o.update({"b0": b0, "dblk": N - b0, "beyond": beyond, "hf_n1": s.at(N - 1)[2]})
            if b0 < N:
                before, after = s.at(b0 - 1), s.at(b0)
                if before[2] is None or after[2] is None:
                    o["cause"] = "?"
                else:
                    jump = abs(after[2] - before[2]) / before[2] if before[2] else 1     # проценты двигают HF на ~1e-9 за блок
                    o["cause"] = "цена" if jump > 1e-6 else "проценты"
                o["hf_b0"] = after[2]
                o["dt_s"] = c.ts(N) - c.ts(b0)
        except Exception as ex:                         # noqa: BLE001
            o["error"] = str(ex)[:160]
        return o

    out = []
    with ThreadPoolExecutor(a.threads) as ex:
        for i, o in enumerate(ex.map(one, ev)):
            out.append(o)
            if i % 10 == 0:
                log(f"{i}/{len(ev)} calls={c.stats['calls']} err={c.stats['errors']}")

    # реверты конкурентов: tx со status=0 в N и N+1 на контракты/от адресов победителей
    known_to = {o["to"] for o in out if o.get("to")}
    known_from = {o["from"] for o in out if o.get("from")}
    if a.receipts:
        def rev(o):
            if "error" in o:
                return
            n = {}
            for b in (o["block"], o["block"] + 1):
                try:
                    rs = c.rpc("eth_getBlockReceipts", [hex(b)], nonnull=True, timeout=30)
                except Exception as ex:                 # noqa: BLE001
                    o["rc_error"] = str(ex)[:100]
                    return
                bad = [r for r in rs if r.get("status") == "0x0" and ((r.get("to") or "").lower() in known_to
                                                                     or (r.get("from") or "").lower() in known_from)]
                n[b - o["block"]] = sorted({r["from"].lower() for r in bad})
                if b == o["block"]:
                    o["rev_idx"] = [int(r["transactionIndex"], 16) for r in bad]
            o["rev_n"], o["rev_n1"] = n.get(0, []), n.get(1, [])
        with ThreadPoolExecutor(a.threads) as ex:
            list(ex.map(rev, out))

    json.dump({"generated": time.strftime("%F %T UTC", time.gmtime()), "chain": a.chain, "days": a.days, "min": a.min,
               "mparams": mparams, "rows": out}, gzip.open(a.out, "wt"))
    report(c, out, a)


def report(c, out, a):
    ok = [o for o in out if "error" not in o]
    P = sum(o["pp"] for o in ok) or 1
    print(f"Реплей доли {c.name} ({a.chain}), {a.days:.0f} сут, эмиттеры {a.emitters[:60]}")
    print(f"событий {len(out)} (ошибок {len(out) - len(ok)}), премия по протоколу ${P:,.0f}; блок {c.bt:.3f} с")
    if not ok:
        return

    def cls(x):
        return "0 (тот же блок)" if x == 0 else "1" if x == 1 else "2" if x == 2 else "3–5" if x <= 5 else "6–30" if x <= 30 else "31–300" if x <= 300 else "301+"
    order = ["0 (тот же блок)", "1", "2", "3–5", "6–30", "31–300", "301+"]
    cnt, ps = Counter(), defaultdict(float)
    for o in ok:
        cnt[cls(o["dblk"])] += 1
        ps[cls(o["dblk"])] += o["pp"]
    print("\nΔ = N − b0 (через сколько блоков после «стала ликвидируемой» взяли):")
    for k in order:
        if cnt.get(k):
            print(f"  Δ {k:<16} событий {cnt[k]:>4}  премии ${ps[k]:>9,.0f}  {ps[k] / P:6.1%}")
    by = [o for o in ok if o.get("beyond")]
    if by:
        print(f"  (из них ликвидируемы дольше окна {a.max_back_h:.0f} ч: {len(by)}, ${sum(o['pp'] for o in by):,.0f})")
    cz = Counter(o.get("cause") for o in ok if o["dblk"] > 0)
    print("причина перехода (Δ>0): " + ", ".join(f"{k} {v}" for k, v in cz.most_common()))

    pos = [o["dblk"] for o in ok if o["dblk"] > 0]
    F = min(pos) if pos else 1
    print(f"\nминимум сети F = {F} бл (самый быстрый победитель); p50 Δ по событиям {st.median(pos) if pos else '-'}, "
          f"по времени p50 {st.median([o['dt_s'] for o in ok if 'dt_s' in o]) if pos else '-'} с")
    print("\nДоля при нашей задержке F+d (мы ставим в блок b0+F+d; Δ=0 не берём):")
    print("  d  | берём (победитель позже нас) | гонка в том же блоке | опоздали")
    for dd in (0, 1, 2, 3):
        t = F + dd
        win = [o for o in ok if o["dblk"] > t]
        tie = [o for o in ok if o["dblk"] == t]
        lose = [o for o in ok if o["dblk"] < t]
        f = lambda r: f"{len(r):>3} ${sum(o['pp'] for o in r):>8,.0f} {sum(o['pp'] for o in r) / P:5.1%}"   # noqa: E731
        print(f"  {dd}  | {f(win)}       | {f(tie)}     | {f(lose)}")

    print("\nпо размеру премии (Δ=F — гонка у пола, Δ>F — победитель опоздал):")
    for lo_, hi_ in ((0, 20), (20, 100), (100, 1000), (1000, 1e12)):
        r = [o for o in ok if lo_ <= o["pp"] < hi_]
        if r:
            pr = sum(o["pp"] for o in r)
            late = sum(o["pp"] for o in r if o["dblk"] > F)
            same = sum(o["pp"] for o in r if o["dblk"] == 0)
            print(f"  ${lo_:>5,.0f}–{hi_ if hi_ < 1e12 else '∞'}: событий {len(r):>3} ${pr:>8,.0f}; Δ>F {late / pr:5.1%}, Δ=0 {same / pr:5.1%}, "
                  f"p50 Δ {st.median(o['dblk'] for o in r)}")

    print("\nпобедители: доля премии, Δ p50, индекс p50, чаевые p50 (gwei), газ p50, комиссия Σ (натив)")
    wb = defaultdict(list)
    for o in ok:
        wb[o["from"]].append(o)
    for x, r in sorted(wb.items(), key=lambda kv: -sum(o["pp"] for o in kv[1]))[:10]:
        pr = sum(o["pp"] for o in r)
        print(f"  {x[:10]} {len(r):>3} соб ${pr:>8,.0f} {pr / P:5.1%}  Δ {st.median(o['dblk'] for o in r):>5}  "
              f"idx {st.median(o['idx'] for o in r):>4}  tip {st.median(o['tip'] for o in r) / 1e9:8.3f}  gas {st.median(o['gas'] for o in r):>9,.0f}  fee Σ {sum(o['fee_nat'] for o in r):,.1f}")

    rv = [o for o in ok if "rev_n" in o]
    if rv:
        at = [o for o in rv if o["dblk"] == F]
        print(f"\nреверты известных ликвидаторов (конкуренты стреляли): событий с данными {len(rv)}")
        for lab, r in (("все", rv), (f"Δ=F", at), ("Δ>F", [o for o in rv if o["dblk"] > F])):
            if r:
                print(f"  {lab:<4}: в N ≥1 реверт {sum(1 for o in r if o['rev_n']) / len(r):5.1%}, p50 {st.median(len(o['rev_n']) for o in r)}, "
                      f"max {max(len(o['rev_n']) for o in r)}; в N+1 ≥1 {sum(1 for o in r if o['rev_n1']) / len(r):5.1%}")
        fired = Counter(x for o in rv for x in set(o["rev_n"] + o["rev_n1"] + [o["from"]]))
        print(f"  разных адресов, стрелявших хотя бы раз: {len(fired)}; топ: " + ", ".join(f"{x[:10]} {n}" for x, n in fired.most_common(8)))

    print("\nкрупные события:")
    for o in sorted(ok, key=lambda o: -o["pp"])[:20]:
        print(f"  {time.strftime('%m-%d %H:%M', time.gmtime(o['ts']))} ${o['pp']:>7,.0f} {(o.get('coll_sym') or '')[:8]}/{(o.get('debt_sym') or '')[:8]:<8} "
              f"{o['from'][:10]} Δ{o['dblk']:>5} ({o.get('dt_s', 0)} с) {o.get('cause', '-'):<8} idx {o['idx']}/{o['ntx']} "
              f"tip {o['tip'] / 1e9:.3f} fee {o['fee_nat']:.2f} реверты N {len(o.get('rev_n', []))} N+1 {len(o.get('rev_n1', []))}")


if __name__ == "__main__":
    main()
