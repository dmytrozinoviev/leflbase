#!/usr/bin/env python3
"""W1 D1b: wider pool registry — what D1 (114 pools) missed (С9 §3: the steady operators trade on pools that are
≈⅓ inside D1's registry, v4 in 22% of their trades).

Sources:
  1. tokens = D1's 14 + every token the steady A1 operators traded ≥ MIN_TOK_HITS times (a1_pools.json `toks`);
  2. factory enumeration over every token pair (the same 6 v3-like factories, Aerodrome v2, Uniswap v2);
  3. the A1 pools themselves (any factory): kind by probe — v3-like (slot0 + standard Swap), Solidly (getAmountOut),
     Uniswap v2 (only the known factory: other forks' fee is unknown);
  4. Uniswap v4: A1 pool ids + PoolManager `Initialize` scan (publicnode, 50k-block windows) where both currencies
     are in the token set (native ETH = 0x0 is mapped to WETH in the graph); hooks that return swap deltas are dropped.
TVL ≥ MIN_TVL (v2/v3: token balances; v4: virtual in-range reserves from StateView liquidity), USD anchored on USDC.

usage: d1_registry2.py <a1_pools.json> <out.json> [min_tvl_usd=10000] [v4_from_block=0]
"""
import itertools
import json
import sys
import time

import d1_common as C

ZERO = "0x" + "0" * 40
MIN_TOK_HITS = 3
PM = "0x498581ff718922c3f8e6a244956af099b2652b2b"
POSM = "0x7c5f5a4bbd8fd63184577525326123b519429bdc"
STATEVIEW = "0xa3c0c9b65bad0b08107aa264b0f3db444b867a71"
V4_GENESIS = 25_350_988                      # PoolManager deployed on Base (Jan 2025); scan starts here
T_INIT = C.topic("Initialize(bytes32,address,address,uint24,int24,address,uint160,int24)")
HOOK_DELTA_FLAGS = (1 << 3) | (1 << 2) | (1 << 1) | (1 << 0)   # before/after swap/add/remove return delta
SCAN_RPC = "https://base-rpc.publicnode.com"
SCAN_STEP = 49_000


def hx(r):
    return int(r, 16) if isinstance(r, str) and len(r) > 2 else 0


def addr(r):
    return "0x" + r[-40:].lower() if isinstance(r, str) and len(r) >= 66 else None


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


def read_string(r):
    if not r or len(r) < 130:
        try:
            return bytes.fromhex(r[2:]).rstrip(b"\0").decode() if r and len(r) == 66 else None
        except Exception:                                             # noqa: BLE001
            return None
    try:
        ln = int(r[66:130], 16)
        return bytes.fromhex(r[130:130 + 2 * ln]).decode(errors="ignore")
    except Exception:                                                 # noqa: BLE001
        return None


def main():
    a1 = json.load(open(sys.argv[1]))
    out = sys.argv[2]
    min_tvl = float(sys.argv[3]) if len(sys.argv) > 3 else 10_000
    v4_from = int(sys.argv[4]) if len(sys.argv) > 4 else V4_GENESIS
    rpc = C.Rpc()

    # ---------- 1. tokens ----------
    tokens = {s: (a, d) for s, (a, d) in C.TOKENS.items()}
    known = {a for a, _ in tokens.values()}
    extra = [t for t, n in a1["toks"].items() if n >= MIN_TOK_HITS and t not in known and t != ZERO]
    res = rpc.batch([C.eth_call(t, C.sel("decimals()")) for t in extra] +
                    [C.eth_call(t, C.sel("symbol()")) for t in extra], rounds=1)
    for i, t in enumerate(extra):
        d, s = res[i], read_string(res[len(extra) + i])
        if not d or not s:
            continue
        s = "".join(ch for ch in s if ch.isprintable())[:16] or t[:8]
        while s in tokens:
            s += "'"
        tokens[s] = (t, hx(d))
    dec = {a: d for a, d in tokens.values()}
    sym = {a: s for s, (a, _) in tokens.items()}
    weth = C.TOKENS["WETH"][0]
    log(f"tokens {len(tokens)} (+{len(tokens) - len(C.TOKENS)} from A1 ≥ {MIN_TOK_HITS} hits)")

    # ---------- 2. factory enumeration ----------
    reqs, meta = [], []
    toks = sorted(dec)
    for a0, a1_ in itertools.combinations(toks, 2):
        for name, (fac, typ, params) in C.V3_FACTORIES.items():
            sg = C.sel(f"getPool(address,address,{typ})")
            for p in params:
                reqs.append(C.eth_call(fac, sg + C.w(a0) + C.w(a1_) + C.w(p)))
                meta.append(name)
        for st in (0, 1):
            reqs.append(C.eth_call(C.AERO_V2_FACTORY, C.sel("getPool(address,address,bool)") + C.w(a0) + C.w(a1_) + C.w(st)))
            meta.append("aero2")
        reqs.append(C.eth_call(C.UNI_V2_FACTORY, C.sel("getPair(address,address)") + C.w(a0) + C.w(a1_)))
        meta.append("uniswap2")
    log(f"factory calls {len(reqs)}")
    res = rpc.batch(reqs, chunk=100, rounds=2)
    cand = {}
    for r, dex in zip(res, meta):
        a = addr(r)
        if a and int(a, 16):
            cand[a] = dex
    log(f"factory pools {len(cand)}")

    # ---------- 3. A1 pools (any factory) ----------
    fac_name = {v[0].lower(): k for k, v in C.V3_FACTORIES.items()}
    fac_name[C.AERO_V2_FACTORY.lower()] = "aero2"
    fac_name[C.UNI_V2_FACTORY.lower()] = "uniswap2"
    a1p = [p for p in a1["pools"] if p not in cand]
    res = rpc.batch([C.eth_call(p, C.sel("factory()")) for p in a1p], rounds=1)
    for p, r in zip(a1p, res):
        f = addr(r)
        cand[p] = fac_name.get(f, f"other:{f[:10]}" if f else "other:none")
    log(f"+ A1 pools {len(a1p)} → candidates {len(cand)}")

    # probe: tokens, slot0, reserves, fee, stable, getAmountOut
    ps = list(cand)
    probes = []
    for p in ps:
        probes += [C.eth_call(p, C.sel("token0()")), C.eth_call(p, C.sel("token1()")), C.eth_call(p, C.sel("slot0()")),
                   C.eth_call(p, C.sel("getReserves()")), C.eth_call(p, C.sel("fee()")), C.eth_call(p, C.sel("stable()"))]
    res = rpc.batch(probes, chunk=120, rounds=1)
    pools = {}
    for i, p in enumerate(ps):
        t0, t1, s0, rs, fee, stb = res[6 * i:6 * i + 6]
        t0, t1 = addr(t0), addr(t1)
        if not t0 or not t1 or t0 not in dec or t1 not in dec:
            continue
        dex = cand[p]
        q = {"pool": p, "dex": dex, "t0": t0, "t1": t1}
        if s0 and len(s0) >= 130 and dex != "uniswap2":
            q.update(kind=0, param=0, fee_ppm=hx(fee) if fee else None)
        elif rs and len(rs) >= 130:
            if dex == "uniswap2":
                q.update(kind=2, param=30, fee_ppm=3000)
            else:
                q.update(kind=1, param=1 if hx(stb) else 0, fee_ppm=None)
        else:
            continue
        pools[p] = q
    log(f"classified {len(pools)}: " + str({k: sum(1 for q in pools.values() if q['kind'] == k) for k in (0, 1, 2)}))

    # Solidly fees: Aerodrome factory getFee, forks — getAmountOut(tiny) vs reserves
    sol = [q for q in pools.values() if q["kind"] == 1]
    reqs = []
    for q in sol:
        if q["dex"] == "aero2":
            reqs.append(C.eth_call(C.AERO_V2_FACTORY, C.sel("getFee(address,bool)") + C.w(q["pool"]) + C.w(q["param"])))
        else:
            reqs.append(C.eth_call(q["pool"], C.sel("getReserves()")))
    res = rpc.batch(reqs, rounds=1)
    reqs2, idx2 = [], []
    for q, r in zip(sol, res):
        if q["dex"] == "aero2":
            q["fee_ppm"] = hx(r) * 100
        elif r:
            r0 = C.words(r)[0]
            q["_r0"] = r0
            amt = max(r0 // 1_000_000, 1000)
            reqs2.append(C.eth_call(q["pool"], C.sel("getAmountOut(uint256,address)") + C.w(amt) + C.w(q["t0"])))
            idx2.append((q, amt))
    res = rpc.batch(reqs2, rounds=1)
    rr = rpc.batch([C.eth_call(q["pool"], C.sel("getReserves()")) for q, _ in idx2], rounds=1)
    for (q, amt), r, rs in zip(idx2, res, rr):
        if not r or not rs:
            continue
        x = C.words(rs)
        out_ = hx(r)
        ideal = amt * x[1] / x[0] if not q["param"] else None
        if ideal:
            q["fee_ppm"] = max(0, round((1 - out_ / ideal) * 1e6))
        else:
            q["fee_ppm"] = 100                                   # stable fork: ≈0.01% (screen only; quote is exact)
    # v3-like without fee(): estimate from slot0 vs a tiny exact quote is overkill — screen with 0.05% (exact quote decides)
    for q in pools.values():
        if q["kind"] == 0 and not q.get("fee_ppm"):
            q["fee_ppm"] = 500
            q["fee_guess"] = True
    pools = {k: q for k, q in pools.items() if q.get("fee_ppm") is not None}

    # balances + mid prices
    ps = list(pools)
    reqs = []
    for a in ps:
        q = pools[a]
        reqs += [C.eth_call(q["t0"], C.sel("balanceOf(address)") + C.w(a)),
                 C.eth_call(q["t1"], C.sel("balanceOf(address)") + C.w(a)),
                 C.eth_call(a, C.sel("slot0()") if q["kind"] == 0 else C.sel("getReserves()"))]
    res = rpc.batch(reqs, chunk=120, rounds=2)
    for i, a in enumerate(ps):
        q = pools[a]
        q["bal0"], q["bal1"] = hx(res[3 * i]), hx(res[3 * i + 1])
        r = res[3 * i + 2]
        q["px"] = None
        if r and len(r) >= 130:
            x = C.words(r)
            if q["kind"] == 0:
                raw = (x[0] / 2 ** 96) ** 2
            else:
                raw = x[1] / x[0] if x[0] else 0
                if q["kind"] == 1 and q["param"] == 1:
                    raw = 10 ** dec[q["t1"]] / 10 ** dec[q["t0"]] if raw else 0
            q["px"] = raw * 10 ** dec[q["t0"]] / 10 ** dec[q["t1"]] if raw else None

    # ---------- 4. Uniswap v4 ----------
    tokset = set(dec) | {ZERO}
    ids = {i for i in a1.get("v4", {})}
    head = int(rpc.call("eth_blockNumber", []), 16)
    t_c0 = ["0x" + t[2:].rjust(64, "0") for t in sorted(tokset)]
    t_c1 = ["0x" + t[2:].rjust(64, "0") for t in sorted(dec)]
    found, b, errs = {}, v4_from, 0
    while b <= head:
        e = min(b + SCAN_STEP, head)
        try:
            lg = rpc.call("eth_getLogs", [{"address": PM, "fromBlock": hex(b), "toBlock": hex(e),
                                           "topics": [T_INIT, None, t_c0, t_c1]}], url=SCAN_RPC)
        except RuntimeError as ex:
            errs += 1
            if errs % 10 == 1:
                log(f"v4 scan error at {b}: {str(ex)[:100]}")
            time.sleep(2)
            if errs > 200:
                break
            continue
        for x in lg:
            w = C.words(x["data"])
            found[x["topics"][1]] = {"c0": "0x" + x["topics"][2][-40:], "c1": "0x" + x["topics"][3][-40:],
                                     "fee": w[0], "ts": C.s256(w[1]) if w[1] >= 2 ** 23 else w[1], "hooks": "0x" + hex(w[2])[2:].rjust(40, "0")}
        b = e + 1
    log(f"v4 Initialize scan: {len(found)} pools with both currencies in the set (errors {errs})")
    for i in ids - set(found):                                   # A1 ids not found by the scan (other currencies) → POSM
        r = rpc.batch([C.eth_call(POSM, C.sel("poolKeys(bytes25)") + i[2:52].ljust(64, "0"))], rounds=1)[0]
        if r and len(r) >= 322:
            w = C.words(r)
            c0, c1 = "0x" + hex(w[0])[2:].rjust(40, "0"), "0x" + hex(w[1])[2:].rjust(40, "0")
            found[i] = {"c0": c0, "c1": c1, "fee": w[2], "ts": w[3] - 2 ** 256 if w[3] >= 2 ** 255 else w[3],
                        "hooks": "0x" + hex(w[4])[2:].rjust(40, "0")}
    v4 = {}
    for i, k in found.items():
        g0 = weth if k["c0"] == ZERO else k["c0"]
        g1 = weth if k["c1"] == ZERO else k["c1"]
        if g0 not in dec or g1 not in dec or g0 == g1:
            continue
        if int(k["hooks"], 16) & HOOK_DELTA_FLAGS:
            continue
        v4[i] = {"pool": i, "dex": "uniswap4" + ("h" if int(k["hooks"], 16) else ""), "kind": 3, "param": 0,
                 "t0": g0, "t1": g1, "c0": k["c0"], "c1": k["c1"], "v4fee": k["fee"], "ts": k["ts"], "hooks": k["hooks"]}
    ids4 = list(v4)
    reqs = []
    for i in ids4:
        reqs += [C.eth_call(STATEVIEW, C.sel("getSlot0(bytes32)") + i[2:]),
                 C.eth_call(STATEVIEW, C.sel("getLiquidity(bytes32)") + i[2:])]
    res = rpc.batch(reqs, chunk=120, rounds=2)
    for n, i in enumerate(ids4):
        q, s0, lq = v4[i], res[2 * n], res[2 * n + 1]
        if not s0 or not lq:
            q["px"] = None
            continue
        w = C.words(s0)
        sp, proto, lp = w[0], w[2], w[3]
        pr = max(proto & 0xFFF, proto >> 12)
        q["fee_ppm"] = pr + lp - pr * lp // 1_000_000
        L = hx(lq)
        raw = (sp / 2 ** 96) ** 2 if sp else 0
        q["px"] = raw * 10 ** dec[q["t0"]] / 10 ** dec[q["t1"]] if raw else None
        q["bal0"] = int(L * 2 ** 96 / sp) if sp else 0         # virtual in-range reserves
        q["bal1"] = int(L * sp / 2 ** 96) if sp else 0
    log(f"v4 kept for TVL check {len(v4)} (A1 ids {len(ids)}, of them in set {len(ids & set(v4))})")
    allp = dict(pools)
    allp.update(v4)

    # ---------- USD + TVL ----------
    usd = {C.TOKENS["USDC"][0]: 1.0, C.TOKENS["USDT"][0]: 1.0, C.TOKENS["USDbC"][0]: 1.0}
    for _ in range(5):
        best = {}
        for p in allp.values():
            if not p.get("px") or p.get("fee_ppm") is None:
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
    for p in allp.values():
        if p["t0"] not in usd or p["t1"] not in usd or not p.get("px") or not p.get("fee_ppm"):
            continue
        s0 = p["bal0"] / 10 ** dec[p["t0"]] * usd[p["t0"]]
        s1 = p["bal1"] / 10 ** dec[p["t1"]] * usd[p["t1"]]
        p["tvl"], p["min_side"] = round(s0 + s1), round(min(s0, s1))
        p["sym"] = f"{sym[p['t0']]}/{sym[p['t1']]}"
        if p["tvl"] >= min_tvl and p["min_side"] >= min_tvl * 0.1:
            keep.append(p)
    keep.sort(key=lambda q: -q["tvl"])
    used = {t for p in keep for t in (p["t0"], p["t1"])}
    by = {}
    for p in keep:
        by[p["dex"].split(":")[0]] = by.get(p["dex"].split(":")[0], 0) + 1
    a1set = set(a1["pools"]) | set(a1.get("v4", {}))
    log(f"kept {len(keep)} (TVL ≥ ${min_tvl:,.0f}) by dex {by}; tokens used {len(used)}; "
        f"A1 pools covered {sum(1 for p in keep if p['pool'] in a1set)} of {len(a1set)}")
    for p in keep:
        for k in ("px", "_r0"):
            p.pop(k, None)
    json.dump({"tokens": {s: (a, d) for s, (a, d) in tokens.items() if a in used},
               "usd": {a: v for a, v in usd.items() if a in used}, "pools": keep}, open(out, "w"), indent=1)


if __name__ == "__main__":
    main()
