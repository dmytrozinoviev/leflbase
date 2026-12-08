#!/usr/bin/env python3
"""AV3 (08.11.2026): как лидеры Avalanche встают сразу за transmit Chainlink — видят мемпул или стреляют вслепую?

Данные — только из цепи, без ключей:
- transmit: getLogs NewTransmission по агрегаторам AVAX/BTC/ETH (все фазы прокси + текущий aggregator()) —
  Tenderly-гейтвей / api.avax.network, окно 200k; цена газа transmit — из txlist форвардеров (Routescan);
- боты: все внешние tx на их контракты за окно (Routescan txlist, keyless, ≤ 1 запрос / `--rs-gap` с):
  статус, газ, цена газа, индекс в блоке, отправитель.

На каждого бота: tx/сут, доля ревертов и их цена; доля tx в блоках с transmit и без; индекс относительно transmit
(до / сразу после / дальше); цена газа = цене transmit этого блока (до wei); покрытие transmit (какая доля
transmit AVAX имела tx бота в том же блоке); tx в блоке (серии). Подпись «спрея» — много tx в блоках без transmit
или перед transmit, массовые реверты; подпись «зрячего» — tx почти только сразу за transmit, gas = transmit.
"""
import argparse
import gzip
import json
import os
import sys
import time
from collections import Counter, defaultdict

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from av_common import FEEDS, ROUTESCAN, T_NEW_TRANSMISSION, Pool, get, hx, pct  # noqa: E402

HELICON_TS = 1790089200   # 22.09.2026 15:00 UTC — Helicon (ACP-194 Continuous Execution) в mainnet
MINFEE_B = 96_218_339     # 26.09.2026 21:28 UTC — base fee ≈ 1 gwei (рост минимума ACP-283; до этого ≈ 0.0002)
PROXIES = {"AVAX": "0x0a77230d17318075983913bc2145db16c7366156", "BTC": "0x2779d32d5166baaa2b2b658333ba7e6ec0c65743",
           "ETH": "0x976b3d034e162d8bd72d6b9c989d545b839003b0"}
LOG_NODES = ["https://avalanche-mainnet.gateway.tenderly.co", "https://api.avax.network/ext/bc/C/rpc"]
REVERTERS = ["0x9d9f3953c38e33ad9833a8453df46b3885aef1f6", "0xd1f6ca075b345c3532ee3957f0a32a0a0c881449",
             "0xa6b9572156147e1ee9f3ccd3d1ad0b8b0c3d064b", "0xe44eea4c6c2085d590a4a6bea01cf83e87a37be5",
             "0x5083404f6045ed69dd1fe8a85aa10605c54415b8", "0x925f76a7d284eb5b5e7270305151460943f309ee"]


def log(m):
    print(f"{time.strftime('%H:%M:%S', time.gmtime())} {m}", file=sys.stderr, flush=True)


class Routescan:
    def __init__(self, gap):
        self.gap, self.last, self.calls = gap, 0, 0

    def q(self, **kw):
        for i in range(8):
            w = self.last + self.gap - time.time()
            if w > 0:
                time.sleep(w)
            self.last = time.time()
            url = ROUTESCAN + "?" + "&".join(f"{k}={v}" for k, v in kw.items())
            try:
                d = json.loads(get(url, 60))
                self.calls += 1
                if d.get("status") == "1" or d.get("message", "").startswith("No transactions"):
                    return d.get("result") or []
                if "rate" in str(d).lower():
                    time.sleep(30)
                    continue
                return d.get("result") if isinstance(d.get("result"), list) else []
            except Exception as e:                  # noqa: BLE001
                log(f"routescan {e}")
                time.sleep(10 * (i + 1))
        raise RuntimeError("routescan: нет ответа")

    def txlist(self, addr, lo, hi, cap=200000):
        out, seen, sb = [], set(), lo
        while True:
            r = self.q(module="account", action="txlist", address=addr, startblock=sb, endblock=hi, page=1,
                       offset=10000, sort="asc")
            new = [x for x in r if x["hash"] not in seen]
            for x in new:
                seen.add(x["hash"])
            out += new
            if len(r) < 10000 or not new or len(out) >= cap:
                break
            sb = int(r[-1]["blockNumber"])
        return out


def slim(x):
    return {"h": x["hash"].lower(), "b": int(x["blockNumber"]), "i": int(x["transactionIndex"]), "t": int(x["timeStamp"]),
            "from": x["from"].lower(), "to": (x.get("to") or "").lower(), "gp": int(x["gasPrice"]),
            "gu": int(x.get("gasUsed") or 0), "gl": int(x.get("gas") or 0), "err": x.get("isError") == "1", "sel": x["input"][:10]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--events", required=True, help="скан ms_scan (43114.json.gz) — откуда лидеры")
    ap.add_argument("--days", type=float, default=90)
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--rs-gap", type=float, default=0.7)
    ap.add_argument("--cache", required=True, help="кэш сырья (json.gz): есть — читать, нет — записать")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    pool = Pool(LOG_NODES, gap=1.0, log=log)
    rs = Routescan(a.rs_gap)
    head = hx(pool.call("eth_blockNumber", []))
    hts = hx(pool.call("eth_getBlockByNumber", [hex(head), False])["timestamp"])
    if os.path.exists(a.cache):
        raw = json.load(gzip.open(a.cache, "rt"))
    else:
        raw = {}
    lo = raw.get("lo")
    if lo is None:      # блок на начало окна — бинпоиск по времени
        t_lo = hts - a.days * 86400
        L, H = head - int(a.days * 86400 / 0.5), head
        L = max(1, L)
        while H - L > 1000:
            m = (L + H) // 2
            if hx(pool.call("eth_getBlockByNumber", [hex(m), False])["timestamp"]) < t_lo:
                L = m
            else:
                H = m
        lo = L
        raw["lo"], raw["hi"] = lo, head
    hi = raw["hi"]
    log(f"окно блоков {lo:,}…{hi:,} ({a.days} сут)")
    # 1) агрегаторы: фазы из FEEDS + текущий aggregator() прокси
    if "aggs" not in raw:
        aggs = {k: list(FEEDS[k]) for k in PROXIES}
        for k, p in PROXIES.items():
            try:
                cur = "0x" + pool.call("eth_call", [{"to": p, "data": "0x245a7bfc"}, "latest"])[-40:]
                if cur.lower() not in aggs[k]:
                    aggs[k].append(cur.lower())
                log(f"{k}: текущий агрегатор {cur}")
            except Exception as e:                  # noqa: BLE001
                log(f"{k}: aggregator() {e}")
        raw["aggs"] = aggs
    aggs = raw["aggs"]
    a2f = {x: k for k, v in aggs.items() for x in v}
    # 2) transmit-логи
    if "transmits" not in raw:
        tr = []
        win = 200000
        b = lo
        while b <= hi:
            e = min(hi, b + win - 1)
            r = pool.call("eth_getLogs", [{"address": list(a2f), "fromBlock": hex(b), "toBlock": hex(e),
                                            "topics": [T_NEW_TRANSMISSION]}], tries=10)
            for x in r:
                d = x["data"][2:]
                tr.append({"b": hx(x["blockNumber"]), "i": hx(x["transactionIndex"]), "h": x["transactionHash"].lower(),
                           "feed": a2f.get(x["address"].lower(), "?"), "transmitter": ("0x" + d[64 + 24:128]).lower()})
            b = e + 1
        raw["transmits"] = tr
        log(f"transmit {len(tr)}: {Counter(x['feed'] for x in tr)}")
        json.dump(raw, gzip.open(a.cache, "wt"))
    tr = raw["transmits"]
    # 3) цена газа transmit: txlist форвардеров
    if "fwd_tx" not in raw:
        fwds = Counter(x["transmitter"] for x in tr)
        need = {x["h"] for x in tr}
        ftx = {}
        for f, n in fwds.most_common():
            for x in rs.txlist(f, lo, hi):
                h = x["hash"].lower()
                if h in need:
                    ftx[h] = {"gp": int(x["gasPrice"]), "from": x["from"].lower(), "gu": int(x.get("gasUsed") or 0)}
            log(f"форвардер {f}: transmit {n}, найдено цен {sum(1 for t in tr if t['h'] in ftx)}/{len(tr)}")
        raw["fwd_tx"] = ftx
        json.dump(raw, gzip.open(a.cache, "wt"))
    ftx = raw["fwd_tx"]
    # 4) боты: лидеры из скана + известные ревертеры
    ev = json.load(gzip.open(a.events, "rt"))["events"]
    t_lo = hts - a.days * 86400
    win_ev = [e for e in ev if e.get("ts", 0) >= t_lo and e.get("premium_usd")]
    by = defaultdict(lambda: [0.0, 0])
    for e in win_ev:
        by[e.get("tx_to") or "?"][0] += e["premium_usd"]
        by[e.get("tx_to") or "?"][1] += 1
    tops = [k for k, _ in sorted(by.items(), key=lambda kv: -kv[1][0]) if k and k != "?"][:a.top]
    bots = list(dict.fromkeys(tops + REVERTERS))
    raw.setdefault("bots", {})
    for bt in bots:
        if bt in raw["bots"]:
            continue
        txs = [slim(x) for x in rs.txlist(bt, lo, hi)]
        raw["bots"][bt] = txs
        log(f"бот {bt}: tx {len(txs)}, ревертов {sum(x['err'] for x in txs)}")
        json.dump(raw, gzip.open(a.cache, "wt"))
    log(f"routescan вызовов {rs.calls}")

    # ── разбор: всё окно + до/после Helicon (22.09.2026 15:00 UTC — асинхронное исполнение C-Chain, ACP-194) ──
    tb = defaultdict(list)          # блок → [(i, feed, gp)]
    for x in tr:
        tb[x["b"]].append((x["i"], x["feed"], (ftx.get(x["h"]) or {}).get("gp")))
    hel_b = raw.get("helicon_block")
    if hel_b is None:
        L_, H_ = lo, hi
        while H_ - L_ > 200:
            m = (L_ + H_) // 2
            if hx(pool.call("eth_getBlockByNumber", [hex(m), False])["timestamp"]) < HELICON_TS:
                L_ = m
            else:
                H_ = m
        hel_b = raw["helicon_block"] = H_
        json.dump(raw, gzip.open(a.cache, "wt"))
    out = {"window": [lo, hi], "helicon_block": hel_b, "transmits": Counter(x["feed"] for x in tr), "periods": {}}
    L = []
    P = L.append
    P(f"AV3 лидеры Avalanche: зрячие или спрей · окно {a.days:g} сут (блоки {lo:,}…{hi:,}) · "
      f"Helicon с блока ≈{hel_b:,} · {time.strftime('%F %H:%M UTC', time.gmtime())}\n")
    P("Колонки: tx/сут; рев% — доля ревертов; газ AVAX — вся плата бота за газ (рев — из неё на реверты);")
    P("в tr% — доля tx в блоках с transmit AVAX/BTC/ETH; до/+1/+2..5/даль — индекс относительно последнего transmit в блоке;")
    P("=gp% — цена газа = цене transmit до wei; >gp% — выше transmit; покр% — доля блоков с transmit AVAX, где бот есть;")
    P("tx/бл p50/max — серии в одном блоке; без tr — tx в блоках без transmit (и из них успешных); gl/gu — лимит/факт газа p50.\n")
    # 22.09–26.09 21:30 base fee ≈ 0 (Helicon без минимума) — отдельно; с 26.09 21:30 минимум газа ACP-283 (цепь, 08.11)
    periods = [("до Helicon", lo, hel_b - 1), ("Helicon без минимума газа (22–26.09)", hel_b, MINFEE_B - 1),
               ("Helicon + минимум газа (с 26.09 21:30)", MINFEE_B, hi)]
    for label, b0, b1 in periods:
        trp = [x for x in tr if b0 <= x["b"] <= b1]
        if not trp:
            continue
        span_days = max(1e-9, (min(b1, hi) - b0) / max(1, hi - lo) * a.days)
        gp_tr = [ftx[x["h"]]["gp"] / 1e9 for x in trp if x["h"] in ftx]
        avax_tr_blocks = {x["b"] for x in trp if x["feed"] == "AVAX"}
        P(f"══ {label}: блоки {b0:,}…{b1:,} (≈{span_days:.0f} сут) ══")
        P(f"transmit по фидам: {dict(Counter(x['feed'] for x in trp))}; /сут AVAX {len(avax_tr_blocks) / span_days:.0f}; "
          f"цена газа найдена у {len(gp_tr)}/{len(trp)}")
        P(f"цена газа transmit gwei p10/50/90: {pct(gp_tr, .1)} / {pct(gp_tr, .5)} / {pct(gp_tr, .9)}; различных {len(set(gp_tr))}; "
          f"топ-5 {Counter(round(g, 4) for g in gp_tr).most_common(5)}")
        P(f"{'бот (контракт)':44} {'премия':>7} {'tx':>6} {'/сут':>6} {'рев%':>5} {'газ AVAX':>9} {'рев':>8} {'в tr%':>6} "
          f"{'до':>4} {'+1':>4} {'+2..5':>5} {'даль':>4} {'=gp%':>5} {'>gp%':>5} {'покр%':>6} {'tx/бл':>6} {'без tr':>7} {'усп':>5} {'gl/gu p50':>15} {'EOA':>4}")
        res = {}
        for bt in bots:
            txs = [x for x in raw["bots"].get(bt, []) if b0 <= x["b"] <= b1]
            if not txs:
                continue
            n = len(txs)
            rev = [x for x in txs if x["err"]]
            cost = sum(x["gu"] * x["gp"] for x in txs) / 1e18
            rev_cost = sum(x["gu"] * x["gp"] for x in rev) / 1e18
            in_tr = [x for x in txs if x["b"] in tb]
            rel = Counter()
            eqgp = higp = 0
            for x in in_tr:
                before = [t for t in tb[x["b"]] if t[0] < x["i"]]
                if not before:
                    rel["до"] += 1
                    continue
                t = max(before)
                d = x["i"] - t[0]
                rel["+1" if d == 1 else "+2..5" if d <= 5 else "даль"] += 1
                if t[2] is not None:
                    eqgp += t[2] == x["gp"]
                    higp += x["gp"] > t[2]
            bl = Counter(x["b"] for x in txs)
            cov = len({x["b"] for x in txs} & avax_tr_blocks) / len(avax_tr_blocks) if avax_tr_blocks else 0
            no_tr = [x for x in txs if x["b"] not in tb]
            r = {"premium_scan": by.get(bt, [0])[0], "tx": n, "per_day": n / span_days, "rev": len(rev), "gas_avax": cost,
                 "rev_gas_avax": rev_cost, "in_tr": len(in_tr), "rel": dict(rel), "eq_gp": eqgp, "hi_gp": higp,
                 "cov_avax": cov, "per_block_p50": pct(list(bl.values()), .5), "per_block_max": max(bl.values()),
                 "no_tr": len(no_tr), "no_tr_ok": sum(1 for x in no_tr if not x["err"]), "ok": n - len(rev),
                 "eoas": len({x["from"] for x in txs}), "sels": Counter(x["sel"] for x in txs).most_common(4),
                 "gp_gwei_p10_50_90": [pct([x["gp"] / 1e9 for x in txs], q) for q in (.1, .5, .9)],
                 "gl_p50": pct([x.get("gl", 0) for x in txs], .5), "gu_p50": pct([x["gu"] for x in txs], .5),
                 "gu_rev_p50": pct([x["gu"] for x in rev], .5)}
            res[bt] = r
            sh = lambda k: f"{100 * rel.get(k, 0) / len(in_tr):.0f}" if in_tr else "—"   # noqa: E731
            P(f"{bt:44} {round(r['premium_scan']):>7} {n:>6} {r['per_day']:>6.1f} {100 * len(rev) / n:>5.0f} {cost:>9.3f} {rev_cost:>8.3f} "
              f"{100 * len(in_tr) / n:>6.0f} {sh('до'):>4} {sh('+1'):>4} {sh('+2..5'):>5} {sh('даль'):>4} "
              f"{(100 * eqgp / len(in_tr)) if in_tr else 0:>5.0f} {(100 * higp / len(in_tr)) if in_tr else 0:>5.0f} {100 * cov:>6.1f} "
              f"{str(r['per_block_p50']) + '/' + str(r['per_block_max']):>6} {len(no_tr):>7} {r['no_tr_ok']:>5} "
              f"{str(r['gl_p50']) + '/' + str(r['gu_p50']):>15} {r['eoas']:>4}")
        P("  селекторы и цена газа p10/50/90 gwei:")
        for bt, r in res.items():
            P(f"    {bt[:14]}: {r['sels']} gp {r['gp_gwei_p10_50_90']} gu рев p50 {r['gu_rev_p50']}")
        wins = [e for e in win_ev if e["premium_usd"] >= 100 and e.get("tx_index") is not None and b0 <= e["block"] <= b1]
        cls = Counter()
        eq = 0
        for e in wins:
            before = [t for t in tb.get(e["block"], []) if t[0] < e["tx_index"]]
            if not before:
                cls["нет transmit до в блоке"] += 1
                continue
            t = max(before)
            cls["+1" if e["tx_index"] - t[0] == 1 else "+2..5" if e["tx_index"] - t[0] <= 5 else "+6.."] += 1
            if t[2] and e.get("eff_gwei") and abs(t[2] / 1e9 - e["eff_gwei"]) < 1e-5:
                eq += 1
        P(f"  победы из скана (≥ $100): {len(wins)} — {dict(cls)}; цена газа = transmit у {eq}\n")
        out["periods"][label] = {"bots": res, "transmits": dict(Counter(x["feed"] for x in trp)), "wins": dict(cls), "wins_eq_gp": eq}
    print("\n".join(L))
    json.dump(out, open(a.out, "w"), indent=1, default=str)


if __name__ == "__main__":
    main()
