#!/usr/bin/env python3
"""G5 — выход из залога (R4), как H5/A5: сколько стоит продать изъятый залог сейчас.

Залоги — резервы Aave-пулов G1 с LT > 0 (не замороженные) и залоги рынков Morpho G1. Котировка LI.FI (агрегатор
агрегаторов, одна сеть → та же сеть) залог → USDC сети на $1k…$1M; цена входа — DefiLlama current.
Стоимость = 1 − выход / (кол-во × цена). Рядом — размер изъятого залога в событиях скана (p50 / p90 / max), год.
Это «сейчас»; в крах хуже (оценка снизу).

    python g5_exit.py --chain 5000 --g1 g1.json --events ../out/5000.fixed.json.gz --out @DIR@/g5.json
"""
import argparse
import gzip
import json
import time
import urllib.parse
import urllib.request
from collections import defaultdict

from p2lib import NET, log

SIZES = (1e3, 1e4, 1e5, 5e5, 1e6)
DUMMY = "0x1111111111111111111111111111111111111111"
UA = {"User-Agent": "Mozilla/5.0 radar-research"}


def get(url):
    return json.loads(urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=40).read())


def quote(cid, t_in, t_out, amt):
    q = urllib.parse.urlencode({"fromChain": cid, "toChain": cid, "fromToken": t_in, "toToken": t_out,
                                "fromAmount": str(int(amt)), "fromAddress": DUMMY, "slippage": "0.05"})
    for i in range(3):
        try:
            d = get("https://li.quest/v1/quote?" + q)
            return int(d["estimate"]["toAmount"]), d.get("tool")
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(20 * (i + 1))
                continue
            try:
                return None, json.loads(e.read()).get("message", "")[:60]
            except Exception:                           # noqa: BLE001
                return None, f"HTTP {e.code}"
        except Exception as e:                          # noqa: BLE001
            return None, str(e)[:60]
    return None, "429"


KYBER = {143: "monad", 5000: "mantle", 100: "gnosis", 1329: "sei"}


def kyber(cid, t_in, t_out, amt):
    """Запасной путь: KyberSwap (Monad — LI.FI отдаёт пусто по WMON/LST, 11.10)."""
    q = urllib.parse.urlencode({"tokenIn": t_in, "tokenOut": t_out, "amountIn": str(int(amt))})
    try:
        req = urllib.request.Request(f"https://aggregator-api.kyberswap.com/{KYBER[cid]}/api/v1/routes?{q}",
                                     headers=dict(UA, **{"x-client-id": "radar-research"}))
        d = json.loads(urllib.request.urlopen(req, timeout=40).read())
        return int(d["data"]["routeSummary"]["amountOut"]), "kyber"
    except Exception as e:                              # noqa: BLE001
        return None, "kyber " + str(e)[:40]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chain", type=int, required=True)
    ap.add_argument("--g1", required=True)
    ap.add_argument("--events", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--gap", type=float, default=2.5)
    a = ap.parse_args()
    net = NET[a.chain]
    g1 = json.load(open(a.g1))
    toks = {}                                           # адрес → (символ, decimals?)
    usdc = None
    for p in g1["aave"]:
        for r in p["reserves"]:
            s = (r["sym"] or "").upper()
            if s in ("USDC", "USDC.E") and not usdc:
                usdc = r["asset"]
            if r["lt"] and not r["frozen"]:
                toks[r["asset"]] = r["sym"]
    for o in g1.get("morpho", []):
        if "coll" in o:
            toks[o["coll"]] = o["coll_sym"]
            if (o.get("loan_sym") or "").upper() == "USDC" and not usdc:
                usdc = o["loan"]
    log(f"{net['name']}: залогов {len(toks)}, USDC {usdc}")
    ev = json.load(gzip.open(a.events))["events"]
    sz = defaultdict(list)
    for e in ev:
        if e.get("segment") == "open" and e.get("coll_usd"):
            sz[e.get("coll")].append(e["coll_usd"])
    px = {}
    keys = [f"{net['llama']}:{t}" for t in toks]
    for i in range(0, len(keys), 50):
        try:
            for k, v in get("https://coins.llama.fi/prices/current/" + ",".join(keys[i:i + 50]))["coins"].items():
                px[k.split(":")[1].lower()] = (v["price"], v.get("decimals"))
        except Exception as e:                          # noqa: BLE001
            log(f"llama: {str(e)[:60]}")
    rows = []
    for t, sym in sorted(toks.items(), key=lambda kv: -sum(sz.get(kv[0], []))):
        if t == usdc or t not in px or not px[t][1]:
            rows.append({"token": t, "sym": sym, "skip": "USDC" if t == usdc else "нет цены"})
            continue
        p, dec = px[t]
        r = {"token": t, "sym": sym, "price": p, "events": len(sz.get(t, [])), "quotes": {}}
        xs = sorted(sz.get(t, []))
        if xs:
            r["seized_p50"], r["seized_p90"], r["seized_max"] = xs[len(xs) // 2], xs[int(len(xs) * 0.9)], xs[-1]
        for s in SIZES:
            out, tool = quote(a.chain, t, usdc, s / p * 10 ** dec)
            if out is None:
                out, tool = kyber(a.chain, t, usdc, s / p * 10 ** dec)
            r["quotes"][str(int(s))] = {"cost": (1 - out / 1e6 / s) if out else None, "tool": tool}
            time.sleep(a.gap)
            if out is None and s >= 1e5:
                break
        rows.append(r)
        log(f"{sym}: " + ", ".join(f"{k}:{v['cost']}" for k, v in r["quotes"].items()))
    json.dump({"generated": time.strftime("%F %T UTC", time.gmtime()), "usdc": usdc, "rows": rows}, open(a.out, "w"), indent=1)

    print(f"G5 выход {net['name']} → USDC (LI.FI, сейчас), стоимость = 1 − выход/вход; изъятый залог в событиях года")
    print(f"{'залог':<14} {'событий':>7} {'p50 $':>9} {'p90 $':>9} {'max $':>10}  " + "  ".join(f"{'$' + format(int(s), ','):>10}" for s in SIZES))
    for r in rows:
        if "skip" in r:
            continue
        print(f"{r['sym'][:14]:<14} {r['events']:>7} {r.get('seized_p50', 0):>9,.0f} {r.get('seized_p90', 0):>9,.0f} "
              f"{r.get('seized_max', 0):>10,.0f}  " + "  ".join(
                  f"{(format(q['cost'], '.2%') if q.get('cost') is not None else '—'):>10}"
                  for q in [r["quotes"].get(str(int(s)), {}) for s in SIZES]))
    sk = [f"{r['sym']} ({r['skip']})" for r in rows if "skip" in r]
    if sk:
        print("без котировки: " + ", ".join(sk))


if __name__ == "__main__":
    main()
