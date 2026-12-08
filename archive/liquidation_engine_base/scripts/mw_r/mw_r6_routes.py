#!/usr/bin/env python3
"""MW-R6 (12.10.2026): маршруты свопа залог → долг для Moonwell — потеря на свопе при $1k / $10k / $60k.

Котировки KyberSwap (бесплатный API, без ключа): (1) все источники — верхняя граница; (2) только UniV3-совместимые
пулы (uniswapv3, pancake-v3, aerodrome-cl) — то, что умеет свопать контракт v5 напрямую через pool.swap.
Потеря = 1 − amountOutUsd / amountInUsd (комиссии пулов + проскальзывание). Пары — из ликвидаций окна (R1) + базовый
список. Сравнить с бонусом: прямая ликвидация ≈ 6.7% излишка, платный путь ≈ 2% погашения.

    python mw_r6_routes.py
"""
import gzip
import json
import os
import time
import urllib.parse
import urllib.request
from collections import defaultdict

from mw_common import HERE, load_meta

meta = load_meta()
BY = {m["sym"]: m for m in meta["markets"] if m["sym"] != "USDbC"}
pairs = defaultdict(float)
p1 = os.path.join(HERE, "mw_r1_liqs.json.gz")
if os.path.exists(p1):
    for r in json.load(gzip.open(p1)):
        if r["coll"] != r["debt"]:
            pairs[(r["coll"], r["debt"])] += r["prem"]
for a, b in (("USDC", "WETH"), ("USDC", "cbBTC"), ("cbXRP", "USDC"), ("EURC", "WETH"), ("cbETH", "WETH"),
             ("AERO", "USDC"), ("wstETH", "WETH"), ("WETH", "USDC"), ("cbBTC", "USDC"), ("cbETH", "USDC"),
             ("USDC", "AERO"), ("cbXRP", "cbBTC"), ("WETH", "cbBTC"), ("LBTC", "cbBTC"), ("weETH", "WETH"), ("rETH", "WETH")):
    pairs.setdefault((a, b), 0.0)
V5 = "uniswapv3,pancake-v3,aerodrome-cl"
SIZES = (1_000, 10_000, 60_000)


def quote(tin, tout, amount, sources=None):
    q = {"tokenIn": tin, "tokenOut": tout, "amountIn": str(amount)}
    if sources:
        q["includedSources"] = sources
    url = "https://aggregator-api.kyberswap.com/base/api/v1/routes?" + urllib.parse.urlencode(q)
    for k in range(3):
        try:
            d = json.loads(urllib.request.urlopen(urllib.request.Request(url, headers={
                "x-client-id": "radar-research", "User-Agent": "Mozilla/5.0"}), timeout=30).read())
            s = (d.get("data") or {}).get("routeSummary") or {}
            if not s:
                return None
            ex = sorted({h.get("exchange") for r in s.get("route", []) for h in r})
            hops = max((len(r) for r in s.get("route", [])), default=0)
            return float(s["amountInUsd"]), float(s["amountOutUsd"]), ex, hops, len(s.get("route", []))
        except Exception:                               # noqa: BLE001
            time.sleep(2 + 2 * k)
    return None


print("MW-R6 — потеря на свопе залог → долг (KyberSwap; «v5» = только UniV3-совместимые пулы)\n")
print(f"{'пара':16s} {'премия окна':>11s} " + " ".join(f"{'$' + str(s // 1000) + 'k все':>10s} {'v5':>7s}" for s in SIZES)
      + "  маршрут v5 на $10k")
out = []
for (a, b), prem in sorted(pairs.items(), key=lambda kv: -kv[1]):
    if a not in BY or b not in BY:
        continue
    ma, mb = BY[a], BY[b]
    row = {"pair": f"{a}->{b}", "prem": prem}
    cells, route10 = [], ""
    for s in SIZES:
        amt = int(s / ma["px"] * 10 ** ma["dec"]) if ma.get("px") else 0
        r_all = quote(ma["und"], mb["und"], amt)
        time.sleep(0.8)
        r_v5 = quote(ma["und"], mb["und"], amt, V5)
        time.sleep(0.8)
        la = (1 - r_all[1] / r_all[0]) if r_all and r_all[0] else None
        lv = (1 - r_v5[1] / r_v5[0]) if r_v5 and r_v5[0] else None
        row[f"all_{s}"], row[f"v5_{s}"] = la, lv
        cells.append(f"{(f'{la:.2%}' if la is not None else '—'):>10s} {(f'{lv:.2%}' if lv is not None else '—'):>7s}")
        if s == 10_000 and r_v5:
            route10 = f"{'+'.join(r_v5[2])} путей {r_v5[4]} хопов ≤{r_v5[3]}"
    out.append(row)
    print(f"{a + '->' + b:16s} {prem:11,.0f} " + " ".join(cells) + "  " + route10, flush=True)
json.dump(out, open(os.path.join(HERE, "mw_r6_routes.json"), "w"), indent=1)
