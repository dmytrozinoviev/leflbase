#!/usr/bin/env python3
"""A1 (26.10.2026): рынок ликвидаций Aave v3 Base — ончейн, вне движка. Решение «расширять ли le-base под Aave».

Метод — `liquidation_engine_v3/scripts/aave_market_watch.py` (эталон Arbitrum, импортируем его rpc/getLogs/цены),
с подменой констант на Base и тремя добавками, которых на Arbitrum не было:
  • премия по AaveOracle на N (после разлока — по ней шла ликвидация) и на N−1 (как в эталоне);
  • квитанция каждой tx: газ L2 + l1Fee, priority fee (effectiveGasPrice − baseFee), позиция в блоке,
    бид победителя из `SolverTxResult`, разлок SVR (`SecondaryRoundIdUpdated`) внутри tx;
  • контекст открытых (не-Atlas) событий: был ли в том же блоке выше разлок/Atlas-ликвидация (бэкран
    разлока) — это и есть сегмент, который le-base уже берёт на Morpho (BR19b).

Сегменты: atlas = tx.to EntryPoint / селектор metacall / известный солвер (вкл. bypass §2.6 PRECHECK);
oev_bot = самостоятельные OEV-боты; open = остальное.

🔴 Локально, бесплатные узлы (без Alchemy/Ankr). Логи — Tenderly окнами по 1000 блоков, параллельно.

Запуск:
    python3 liquidator_market_analysis/base/aave_v3/scripts/base_aave_market.py --days 365 \
        --json liquidator_market_analysis/base/aave_v3/data/a1_365d.json.gz
"""
import argparse
import gzip
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "../../../../liquidation_engine_v3/scripts"))
sys.path.insert(1, os.path.join(HERE, "../../../../archive/liquidation_engine_v3/scripts"))   # 13.11: эталон в archive/
import aave_market_watch as amw  # noqa: E402
import urllib.request  # noqa: E402

# publicnode/mainnet.base.org отдают 403 на UA «Python-urllib», а эталон читает 403 как rate-limit и спит.
_opener = urllib.request.build_opener()
_opener.addheaders = [("User-Agent", "curl/8.4.0")]
urllib.request.install_opener(_opener)

amw.ENDPOINTS[:] = ["https://base.gateway.tenderly.co", "https://mainnet.base.org",
                    "https://base.drpc.org", "https://1rpc.io/base"]
amw.ARCHIVE_ENDPOINTS[:] = list(amw.ENDPOINTS)
# getLogs: Tenderly — ≤ 1000 блоков (публичный), publicnode — ≤ 50k, но банит 403 на серии запросов (26.10).
amw.LOG_ENDPOINTS[:] = ["https://base.gateway.tenderly.co"]
amw.POOL = "0xA238Dd80C259a72e81d7e4664a9801593F98d1c5"
amw.ORACLE = "0x2cc0fc26ed4563a5ce5e8bdcfe1a2878676ae156"       # PoolAddressesProvider.getPriceOracle() 26.10
amw.ATLAS_ENTRYPOINT = "0x583dcfef0d240dc80753f0f0b26513fee27d9b77"
amw.ATLAS_SOLVERS = {"0xd12810b19b596347a3afac206d3ca65d08594b3f",
                     "0xdd1c219f" ,                            # префикс — сверка ниже по startswith
                     "0x24889147fcdd6e3931f96339c4380ef025067b7f"}  # bypass-солвер (PRECHECK §2.6)
amw.BLOCKS_PER_SEC = 5.0   # 13.11: после Denim (05.11 18:00) блок 0.2 с; было 0.5 (2 с) — окна --days до Denim короче в 10 раз

SOLVER_TX_RESULT = "0x94e79da376f3bc5202c947c2466a329832d3e9af2f4e094a18c160868453273c"
SECONDARY_ROUND = "0x8d530b9ddc4b318d28fdd4c3a21fcfecece54c1a72a824f262985b99afef009b"
WETH = "0x4200000000000000000000000000000000000006"
ZERO = "0x" + "0" * 40


def segment(tx, liquidator):
    if (tx["to"] == amw.ATLAS_ENTRYPOINT or tx["sel"] == amw.ATLAS_SELECTOR
            or any(liquidator.startswith(s) or tx["to"].startswith(s) for s in amw.ATLAS_SOLVERS)):
        return "atlas"
    if liquidator in amw.OEV_BOTS or tx["to"] in amw.OEV_BOTS:
        return "oev_bot"
    return "open"


def block_hdr(block):
    def _f():
        b = amw.rpc("eth_getBlockByNumber", [hex(block), False])
        return {"ts": int(b["timestamp"], 16), "base_fee": int(b.get("baseFeePerGas") or "0x0", 16)}
    return amw._cached(("blk", block), _f)


def receipt(h):
    def _f():
        rc = amw.rpc("eth_getTransactionReceipt", [h])
        bids, unlock = [], []
        for lg in rc["logs"]:
            tp = [t.lower() for t in lg["topics"]]
            if not tp:
                continue
            if tp[0] == SOLVER_TX_RESULT:
                w = [lg["data"][2 + i:2 + i + 64] for i in range(0, len(lg["data"]) - 2, 64)]
                bids.append({"solver": amw._addr(tp[1]), "bid_token": amw._addr(w[0]), "bid_wei": int(w[1], 16),
                             "success": bool(int(w[3], 16))})
            elif tp[0] == SECONDARY_ROUND:
                unlock.append(lg["address"].lower())
        return {"gas_used": int(rc["gasUsed"], 16), "egp": int(rc.get("effectiveGasPrice") or "0x0", 16),
                "l1_fee": int(rc.get("l1Fee") or "0x0", 16), "tx_index": int(rc["transactionIndex"], 16),
                "status": int(rc["status"], 16), "bids": bids, "unlock": unlock, "n_logs": len(rc["logs"])}
    return amw._cached(("rc", h), _f)


def px(asset, block):
    try:
        return amw.oracle_price(asset, block)
    except Exception:                                 # noqa: BLE001 — нет цены ≠ 0
        return None


def enrich(lg):
    t = lg["topics"]
    d = lg["data"][2:]
    coll, debt, user = amw._addr(t[1]), amw._addr(t[2]), amw._addr(t[3])
    debt_amt, coll_amt = int(d[0:64], 16), int(d[64:128], 16)
    liquidator = amw._addr(d[128:192])
    block = int(lg["blockNumber"], 16)
    h = lg["transactionHash"]
    tx = amw.tx_info(h)
    hdr = block_hdr(block)
    rc = receipt(h)
    ev = {"block": block, "tx": h, "log_index": int(lg["logIndex"], 16), "tx_index": rc["tx_index"],
          "borrower": user, "collateral": coll, "debt": debt, "liquidator": liquidator,
          "tx_to": tx["to"], "tx_from": tx["from"], "sel": tx["sel"], "segment": segment(tx, liquidator),
          "ts": hdr["ts"], "coll_symbol": amw.symbol(coll), "debt_symbol": amw.symbol(debt),
          "prio_gwei": round(max(rc["egp"] - hdr["base_fee"], 0) / 1e9, 6),
          "gas_eth": (rc["gas_used"] * rc["egp"] + rc["l1_fee"]) / 1e18,
          "bid_wei": sum(b["bid_wei"] for b in rc["bids"] if b["success"]),
          "n_solver_ops": len(rc["bids"]), "unlock_in_tx": bool(rc["unlock"]), "unlock_aggs": rc["unlock"]}
    try:
        dc, dd = amw.decimals(coll), amw.decimals(debt)
        for tag, b in (("n", block), ("pre", block - 1)):
            pc, pd = px(coll, b), px(debt, b)
            if pc is None or pd is None:
                ev[f"premium_{tag}"] = None
                continue
            c_usd, d_usd = coll_amt / 10 ** dc * pc, debt_amt / 10 ** dd * pd
            ev[f"premium_{tag}"] = round(c_usd - d_usd, 2)
            if tag == "n":
                ev["debt_usd"], ev["coll_usd"] = round(d_usd, 2), round(c_usd, 2)
        ev["eth_usd"] = px(WETH, block)
    except Exception as exc:                          # noqa: BLE001
        ev.update(premium_n=None, premium_pre=None, debt_usd=None, price_error=str(exc)[:120])
    return ev


def par_logs(flt, start, head, step, workers, label):
    wins = [(lo, min(lo + step - 1, head)) for lo in range(start, head + 1, step)]
    out, done = [], [0]

    def _w(w):
        r = amw.get_logs(flt, *w)
        done[0] += 1
        if done[0] % 500 == 0:
            print(f"  {label}: окон {done[0]}/{len(wins)}", file=sys.stderr)
        return r
    with ThreadPoolExecutor(workers) as ex:
        for r in ex.map(_w, wins):
            out += r
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=float, default=90.0)
    ap.add_argument("--to-block", type=int)
    ap.add_argument("--step", type=int, default=1000)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--json", required=True)
    ap.add_argument("--aggs", help="доп. адреса DualAggregator через запятую")
    a = ap.parse_args()

    head = a.to_block or int(amw.rpc("eth_blockNumber", []), 16)
    start = head - int(a.days * 86400 * amw.BLOCKS_PER_SEC)
    print(f"Aave v3 Base, блоки {start}..{head}", file=sys.stderr)
    t0 = time.time()
    logs = par_logs({"address": amw.POOL, "topics": [amw.LIQ_TOPIC]}, start, head, a.step, a.workers, "LiquidationCall")
    print(f"LiquidationCall: {len(logs)} за {time.time() - t0:.0f} с", file=sys.stderr)
    done = [0]

    def _job(lg):
        try:
            return enrich(lg)
        finally:
            done[0] += 1
            if done[0] % 200 == 0:
                print(f"  enrich {done[0]}/{len(logs)}  {time.time() - t0:.0f} с", file=sys.stderr)

    with ThreadPoolExecutor(a.workers) as ex:
        events = list(ex.map(_job, logs))
    events.sort(key=lambda e: (e["block"], e["log_index"]))

    # разлоки SVR — контекст открытого сегмента. publicnode не даёт getLogs без адреса, поэтому адреса
    # DualAggregator берём из разлоков внутри Atlas-tx (+ ручной список через --aggs).
    aggs = sorted({x for e in events for x in e["unlock_aggs"]} | set(a.aggs.split(",") if a.aggs else []))
    # только блоки открытых событий ≥ $1 (и N−1): скан разлоков по всей сети — 16k окон впустую
    ctx_blocks = sorted({e["block"] for e in events if e["segment"] != "atlas" and (e.get("premium_n") or 0) >= 1})
    with ThreadPoolExecutor(a.workers) as ex:
        unl = [x for r in ex.map(lambda b: amw.get_logs({"address": aggs, "topics": [SECONDARY_ROUND]}, b - 1, b),
                                 ctx_blocks if aggs else []) for x in r]
    unlocks = sorted({(int(x["blockNumber"], 16), int(x["transactionIndex"], 16), x["address"].lower()) for x in unl})
    print(f"агрегаторов {len(aggs)}, разлоков {len(unlocks)}, {time.time() - t0:.0f} с", file=sys.stderr)

    by_block = {}
    for b, i, addr in unlocks:
        by_block.setdefault(b, []).append((i, addr))
    atlas_idx = {}
    for e in events:
        if e["segment"] == "atlas":
            atlas_idx.setdefault(e["block"], []).append(e["tx_index"])
    ctx_set = set(ctx_blocks)
    for e in events:
        if e["segment"] == "atlas" or e["block"] not in ctx_set:
            continue
        ub = [i for i, _ in by_block.get(e["block"], []) if i < e["tx_index"]]
        ab = [i for i in atlas_idx.get(e["block"], []) if i < e["tx_index"]]
        e["ctx"] = ("after_atlas" if ab else "after_unlock" if ub else
                    "unlock_prev_block" if by_block.get(e["block"] - 1) else "other")

    op = gzip.open if a.json.endswith(".gz") else open
    with op(a.json, "wt") as f:
        json.dump({"from_block": start, "to_block": head, "drops": amw._drops, "n_unlocks": len(unlocks), "aggs": aggs,
                   "unlock_blocks": sorted(by_block), "events": events}, f)
    print(f"→ {a.json}: {len(events)} событий, дропов {len(amw._drops)}, {time.time() - t0:.0f} с", file=sys.stderr)


if __name__ == "__main__":
    main()
