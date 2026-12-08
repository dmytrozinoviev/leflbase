"""AGG/RFQ probe (15.11.2026): how much does selling N cbBTC cost via aggregators / RFQ vs the solver's own pools?

  venv/bin/python scripts/agg_rfq_probe/probe.py [sizes_cbBTC, default 1,3,10,20,30]  → one JSON line per size on stdout

ours   = opt.greedy over markets.json opt_pools (exact solver logic: sell legs + WETH→USDC buy-back of the debt),
         reported as USDC-equivalent of N cbBTC (debt + leftover WETH × ETH/USD)
kyber  = KyberSwap aggregator route (public), velora = ParaSwap/Velora v6.2 (public, includes RFQ sources),
bebop  = Bebop PMM (RFQ) cbBTC→WETH and →USDC. Slippage vs the Morpho cbBTC/USDC oracle price (Chainlink).
Gas of each route is reported: the Atlas solver limit is 6M incl. liquidations (≈1–2M).
"""
import json, os, sys, time, urllib.request
D = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(D, "..", "atlas_solver_bot"))
import sim as S
S.RPCS = ["https://base.drpc.org", "https://base-mainnet.public.blastapi.io", "https://base.gateway.tenderly.co"]
import opt as O

CB = "0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf"
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
WETH = "0x4200000000000000000000000000000000000006"
TAKER = "0x000000000000000000000000000000000000dEaD"
MID = "0x9103c3b4e834476c9a62ea009ba2c884ee42e94e6e314a26f04d312434191836"
M = json.load(open(os.path.join(D, "..", "atlas_solver_bot", "markets.json")))["markets"][MID]


def get(url, data=None, headers=None):
    h = {"User-Agent": "curl/8", "Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=json.dumps(data).encode() if data else None, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:   # close the socket now (fd leak 15.11)
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return {"http_error": e.code, "body": e.read().decode()[:300]}
        except Exception:
            return {"http_error": e.code}
        finally:
            e.close()
    except Exception as e:
        return {"error": repr(e)[:200]}


def kyber(amt, out=USDC):
    t = time.time()
    j = get(f"https://aggregator-api.kyberswap.com/base/api/v1/routes?tokenIn={CB}&tokenOut={out}&amountIn={amt}",
            headers={"x-client-id": "probe"})
    try:
        s = j["data"]["routeSummary"]
        ex = sorted({h.get("exchange") for r in s["route"] for h in r})
        return {"out": int(s["amountOut"]), "gas": int(s["gas"]), "ex": ex, "ms": int((time.time() - t) * 1000)}
    except Exception:
        return {"err": json.dumps(j)[:200]}


def velora(amt, out=USDC, out_dec=6, max_gas=None):
    t = time.time()
    u = (f"https://api.paraswap.io/prices?srcToken={CB}&destToken={out}&amount={amt}&srcDecimals=8&destDecimals={out_dec}"
         f"&side=SELL&network=8453&version=6.2")
    j = get(u)
    try:
        p = j["priceRoute"]
        ex = sorted({s2["exchange"] for r in p["bestRoute"] for s in r["swaps"] for s2 in s["swapExchanges"]})
        return {"out": int(p["destAmount"]), "gas": int(p["gasCost"]), "ex": ex, "ms": int((time.time() - t) * 1000)}
    except Exception:
        return {"err": json.dumps(j)[:200]}


def bebop(amt, out):
    t = time.time()
    u = (f"https://api.bebop.xyz/pmm/base/v3/quote?sell_tokens={CB}&buy_tokens={out}&sell_amounts={amt}"
         f"&taker_address={TAKER}&approval_type=Standard&skip_validation=true&gasless=false")
    j = get(u)
    try:
        b = j["buyTokens"][out] if out in j.get("buyTokens", {}) else list(j["buyTokens"].values())[0]
        return {"out": int(b["amount"]), "expiry_s": j.get("expiry", 0) - int(time.time()), "ms": int((time.time() - t) * 1000)}
    except Exception:
        return {"err": json.dumps(j)[:200]}


def main():
    sizes = [float(x) for x in (sys.argv[1] if len(sys.argv) > 1 else "1,3,10,20,30").split(",")]
    eth = O.eth_usd()
    price = O.oracle_price(M["mp"][2])                 # USDC raw per cbBTC raw, 1e36
    blk = hex(int(S.rpc("eth_blockNumber", []), 16))
    pools = O.market_pools(M)
    for n in sizes:
        amt = int(n * 1e8)
        val = amt * price // 10**36                    # USDC raw at oracle price
        rec = {"t": int(time.time()), "block": int(blk, 16), "cbBTC": n, "oracle_usd": val / 1e6, "eth_usd": eth}
        debt = int(val * 0.9)                          # the solver must buy back ~the debt (≈ 1/LIF of value)
        try:
            g = O.greedy(CB, USDC, pools, amt, debt, blk)
            if g:
                eq = debt + g[0] * eth * 1e6
                rec["ours"] = {"usd": eq / 1e6, "slip_pct": round(100 * (1 - eq / val), 3), "legs": len(g[1])}
        except Exception as e:
            rec["ours"] = {"err": repr(e)[:150]}
        for name, f in (("kyber", lambda: kyber(amt)), ("velora", lambda: velora(amt)),
                        ("kyber_weth", lambda: kyber(amt, WETH)), ("velora_weth", lambda: velora(amt, WETH, 18)),
                        ("bebop_weth", lambda: bebop(amt, WETH)), ("bebop_usdc", lambda: bebop(amt, USDC))):
            r = f()
            if "out" in r:
                usd = r["out"] / 1e6 if not name.endswith("weth") else r["out"] / 1e18 * eth
                r["usd"] = round(usd, 2); r["slip_pct"] = round(100 * (1 - usd * 1e6 / val), 3)
                del r["out"]
            rec[name] = r
        print(json.dumps(rec), flush=True)


if __name__ == "__main__":
    main()
