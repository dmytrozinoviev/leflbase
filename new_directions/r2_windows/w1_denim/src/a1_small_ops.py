#!/usr/bin/env python3
"""A1 (15.11.2026): who are the steady small atomic-arb operators on Base after Denim and what would we need to do the same.

Input: S8 daily dirs (~/research/data/w1_s8/<day>/contracts_base.json, txs_base.jsonl.gz, prices_base.json), days 06.11..14.11.
Steady = net > $10/day on ≥ 5 of the 9 days (S8 estimate: 5% block sample ×20).
Per steady contract: up to N sampled arb tx → receipt + tx: DEX types, pools, hops, tokens, flash events, gas, tip, position,
backrun flag, profit $; plus keys (senders) and their ETH, and the contract's own balances of the tokens it trades
(= the inventory it works with; flash-only operators keep ~0).

usage: a1_small_ops.py <s8_data_root> <out_dir> [per_contract=40]
"""
import collections
import gzip
import json
import os
import statistics as st
import sys
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import s8_daily as S  # noqa: E402

DAYS = [f"2026-11-{d:02d}" for d in range(6, 15)]
FLASH = {
    "0x0d7d75e01ab95780d3cd1c8ec0dd6c2ce19e3a20427eec8bf53283b6fb8e95f0": "balancer_flash",
    "0xbdbdb71d7860376ba52b25a5028beea23581364a40522f6bcfb86bb1f2dca633": "v3_flash",
    "0xefefaba5e921573100900a3ad9cf29f222d995fb3b6045797eaea7521bd8d6f0": "aave_flash",
    "0xc76f1b4fe4396ac07a9fa55a415d4ca430e72651d37d3401f3bed7cb13fc4f12": "morpho_flash",
}
SEL_BAL = "0x70a08231"
SEL_SYM = "0x95d89b41"


def h2i(x):
    return int(x, 16) if isinstance(x, str) and x.startswith("0x") else int(x or 0)


def main():
    root, out = sys.argv[1], sys.argv[2]
    per = int(sys.argv[3]) if len(sys.argv) > 3 else 40
    os.makedirs(out, exist_ok=True)
    rpc = S.Rpc(S.CHAINS["base"]["rpc"])

    # 1. steady contracts
    per_c = collections.defaultdict(dict)
    for d in DAYS:
        for a, x in json.load(open(f"{root}/{d}/contracts_base.json")).items():
            per_c[a][d] = x
    steady = {}
    for a, m in per_c.items():
        nets = [m[d]["net"] if d in m else 0.0 for d in DAYS]
        if sum(v > 10 for v in nets) >= 5:
            steady[a] = {"net_med": st.median(nets), "nets": nets, "pos": sum(v > 10 for v in nets),
                         "gross_med": st.median(m[d]["gross"] if d in m else 0.0 for d in DAYS),
                         "keys": st.median(x["keys"] for x in m.values()),
                         "arb_day": st.median(x["n_arb"] for x in m.values()),
                         "rev_day": st.median(x["n_rev"] for x in m.values())}
    print(f"steady contracts: {len(steady)}", file=sys.stderr)

    # 2. sampled arb rows + all their tx rows (reverts/empties too, for gas and keys)
    rows = collections.defaultdict(list)
    allrows = collections.defaultdict(list)
    px = {}
    for d in DAYS:
        px.update({k: v for k, v in json.load(open(f"{root}/{d}/prices_base.json")).items() if v})
        for line in gzip.open(f"{root}/{d}/txs_base.jsonl.gz", "rt"):
            if not any(a in line for a in steady):
                continue
            r = json.loads(line)
            if r["t"] in steady:
                allrows[r["t"]].append(r)
                if r["k"] == "arb" and "x" in r:
                    rows[r["t"]].append(r)

    def one(r):
        rc = rpc("eth_getTransactionReceipt", [r["x"]])
        tx = rpc("eth_getTransactionByHash", [r["x"]])
        if not rc or not tx:
            return None
        kinds, pools, flash, toks = collections.Counter(), set(), set(), set()
        for lg in rc["logs"]:
            tp = lg["topics"]
            if not tp:
                continue
            if tp[0] in S.SWAPS:
                k = S.SWAPS[tp[0]]
                kinds[k] += 1
                pools.add(tp[1].lower() if k in S.POOL_IN_TOPIC else lg["address"].lower())
            elif tp[0] in FLASH:
                flash.add(FLASH[tp[0]])
            elif tp[0] == S.TRANSFER and len(tp) == 3:
                toks.add(lg["address"].lower())
        prof = [S.usd(px, t, v) for t, v in r.get("d", {}).items()]
        return {"x": r["x"], "b": r["b"], "i": r["i"], "from": r["f"], "kinds": dict(kinds), "pools": sorted(pools),
                "toks": sorted(toks), "flash": sorted(flash), "gas_used": h2i(rc["gasUsed"]), "gas_limit": h2i(tx["gas"]),
                "cost_eth": int(r["g"]) / 1e18, "tip_gwei": r["pf"], "br": r.get("br"), "hops": r["h"],
                "profit_usd": sum(p for p in prof if p is not None) if any(p is not None for p in prof) else None,
                "input_len": (len(tx["input"]) - 2) // 2}

    det = {}
    with ThreadPoolExecutor(8) as ex:
        for a in steady:
            sm = rows[a][:: max(1, len(rows[a]) // per)][:per]
            det[a] = [x for x in ex.map(one, sm) if x]
            print(f"{a[:10]} sampled {len(det[a])}/{len(rows[a])}", file=sys.stderr)

    # 3. capital: contract balances of its traded tokens + keys' ETH (latest)
    def bal(tok, who):
        r = rpc("eth_call", [{"to": tok, "data": SEL_BAL + who[2:].rjust(64, "0")}, "latest"])
        return h2i(r) if r and r != "0x" else 0

    rep = {}
    for a, info in sorted(steady.items(), key=lambda kv: -kv[1]["net_med"]):
        ds = det[a]
        tokc = collections.Counter(t for x in ds for t in x["toks"])
        inv = 0.0
        inv_rows = []
        for t, _ in tokc.most_common(8):
            v = S.usd(px, t, bal(t, a))
            if v:
                inv += v
                inv_rows.append(((px.get(t) or {}).get("sym"), round(v)))
        eth_c = h2i(rpc("eth_getBalance", [a, "latest"]) or "0x0") / 1e18
        keys = collections.Counter(r["f"] for r in allrows[a])
        eth_keys = [h2i(rpc("eth_getBalance", [k, "latest"]) or "0x0") / 1e18 for k, _ in keys.most_common(5)]
        weth_p = px[S.CHAINS["base"]["weth"]]["p"]
        dexes = collections.Counter(k for x in ds for k in x["kinds"])
        thin = sum(1 for x in ds for t in x["toks"] if (px.get(t) or {}).get("liq") is not None
                   and (px[t]["liq"] or 0) < 1_000_000) / max(1, sum(len(x["toks"]) for x in ds))
        code = rpc("eth_getCode", [a, "latest"]) or "0x"
        rep[a] = {**{k: v for k, v in info.items() if k != "nets"}, "nets": [round(v) for v in info["nets"]],
                  "sampled": len(ds), "dex_mix": dict(dexes),
                  "hops_p50": st.median(x["hops"] for x in ds) if ds else None,
                  "pools_unique": len({p for x in ds for p in x["pools"]}),
                  "top_tokens": [((px.get(t) or {}).get("sym") or t[:10]) for t, _ in tokc.most_common(6)],
                  "thin_token_share": round(thin, 2),
                  "flash_share": round(sum(1 for x in ds if x["flash"]) / max(1, len(ds)), 2),
                  "gas_used_p50": st.median(x["gas_used"] for x in ds) if ds else None,
                  "cost_usd_p50": round(st.median(x["cost_eth"] for x in ds) * weth_p, 4) if ds else None,
                  "tip_gwei_p50": st.median(x["tip_gwei"] for x in ds) if ds else None,
                  "idx_p50": st.median(x["i"] for x in ds) if ds else None,
                  "backrun_share": round(sum(1 for x in ds if x["br"]) / max(1, len(ds)), 2),
                  "profit_usd_p50": round(st.median([x["profit_usd"] for x in ds if x["profit_usd"] is not None] or [0]), 4),
                  "profit_usd_max": round(max([x["profit_usd"] for x in ds if x["profit_usd"] is not None] or [0]), 2),
                  "input_len_p50": st.median(x["input_len"] for x in ds) if ds else None,
                  "contract_code_bytes": (len(code) - 2) // 2,
                  "inventory_usd": round(inv), "inventory": inv_rows, "contract_eth": round(eth_c, 4),
                  "keys_seen": len(keys), "keys_eth_top5": [round(v, 4) for v in eth_keys],
                  "tx_rows": len(allrows[a]),
                  "rev_share_rows": round(sum(1 for r in allrows[a] if r["s"] == 0) / max(1, len(allrows[a])), 2)}
    json.dump({"steady": rep, "detail": det}, open(f"{out}/a1.json", "w"), indent=1)

    hdr = ("contract   net$/d pos  gross keys arb/d  rev/d | dex mix                  hops pools thin flash gas    "
           "cost$  tip   idx br   p50$/tx  inv$     keysETH")
    print(hdr)
    for a, x in rep.items():
        mix = ",".join(f"{k}{v}" for k, v in sorted(x["dex_mix"].items(), key=lambda kv: -kv[1]))[:24]
        print(f"{a[:10]} {x['net_med']:6.0f} {x['pos']}/9 {x['gross_med']:6.0f} {x['keys']:4.0f} {x['arb_day']:5.0f} "
              f"{x['rev_day']:6.0f} | {mix:24s} {x['hops_p50'] or 0:4.0f} {x['pools_unique']:5d} {x['thin_token_share']:4.0%} "
              f"{x['flash_share']:4.0%} {x['gas_used_p50'] or 0:7.0f} {x['cost_usd_p50'] or 0:6.3f} {x['tip_gwei_p50'] or 0:5.3f} "
              f"{x['idx_p50'] or 0:4.0f} {x['backrun_share']:4.0%} {x['profit_usd_p50']:7.3f} {x['inventory_usd']:7d} "
              f"{sum(x['keys_eth_top5']):.4f}  {x['top_tokens'][:4]}")


if __name__ == "__main__":
    main()
