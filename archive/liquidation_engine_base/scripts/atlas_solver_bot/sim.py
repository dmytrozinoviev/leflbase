"""Exact solve simulation for the Atlas solver dry-run bidder (ATLAS-SOLVER шаг 1, 14.11.2026).

One eth_call runs AtlasSolverSim.sim (= AtlasSolverV1._solve: plan → Morpho flash → liquidate → sell → buy-back) with
two state overrides: the Sim runtime at SIM_ADDR, and AggregatorStub over the SVR aggregator returning the auction's
new answer. Result = WETH capacity (the most we could bid, before Atlas gas), liquidations, repaid, solve gas.
Runtime code: sim_runtime.hex / agg_stub_runtime.hex (deployed on a local anvil, immutables baked in:
Morpho 0xBBBB…, Atlas 0x583dcfef…, WETH).
"""
import json, os, time, urllib.error, urllib.request
from eth_abi import encode, decode
from eth_utils import keccak, to_checksum_address

D = os.path.dirname(os.path.abspath(__file__))
SIM_CODE = open(os.path.join(D, "sim_runtime.hex")).read().strip()
STUB_CODE = open(os.path.join(D, "agg_stub_runtime.hex")).read().strip()
SIM_ADDR = "0x51a7000000000000000000000000000000005173"
FROM = "0x000000000000000000000000000000000000dEaD"
SEL_SIM = keccak(text="sim(bytes)")[:4]

RPCS = ["https://base.gateway.tenderly.co", "https://base-mainnet.public.blastapi.io", "https://base-rpc.publicnode.com"]

PLAN_T = "((address,address,address,address,uint256),address[],uint256,uint256,(uint256,(address,address)[])[],(address,uint256)[],uint256)"
# AGG-LEG (16.11): AtlasSolverV3 = V1 plan + (router, amountIn, tokenOut, data). use_v3(contract) switches encode/sim:
# the Sim V3 runtime goes AT THE LIVE CONTRACT ADDRESS (Kyber calldata has recipient = that address), result has aggOut.
PLAN_T3 = PLAN_T[:-1] + ",(address,uint256,address,bytes))"
V3 = False
NO_AGG = ("0x" + "0" * 40, 0, "0x" + "0" * 40, b"")


def use_v3(contract):
    global V3, SIM_ADDR, SIM_CODE
    V3, SIM_ADDR = True, contract
    SIM_CODE = open(os.path.join(D, "sim3_runtime.hex")).read().strip()


def rpc(method, params, timeout=20, urls=None):
    """urls — own node order (opt.py: background optimiser starts from the END of RPCS, the hot path from the head)"""
    err = None
    for u in (urls or RPCS):
        try:
            req = urllib.request.Request(u, data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                                                              "params": params}).encode(),
                                         headers={"Content-Type": "application/json", "User-Agent": "curl/8"})
            with urllib.request.urlopen(req, timeout=timeout) as r:   # close the socket now (fd leak 15.11)
                j = json.load(r)
            if "result" in j:
                return j["result"]
            err = j.get("error")
            if err and "revert" in json.dumps(err).lower():
                raise RuntimeError(json.dumps(err)[:400])
        except RuntimeError:
            raise
        except Exception as e:
            if isinstance(e, urllib.error.HTTPError):
                e.close()
            err = repr(e)[:300]   # a string, not the exception: no frame↔exception cycle holding a socket
    raise RuntimeError(f"{method}: {err}")


def slot(i):
    return "0x" + hex(i)[2:].rjust(64, "0")


def word(v):
    return "0x" + hex(v % (1 << 256))[2:].rjust(64, "0")


def encode_plan(mp, borrowers, sell, buy, min_each=0, max_seized=0, min_profit_weth=0, agg=None):
    """mp = (loan, coll, oracle, irm, lltv); sell = [(bps, [(pool, tokenOut), ...]), ...]; buy = [(pool, bps), ...];
    agg (V3 only) = (router, amountIn, tokenOut, calldata bytes) or None"""
    base = (tuple(mp), list(borrowers), min_each, max_seized,
            [(b, [tuple(h) for h in hops]) for b, hops in sell],
            [tuple(x) for x in buy], min_profit_weth)
    if V3:
        return encode([PLAN_T3], [base + (tuple(agg) if agg else NO_AGG,)])
    if agg:
        raise ValueError("aggregator leg needs AtlasSolverV3 (use_v3)")
    return encode([PLAN_T], [base])


def simulate(plan_bytes, aggregator=None, answer=None, decimals=8, block="latest", ts=None, timeout=20):
    """→ dict(cap_weth, n, repaid, gas) or dict(error=...)."""
    data = "0x" + (SEL_SIM + encode(["bytes"], [plan_bytes])).hex()
    ov = {SIM_ADDR: {"code": SIM_CODE}}
    if aggregator:
        ov[aggregator] = {"code": STUB_CODE, "stateDiff": {
            slot(0): word(answer), slot(1): word(1 << 64), slot(2): word(ts or int(time.time())), slot(3): word(decimals)}}
    blk = block if isinstance(block, str) else hex(block)
    try:
        r = rpc("eth_call", [{"from": FROM, "to": SIM_ADDR, "data": data, "gas": hex(30_000_000)}, blk, ov],
                timeout=timeout)
    except RuntimeError as e:
        if "0x8c20998d" in str(e):          # AtlasSolverV1.NothingToLiquidate() — nobody under HF 1 at this price
            return {"none": True}
        return {"error": str(e)[:300]}
    if V3:
        cap, n, repaid, gas, agg_out = decode(["uint256"] * 5, bytes.fromhex(r[2:]))
        return {"cap_weth": cap / 1e18, "n": n, "repaid": repaid, "gas": gas, "agg_out": agg_out}
    cap, n, repaid, gas = decode(["uint256"] * 4, bytes.fromhex(r[2:]))
    return {"cap_weth": cap / 1e18, "n": n, "repaid": repaid, "gas": gas}


if __name__ == "__main__":
    # calibration: round 16195 — state at the end of 57164691, BTC/USD SVR aggregator → the round's new answer;
    # route = winner's split (fork C1 = 71.230 ETH)
    USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"; WETH = "0x4200000000000000000000000000000000000006"
    CB = "0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf"
    mp = (USDC, CB, "0x663BECd10daE6C4A3Dcd89F1d76c1174199639B9", "0x46415998764C29aB2a25CbeA6254146D50D22687",
          860000000000000000)
    bs = ["0x5A73669A3B9A1381439DFD9F0D998529009eA27a", "0x0dd949ec28c59476D0b29292a048D75939f0C090",
          "0x746255CCc4dEf2be86147d36E477c57f68A18de7", "0x8be894Eba24BFdb363483Fcb68356cFd7245f0aE",
          "0xF0833a00325236Dfb4911223762e3C1452FB5C40", "0x618f77878667b51fF96e2Fd16a6e971A316b7860",
          "0x6B0739e0D391a37cd553484B87DE783A5236a050", "0x7A93AE4Ceed156850C51b50C2F28cf2B79Fb76Af",
          "0x7412C74cDa2759De98243b3ab369020976bcbdA8", "0x348C98ca8c8Dadf39a9C216e961ec5B23ad49Ae4",
          "0xF5a0165031b4329D7313A6b68AA7e716D226c712"]
    sell = [(611, [("0xfBB6Eed8e7aa03B138556eeDaF5D271A5E1e43ef", USDC)]),
            (486, [("0x42609aA1E58C5dD7E5a012DC74118fFf975F0Eac", USDC)]),
            (6037, [("0x7AeA2E8A3843516afa07293a10Ac8E49906dabD1", WETH)]),
            (1827, [("0xbB5507DaaE822ba89C4dA61BbfDf4b49a1666BAc", WETH)]),
            (0, [("0x8c7080564B5A792A33Ef2FD473fbA6364d5495e5", WETH)])]
    buy = [("0x6c561B446416E1A00E8E93E221854d6eA4171372", 0)]
    p = encode_plan(mp, bs, sell, buy)
    t = time.time()
    print("no override (old price):", simulate(p, block=57164691))
    print("new answer:", simulate(p, "0xe5ec87a39445b8D5b751b116802A53C5ae7e9Df1", 6727209528156, 8, 57164691,
                                  1794623298), f"{time.time() - t:.2f}s")
