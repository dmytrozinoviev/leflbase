"""AGG exec check: build the aggregator's calldata now, eth_call it now and again after DELAYS seconds
(the solverOp lands ≈3.5 s after the auction). Sender = throwaway address with cbBTC balance + allowance overridden.

  venv/bin/python scripts/agg_rfq_probe/exec_check.py N_cbBTC [kyber|velora] [include_sources]
"""
import json, os, sys, time
D = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, D); sys.path.insert(0, os.path.join(D, "..", "atlas_solver_bot"))
import sim as S
S.RPCS = ["https://base.drpc.org", "https://base-mainnet.public.blastapi.io", "https://base.gateway.tenderly.co"]
from eth_utils import keccak
from probe import get, CB, USDC, TAKER, M
import opt as O

SENDER = "0x5e11e40000000000000000000000000000005e11"
DELAYS = (0, 3, 10, 30)


def word(v):
    return "0x" + hex(v)[2:].rjust(64, "0")


def map_slot(addr, slot):
    return "0x" + keccak(bytes.fromhex(addr[2:].lower().rjust(64, "0") + hex(slot)[2:].rjust(64, "0"))).hex()


def find_balance_slot(token):
    for s in range(0, 60):
        ov = {token: {"stateDiff": {map_slot(SENDER, s): word(12345)}}}
        r = S.rpc("eth_call", [{"to": token, "data": "0x70a08231" + SENDER[2:].rjust(64, "0")}, "latest", ov])
        if int(r, 16) == 12345:
            return s
    raise RuntimeError("balance slot not found")


def allowance_slot(token, spender, bal_slot):
    for s in list(range(0, 60)):
        inner = map_slot(SENDER, s)
        k = "0x" + keccak(bytes.fromhex(spender[2:].lower().rjust(64, "0") + inner[2:])).hex()
        ov = {token: {"stateDiff": {k: word(777)}}}
        d = "0xdd62ed3e" + SENDER[2:].rjust(64, "0") + spender[2:].lower().rjust(64, "0")
        if int(S.rpc("eth_call", [{"to": token, "data": d}, "latest", ov]), 16) == 777:
            return k
    raise RuntimeError("allowance slot not found")


def build_kyber(amt, inc=None):
    q = f"https://aggregator-api.kyberswap.com/base/api/v1/routes?tokenIn={CB}&tokenOut={USDC}&amountIn={amt}"
    if inc:
        q += f"&includedSources={inc}"
    j = get(q, headers={"x-client-id": "probe"})
    rs = j["data"]["routeSummary"]
    b = get("https://aggregator-api.kyberswap.com/base/api/v1/route/build",
            {"routeSummary": rs, "sender": SENDER, "recipient": SENDER, "slippageTolerance": 5,
             "skipSimulateTx": True, "enableGasEstimation": False}, headers={"x-client-id": "probe"})
    d = b["data"]
    return d["routerAddress"], d["data"], int(rs["amountOut"]), int(rs["gas"])


def build_velora(amt, inc=None):
    u = (f"https://api.paraswap.io/prices?srcToken={CB}&destToken={USDC}&amount={amt}&srcDecimals=8&destDecimals=6"
         f"&side=SELL&network=8453&version=6.2&userAddress={SENDER}")
    if inc:
        u += f"&includeDEXS={inc}"
    p = get(u)["priceRoute"]
    t = get("https://api.paraswap.io/transactions/8453?ignoreChecks=true&ignoreGasEstimate=true",
            {"priceRoute": p, "srcToken": CB, "destToken": USDC, "srcAmount": str(amt), "slippage": 50,
             "userAddress": SENDER, "srcDecimals": 8, "destDecimals": 6})
    if "data" not in t:
        raise RuntimeError(json.dumps(t)[:300])
    return t["to"], t["data"], int(p["destAmount"]), int(p["gasCost"])


def usdc_out(router, data, amt, bal_slot, allow_key):
    ov = {CB: {"stateDiff": {map_slot(SENDER, bal_slot): word(amt), allow_key: word(2**255)}},
          USDC: {}}
    # USDC balance after: run swap then read — eth_call returns router's return value; decode amountOut from it
    r = S.rpc("eth_call", [{"from": SENDER, "to": router, "data": data, "gas": hex(30_000_000)}, "latest", ov])
    g = int(S.rpc("eth_estimateGas", [{"from": SENDER, "to": router, "data": data}, "latest", ov]), 16)
    return r, g


def main():
    n = float(sys.argv[1]); who = sys.argv[2] if len(sys.argv) > 2 else "kyber"
    inc = sys.argv[3] if len(sys.argv) > 3 else None
    amt = int(n * 1e8)
    bal_slot = find_balance_slot(CB)
    router, data, quoted, qgas = (build_kyber if who == "kyber" else build_velora)(amt, inc)
    allow_key = allowance_slot(CB, router, bal_slot)
    val = amt * O.oracle_price(M["mp"][2]) // 10**36
    eth = O.eth_usd(); blk = hex(int(S.rpc("eth_blockNumber", []), 16))
    debt = int(val * 0.9)
    g0 = O.greedy(CB, USDC, O.market_pools(M), amt, debt, blk)
    ours = debt + g0[0] * eth * 1e6
    print(f"  ours (greedy, {len(g0[1])} legs) {ours / 1e6:,.0f} USDC-eq; agg − ours = {(quoted - ours) / 1e6:+,.0f} $", flush=True)
    print(f"{who} {n} cbBTC: quoted {quoted / 1e6:,.0f} USDC (slip {100 * (1 - quoted / val):.3f}%), api gas {qgas:,}, "
          f"router {router}", flush=True)
    t0 = time.time()
    for d in DELAYS:
        while time.time() - t0 < d:
            time.sleep(0.2)
        try:
            r, g = usdc_out(router, data, amt, bal_slot, allow_key)
            words = [int(r[2 + i:66 + i], 16) for i in range(0, min(len(r) - 2, 64 * 4), 64)]
            print(f"  +{d:>2}s ok gas {g:,} ret {[w / 1e6 for w in words[:2]]}", flush=True)
        except Exception as e:
            print(f"  +{d:>2}s FAIL {str(e)[:200]}", flush=True)


if __name__ == "__main__":
    main()
