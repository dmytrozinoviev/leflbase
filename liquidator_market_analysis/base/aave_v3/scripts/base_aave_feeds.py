#!/usr/bin/env python3
"""A2 (26.10.2026): фиды резервов Aave v3 Base — какие идут через SVR (DualAggregator → разлок Atlas), какие нет.

Для каждого резерва: AaveOracle.getSourceOfAsset → источник; у источника пробуем aggregator() (прокси Chainlink) и
у адаптеров (capped/composite/ratio) — BASE_TO_USD_AGGREGATOR()/ASSET_TO_USD_AGGREGATOR()/RATIO_PROVIDER(); у каждого
найденного агрегатора — typeAndVersion(). «DualAggregator» в цепочке = цена применяется только разлоком Atlas или cutoff.
Плюс конфиг резерва: LTV/LT/бонус, долг и залог в $.
"""
import json, sys, os
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
import base_aave_market as b  # noqa: E402 — те же узлы/UA
amw = b.amw

def call(to, data, block="latest"):
    try:
        return amw.rpc("eth_call", [{"to": to, "data": data}, block], tries=6)
    except Exception:
        return None

def addr_of(to, sel):
    r = call(to, sel)
    if r and len(r) >= 66 and int(r, 16):
        return "0x" + r[-40:].lower()
    return None

def tav(a):
    r = call(a, "0x181f5a77")
    if not r or len(r) < 130:
        return None
    n = int(r[66:130], 16); return bytes.fromhex(r[130:130 + 2 * n]).decode(errors="replace")

# селекторы — keccak (web3), сверено 26.10
SELS = {"aggregator": "0x245a7bfc", "BASE_TO_USD_AGGREGATOR": "0xd221087c", "ASSET_TO_USD_AGGREGATOR": "0x4ebdc284",
        "RATIO_PROVIDER": "0xdc4a4be8", "BASE_TO_PEG": "0x6753b8c4", "ASSET_TO_PEG": "0x910bb70c"}


def desc(a):
    for sel in ("0x7284e416", "0xf1ae8856"):                # description() / DESCRIPTION()
        r = call(a, sel)
        if r and len(r) >= 130:
            n = int(r[66:130], 16)
            return bytes.fromhex(r[130:130 + 2 * n]).decode(errors="replace")
    return None

def chain(src, depth=0, seen=None):
    seen = seen or set()
    if not src or src in seen or depth > 4:
        return []
    seen.add(src)
    out = [(depth, src, tav(src) or desc(src))]
    for name, sel in SELS.items():
        a = addr_of(src, sel)
        if a and a not in seen:
            out += [(d, x, t) for d, x, t in chain(a, depth + 1, seen)]
    return out

pool = amw.POOL
r = call(pool, "0xd1946dbc")              # getReservesList()
w = r[2:]; n = int(w[64:128], 16)
reserves = ["0x" + w[128 + 64 * i + 24:128 + 64 * (i + 1)] for i in range(n)]
rows = []
for a in reserves:
    sym = amw.symbol(a)
    src = addr_of(amw.ORACLE, "0x92bf2be0" + a[2:].zfill(64))   # getSourceOfAsset
    ch = chain(src)
    dual = any(t and "DualAggregator" in t for _, _, t in ch)
    # getReserveData → aToken / variableDebtToken; totalSupply по ним
    rd = call(pool, "0x35ea6a75" + a[2:].zfill(64))[2:]
    words = [rd[i:i + 64] for i in range(0, len(rd), 64)]
    atok, vdebt = "0x" + words[8][24:], "0x" + words[10][24:]
    cfg = int(words[0], 16)
    ltv, lt, bonus = cfg & 0xFFFF, (cfg >> 16) & 0xFFFF, (cfg >> 32) & 0xFFFF
    dec = amw.decimals(a); p = amw.oracle_price(a, int(amw.rpc("eth_blockNumber", []), 16) - 5)
    ts = lambda t: int(call(t, "0x18160ddd") or "0x0", 16) / 10 ** dec * p
    rows.append({"asset": a, "symbol": sym, "price": p, "source": src, "dual": dual, "chain": ch,
                 "ltv": ltv / 100, "lt": lt / 100, "bonus": (bonus - 10000) / 100 if bonus else 0,
                 "supply_usd": round(ts(atok)), "debt_usd": round(ts(vdebt))})
    print(f"{sym:10} {'SVR' if dual else '---':4} LT {lt/100:5.1f}% бонус {(bonus-10000)/100 if bonus else 0:4.1f}%  "
          f"залог ${rows[-1]['supply_usd']:>13,}  долг ${rows[-1]['debt_usd']:>12,}   "
          + " → ".join(f"{'  ' * d}{(t or '?')[:34]}" for d, _, t in ch), flush=True)
json.dump(rows, open(os.path.join(HERE, "../data/a2_feeds.json"), "w"), indent=1)
