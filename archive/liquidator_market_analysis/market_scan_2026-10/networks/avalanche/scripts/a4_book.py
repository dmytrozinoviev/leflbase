#!/usr/bin/env python3
"""A4 — книга заёмщиков Avalanche сейчас и кривая удара (README §3, R2).

Есть ли что ликвидировать в следующий удар по AVAX: Aave V3 и Benqi Core на latest, премия при падении на −5…−40%.

  1. Заёмщики — из всей истории Borrow (Tenderly-гейтвей: адрес обязателен, окно 200k блоков):
     Aave V3 Borrow → onBehalfOf (topic2); Benqi qiToken Borrow(address borrower, …) — borrower в data (не индексирован).
  2. Aave V3 — как HyperEVM H4 (`h4_book.aave_book`, `aave_shock`): getUserAccountData → балансы aToken/vDebt,
     калибровка k под e-mode; close factor 50% (100% при HF < 0.95), бонус крупнейшего залога.
  3. Benqi — getAccountSnapshot(user) по всем рынкам (qiToken-баланс × exchangeRate, borrowBalanceStored),
     цена getUnderlyingPrice, CF рынка; ликвидно, если Σ залог·CF < Σ долг; close factor 50%, ликвидатору
     incentive·(1 − seize share) − 1 (= 6.7%), не больше залога.
  4. Удар: A — семейство AVAX (WAVAX, sAVAX, AVAX, ggAVAX) −s; B — все волатильные (AVAX, BTC, ETH, прочие) −s.
     Пары внутри семейства (sAVAX/WAVAX) от удара не меняются.

    python a4_book.py --chains ../chains.json --a1 a1_census.json --out @DIR@/a4_book.json.gz
"""
import argparse
import gzip
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in ("../../../scripts", "../../hyperevm/scripts", "..", "../hyperevm"):    # локально / Hetzner ~/research/ms/avalanche
    sys.path.insert(0, os.path.join(HERE, _p))
from ms_scan import Chain, S, T, addr, pad  # noqa: E402
import h4_book as h4  # noqa: E402

TENDERLY = "https://avalanche-mainnet.gateway.tenderly.co"
AAVE3 = "0x794a61358d6845594f94dc1db02a252b5b4814ad"
BENQI = "0x486af39519b4dc9a7fccd318217352830e8ad9b4"
AAVE3_FROM, BENQI_FROM = 11_970_000, 3_000_000          # деплой Aave V3 Avalanche (03.2022), Benqi (08.2021)
AAVE_BORROW = T("Borrow(address,address,address,uint256,uint8,uint256,uint16)")
COMP_BORROW = T("Borrow(address,uint256,uint256,uint256)")
STABLE = ("USD", "DAI", "FRAX", "MAI", "GHO", "EURC", "BUSD")
SHOCKS = h4.SHOCKS


def fam(sym):
    s = (sym or "").upper()
    if "AVAX" in s:
        return "AVAX"
    if any(k in s for k in STABLE):
        return "STABLE"
    for k in ("BTC", "ETH"):
        if k in s:
            return k
    return "OTHER"


def shocked(sym, s, scen):
    f = fam(sym)
    if f == "STABLE":
        return 1.0
    if scen == "A":
        return 1 - s if f == "AVAX" else 1.0
    return 1 - s


h4.fam = fam                                            # h4.aave_shock читает fam/shocked модуля
h4.shocked = shocked                                    # в h4 семейство A — «HYPE» (09.10: давало нули по AVAX)
h4.SHOCKS = SHOCKS
h4.POOLS[AAVE3] = "Aave V3"


def logs(c, address, topic, lo, hi, win, log, label, threads=1):
    out = []
    rng = list(range(lo, hi + 1, win))

    def one(b):
        return c.rpc("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(min(hi, b + win - 1)), "address": address,
                                      "topics": [topic]}], nodes=[TENDERLY], tries=10, timeout=90)
    with ThreadPoolExecutor(threads) as ex:            # Tenderly-гейтвей: 3 потока + соседние пробы → 429
        for i, lg in enumerate(ex.map(one, rng)):
            out += lg
            if i % 50 == 0:
                log(f"{label}: окно {i}/{len(rng)}, логов {len(out)}")
    return out


def benqi_book(c, comp, users, min_debt, log):
    mk = [m for m in comp["markets"] if m.get("listed")]
    U = sorted(users)
    calls = [(m["ctoken"], S("getAccountSnapshot(address)") + pad(x)) for x in U for m in mk]
    out = h4.mcall(c, calls, batch=400)
    pos, k = [], 0
    for x in U:
        coll, debt = [], []
        for m in mk:
            b = out[k]; k += 1
            if not b:
                continue
            bal, bor, xr = h4.u(b, 1), h4.u(b, 2), h4.u(b, 3)
            px = (m.get("price_raw") or 0) / 1e18                 # getUnderlyingPrice = $·1e36 / 10^dec за сырую единицу
            cv = bal * xr / 1e18 * px / 1e18
            dv = bor * px / 1e18
            if cv > 0.01 and m.get("cf"):
                coll.append((m["und_sym"], cv, m["cf"], comp["incentive"] * (1 - m["seize_share"]) - 1))
            if dv > 0.01:
                debt.append((m["und_sym"], dv))
        D = sum(v for _, v in debt)
        if D < min_debt:
            continue
        W = sum(v * cf for _, v, cf, _ in coll)
        pos.append({"user": x, "hf": W / D if D else 9, "debt": debt, "coll": coll, "k": 1.0})
    log(f"Benqi: заёмщиков в истории {len(U)}, с долгом ≥ ${min_debt}: {len(pos)}")
    return pos


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chains")
    ap.add_argument("--a1")
    ap.add_argument("--out")
    ap.add_argument("--min-debt", type=float, default=50)
    ap.add_argument("--win", type=int, default=400000)
    ap.add_argument("--from-book", help="пересчитать удар по сохранённой книге (json.gz), без RPC")
    ap.add_argument("--users-cache", help="кэш заёмщиков (json): есть — читать, нет — записать")
    ap.add_argument("--gap", type=float, default=0.5, help="пауза между запросами к одному узлу, с")
    a = ap.parse_args()
    if a.from_book:
        report(json.load(gzip.open(a.from_book)), a.min_debt)
        return
    cfg = json.load(open(a.chains))["43114"]

    def log(m):
        print(f"[{time.strftime('%H:%M:%S', time.gmtime())}Z] {m}", file=sys.stderr, flush=True)
    c = Chain(43114, cfg, log)
    # AV 08.11: AV_NODES (через запятую) — узлы вызовов вместо drpc/publicnode (общие с пробами ETH/BSC)
    c.call_nodes = os.environ["AV_NODES"].split(",") if os.environ.get("AV_NODES") else [u for u in c.call_nodes if "drpc" in u or "publicnode" in u] + [TENDERLY]
    pace = c._pace
    c._pace = lambda url, gap=a.gap: pace(url, gap)
    a1 = json.load(open(a.a1))
    hd = int(c.rpc("eth_blockNumber", [], nodes=[TENDERLY]), 16)
    comp = next(o for o in a1["comp"] if o["comptroller"] == BENQI)
    if a.users_cache and os.path.exists(a.users_cache):
        uc = json.load(open(a.users_cache))
        ua, ub = set(uc["aave"]), set(uc["benqi"])
    else:
        lg = logs(c, AAVE3, AAVE_BORROW, AAVE3_FROM, hd, a.win, log, "Aave V3 Borrow")
        ua = {addr(x["topics"][2]) for x in lg}
        qi = [m["ctoken"] for m in comp["markets"]]
        lg = logs(c, qi, COMP_BORROW, BENQI_FROM, hd, a.win, log, "Benqi Borrow")
        ub = {addr("0x" + x["data"][2:66]) for x in lg}
        if a.users_cache:
            json.dump({"head": hd, "aave": sorted(ua), "benqi": sorted(ub)}, open(a.users_cache, "w"))
    log(f"заёмщиков: Aave V3 {len(ua)}, Benqi {len(ub)}")
    info = next(p for p in a1["aave"] if p["pool"] == AAVE3)
    res = {"generated": time.strftime("%F %T UTC", time.gmtime()), "head": hd,
           "aave": h4.aave_book(c, AAVE3, info, ua, a.min_debt, log), "benqi": benqi_book(c, comp, ub, a.min_debt, log)}
    json.dump(res, gzip.open(a.out, "wt"))
    report(res, a.min_debt)


def report(res, min_debt):
    print(f"A4 книга Avalanche на latest (блок {res['head']:,}), {res['generated']}; позиции с долгом ≥ ${min_debt:.0f}")
    tot = {"A": [0.0] * len(SHOCKS), "B": [0.0] * len(SHOCKS)}
    for nm, pos in (("Aave V3", res["aave"]), ("Benqi Core", res["benqi"])):
        D = sum(sum(v for _, v in p["debt"]) for p in pos)
        C = sum(sum(v for _, v, *_ in p["coll"]) for p in pos)
        vol = sum(sum(v for s, v, *_ in p["coll"] if fam(s) != "STABLE") for p in pos)
        avx = sum(sum(v for s, v, *_ in p["coll"] if fam(s) == "AVAX") for p in pos)
        ld0, pr0 = h4.aave_shock(pos, 0, "A")
        near = sum(sum(v for _, v in p["debt"]) for p in pos if p["hf"] < 1.1)
        print(f"\n{nm}: позиций {len(pos)}, долг ${D / 1e6:,.1f}M, залог ${C / 1e6:,.1f}M (волатильный {vol / max(1, C):.0%}, "
              f"семейство AVAX {avx / max(1, C):.0%}); HF < 1.1 — долг ${near / 1e6:,.2f}M; ликвидируемо сейчас: "
              f"долг ${ld0:,.0f}, премия ${pr0:,.0f}")
        for scen, lab in (("A", "AVAX-семейство"), ("B", "все волатильные")):
            row = []
            for i, s in enumerate(SHOCKS):
                ld, pr = h4.aave_shock(pos, s, scen)
                tot[scen][i] += pr
                row.append(f"−{s:.0%}: ${ld / 1e3:,.0f}k/${pr / 1e3:,.1f}k")
            print(f"  удар {lab} (долг к ликв./премия): " + " · ".join(row))
        big = sorted(pos, key=lambda p: -sum(v for _, v in p["debt"]))[:8]
        print("  крупнейшие: " + "; ".join(
            f"{p['user'][:8]} долг ${sum(v for _, v in p['debt']) / 1e6:.1f}M HF {p['hf']:.2f} "
            f"({'+'.join(sorted({s for s, *_ in p['coll']}))[:30]})" for p in big))
    print("\nИТОГО премия по удару: " + " | ".join(
        f"{lab}: " + ", ".join(f"−{s:.0%} ${v / 1e3:,.0f}k" for s, v in zip(SHOCKS, tot[k]))
        for k, lab in (("A", "AVAX"), ("B", "все"))))


if __name__ == "__main__":
    main()
