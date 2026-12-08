"""AGG watch (15.11.2026): aggregator routes vs the solver's own pools, calm vs pour, for HOURS.

  python agg_watch.py HOURS OUT.jsonl  → per-tick JSON lines to OUT, summary to stdout at the end (run_probe.sh → TG)

Tick every CALM_SEC (60 s); while BTC/USD (Chainlink) is ≥ POUR_DROP below its 10-min high — every POUR_SEC (15 s)
for at least POUR_HOLD s. Per tick, for SIZES cbBTC → USDC:
  ours   — opt.greedy over markets.json opt_pools (the solver's split + WETH→USDC buy-back), USDC-equivalent
  kyber  — KyberSwap route quote (public),  velora — ParaSwap/Velora v6.2 quote (public)
  velx   — Velora restricted to market-maker sources + Uni/Aero (fits ~5.5M gas), built and eth_call-executed
           now and +EXEC_DELAY s (the metacall lands ≈3.5 s after the auction) → realised output, gas, ok/fail.
Summary: per regime (calm / pour) and size — median and p10/p90 of (aggregator − ours) as % of value and $,
execution success of velx at +0 / +3 s, realised − quoted, gas, API latency.

AGG-LEG (16.11, second instance next to the running one — env, defaults = the first instance's behaviour):
  AGG_WATCH_SIZES (10,30) · AGG_WATCH_VELX (1) · AGG_WATCH_KYG (0) — kyg = KyberSwap gasInclude route (what the solver
  contract V3 uses: one MM path ≈0.3M gas), built for a throwaway sender, eth_call-executed at +0 / +3 / +8 s
  · AGG_WATCH_RPCS — own Base nodes (S.RPCS and the optimiser), AGG_WATCH_RPS (6) — cap on our RPC calls per second
  (the free nodes on the probe host are shared with other probes) · AGG_WATCH_CALM_SEC / AGG_WATCH_POUR_SEC.
"""
import json, os, statistics, sys, time
D = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, D); sys.path.insert(0, os.path.join(D, "..", "atlas_solver_bot"))
import threading
import probe as P
import exec_check as X
import opt as O
import sim as S

ENV = os.environ
SIZES = tuple(float(x) for x in ENV.get("AGG_WATCH_SIZES", "10,30").split(","))
VELX_ON = ENV.get("AGG_WATCH_VELX", "1") == "1"
KYG_ON = ENV.get("AGG_WATCH_KYG", "0") == "1"
KYG_DELAYS = (0.0, 3.0, 8.0)
CALM_SEC, POUR_SEC = int(ENV.get("AGG_WATCH_CALM_SEC", "60")), int(ENV.get("AGG_WATCH_POUR_SEC", "15"))
POUR_HOLD, POUR_DROP = 1200, 0.007
EXEC_DELAY = 3.0
if ENV.get("AGG_WATCH_RPCS"):
    S.RPCS = [x.strip() for x in ENV["AGG_WATCH_RPCS"].split(",") if x.strip()]
    if hasattr(O, "OPT_RPCS"):
        O.OPT_RPCS = list(S.RPCS)
_RPS = float(ENV.get("AGG_WATCH_RPS", "0"))
if _RPS > 0:                     # token bucket in front of every RPC call (S.rpc is what opt.rpc calls too)
    _raw_rpc, _lk, _next = S.rpc, threading.Lock(), [0.0]

    def _limited(*a, **k):
        with _lk:
            now = time.time()
            wait = _next[0] - now
            _next[0] = max(now, _next[0]) + 1.0 / _RPS
        if wait > 0:
            time.sleep(wait)
        return _raw_rpc(*a, **k)
    S.rpc = _limited
VELX_SRC = "kipseli,metric-v1,elfomo,native,uniswapv3,aerocl"
BTC_FEED = "0x64c911996D3c6aC71f9b455B1E8E7266BcbD848F"     # Chainlink BTC/USD proxy (cbBTC/USDC market feed)


def btc():
    return int(S.rpc("eth_call", [{"to": BTC_FEED, "data": "0x50d25bcd"}, "latest"]), 16) / 1e8


def velx(amt, bal_slot, allow_cache):
    t = time.time()
    router, data, quoted, qgas = X.build_velora(amt, VELX_SRC)
    lat = time.time() - t
    if router not in allow_cache:
        allow_cache[router] = X.allowance_slot(P.CB, router, bal_slot)
    out = {"quoted": quoted / 1e6, "api_gas": qgas, "api_s": round(lat, 2)}
    t0 = time.time()
    for tag, d in (("e0", 0.0), ("e3", EXEC_DELAY)):
        while time.time() - t0 < d:
            time.sleep(0.1)
        try:
            r, g = X.usdc_out(router, data, amt, bal_slot, allow_cache[router])
            out[tag] = {"ok": 1, "gas": g, "got": int(r[2:66], 16) / 1e6}
        except Exception as e:
            out[tag] = {"ok": 0, "err": str(e)[:80]}
    return out


def kyg(amt, bal_slot, allow_cache):
    """Kyber gasInclude (the solver's AGG-LEG source): quote + build, then execute at +0 / +3 / +8 s"""
    gp = int(float(ENV.get("AGG_WATCH_KYG_GWEI", "15")) * 1e9)
    t = time.time()
    j = P.get(f"https://aggregator-api.kyberswap.com/base/api/v1/routes?tokenIn={P.CB}&tokenOut={P.USDC}"
              f"&amountIn={amt}&gasInclude=true&gasPrice={gp}", headers={"x-client-id": "probe"})
    rs = j["data"]["routeSummary"]
    b = P.get("https://aggregator-api.kyberswap.com/base/api/v1/route/build",
              {"routeSummary": rs, "sender": X.SENDER, "recipient": X.SENDER, "slippageTolerance": 30,
               "skipSimulateTx": True, "enableGasEstimation": False}, headers={"x-client-id": "probe"})
    router, data = b["data"]["routerAddress"], b["data"]["data"]
    out = {"quoted": int(rs["amountOut"]) / 1e6, "api_gas": int(rs["gas"]), "api_s": round(time.time() - t, 2),
           "paths": ["/".join(h.get("exchange", "?") for h in r) for r in rs.get("route", [])]}
    if router not in allow_cache:
        allow_cache[router] = X.allowance_slot(P.CB, router, bal_slot)
    t0 = time.time()
    for d in KYG_DELAYS:
        while time.time() - t0 < d:
            time.sleep(0.1)
        try:
            r, g = X.usdc_out(router, data, amt, bal_slot, allow_cache[router])
            out[f"e{int(d)}"] = {"ok": 1, "gas": g, "got": int(r[2:66], 16) / 1e6}
        except Exception as e:
            out[f"e{int(d)}"] = {"ok": 0, "err": str(e)[:80]}
    return out


def tick(bal_slot, allow_cache, regime, px):
    eth = O.eth_usd()
    price = O.oracle_price(P.M["mp"][2])
    blk = hex(int(S.rpc("eth_blockNumber", []), 16))
    pools = O.market_pools(P.M)
    rows = []
    for n in SIZES:
        amt = int(n * 1e8)
        val = amt * price // 10**36
        rec = {"t": int(time.time()), "regime": regime, "btc": px, "cbBTC": n, "value": val / 1e6, "eth": eth}
        try:
            debt = int(val * 0.9)
            g = O.greedy(P.CB, P.USDC, pools, amt, debt, blk)
            rec["ours"] = (debt + g[0] * eth * 1e6) / 1e6 if g else None
        except Exception as e:
            rec["ours"] = None; rec["ours_err"] = repr(e)[:80]
        for name, f in (("kyber", P.kyber), ("velora", P.velora)):
            r = f(amt)
            rec[name] = {"usd": r["out"] / 1e6, "gas": r["gas"], "ms": r["ms"]} if "out" in r else {"err": r.get("err", "")[:80]}
        if VELX_ON:
            try:
                rec["velx"] = velx(amt, bal_slot, allow_cache)
            except Exception as e:
                rec["velx"] = {"err": repr(e)[:120]}
        if KYG_ON:
            try:
                rec["kyg"] = kyg(amt, bal_slot, allow_cache)
            except Exception as e:
                rec["kyg"] = {"err": repr(e)[:120]}
        rows.append(rec)
    return rows


def q(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p * len(xs)))] if xs else float("nan")


def summary(path):
    R = [json.loads(l) for l in open(path)]
    print(f"AGG watch: {len(R)} rows, {R[0]['t'] if R else 0}–{R[-1]['t'] if R else 0}")
    for regime in ("calm", "pour"):
        for n in SIZES:
            rs = [r for r in R if r["regime"] == regime and r["cbBTC"] == n and r.get("ours")]
            if not rs:
                print(f"{regime:5} {n:>4} cbBTC: no rows"); continue
            print(f"{regime:5} {n:>4} cbBTC ({len(rs)} ticks, value ≈${statistics.median(r['value'] for r in rs):,.0f}):")
            for name in ("kyber", "velora"):
                d = [(r[name]["usd"] - r["ours"]) for r in rs if "usd" in r.get(name, {})]
                pc = [100 * (r[name]["usd"] - r["ours"]) / r["value"] for r in rs if "usd" in r.get(name, {})]
                gas = [r[name]["gas"] for r in rs if "gas" in r.get(name, {})]
                print(f"   {name:6} − ours: median {q(pc, .5):+.3f}% (${q(d, .5):+,.0f})  p10 {q(pc, .1):+.3f}%  p90 {q(pc, .9):+.3f}%"
                      f"  api gas med {q(gas, .5):,.0f}  ok {len(d)}/{len(rs)}")
            vx = [r["velx"] for r in rs if "quoted" in r.get("velx", {})]
            for tag in ("e0", "e3"):
                ok = [v for v in vx if v.get(tag, {}).get("ok")]
                got = [100 * (v[tag]["got"] - r["ours"]) / r["value"]
                       for r in rs for v in [r.get("velx", {})] if v.get(tag, {}).get("ok")]
                gas = [v[tag]["gas"] for v in ok]
                print(f"   velx {tag}: executed {len(ok)}/{len(vx)}  realised − ours median {q(got, .5):+.3f}% "
                      f"p10 {q(got, .1):+.3f}%  gas med {q(gas, .5):,.0f}")
            lat = [v["api_s"] for v in vx]
            if vx:
                print(f"   velx api latency med {q(lat, .5):.2f}s p90 {q(lat, .9):.2f}s")
            kx = [(r, r["kyg"]) for r in rs if "quoted" in r.get("kyg", {})]
            if kx:
                qd = [100 * (k["quoted"] - r["ours"]) / r["value"] for r, k in kx]
                print(f"   kyg quoted − ours median {q(qd, .5):+.3f}% p10 {q(qd, .1):+.3f}% p90 {q(qd, .9):+.3f}%  "
                      f"api med {q([k['api_s'] for _, k in kx], .5):.2f}s  one-path {sum(len(k['paths']) == 1 for _, k in kx)}/{len(kx)}")
                for tag in ("e0", "e3", "e8"):
                    ok = [(r, k) for r, k in kx if k.get(tag, {}).get("ok")]
                    got = [100 * (k[tag]["got"] - r["ours"]) / r["value"] for r, k in ok]
                    print(f"   kyg {tag}: executed {len(ok)}/{len(kx)}  realised − ours median {q(got, .5):+.3f}% "
                          f"p10 {q(got, .1):+.3f}%  gas med {q([k[tag]['gas'] for _, k in ok], .5):,.0f}")


def main():
    hours = float(sys.argv[1]); out = sys.argv[2]
    t_end = time.time() + hours * 3600
    bal_slot = X.find_balance_slot(P.CB)
    allow_cache, hist, pour_until = {}, [], 0
    f = open(out, "a")
    while time.time() < t_end:
        t = time.time()
        try:
            px = btc()
            hist = [(a, b) for a, b in hist if t - a < 600] + [(t, px)]
            hi = max(b for _, b in hist)
            if px <= hi * (1 - POUR_DROP):
                pour_until = t + POUR_HOLD
            regime = "pour" if t < pour_until else "calm"
            for r in tick(bal_slot, allow_cache, regime, px):
                f.write(json.dumps(r) + "\n")
            f.flush()
        except Exception as e:
            print("tick", repr(e)[:200], file=sys.stderr, flush=True)
            regime = "calm"
        dt = (POUR_SEC if regime == "pour" else CALM_SEC) - (time.time() - t)
        if dt > 0:
            time.sleep(dt)
    summary(out)


if __name__ == "__main__":
    if sys.argv[1] == "summary":
        summary(sys.argv[2])
    else:
        main()
