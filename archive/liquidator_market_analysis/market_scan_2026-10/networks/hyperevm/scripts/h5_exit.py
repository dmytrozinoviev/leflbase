#!/usr/bin/env python3
"""H5 — выход из залога на HyperEVM: сколько стоит продать изъятый залог сейчас (README §3, R4).

Залоги — резервы HyperLend/HypurrFi с LT > 0 и залоги рынков Morpho из H1 (стейблы — отдельной строкой, для
контроля). Котировка KyberSwap (агрегатор по всем DEX HyperEVM) залог → USD₮0 на размерах $1k…$3M; цена входа —
DefiLlama current. Стоимость выхода = 1 − выход / (кол-во × цена). Рядом — размер изъятого залога в событиях скана
(p50 / p90 / max, $), чтобы видеть, какие размеры реальны. Это «сейчас», в крах ликвидность хуже (оценка снизу).

    python h5_exit.py --h1 h1_census.json --events ../out/999.json.gz --out @DIR@/h5_exit.json
"""
import argparse
import gzip
import json
import sys
import time
import urllib.request
from collections import defaultdict

USDT0 = "0xb8ce59fc3717ada4c02eadf9682a9e934f625ebb"
KYBER = "https://aggregator-api.kyberswap.com/hyperevm/api/v1/routes?tokenIn={}&tokenOut={}&amountIn={}"
SIZES = (1e3, 1e4, 1e5, 5e5, 1e6, 3e6)
RPC = "https://hyperevm.rpc.sentio.xyz"
UA = {"User-Agent": "Mozilla/5.0 radar-research", "x-client-id": "radar-research"}


def get(url):
    return json.loads(urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30).read())


def decimals(t):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                       "params": [{"to": t, "data": "0x313ce567"}, "latest"]}).encode()
    r = urllib.request.urlopen(urllib.request.Request(RPC, body, {**UA, "Content-Type": "application/json"}), timeout=20)
    return int(json.loads(r.read())["result"][:66], 16)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--h1", required=True)
    ap.add_argument("--events", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    h1 = json.load(open(a.h1))
    toks = {}
    for p in h1["aave"]:
        if p.get("market_id") not in ("HyperLend Market", "HypurrFi Mainnet"):
            continue
        for r in p["reserves"]:
            if r["lt"]:
                toks.setdefault(r["asset"], r["sym"])
    for m in h1["morpho"]:
        if "coll" in m and m.get("borrow_now", 0) > 1000:
            toks.setdefault(m["coll"], m["coll_sym"])
    ev = json.load(gzip.open(a.events))["events"]
    sz = defaultdict(list)
    for e in ev:
        if e.get("coll") in toks and e.get("coll_usd") and e.get("segment") != "dust":
            sz[e["coll"]].append(e["coll_usd"])
    keys = ",".join(f"hyperliquid:{t}" for t in toks)
    px = {k.split(":")[1].lower(): v["price"] for k, v in get("https://coins.llama.fi/prices/current/" + keys)["coins"].items()}
    dec = {t: decimals(t) for t in toks}
    out = {"generated": time.strftime("%F %T UTC", time.gmtime()), "tokens": []}
    print(f"H5 выход из залога HyperEVM → USD₮0 (KyberSwap), {out['generated']}")
    print(f"{'залог':<22}{'цена $':>10}  " + "".join(f"{'$' + format(s, ',.0f'):>12}" for s in SIZES) + "   изъято в событиях p50/p90/max")
    for t, sym in sorted(toks.items(), key=lambda kv: -sum(sz.get(kv[0], [0]))):
        p = px.get(t)
        row = {"token": t, "sym": sym, "price": p, "quotes": {}}
        cells = []
        for s in SIZES:
            if not p or t == USDT0:
                cells.append(f"{'—':>12}")
                continue
            amt = int(s / p * 10 ** dec.get(t, 18))
            try:
                d = get(KYBER.format(t, USDT0, amt))["data"]["routeSummary"]
                outv = int(d["amountOut"]) / 1e6
                cost = 1 - outv / s
                row["quotes"][str(int(s))] = {"out_usd": outv, "cost": cost, "kyber_in_usd": float(d.get("amountInUsd") or 0)}
                cells.append(f"{cost:>11.1%} ")
            except Exception as e:                      # noqa: BLE001
                row["quotes"][str(int(s))] = {"error": str(e)[:80]}
                cells.append(f"{'нет':>12}")
            time.sleep(1.2)
        v = sorted(sz.get(t, []))
        q = (f"${v[len(v) // 2]:,.0f} / ${v[int(.9 * len(v))]:,.0f} / ${v[-1]:,.0f} (n={len(v)})") if v else "—"
        row["seized"] = {"n": len(v), "p50": v[len(v) // 2] if v else None, "p90": v[int(.9 * len(v))] if v else None,
                         "max": v[-1] if v else None}
        out["tokens"].append(row)
        print(f"{sym[:21]:<22}{(p or 0):>10.4g}  " + "".join(cells) + "   " + q, flush=True)
    json.dump(out, open(a.out, "w"), indent=1)


if __name__ == "__main__":
    main()
