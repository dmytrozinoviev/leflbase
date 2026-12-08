"""Replay of real Atlas rounds through the LIVE bot's own decision code (ATLAS-SOLVER, 14.11.2026 review).

  python3 scripts/atlas_solver_bot/replay_night.py LOGS.jsonl OUT.json [margin]

LOGS = SolverTxResult + MetacallResult logs of the EntryPoint (atlas_solver_step0/scan3.py). For each metacall:
  - new answer = AnswerUpdated of the SVR aggregator inside the metacall tx; the bot's markets = by_aggregator;
  - book = borrowers the winner liquidated in that market + borrowers liquidated in that market (anyone) within
    ±BOOK_WIN blocks (stand-in for the Morpho API book, HF ≤ 1.10) — the contract's on-chain plan skips healthy ones;
  - capacity = sim.simulate at block N−1 with the aggregator stubbed to the new answer, over the bot's own
    candidate_routes (splits.json now + fallback grid), gas cap 5.6M — exactly bot.sim_market;
  - bid = cap − (solve_gas + 0.7M)·maxFee·1.1 − max(cap·margin, MIN_PROFIT_USD) — exactly bot.bid_for (MRG 20.11);
  - compared with the winner's bidAmount (SolverTxResult success=1).
Limits: pools at N−1 without other trades of that block; splits.json is today's (the bot refreshes every 10 min);
competitors don't react to our bid; the relay's open-slot choice is assumed to take the higher bid.
"""
import json, os, sys, collections
from concurrent.futures import ThreadPoolExecutor
D = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, D)
import sim as S
S.RPCS = ["https://base.gateway.tenderly.co", "https://base-mainnet.public.blastapi.io", "https://base.drpc.org",
          "https://base-rpc.publicnode.com", "https://mainnet.base.org"]
import bot as B
import book as BK
sys.path.insert(0, os.path.join(D, "..", "atlas_solver_step0"))
import rpc as R0
R0.RPCS = ["https://base-rpc.publicnode.com", "https://base.drpc.org"]

STR = "0x94e79da376f3bc5202c947c2466a329832d3e9af2f4e094a18c160868453273c"
LIQ = "0xa4946ede45d0c6f06a0f5ce92c9ad3b4751452d2fe0e25010783bcab57a67e41"
ANS = "0x0559884fd3a460db3073b7fc896cc77986f16e378210ded43186175bf646fc5f"
SVR_EV = None   # set from the first metacall: the aggregator event (topic0 0x8d530b9d…)
MORPHO = "0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb"
ETHUSD = "0x71041dddad3595f9ced3dccfbe3d1f4b0a16bb70"
BOOK_WIN = 1500          # ±5 min of 0.2 s blocks
MAXFEE = 15_007_000_000
LIQS = {}


def w(h):
    h = h[2:]
    return [int(h[i:i + 64], 16) for i in range(0, len(h), 64)]


def liqs_around(mid, blk):
    key = (mid, blk // 500)
    if key not in LIQS:
        L = R0.rpc("eth_getLogs", [{"address": MORPHO, "fromBlock": hex(blk - BOOK_WIN), "toBlock": hex(blk + BOOK_WIN),
                                   "topics": [LIQ, mid]}])
        LIQS[key] = ["0x" + l["topics"][3][26:] for l in L]
    return LIQS[key]


def one(txh, margin):
    rc = S.rpc("eth_getTransactionReceipt", [txh])
    blk = int(rc["blockNumber"], 16)
    ts = int(S.rpc("eth_getBlockByNumber", [hex(blk), False])["timestamp"], 16)
    eth = int(S.rpc("eth_call", [{"to": ETHUSD, "data": "0x50d25bcd"}, hex(blk)]), 16) / 1e8
    bids = []
    for l in rc["logs"]:
        if l["topics"][0] == STR and l["address"].lower() == B.ATLAS.lower():
            d = w(l["data"]); bids.append({"solver": "0x" + l["topics"][1][26:], "bid": d[1] / 1e18, "ok": bool(d[3])})
    win = next((b for b in bids if b["ok"]), None)
    aggs = []
    for l in rc["logs"]:
        a = l["address"].lower()
        if (l["topics"][0] == ANS or l["topics"][0].startswith("0x8d530b9d")) and a not in [x for x, _ in aggs]:
            aggs.append((a, int(S.rpc("eth_call", [{"to": a, "data": "0x50d25bcd"}, hex(blk)]), 16)))
    aggs.sort(key=lambda x: x[0] not in B.M["by_aggregator"])
    taken = collections.defaultdict(list)
    rs = collections.defaultdict(lambda: [0, 0])          # market → [repaid, seized] of the winner (raw units)
    for l in rc["logs"]:
        if l["topics"][0] == LIQ and l["address"].lower() == MORPHO:
            taken[l["topics"][1]].append("0x" + l["topics"][3][26:])
            d = w(l["data"]); rs[l["topics"][1]][0] += d[0]; rs[l["topics"][1]][1] += d[2]
    r = {"blk": blk, "tx": txh, "ts": ts, "eth": eth, "bids": bids, "win": win, "aggs": [a for a, _ in aggs],
         "taken": {k[:10]: len(v) for k, v in taken.items()}}
    if not aggs:
        r["skip"] = "no AnswerUpdated"; return r
    agg, ans = aggs[0]
    mids = B.M["by_aggregator"].get(agg)
    if not mids:
        r["skip"] = "aggregator not mapped"; return r
    dec = next(f["decimals"] for mid in mids for f in B.M["markets"][mid]["feeds"]
               if f["aggregator"] and f["aggregator"].lower() == agg)
    outs = []
    for mid in mids:
        book = list(dict.fromkeys([to for to in taken.get(mid, [])] + liqs_around(mid, blk)))
        bk = [B.to_checksum_address(x) for x in book]   # local: rounds run in parallel threads
        m = B.M["markets"][mid]
        # same path as the live bot: snapshot of the universe at N−1 → select → top-K variants × routes
        snap = BK.snapshot(m, bk, block=blk - 1, timeout=30)
        x0 = B.sim_market(mid, agg, ans, dec, blk - 1, ts, snap=snap, timeout=30)
        res = x0.get("routes", [])
        ok = [x for x in res if "cap_weth" in x]
        o = {"mid": mid[:10], "coll": m["coll_sym"], "book": len(book), "taken": len(taken.get(mid, [])),
             "routes": res, "sel": x0.get("sel")}
        if ok:
            b = max(ok, key=lambda x: x["cap_weth"])
            o.update(cap=b["cap_weth"], n=b["n"], gas=b["gas"], route=b["route"])
        outs.append(o)
    r["markets"] = outs
    # premium of the round (winner's liquidations in our markets, at the oracle price after the update) — for the
    # inventory counterfactual: a solver that keeps the collateral bids up to ~premium − costs
    prem_eth, rep_usd = 0.0, 0.0
    for mid in mids:
        if mid not in rs:
            continue
        mm = B.M["markets"][mid]
        px = int(S.rpc("eth_call", [{"to": mm["mp"][2], "data": "0xa035b1fe"}, hex(blk)]), 16)
        rep, sz = rs[mid]
        ld = 6 if mm["mp"][0].lower() == B.BK_USDC else 18
        to_eth = (1 / eth) if ld == 6 else 1.0
        prem_eth += (sz * px / 1e36 - rep) / 10 ** ld * to_eth
        rep_usd += rep / 10 ** ld * (1 if ld == 6 else eth)
    r["premium_eth"], r["repaid_usd"] = prem_eth, rep_usd
    best = max([o for o in outs if "cap" in o], key=lambda o: o["cap"], default=None)
    if not best:
        r["skip"] = "no capacity (" + ";".join(
            f"{o['coll']} book {o['book']}: " + ",".join(sorted({('over_gas' if 'over_gas' in x else 'none' if x.get('none')
                                                                   else 'err') for x in o['routes']})) for o in outs) + ")"
        return r
    gas_eth = (best["gas"] + B.ATLAS_OVERHEAD_GAS) * MAXFEE * 1.1 / 1e18
    B.BID_MARGIN, B.STATE["eth_usd"] = margin, eth       # MRG (20.11): the live formula — max(margin, min profit)
    bid = B.bid_for(best["cap"], gas_eth)
    r.update(coll=best["coll"], cap=best["cap"], n=best["n"], solve_gas=best["gas"], gas_eth=gas_eth, bid=bid,
             route=best["route"], exp_profit_usd=(best["cap"] - bid - gas_eth) * eth)
    if bid <= 0 or r["exp_profit_usd"] < B.MIN_PROFIT_USD - 1e-6:
        r["skip"] = "profit below min"; return r
    wb = win["bid"] if win else 0
    r["we_win"] = bid > wb
    r["our_profit_usd"] = (best["cap"] - bid - gas_eth) * eth if r["we_win"] else 0
    # what a bidder who knew the winner's bid could take with the same capacity (upper bound of a smarter policy)
    r["max_profit_usd"] = max(0.0, (best["cap"] - wb * 1.002 - gas_eth) * eth)
    return r


def main():
    logs, out = sys.argv[1], sys.argv[2]
    margin = float(sys.argv[3]) if len(sys.argv) > 3 else 0.02
    B.SPLITS.update(json.load(open(os.path.join(D, "splits.json"))))
    txs = list(dict.fromkeys(json.loads(x)["transactionHash"] for x in open(logs)))
    with ThreadPoolExecutor(int(os.environ.get("REPLAY_WORKERS", "2"))) as ex:
        rows = list(ex.map(lambda t: _safe(t, margin), txs))
    rows.sort(key=lambda r: r.get("blk", 0))
    json.dump(rows, open(out, "w"))
    for r in rows:
        w_ = r.get("win") or {}
        print(f"{r.get('blk')} win {w_.get('solver', '-')[:10]} {w_.get('bid', 0):8.3f} ETH | "
              + (f"{r['coll']:>5} n={r['n']:2d} cap {r['cap']:8.3f} bid {r['bid']:8.3f} "
                 f"{'WIN' if r.get('we_win') else 'lose' if 'we_win' in r else ''} "
                 f"${r.get('our_profit_usd', 0):,.0f} (max ${r.get('max_profit_usd', 0):,.0f}) {r.get('skip', '')}"
                 if "cap" in r else r.get("skip", r.get("error", ""))), flush=True)


def _safe(t, margin):
    import time
    for i in range(6):                       # free nodes answer 429 under load — back off and retry the round
        try:
            return one(t, margin)
        except Exception as e:
            err = repr(e)[:200]
            if "429" not in err:
                break
            time.sleep(3 * (i + 1))
    return {"tx": t, "error": err}


if __name__ == "__main__":
    main()
