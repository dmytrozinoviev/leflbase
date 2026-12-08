#!/usr/bin/env python3
"""R1b (11.10): расписание пересечений HF = 1 по процентам — Morpho Blue на Flare.

Заёмщики рынков — события Borrow с развёртывания Morpho; по каждой позиции сейчас: долг с начислением, maxBorrow,
HF, ставка займа (borrowRateView IRM). Дрейф цены оракула g — по истории price() (−1/−7/−30 сут). Если цену не двигает
рынок (FXRP/stXRP: XRP сокращается, остаётся курс хранилища stXRP), HF(t) = HF0 · exp((g − r)·t) → момент пересечения
t* = ln(HF0) / (r − g) известен заранее: это класс «верх блока» реплея R1 (35% премии Flare, один бот).

    python ms_r1b_flare_schedule.py --chains chains.json --markets f1_morpho_markets.json --events out/14.json.gz > report.txt
"""
import argparse
import gzip
import json
import math
import statistics as st
import sys
import time
from collections import defaultdict

from ms_scan import S, T, Chain

MORPHO = "0xf4346f5132e810f80a28487a79c7559d9797e8b0"
BORROW = T("Borrow(bytes32,address,address,address,uint256,uint256)")
POS, MKT, MPAR = S("position(bytes32,address)"), S("market(bytes32)"), S("idToMarketParams(bytes32)")
PRICE = S("price()")
RATE = S("borrowRateView((address,address,address,address,uint256),(uint128,uint128,uint128,uint128,uint128,uint128))")
WAD, YEAR = 10 ** 18, 365 * 86400


def log(m):
    print(f"[{time.strftime('%H:%M:%S', time.gmtime())}Z] {m}", file=sys.stderr, flush=True)


def w(h, i):
    return int(h[2 + 64 * i: 66 + 64 * i], 16)


def p32(x):
    return x[2:].lower().rjust(64, "0") if isinstance(x, str) else hex(x)[2:].rjust(64, "0")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chains", required=True)
    ap.add_argument("--markets", required=True)
    ap.add_argument("--events", required=True, help="события скана Flare — цены токенов в $")
    ap.add_argument("--min-debt", type=float, default=10, help="$")
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    cfg = json.load(open(a.chains))["14"]
    cfg["nodes"].append({"url": "https://flare.public-rpc.com", "head": 1})
    c = Chain(14, cfg, log)
    c.call_nodes = ["https://rpc.ankr.com/flare", "https://flare.public-rpc.com"]
    c.gap = 0.25
    call = lambda to, data, b="latest": c.rpc("eth_call", [{"to": to, "data": data}, b if isinstance(b, str) else hex(b)], tries=8)  # noqa: E731

    # цены токенов в $ (медиана по событиям скана за 30 сут) — только для размера
    ev = json.load(gzip.open(a.events))
    px = defaultdict(list)
    for e in ev["events"]:
        if e["ts"] < ev["hi_ts"] - 30 * 86400:
            continue
        for side in ("coll", "debt"):
            if e.get(f"{side}_usd") and int(e[f"{side}_raw"]) > 0:
                px[e[side]].append(e[f"{side}_usd"] / (int(e[f"{side}_raw"]) / 10 ** e[f"{side}_dec"]))
    usd = {k: st.median(v) for k, v in px.items()}
    dec = {}
    for e in ev["events"]:
        dec[e["coll"]], dec[e["debt"]] = e["coll_dec"], e["debt_dec"]
    sym = {}
    for e in ev["events"]:
        sym[e["coll"]], sym[e["debt"]] = e.get("coll_sym"), e.get("debt_sym")

    # развёртывание Morpho
    hd = c.head()
    lo, hi = 1, hd
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if c.rpc("eth_getCode", [MORPHO, hex(mid)], tries=8) not in ("0x", None):
            hi = mid
        else:
            lo = mid
    log(f"Morpho с блока {hi}, голова {hd}")
    mk = json.load(open(a.markets))["markets"]
    ids = [m["id"] for m in mk]
    users = defaultdict(set)
    win = 200000
    for b in range(hi, hd, win):
        for x in c.rpc("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(min(hd, b + win - 1)), "address": MORPHO,
                                        "topics": [BORROW, ids]}], nodes=["https://rpc.ankr.com/flare"], tries=8, timeout=60):
            users[x["topics"][1]].add("0x" + x["topics"][2][26:])
    log("заёмщиков: " + ", ".join(f"{k[:10]} {len(v)}" for k, v in users.items()))

    bt = c.bt
    now_ts = int(c.rpc("eth_getBlockByNumber", ["latest", False])["timestamp"], 16)
    out = []
    print(f"R1b — Morpho Flare: расписание пересечений HF=1 по процентам (без движения рынка), "
          f"{time.strftime('%F %H:%M UTC', time.gmtime(now_ts))}\n")
    print("рынок (долг/залог)          LLTV  ставка займа  дрейф цены оракула (−7д / −30д), годовых   позиций")
    for m in mk:
        mid = m["id"]
        r = call(MORPHO, MPAR + p32(mid))
        mp = {"loan": "0x" + r[26:66], "coll": "0x" + r[90:130], "oracle": "0x" + r[154:194], "irm": "0x" + r[218:258], "lltv": w(r, 4)}
        mm = [w(call(MORPHO, MKT + p32(mid)), i) for i in range(6)]
        arg = "".join(p32(x) for x in (mp["loan"], mp["coll"], mp["oracle"], mp["irm"], mp["lltv"])) + "".join(p32(x) for x in mm)
        try:
            rate = w(call(mp["irm"], RATE + arg), 0) / WAD * YEAR       # непрерывная, годовых
        except Exception:                               # noqa: BLE001
            rate = float("nan")
        p_now = w(call(mp["oracle"], PRICE), 0)
        g = {}
        for days in (7, 30):
            try:
                p0 = w(call(mp["oracle"], PRICE, hd - int(days * 86400 / bt)), 0)
                g[days] = math.log(p_now / p0) / (days / 365) if p0 else float("nan")
            except Exception:                           # noqa: BLE001
                g[days] = float("nan")
        name = f"{sym.get(mp['loan'], mp['loan'][:6])}/{sym.get(mp['coll'], mp['coll'][:6])}"
        print(f"  {name:<26} {mp['lltv'] / WAD:.3f}  {rate:8.2%}      {g[7]:+9.2%} / {g[30]:+9.2%}          {len(users.get(mid, []))}")
        lif = min(1.15, 1 / (0.3 * mp["lltv"] / WAD + 0.7))
        tba, tbs, last = mm[2], mm[3], mm[4]
        if now_ts > last and tba:
            x = int(rate / YEAR * WAD) * (now_ts - last)
            tba += tba * (x + x * x // (2 * WAD)) // WAD
        for u in users.get(mid, []):
            pos = call(MORPHO, POS + p32(mid) + p32(u))
            sh, coll = w(pos, 1), w(pos, 2)
            if not sh:
                continue
            borrowed = sh * (tba + 1) / (tbs + 10 ** 6)
            maxb = coll * p_now / 10 ** 36 * mp["lltv"] / WAD
            hf = maxb / borrowed if borrowed else float("inf")
            debt_usd = borrowed / 10 ** dec.get(mp["loan"], 18) * usd.get(mp["loan"], 0)
            drift = rate - (g[30] if not math.isnan(g[30]) else 0)
            t_star = math.log(hf) / drift * YEAR if hf > 1 and drift > 0 else (0 if hf <= 1 else float("inf"))
            out.append({"market": name, "id": mid, "user": u, "hf": hf, "debt_usd": debt_usd, "rate": rate, "g30": g[30],
                        "t_star_s": t_star, "prize_usd": debt_usd * (lif - 1), "lif": lif})
    if a.out:
        json.dump(out, open(a.out, "w"))

    def fmt(t):
        return "уже ≤1" if t == 0 else "∞" if t == float("inf") else f"{t / 86400:.1f} сут"
    big = [o for o in out if o["debt_usd"] >= a.min_debt]
    print(f"\nпозиций с долгом ≥ ${a.min_debt:.0f}: {len(big)}, долг ${sum(o['debt_usd'] for o in big):,.0f}")
    print("\nближайшие пересечения по процентам (цена оракула — по дрейфу 30 сут):")
    for o in sorted(big, key=lambda o: o["t_star_s"])[:25]:
        print(f"  {o['market']:<22} {o['user'][:10]} HF {o['hf']:.5f} долг ${o['debt_usd']:>9,.0f} приз ≈ ${o['prize_usd']:>7,.0f} "
              f"через {fmt(o['t_star_s'])}  (ставка {o['rate']:.1%}, дрейф цены {o['g30']:+.1%})")
    for lab, lim in (("≤ 7 сут", 7), ("≤ 30 сут", 30), ("≤ 90 сут", 90)):
        r = [o for o in big if o["t_star_s"] <= lim * 86400]
        print(f"пересекут {lab}: {len(r)} позиций, долг ${sum(o['debt_usd'] for o in r):,.0f}, приз ≈ ${sum(o['prize_usd'] for o in r):,.0f}")
    print("\nHF-распределение по рынкам (долг $, позиции с HF < 1.05 / 1.05–1.2 / > 1.2):")
    by = defaultdict(lambda: [0.0, 0.0, 0.0])
    for o in big:
        k = 0 if o["hf"] < 1.05 else 1 if o["hf"] < 1.2 else 2
        by[o["market"]][k] += o["debt_usd"]
    for k, v in sorted(by.items(), key=lambda kv: -sum(kv[1])):
        print(f"  {k:<26} ${v[0]:>9,.0f} / ${v[1]:>9,.0f} / ${v[2]:>9,.0f}")


if __name__ == "__main__":
    main()
