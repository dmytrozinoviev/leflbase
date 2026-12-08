#!/usr/bin/env python3
"""A1b — оракулы-триггеры Avalanche: кто обновляет цену, как часто, кто отправитель tx (README §3, K1/H10).

Benqi Core — BenqiDualOracle: режим (EDGE_ONLY / CL_ONLY / DUAL), по рынку пара фидов (Edge Chaos Labs, Chainlink).
Aave V3 — источники из A1 (Chainlink OCR2 / Capped-адаптеры). По каждому агрегатору за --hours часов: события
обновления (topic0 любого лога агрегатора), их частота, отправители tx (from) и to — прямой transmit или через
посредника (признак OEV-аукциона: tx не от трансмиттера, в той же tx — ликвидация).

    python a1b_oracles.py --chains ../../../data/chains.json --a1 ../data/a1_census.json --hours 24 \
        --out ../data/a1b_oracles.json > ../data/a1b_oracles.txt
"""
import argparse
import json
import os
import sys
import time
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in ("../../../scripts", "../../hyperevm/scripts", "..", "../hyperevm"):    # локально / Hetzner ~/research/ms/avalanche
    sys.path.insert(0, os.path.join(HERE, _p))
from ms_scan import Chain, S, addr, pad  # noqa: E402
import h1_census as h1  # noqa: E402

BENQI_ORACLE = "0xf81b4c4abf7de8b8fc560d66f0eb70598d8bf15e"
MODES = ["EDGE_ONLY", "CL_ONLY", "DUAL"]
TOPICS = {  # известные topic0 обновлений
    "0xc797025feeeaf2cd924c99e9205acb8ec04d5cad21c41ce637a38fb6dee6016a": "NewTransmission(OCR2)",
    "0x0109fc6f55cf40689f02fbaad7af7fe7bbac8a3d2186600afc7d3e10cac60271": "AnswerUpdated",
    "0x0559884fd3a460db3073b7fc896cc77986f16e378210ded43186175bf646fc5f": "AnswerUpdated(v)",
}


def lrd(c, f):
    r = h1.try_call(c, f, "latestRoundData()")
    if isinstance(r, str) and r.startswith("0x") and len(r) >= 2 + 64 * 5:
        return int(r[2 + 64:2 + 128], 16), int(r[2 + 64 * 3:2 + 64 * 4], 16)
    return None, None


def describe(c, f):
    d = {"addr": f, "description": h1.as_str(h1.try_call(c, f, "description()")),
         "typeAndVersion": h1.as_str(h1.try_call(c, f, "typeAndVersion()")), "code": h1.codesize(c, f)}
    ag = h1.as_addr(h1.try_call(c, f, "aggregator()"))
    d["aggregator"] = ag
    if ag:
        d["agg_tv"] = h1.as_str(h1.try_call(c, ag, "typeAndVersion()"))
    for k in ("owner()", "admin()", "transmitters()", "getTransmitters()"):
        r = h1.try_call(c, ag or f, k)
        if isinstance(r, str) and r.startswith("0x") and len(r) >= 66:
            d[k[:-2]] = h1.as_addr(r) if k in ("owner()", "admin()") else r[:400]
    d["answer"], d["updatedAt"] = lrd(c, f)
    return d


def activity(c, target, lo, hi, nmax=400):
    """Логи target за [lo, hi]: по topic0, отправители tx (from/to) — выборка до nmax tx."""
    logs = []
    win = 2000
    for b in range(lo, hi + 1, win):
        logs += c.rpc("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(min(hi, b + win - 1)), "address": target}],
                      nodes=[u for u, _ in c.log_nodes], tries=8, timeout=60)
    tp = Counter(TOPICS.get(x["topics"][0], x["topics"][0][:10]) for x in logs if x["topics"])
    txs = list(dict.fromkeys(x["transactionHash"] for x in logs))
    frm, to = Counter(), Counter()
    sample = txs[:: max(1, len(txs) // nmax)][:nmax]
    for t in sample:
        tx = c.rpc("eth_getTransactionByHash", [t], nonnull=True)
        frm[tx["from"].lower()] += 1
        to[(tx.get("to") or "").lower()] += 1
    blocks = sorted({int(x["blockNumber"], 16) for x in logs})
    gaps = [b - a for a, b in zip(blocks, blocks[1:])]
    return {"logs": len(logs), "txs": len(txs), "topics": dict(tp), "from": frm.most_common(8), "to": to.most_common(5),
            "sampled": len(sample), "gap_blocks_p50": sorted(gaps)[len(gaps) // 2] if gaps else None}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chains", required=True)
    ap.add_argument("--a1", required=True)
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    cfg = json.load(open(a.chains))["43114"]

    def log(m):
        print(f"[{time.strftime('%H:%M:%S', time.gmtime())}Z] {m}", file=sys.stderr, flush=True)
    c = Chain(43114, cfg, log)
    # AV 08.11: AV_NODES (через запятую) — узлы вызовов вместо drpc/publicnode (общие с пробами ETH/BSC)
    c.call_nodes = os.environ["AV_NODES"].split(",") if os.environ.get("AV_NODES") else [u for u in c.call_nodes if "api.avax.network" in u or "publicnode" in u]
    a1 = json.load(open(a.a1))
    hd = c.head()
    lo = hd - int(a.hours * 3600 / cfg["block_time"])
    res = {"generated": time.strftime("%F %T UTC", time.gmtime()), "head": hd, "from_block": lo, "benqi": {}, "aave": {}}

    mode = h1.try_call(c, BENQI_ORACLE, "oracleMode()")
    res["benqi"]["mode"] = MODES[int(mode, 16)] if isinstance(mode, str) and mode.startswith("0x") else mode
    for k in ("edgeOracle()", "chainlinkOracle()", "owner()", "deviationThreshold()"):
        r = h1.try_call(c, BENQI_ORACLE, k)
        res["benqi"][k[:-2]] = (int(r[:66], 16) / 1e18 if "Threshold" in k else h1.as_addr(r)) if isinstance(r, str) else r
    comp = next(o for o in a1["comp"] if o["comptroller"] == "0x486af39519b4dc9a7fccd318217352830e8ad9b4")
    res["benqi"]["markets"] = []
    acts = {}
    for m in sorted(comp["markets"], key=lambda m: -(m.get("borrows_usd") or 0))[:8]:
        r = h1.try_call(c, BENQI_ORACLE, "getFeeds(address)", pad(m["ctoken"]))
        if not (isinstance(r, str) and r.startswith("0x") and len(r) >= 130):
            continue
        ef, cf = addr(r[:66]), addr("0x" + r[66:130])
        cfgw = h1.try_call(c, BENQI_ORACLE, "assetConfigs(address)", pad(m["ctoken"]))
        st = int(cfgw[2:66], 16) if isinstance(cfgw, str) and cfgw.startswith("0x") else None
        dv = int(cfgw[130:194], 16) / 1e18 if isinstance(cfgw, str) and len(cfgw) >= 194 else None
        row = {"ctoken": m["ctoken"], "sym": m["sym"], "und": m["und_sym"], "borrows_usd": m.get("borrows_usd"),
               "stale_s": st, "dev": dv, "edge": describe(c, ef), "chainlink": describe(c, cf)}
        res["benqi"]["markets"].append(row)
        for side in ("edge", "chainlink"):
            tgt = row[side]["aggregator"] or row[side]["addr"]
            if tgt not in acts and m["und_sym"] in ("AVAX(native)", "USDC", "BTC.b", "USDt", "WETH.e"):
                log(f"активность {side} {m['und_sym']} {tgt}")
                acts[tgt] = activity(c, tgt, lo, hd)
    aave = next(p for p in a1["aave"] if p["pool"] == "0x794a61358d6845594f94dc1db02a252b5b4814ad")
    for r in aave["reserves"]:
        if r["sym"] not in ("WAVAX", "BTC.b", "WETH.e", "sAVAX", "USDC", "USDt"):
            continue
        s = r["source"]
        d = describe(c, s["addr"])
        base = s.get("BASE_TO_USD_AGGREGATOR") or s.get("ASSET_TO_USD_AGGREGATOR")
        if isinstance(base, dict):
            d["base"] = describe(c, base["addr"])
        res["aave"][r["sym"]] = d
        tgt = (d.get("base") or d)["aggregator"] or (d.get("base") or d)["addr"]
        if tgt not in acts:
            log(f"активность aave {r['sym']} {tgt}")
            acts[tgt] = activity(c, tgt, lo, hd)
    res["activity"] = acts
    json.dump(res, open(a.out, "w"), indent=1)

    hrs = a.hours
    print(f"A1b оракулы Avalanche {res['generated']}, блоки {lo:,}…{hd:,} ({hrs:.0f} ч)")
    b = res["benqi"]
    print(f"\nBenqiDualOracle {BENQI_ORACLE}: режим {b['mode']}, edge {b.get('edgeOracle')}, chainlink "
          f"{b.get('chainlinkOracle')}, owner {b.get('owner')}, отклонение по умолчанию {b.get('deviationThreshold')}")
    for m in b["markets"]:
        for side in ("edge", "chainlink"):
            f = m[side]
            tgt = f["aggregator"] or f["addr"]
            ac = acts.get(tgt, {})
            age = res_age = (time.time() - f["updatedAt"]) if f.get("updatedAt") else None
            print(f"  {m['und']:<13} {side:<9} {f['addr'][:10]} «{f['description']}» tv «{f['typeAndVersion']}» "
                  f"агр {str(f['aggregator'])[:10]} «{f.get('agg_tv')}» возраст {age and round(age)} с; stale {m['stale_s']} с "
                  f"dev {m['dev']}; за {hrs:.0f} ч: логов {ac.get('logs')}, tx {ac.get('txs')}, шаг p50 {ac.get('gap_blocks_p50')} бл, "
                  f"from {[(x[:10], n) for x, n in ac.get('from', [])[:4]]} to {[(x[:10], n) for x, n in ac.get('to', [])[:3]]}")
    print("\nAave V3:")
    for sym, d in res["aave"].items():
        x = d.get("base") or d
        tgt = x["aggregator"] or x["addr"]
        ac = acts.get(tgt, {})
        print(f"  {sym:<7} {d['addr'][:10]} «{d['description']}» → {x['addr'][:10]} «{x['description']}» агр «{x.get('agg_tv')}» "
              f"за {hrs:.0f} ч: логов {ac.get('logs')}, tx {ac.get('txs')}, шаг p50 {ac.get('gap_blocks_p50')} бл, "
              f"from {[(y[:10], n) for y, n in ac.get('from', [])[:4]]} to {[(y[:10], n) for y, n in ac.get('to', [])[:3]]}")


if __name__ == "__main__":
    main()
