"""MW-BQ (06.11.2026): нужен ли Moonwell пачечный контракт или хватает цепочки MVT (≤6 условных tx)?

Данные: LiquidateBorrow Moonwell Base — сырьё исследования R (`~/research/ms/mw/mw_logs.jsonl.gz`, 48 426 126..52 510 722,
94.6 сут) + дозагрузка хвоста до головы (drpc, окна 10k; запасной — Tenderly 1k) в `tail_liq.jsonl.gz`.

Премия ликвидации ≈ repay_usd × (LI − 1) по текущим ценам оракула Moonwell (форма распределения, не бухгалтерия:
дрейф цен Jul→Nov искажает $ в разы меньше, чем разброс размеров позиций).

Событие-триггер — ликвидации с одним рынком залога, идущие с разрывом ≤ GAP_SEC (по времени блоков: до Denim 2 с, после —
0.2 с). Внутри события: число разных заёмщиков, доля премии у топ-K заёмщиков, и «окно T+0» — первые FIRST_SEC события
(то, что взяла бы условная tx/пачка в блоке транзмита). Пачка выигрывает у цепочки только на событиях, где заёмщиков > K.

usage: python mw_batch_q.py [--no-tail]
"""
from __future__ import annotations

import collections
import gzip
import json
import os
import sys
import time
import urllib.request

sys.path.insert(0, os.path.expanduser("~/research/ms/mw"))
import mw_common as C  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "out")
T_LIQ = "0x298637f684da70674f26509b10f07ec2fbc77a335ab1e7d6215a4b2484d8bb52"
DENIM = 53556127
GAP_SEC = float(os.getenv("GAP_SEC", "30"))
FIRST_SEC = float(os.getenv("FIRST_SEC", "4"))
KS = (1, 3, 6, 12)
DRPC = "https://base.drpc.org"


def rpc(url, method, params, timeout=40):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(url, data=body, headers={"content-type": "application/json", "user-agent": "curl/8"})
    r = json.load(urllib.request.urlopen(req, timeout=timeout))
    if "error" in r:
        raise RuntimeError(str(r["error"])[:160])
    return r["result"]


def t_of(b: int) -> float:
    """Секунды относительно Denim: до — 2 с на блок, после — 0.2 с."""
    return (b - DENIM) * 2.0 if b < DENIM else (b - DENIM) * 0.2


NODES = [DRPC, "https://base.gateway.tenderly.co"]
WIN = 1000


def fetch_tail(lo: int, hi: int, addrs: list, path: str) -> int:
    """Окна по WIN (drpc на деле < 5000, Tenderly 1000), по потоку на узел; сбой узла — окно уходит другому."""
    import concurrent.futures as cf
    import threading
    wins = [(b, min(hi, b + WIN - 1)) for b in range(lo, hi + 1, WIN)]
    out: list = []
    lock = threading.Lock()
    q = list(reversed(wins))
    done = [0]

    def worker(k):
        node = NODES[k]
        while True:
            with lock:
                if not q:
                    return
                b, to = q.pop()
            for attempt in range(10):
                url = NODES[(k + attempt) % len(NODES)]
                try:
                    rows = rpc(url, "eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(to), "address": addrs,
                                                     "topics": [[T_LIQ]]}])
                    break
                except Exception as e:  # noqa: BLE001
                    print(f"  {url[8:20]} {b}-{to}: {str(e)[:80]} (повтор {attempt + 1})", file=sys.stderr, flush=True)
                    time.sleep(1 + attempt)
            else:
                raise SystemExit(f"не скачалось окно {b}-{to}")
            with lock:
                for l in rows:
                    out.append({"a": l["address"].lower(), "t": l["topics"], "d": l["data"],
                                "b": int(l["blockNumber"], 16), "x": l["transactionHash"],
                                "i": int(l["logIndex"], 16), "ti": int(l["transactionIndex"], 16)})
                done[0] += 1
                if done[0] % 200 == 0:
                    print(f"  хвост окон {done[0]}/{len(wins)}, логов {len(out)}", file=sys.stderr, flush=True)
            time.sleep(0.25)
    with cf.ThreadPoolExecutor(len(NODES)) as ex:
        list(ex.map(worker, range(len(NODES))))
    out.sort(key=lambda l: (l["b"], l["i"]))
    with gzip.open(path, "wt") as f:
        for l in out:
            f.write(json.dumps(l) + "\n")
    return len(out)


def market_meta(c, mtokens: list) -> dict:
    """mToken → symbol, dec underlying, цена USD за 1 underlying (оракул Moonwell сейчас)."""
    out = {}
    for m in mtokens:
        try:
            und = "0x" + C.call(c, m, C.S("underlying()"))[-40:]
            dec = C.word(C.call(c, und, C.S("decimals()")))
            sym_raw = C.call(c, und, C.S("symbol()"))
            try:
                from eth_abi import decode
                sym = decode(["string"], bytes.fromhex(sym_raw[2:]))[0]
            except Exception:  # noqa: BLE001
                sym = und[:8]
        except Exception:  # noqa: BLE001 — mWETH: underlying() у делегата тоже есть; иначе ETH
            und, dec, sym = C.WETH, 18, "WETH"
        p = C.word(C.call(c, C.ORA, C.S("getUnderlyingPrice(address)") + C.p32(m)))
        price = p / 10 ** (36 - dec)
        out[m] = {"sym": sym, "dec": dec, "usd": price}
    return out


def main():
    os.makedirs(OUT, exist_ok=True)
    c = C.chain()
    meta = C.logs_meta()
    liq = []
    for l in C.iter_logs():
        if l["t"][0] == T_LIQ:
            liq.append(l)
    mtokens = sorted({l["a"] for l in liq})
    print(f"R: {len(liq)} LiquidateBorrow, рынков {len(mtokens)}, окно {meta['lo']}..{meta['hi']}", flush=True)
    tail_path = os.path.join(OUT, "tail_liq.jsonl.gz")
    if "--no-tail" not in sys.argv:
        all_m = list(mtokens)
        try:
            from eth_abi import decode
            r = C.call(c, C.CMP, C.S("getAllMarkets()"))
            all_m = sorted({a.lower() for a in decode(["address[]"], bytes.fromhex(r[2:]))[0]} | set(mtokens))
        except Exception as e:  # noqa: BLE001
            print(f"getAllMarkets: {e}", file=sys.stderr)
        head = int(rpc(DRPC, "eth_blockNumber", []), 16)
        n = fetch_tail(meta["hi"] + 1, head, all_m, tail_path)
        print(f"хвост: +{n} логов до {head}", flush=True)
        mtokens = all_m
    if os.path.exists(tail_path):
        for line in gzip.open(tail_path, "rt"):
            liq.append(json.loads(line))
    mm = market_meta(c, sorted({l["a"] for l in liq} | {C.da(l, 3).lower() for l in liq}))
    li = C.word(C.call(c, C.CMP, C.S("liquidationIncentiveMantissa()"))) / 1e18
    rows = []
    for l in liq:
        loan = l["a"].lower()
        coll = C.da(l, 3).lower()
        borrower = C.da(l, 1).lower()
        repay = C.dw(l, 2)
        mk = mm.get(loan) or {"dec": 18, "usd": 0.0, "sym": "?"}
        repay_usd = repay / 10 ** mk["dec"] * mk["usd"]
        rows.append({"b": l["b"], "t": t_of(l["b"]), "x": l["x"], "ti": l.get("ti", 0), "borrower": borrower,
                     "loan": mk["sym"], "coll": (mm.get(coll) or {}).get("sym", coll[:8]), "coll_m": coll,
                     "repay_usd": repay_usd, "prem": repay_usd * (li - 1), "liquidator": C.da(l, 0).lower()})
    rows.sort(key=lambda r: (r["b"], r["ti"]))
    # события: по рынку залога, разрыв ≤ GAP_SEC
    open_ev: dict = {}
    events = []
    for r in rows:
        ev = open_ev.get(r["coll_m"])
        if ev is None or r["t"] - ev["t_last"] > GAP_SEC:
            ev = {"coll": r["coll"], "t0": r["t"], "b0": r["b"], "t_last": r["t"], "rows": []}
            open_ev[r["coll_m"]] = ev
            events.append(ev)
        ev["rows"].append(r)
        ev["t_last"] = r["t"]
    rep = []
    tot = sum(r["prem"] for r in rows)
    rep.append(f"MW-BQ {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}: ликвидаций {len(rows)}, "
               f"премия ≈${tot:,.0f} (LI {li:.3f}, цены оракула сейчас), событий {len(events)} "
               f"(GAP {GAP_SEC:g} с, окно T+0 = первые {FIRST_SEC:g} с)")
    span = rows[-1]["t"] - rows[0]["t"]
    rep.append(f"окно {rows[0]['b']}..{rows[-1]['b']} ≈ {span / 86400:.1f} сут")

    def ev_stats(ev, first_only=False):
        rs = [r for r in ev["rows"] if not first_only or r["t"] - ev["t0"] <= FIRST_SEC]
        by_b = collections.defaultdict(float)
        for r in rs:
            by_b[r["borrower"]] += r["prem"]
        vals = sorted(by_b.values(), reverse=True)
        return len(vals), sum(vals), {k: sum(vals[:k]) for k in KS}

    for first_only in (False, True):
        title = "окно T+0 (первые %g с события)" % FIRST_SEC if first_only else "всё событие"
        buckets = collections.OrderedDict((k, [0, 0.0]) for k in ("1", "2–3", "4–6", "7–12", "13+"))
        cap = {k: 0.0 for k in KS}
        total = 0.0
        for ev in events:
            n, s, top = ev_stats(ev, first_only)
            if n == 0:
                continue
            key = "1" if n == 1 else "2–3" if n <= 3 else "4–6" if n <= 6 else "7–12" if n <= 12 else "13+"
            buckets[key][0] += 1
            buckets[key][1] += s
            total += s
            for k in KS:
                cap[k] += top[k]
        rep.append(f"\n== {title}: премия ${total:,.0f}")
        rep.append("заёмщиков в событии | событий | премия | доля $")
        for k, (n, s) in buckets.items():
            rep.append(f"  {k:>5} | {n:5d} | ${s:>10,.0f} | {s / total * 100 if total else 0:5.1f}%")
        rep.append("влезает в K tx на событие (топ-K заёмщиков по премии): " +
                   ", ".join(f"K={k}: {cap[k] / total * 100 if total else 0:.1f}% (${cap[k]:,.0f})" for k in KS))
    big = sorted(events, key=lambda e: -sum(r["prem"] for r in e["rows"]))[:15]
    rep.append("\n== топ-15 событий по премии")
    rep.append("блок      дата(≈)  залог     заёмщ. ликв. длит,с  премия   T+0: заёмщ./премия   топ6 доля")
    for ev in big:
        n, s, top = ev_stats(ev)
        n0, s0, _ = ev_stats(ev, True)
        dur = ev["t_last"] - ev["t0"]
        ts = C.ts_of(ev["b0"]) if ev["b0"] < DENIM else C.ts_of(DENIM) + (ev["b0"] - DENIM) * 0.2
        rep.append(f"{ev['b0']} {time.strftime('%d.%m %H:%M', time.gmtime(ts))} {ev['coll']:<9} {n:5d} "
                   f"{len(ev['rows']):5d} {dur:7.0f} ${s:>8,.0f}   {n0:3d} / ${s0:>8,.0f}   "
                   f"{top[6] / s * 100 if s else 0:5.1f}%")
    liqs = collections.Counter(r["liquidator"] for r in rows)
    rep.append("\n== ликвидаторы (топ-8 по числу): " + ", ".join(f"{a[:10]} {n}" for a, n in liqs.most_common(8)))
    txc = collections.Counter(r["x"] for r in rows)
    multi = [n for n in txc.values() if n > 1]
    rep.append(f"tx с >1 ликвидацией (пачки конкурентов): {len(multi)} tx, ликвидаций в них {sum(multi)}, "
               f"макс {max(multi) if multi else 0} в одной tx")
    text = "\n".join(rep)
    print(text)
    open(os.path.join(OUT, "report.txt"), "w").write(text + "\n")
    with gzip.open(os.path.join(OUT, "rows.jsonl.gz"), "wt") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


if __name__ == "__main__":
    main()
