#!/usr/bin/env python3
"""F5 (11.10): выход залога Morpho Flare → токен долга через LI.FI (на Flare — OpenOcean) на $100…$500k; потери к $100."""
import json, sys, time, urllib.parse, urllib.request
T = {"FXRP": ("0xad552a648c74d49e10027ab8a618a3ad4901c5be", 6), "stXRP": ("0x4c18ff3c89632c3dd62e796c0afa5c07c4c1b2b3", 6),
     "WFLR": ("0x1d80c49bbbcd1c0911346656b529df9e5c2f783d", 18), "USDT0": ("0xe7cd86e13ac4309349f30b3435a9d337750fc82d", 6)}
PAIRS = [("FXRP", "USDT0"), ("stXRP", "FXRP"), ("stXRP", "USDT0"), ("WFLR", "USDT0"), ("WFLR", "FXRP"), ("USDT0", "FXRP")]
PX = {"FXRP": float(sys.argv[1]), "stXRP": float(sys.argv[2]), "WFLR": float(sys.argv[3]), "USDT0": 1.0}
SIZES = [100, 1000, 5000, 10000, 50000, 100000, 500000]


def q(a, b, usd):
    ta, da = T[a]
    amt = int(usd / PX[a] * 10 ** da)
    p = urllib.parse.urlencode({"fromChain": 14, "toChain": 14, "fromToken": ta, "toToken": T[b][0], "fromAmount": amt,
                                "fromAddress": "0x000000000000000000000000000000000000dEaD", "slippage": 0.05})
    for k in range(4):
        try:
            d = json.load(urllib.request.urlopen(urllib.request.Request("https://li.quest/v1/quote?" + p, headers={"User-Agent": "f5"}), timeout=30))
            return int(d["estimate"]["toAmount"]) / 10 ** T[b][1] * PX[b], d.get("tool")
        except Exception as e:                          # noqa: BLE001
            err = str(e)[:60]
            time.sleep(3 + 3 * k)
    return None, err


print("F5 выход Morpho Flare (LI.FI): получено $ / отдано $, потери к котировке $100")
for a, b in PAIRS:
    ref = None
    row = []
    for s in SIZES:
        out, tool = q(a, b, s)
        time.sleep(1.2)
        if out is None:
            row.append(f"${s:,}: нет ({tool})")
            continue
        r = out / s
        ref = ref or r
        row.append(f"${s:,}: {1 - r / ref:+.1%}")
    print(f"  {a:>5} → {b:<5} (к $100: {ref:.4f}, {tool}) " + " | ".join(row))
