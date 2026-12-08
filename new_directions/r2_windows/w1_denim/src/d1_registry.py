#!/usr/bin/env python3
"""W1 D1: pool registry for the paper detector — every pair of TOKENS on 6 v3-like factories, Aerodrome v2 (stable +
volatile) and Uniswap v2 → pools with TVL ≥ MIN_TVL (both token balances at USD prices from the pools themselves,
anchored on USDC).

usage: d1_registry.py <out.json> [min_tvl_usd=30000]
"""
import itertools
import json
import sys

import d1_common as C

ZERO = "0x" + "0" * 40


def hx(r):
    return int(r, 16) if isinstance(r, str) and len(r) > 2 else 0


def main():
    out = sys.argv[1]
    min_tvl = float(sys.argv[2]) if len(sys.argv) > 2 else 30_000
    rpc = C.Rpc()
    toks = {s: a for s, (a, _) in C.TOKENS.items()}
    dec = {a: d for a, d in C.TOKENS.values()}
    sym = {a: s for s, (a, _) in C.TOKENS.items()}

    reqs, meta = [], []
    for (s0, a0), (s1, a1) in itertools.combinations(toks.items(), 2):
        for name, (fac, typ, params) in C.V3_FACTORIES.items():
            sg = C.sel(f"getPool(address,address,{typ})")
            for p in params:
                reqs.append(C.eth_call(fac, sg + C.w(a0) + C.w(a1) + C.w(p)))
                meta.append((name, 0, p))
        for st in (0, 1):
            reqs.append(C.eth_call(C.AERO_V2_FACTORY, C.sel("getPool(address,address,bool)") + C.w(a0) + C.w(a1) + C.w(st)))
            meta.append(("aero2_stable" if st else "aero2", 1, st))
        reqs.append(C.eth_call(C.UNI_V2_FACTORY, C.sel("getPair(address,address)") + C.w(a0) + C.w(a1)))
        meta.append(("uniswap2", 2, 30))
    print(f"factory calls {len(reqs)}", file=sys.stderr)
    res = rpc.batch(reqs)
    pools = {}
    for r, (dex, kind, p) in zip(res, meta):
        if r and len(r) >= 66 and int(r, 16):
            a = "0x" + r[-40:].lower()
            pools[a] = {"pool": a, "dex": dex, "kind": kind, "param": p}
    print(f"pools found {len(pools)}", file=sys.stderr)

    # token0/token1, balances, fee
    ps = list(pools)
    reqs = []
    for a in ps:
        reqs += [C.eth_call(a, C.sel("token0()")), C.eth_call(a, C.sel("token1()"))]
    res = rpc.batch(reqs)
    for i, a in enumerate(ps):
        pools[a]["t0"] = "0x" + (res[2 * i] or "0x" + "0" * 64)[-40:].lower()
        pools[a]["t1"] = "0x" + (res[2 * i + 1] or "0x" + "0" * 64)[-40:].lower()
    reqs = []
    for a in ps:
        p = pools[a]
        reqs += [C.eth_call(p["t0"], C.sel("balanceOf(address)") + C.w(a)),
                 C.eth_call(p["t1"], C.sel("balanceOf(address)") + C.w(a))]
        if p["kind"] == 0:
            reqs.append(C.eth_call(a, C.sel("fee()")))
        elif p["kind"] == 1:
            reqs.append(C.eth_call(C.AERO_V2_FACTORY, C.sel("getFee(address,bool)") + C.w(a) + C.w(p["param"])))
        else:
            reqs.append(("eth_chainId", []))
    res = rpc.batch(reqs)
    for i, a in enumerate(ps):
        p = pools[a]
        b0, b1, fee = res[3 * i], res[3 * i + 1], res[3 * i + 2]
        p["bal0"], p["bal1"] = hx(b0), hx(b1)
        if p["kind"] == 0:
            p["fee_ppm"] = hx(fee)
        elif p["kind"] == 1:
            p["fee_ppm"] = hx(fee) * 100        # Aerodrome v2: bps → ppm
        else:
            p["fee_ppm"] = 3000

    # mid price token1 per token0 (human units): v3 — slot0 sqrtPriceX96; v2/Solidly — reserves (stable pools ≈ 1:1 near peg)
    reqs = [C.eth_call(a, C.sel("slot0()") if pools[a]["kind"] == 0 else C.sel("getReserves()")) for a in ps]
    res = rpc.batch(reqs)
    for a, r in zip(ps, res):
        p = pools[a]
        if not r or len(r) < 130 or p["t0"] not in dec or p["t1"] not in dec:
            p["px"] = None
            continue
        x = C.words(r)
        if p["kind"] == 0:
            raw = (x[0] / 2 ** 96) ** 2
        else:
            raw = x[1] / x[0] if x[0] else 0
            if p["kind"] == 1 and p["param"] == 1:
                raw = 10 ** dec[p["t1"]] / 10 ** dec[p["t0"]] if raw else 0
        p["px"] = raw * 10 ** dec[p["t0"]] / 10 ** dec[p["t1"]] if raw else None

    # USD: stables = 1; others from the deepest (by priced-side balance) pool vs an already priced token
    usd = {toks["USDC"]: 1.0, toks["USDT"]: 1.0, toks["USDbC"]: 1.0}
    for _ in range(4):
        best = {}
        for p in pools.values():
            if not p.get("px"):
                continue
            t0, t1 = p["t0"], p["t1"]
            if t0 in usd and t1 not in usd:
                depth = p["bal0"] / 10 ** dec[t0] * usd[t0]
                if depth > best.get(t1, (0, 0))[0]:
                    best[t1] = (depth, usd[t0] / p["px"])
            elif t1 in usd and t0 not in usd:
                depth = p["bal1"] / 10 ** dec[t1] * usd[t1]
                if depth > best.get(t0, (0, 0))[0]:
                    best[t0] = (depth, usd[t1] * p["px"])
        for t, (_, v) in best.items():
            usd[t] = v
    keep = []
    for p in pools.values():
        if p["t0"] not in usd or p["t1"] not in usd:
            continue
        tvl = p["bal0"] / 10 ** dec[p["t0"]] * usd[p["t0"]] + p["bal1"] / 10 ** dec[p["t1"]] * usd[p["t1"]]
        side = min(p["bal0"] / 10 ** dec[p["t0"]] * usd[p["t0"]], p["bal1"] / 10 ** dec[p["t1"]] * usd[p["t1"]])
        p["tvl"], p["min_side"] = round(tvl), round(side)
        p["sym"] = f"{sym[p['t0']]}/{sym[p['t1']]}"
        if tvl >= min_tvl and side >= min_tvl * 0.1 and p["fee_ppm"] > 0:
            keep.append(p)
    keep.sort(key=lambda q: -q["tvl"])
    by = {}
    for p in keep:
        by[p["dex"]] = by.get(p["dex"], 0) + 1
    print(f"kept {len(keep)} (TVL ≥ ${min_tvl:,.0f}) by dex {by}", file=sys.stderr)
    print("usd", {sym[a]: round(v, 4) for a, v in usd.items()}, file=sys.stderr)
    json.dump({"tokens": C.TOKENS, "usd": usd, "pools": keep}, open(out, "w"), indent=1)


if __name__ == "__main__":
    main()
