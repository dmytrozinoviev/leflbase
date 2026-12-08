"""Match a dry-run log (bot.py) with the metacalls on chain: would our max bid have won, and with what margin.

  venv/bin/python scripts/atlas_solver_bot/report.py data/dry_YYYYMMDD_HHMM.jsonl

For every logged auction with a positive capacity: find the metacall whose solverOps carry its userOpHash (EntryPoint
SolverTxResult logs in a window before the auction deadline (≈ auction block + 1000), tx input contains the hash),
read the winning bid (SolverTxResult word1 = bidAmount, word3 = success). Auctions where nothing was liquidatable
are counted only. Matching is by userOpHash: the two parallel auctions of a BTC/ETH feed share it.
"""
import json, os, sys, collections
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sim import rpc

EP = "0x583dcfef0d240dc80753f0f0b26513fee27d9b77"
SOLVER_TX_RESULT = "0x94e79da3"   # topic prefix (ATLAS.md)


def words(h):
    h = h[2:]
    return [int(h[i:i + 64], 16) for i in range(0, len(h), 64)]


def find_metacall(user_op_hash, deadline):
    lo, hi = deadline - 1100, deadline - 900
    logs = rpc("eth_getLogs", [{"address": EP, "fromBlock": hex(lo), "toBlock": hex(hi)}])
    txs = {}
    for l in logs:
        if l["topics"][0].startswith(SOLVER_TX_RESULT):
            txs.setdefault(l["transactionHash"], []).append(l)
    for h, ls in txs.items():
        tx = rpc("eth_getTransactionByHash", [h])
        if user_op_hash[2:].lower() in tx["input"].lower():
            res = []
            for l in ls:
                w = words(l["data"])
                res.append({"solver_to": "0x" + l["topics"][1][-40:], "bid_wei": w[1], "success": bool(w[3])})
            return {"tx": h, "block": int(tx["blockNumber"], 16), "ops": res}
    return None


def main(path):
    L = [json.loads(x) for x in open(path)]
    c = collections.Counter()
    rows = []
    seen = set()
    for r in L:
        if r.get("skip"):
            c["unmapped aggregator"] += 1; continue
        if r["userOpHash"] in seen:
            c["parallel duplicate"] += 1; continue
        seen.add(r["userOpHash"])
        c["mapped auctions"] += 1
        if r.get("t_ready", 9) > 2:
            c["ready > 2 s"] += 1
        if not r.get("cap_weth"):
            c["nothing to liquidate / error"] += 1; continue
        mc = find_metacall(r["userOpHash"], r["deadline"])
        win = max([o for o in (mc or {}).get("ops", []) if o["success"]], key=lambda o: o["bid_wei"], default=None)
        row = {"auction": r["auction_id"][:8], "cap_eth": r["cap_weth"], "max_bid_eth": r["max_bid_eth"],
               "ready_s": r["t_ready"], "metacall": (mc or {}).get("tx"), "winner_bid_eth": win and win["bid_wei"] / 1e18}
        if win:
            row["we_win"] = r["max_bid_eth"] > row["winner_bid_eth"] * 1.002
            row["margin_eth"] = r["max_bid_eth"] - row["winner_bid_eth"] * 1.002
        rows.append(row)
        print(json.dumps(row), flush=True)
    print(dict(c))
    wins = [x for x in rows if x.get("we_win")]
    print(f"with capacity: {len(rows)}, would win: {len(wins)}, "
          f"margin over winner+0.2%: {sum(x['margin_eth'] for x in wins):.4f} ETH")


if __name__ == "__main__":
    main(sys.argv[1])
