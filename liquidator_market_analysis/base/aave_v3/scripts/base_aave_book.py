#!/usr/bin/env python3
"""A3 (26.10.2026): книга Aave v3 Base сейчас — HF, долг, кривая удара по ETH/BTC (R2 метода market_scan).

Адреса — перепись субграфа 03.08 (`le-base/research/data/aave_base_census.json`, 92 746, вкл. зомби): заёмщики,
впервые взявшие долг после 03.08, не видны — оценка книги снизу.
  1) Pool.getUserAccountData по всем (Multicall3.aggregate3, батч 250);
  2) долг ≥ $1k → балансы aToken/variableDebtToken всех резервов (балансы уже с процентами);
  3) удар: семейство ETH (WETH и LST — их цена = ETH/USD × курс) и BTC (cbBTC/tBTC/LBTC) × (1−s), стейблы и
     прочее — без изменений; HF' = Σзалог'·LT_ср / Σдолг'; премия ≈ бонус залога × погашаемый долг
     (close factor 50 %, 100 % если HF' < 0.95 или долг < $2k — правила v3.3).
"""
import gzip
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import base_aave_market as b  # noqa: E402

amw = b.amw
MC3 = "0xca11bde05977b3631167028862be2a173976ca11"
ETH_FAM = {"WETH", "cbETH", "wstETH", "weETH", "ezETH", "wrsETH"}
BTC_FAM = {"cbBTC", "tBTC", "LBTC"}
SHOCKS = [0.05, 0.10, 0.15, 0.20, 0.30]


def enc_aggregate3(calls):
    """aggregate3((address,bool,bytes)[]) — ручной ABI (без web3)."""
    n = len(calls)
    head = "82ad56cb" + f"{32:064x}" + f"{n:064x}"
    bodies, offs, cur = [], [], 32 * n
    for to, data in calls:
        d = data[2:] if data.startswith("0x") else data
        dl = len(d) // 2
        pad = d + "0" * ((64 - len(d) % 64) % 64)
        body = to[2:].lower().zfill(64) + f"{1:064x}" + f"{96:064x}" + f"{dl:064x}" + pad
        offs.append(cur)
        bodies.append(body)
        cur += len(body) // 2
    return "0x" + head + "".join(f"{o:064x}" for o in offs) + "".join(bodies)


def dec_aggregate3(res):
    r = res[2:]
    w = lambda i: int(r[i * 64:(i + 1) * 64], 16)  # noqa: E731
    base = w(0) // 32
    n = w(base)
    out = []
    for k in range(n):
        o = (base + 1) * 64 + w(base + 1 + k) * 2
        ok = int(r[o:o + 64], 16)
        doff = int(r[o + 64:o + 128], 16) * 2
        ln = int(r[o + doff:o + doff + 64], 16)
        out.append((bool(ok), r[o + doff + 64:o + doff + 64 + ln * 2]))
    return out


def mcall(calls):
    return dec_aggregate3(amw.rpc("eth_call", [{"to": MC3, "data": enc_aggregate3(calls)}, "latest"], tries=12))


def main():
    addrs = json.load(open(os.path.join(HERE, "../../../../le-base/research/data/aave_base_census.json")))["addresses"]
    feeds = {r["asset"]: r for r in json.load(open(os.path.join(HERE, "../data/a2_feeds.json")))}
    sel = "0xbf92857c"                                  # getUserAccountData(address)
    batches = [addrs[i:i + 250] for i in range(0, len(addrs), 250)]

    def _acc(batch):
        res = mcall([(amw.POOL, sel + a[2:].lower().zfill(64)) for a in batch])
        out = []
        for a, (ok, d) in zip(batch, res):
            if not ok or len(d) < 384:
                continue
            v = [int(d[i:i + 64], 16) for i in range(0, 384, 64)]
            if v[1] == 0:
                continue
            out.append({"user": a.lower(), "coll": v[0] / 1e8, "debt": v[1] / 1e8, "lt": v[3] / 1e4, "hf": v[5] / 1e18})
        return out
    with ThreadPoolExecutor(6) as ex:
        users = [u for r in ex.map(_acc, batches) for u in r]
    print(f"живых с долгом: {len(users)} из {len(addrs)}; долг ${sum(u['debt'] for u in users):,.0f}", flush=True)

    # aToken / vDebt адреса резервов
    toks = []
    for asset, r in feeds.items():
        rd = amw.rpc("eth_call", [{"to": amw.POOL, "data": "0x35ea6a75" + asset[2:].zfill(64)}, "latest"])[2:]
        words = [rd[i:i + 64] for i in range(0, len(rd), 64)]
        toks.append((asset, r["symbol"], "0x" + words[8][24:], "0x" + words[10][24:], r["price"],
                     amw.decimals(asset), r["bonus"] / 100))
    big = [u for u in users if u["debt"] >= 1000]

    def _bal(u):
        calls = []
        for _, _, at, vd, *_ in toks:
            calls += [(at, "0x70a08231" + u["user"][2:].zfill(64)), (vd, "0x70a08231" + u["user"][2:].zfill(64))]
        res = mcall(calls)
        pos = {}
        for k, (asset, sym, _, _, p, dec, bonus) in enumerate(toks):
            c = int(res[2 * k][1] or "0", 16) / 10 ** dec * p
            d = int(res[2 * k + 1][1] or "0", 16) / 10 ** dec * p
            if c > 0.01 or d > 0.01:
                pos[sym] = (round(c, 2), round(d, 2), bonus)
        u["pos"] = pos
        return u
    with ThreadPoolExecutor(6) as ex:
        big = list(ex.map(_bal, big))

    def fam(sym):
        return "eth" if sym in ETH_FAM else "btc" if sym in BTC_FAM else "flat"

    curve = []
    for s in [0.0] + SHOCKS:
        for which in ("eth", "btc", "both"):
            if s == 0 and which != "both":
                continue
            n, debt_liq, prem = 0, 0.0, 0.0
            for u in big:
                k = lambda sym: (1 - s) if fam(sym) in ({"eth", "btc"} if which == "both" else {which}) else 1  # noqa
                c2 = sum(c * k(sym) for sym, (c, _, _) in u["pos"].items())
                d2 = sum(d * k(sym) for sym, (_, d, _) in u["pos"].items())
                if d2 <= 0:
                    continue
                hf2 = c2 * u["lt"] / d2
                if hf2 >= 1:
                    continue
                cf = 1.0 if (hf2 < 0.95 or d2 < 2000) else 0.5
                top = max(u["pos"].items(), key=lambda kv: kv[1][0])[1][2] if u["pos"] else 0.05
                n += 1
                debt_liq += d2
                prem += min(d2 * cf * top, c2)
            curve.append({"shock": s, "assets": which, "n": n, "debt": round(debt_liq), "premium": round(prem)})
            print(f"удар {which:4} −{s * 100:4.0f}%: позиций {n:4}, долг ${debt_liq:>13,.0f}, премия ≈ ${prem:>11,.0f}")

    hf_b = {"<1": 0, "1–1.02": 0, "1.02–1.05": 0, "1.05–1.1": 0, "1.1–1.25": 0, "≥1.25": 0}
    for u in users:
        h = u["hf"]
        key = "<1" if h < 1 else "1–1.02" if h < 1.02 else "1.02–1.05" if h < 1.05 else "1.05–1.1" if h < 1.1 \
            else "1.1–1.25" if h < 1.25 else "≥1.25"
        hf_b[key] += u["debt"]
    print("долг по HF:", {k: round(v) for k, v in hf_b.items()})
    json.dump({"n_live": len(users), "debt_total": sum(u["debt"] for u in users), "hf_debt": hf_b, "curve": curve,
               "big": big}, gzip.open(os.path.join(HERE, "../data/a3_book.json.gz"), "wt"))


if __name__ == "__main__":
    main()
