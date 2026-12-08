#!/usr/bin/env python3
"""W1 B1a — how do the small steady backrunners land right behind their target in the same 200-ms block? Read-only.

Input: A1 sample (a1.json: per steady contract ≤ 40 arb txs with block `b`, index `i`, `br` flag, sender `from`).
For every backrun tx (br) of the chosen operators: the whole block (txs + receipts) →
  * block order: is the block sorted by effective tip (inversions between neighbours, deposits excluded)?
  * target = nearest earlier foreign tx that swapped one of the backrun's pools; Δtx, tip(target) vs tip(backrun);
    target `to` (router/aggregator) and type;
  * the operator's other txs in the same block (to = its contract or from = its keys): count, success-with-swap (arb),
    success-without-swap (empty), reverted; their tips and positions → «ladder» (many tip levels) or single shot.
Baseline: RANDOM blocks of the same days → operator txs per block (does it fire without a target?).

usage: b1_backrun.py <a1.json> [per_operator=25] [random_blocks=60]
"""
import collections
import json
import random
import statistics as st
import sys

import d1_common as C

SWAPS = {C.T_SWAP_V3, C.T_SWAP_PCS, C.topic("Swap(address,uint256,uint256,uint256,uint256,address)"),
         C.topic("Swap(address,address,uint256,uint256,uint256,uint256)"),
         C.topic("Swap(bytes32,address,int128,int128,uint160,uint128,int24,uint24)")}
PM = "0x498581ff718922c3f8e6a244956af099b2652b2b"


def tip_of(tx, base):
    if tx.get("type") == "0x7e":
        return None
    gp = int(tx.get("gasPrice", "0x0"), 16)
    if tx.get("maxPriorityFeePerGas") is not None:
        return min(int(tx["maxPriorityFeePerGas"], 16), int(tx["maxFeePerGas"], 16) - base)
    return gp - base


def pools_of(rc):
    out = set()
    for lg in rc["logs"]:
        if lg["topics"] and lg["topics"][0] in SWAPS:
            out.add(lg["topics"][1].lower() if lg["address"].lower() == PM else lg["address"].lower())
    return out


def load_block(rpc, b):
    blk = rpc.call("eth_getBlockByNumber", [hex(b), True])
    rcs = rpc.call("eth_getBlockReceipts", [hex(b)])
    base = int(blk.get("baseFeePerGas", "0x0"), 16)
    rows = []
    for tx, rc in zip(blk["transactions"], rcs):
        rows.append({"i": int(tx["transactionIndex"], 16), "h": tx["hash"], "from": tx["from"].lower(),
                     "to": (tx.get("to") or "").lower(), "tip": tip_of(tx, base), "ok": rc["status"] == "0x1",
                     "pools": pools_of(rc), "sel": tx["input"][:10], "gas": int(rc["gasUsed"], 16)})
    return rows, base


def main():
    a1 = json.load(open(sys.argv[1]))
    per = int(sys.argv[2]) if len(sys.argv) > 2 else 25
    nrand = int(sys.argv[3]) if len(sys.argv) > 3 else 60
    steady, detail = a1["steady"], a1["detail"]
    ops = [c for c, v in steady.items() if v["backrun_share"] >= 0.3]
    ops.sort(key=lambda c: -steady[c]["net_med"])
    rpc = C.Rpc()
    keys = {c: {r["from"].lower() for r in detail[c]} for c in ops}
    random.seed(7)
    agg = collections.defaultdict(lambda: collections.defaultdict(list))
    blocks_seen = []
    inv_all = [0, 0]
    for c in ops:
        evs = [r for r in detail[c] if r.get("br")]
        for r in random.sample(evs, min(per, len(evs))):
            try:
                rows, base = load_block(rpc, r["b"])
            except RuntimeError:
                continue
            blocks_seen.append(r["b"])
            tips = [x["tip"] for x in rows if x["tip"] is not None]
            inv = sum(1 for a, b in zip(tips, tips[1:]) if b > a)
            inv_all[0] += inv
            inv_all[1] += max(1, len(tips) - 1)
            me = next((x for x in rows if x["h"].lower() == r["x"].lower()), None)
            if not me:
                continue
            mine = [x for x in rows if x["to"] == c or x["from"] in keys[c]]
            tgt = None
            for x in reversed(rows[:me["i"]]):
                if x["to"] != c and x["from"] not in keys[c] and x["pools"] & me["pools"]:
                    tgt = x
                    break
            A = agg[c]
            A["n"].append(1)
            A["n_txs_block"].append(len(rows))
            A["mine_in_block"].append(len(mine))
            A["mine_arb"].append(sum(1 for x in mine if x["ok"] and x["pools"]))
            A["mine_empty"].append(sum(1 for x in mine if x["ok"] and not x["pools"]))
            A["mine_rev"].append(sum(1 for x in mine if not x["ok"]))
            A["mine_tip_levels"].append(len({x["tip"] for x in mine}))
            A["keys_in_block"].append(len({x["from"] for x in mine}))
            A["pos_rel"].append(me["i"] / max(1, len(rows)))
            if tgt:
                A["dtx"].append(me["i"] - tgt["i"])
                tt, tb = tgt["tip"] or 0, me["tip"] or 0
                A["tip_rel"].append("eq" if tt == tb else ("b<t" if tb < tt else "b>t"))
                A["tip_ratio"].append(tb / tt if tt else float("inf"))
                A["tgt_to"].append(tgt["to"][:10])
                A["tgt_tip_gwei"].append(tt / 1e9)
                A["bk_tip_gwei"].append(tb / 1e9)
                # who sits between target and backrun, and the next tx after the backrun
                nxt = rows[me["i"] + 1] if me["i"] + 1 < len(rows) else None
                A["next_tip_le_backrun"].append(bool(nxt and nxt["tip"] is not None and nxt["tip"] <= tb))
            else:
                A["dtx"].append(None)
    # baseline: random blocks in the A1 span → operator txs per block
    lo, hi = min(blocks_seen), max(blocks_seen)
    base_cnt = collections.defaultdict(list)
    for b in random.sample(range(lo, hi), nrand):
        try:
            rows, _ = load_block(rpc, b)
        except RuntimeError:
            continue
        for c in ops:
            mine = [x for x in rows if x["to"] == c or x["from"] in keys[c]]
            base_cnt[c].append((len(mine), sum(1 for x in mine if x["ok"] and x["pools"])))

    def p50(v):
        v = [x for x in v if x is not None]
        return st.median(v) if v else None

    print(f"W1 B1a: бэкранеры A1 (backrun ≥ 30%), событий ≤ {per} на оператора, случайных блоков {nrand}")
    print(f"сортировка блоков по tip: инверсий соседей {inv_all[0]} из {inv_all[1]} ({inv_all[0] / max(1, inv_all[1]):.1%})")
    print("оператор | $/сут A1 | соб. | Δtx p50 (цель найдена) | tip бэкрана vs цели eq/b<t/b>t | tip цель/бэкран p50 gwei | "
          "след. tx tip ≤ бэкрана | его tx в блоке p50 (арб/пусто/ревёрт сумм.) | уровней tip | ключей | "
          "в случайном блоке tx p50/среднее, с арбом")
    for c in ops:
        A = agg[c]
        if not A["n"]:
            continue
        rel = collections.Counter(A["tip_rel"])
        found = [d for d in A["dtx"] if d is not None]
        bc = base_cnt.get(c, [])
        print(f"{c[:10]} | {steady[c]['net_med']:.0f} | {len(A['n'])} | {p50(found)} ({len(found)}/{len(A['dtx'])}) | "
              f"{rel['eq']}/{rel['b<t']}/{rel['b>t']} | {p50(A['tgt_tip_gwei']) or 0:.4f}/{p50(A['bk_tip_gwei']) or 0:.4f} | "
              f"{sum(A['next_tip_le_backrun'])}/{len(A['next_tip_le_backrun'])} | {p50(A['mine_in_block'])} "
              f"({sum(A['mine_arb'])}/{sum(A['mine_empty'])}/{sum(A['mine_rev'])}) | {p50(A['mine_tip_levels'])} | "
              f"{p50(A['keys_in_block'])} | {p50([x[0] for x in bc])}/{(sum(x[0] for x in bc) / max(1, len(bc))):.2f}, "
              f"{sum(1 for x in bc if x[1])}/{len(bc)}")
        print(f"    цели (to): {collections.Counter(A['tgt_to']).most_common(4)}; tip бэкран/цель p50 {p50([r for r in A['tip_ratio'] if r != float('inf')])}")
    json.dump({c: {k: v for k, v in A.items()} for c, A in agg.items()}, open("b1a_raw.json", "w"))


if __name__ == "__main__":
    main()
