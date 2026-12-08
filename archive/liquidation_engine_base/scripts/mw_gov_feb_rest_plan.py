#!/usr/bin/env python3
"""MW-REST (18.10.2026) — боевой код на остатке после каждой ликвидации разлока 15.02. Только чтение.

На каждый блок B ∈ [N, N+FOLLOW], где были LiquidateBorrow: книга, пулы v5 (и тики) на архивном B, ликвидированные в B
заёмщики → `moonwell_worker._candidates` → `moonwell_shot.best_plan` в двух режимах: PAIR_BY_PLAN=1 (MW-REST) и 0
(как было: пара по премии оракула, при no_route — следующая). Плюс фильтр пыли SF (`_standing_value`) в обоих.
Наш выстрел (STANDING_ON_LIQ) — в B+1; следующая чужая ликвидация того же заёмщика: +1 — гонка, ≥ +2 — были бы
первыми, нет до N+FOLLOW — остаток лежит. Газ — base fee B + MOONWELL_PRIORITY_GWEI.

    python scripts/mw_gov_feb_rest_plan.py --out probe.jsonl [--block 42194663] [--follow 30]
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mw_gov_feb_replay as fr  # noqa: E402

import config  # noqa: E402
from analysis.moonwell_hf import usd  # noqa: E402
from services.moonwell_book import MoonwellBook  # noqa: E402
from workers import moonwell_shot as shot  # noqa: E402
from workers import moonwell_worker as mw  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--block", type=int, default=42194663)
    ap.add_argument("--follow", type=int, default=30)
    a = ap.parse_args()
    n, t0 = a.block, time.time()
    out = open(a.out, "w")
    b0 = MoonwellBook(fr.caller(n), log=lambda x: None)
    b0.load_markets(n)
    logs = []
    for f in range(n, n + a.follow + 1, 10):
        logs += fr.rpc("eth_getLogs", [{"address": list(b0.markets), "topics": [shot.LIQUIDATE_BORROW_TOPIC],
                                        "fromBlock": hex(f), "toBlock": hex(min(n + a.follow, f + 9))}])
    rows = sorted((shot.parse_liquidate_borrow(l) for l in logs), key=lambda x: (x["block"], x["tx_index"]))
    blocks = collections.defaultdict(set)
    nxt: dict = {}
    by = collections.defaultdict(list)
    for x in rows:
        blocks[x["block"]].add(x["borrower"])
        by[x["borrower"]].append(x["block"])
    for b, bl in by.items():
        for blk in set(bl):
            later = [y for y in bl if y > blk]
            nxt[(b, blk)] = min(later) if later else None
    prio = float(getattr(config, "MOONWELL_PRIORITY_GWEI", 0.01) or 0.01)
    print(f"[rest-plan] N={n} ликвидаций {len(rows)}, блоков {len(blocks)}", flush=True)
    for blk in sorted(blocks):
        bk = MoonwellBook(fr.caller(blk), log=lambda x: None)
        bk.load_markets(blk)
        bk.tick(blk)
        bs = sorted(blocks[blk])
        bk.add(bs)
        bk.refresh(bs, blk)
        fr.load_pools(blk)
        hdr = fr.rpc("eth_getBlockByNumber", [hex(blk), False])
        ts, base_fee = int(hdr["timestamp"], 16), int(hdr.get("baseFeePerGas") or "0x0", 16)
        weth = next((m for m in bk.markets.values() if m.symbol == "WETH"), None)
        kw = {"now": time.time(), "gas_gwei": base_fee / 1e9 + prio, "eth_usd": usd(10 ** 18, weth.price) if weth else 0.0}
        call = fr.caller(blk)
        for b in bs:
            sf = fr.shortfall_chain(call, b)
            rec = {"block": blk, "dn": blk - n, "borrower": b, "sf_usd": None if sf is None else sf / 1e18,
                   "next_dn": None if nxt[(b, blk)] is None else nxt[(b, blk)] - blk}
            for mode in (True, False):
                config.MOONWELL_PAIR_BY_PLAN = mode
                key = "plan" if mode else "oracle"
                cands = mw._candidates(bk, ts=ts + 2, only={b})
                if not cands:
                    rec[key] = {"verdict": "not_candidate"}
                    continue
                c = cands[0]
                pl, pair, err = shot.best_plan(shot.cand_pairs(c), dict(bk.markets), **kw)
                if pl is None:
                    rec[key] = {"verdict": getattr(err, "reason", "no_route"), "n_pairs": len(shot.cand_pairs(c))}
                    continue
                dust = float(pl["est_usd"]) if mode else float(c["pair"].get("gross_usd", 0) or 0)
                rec[key] = {"verdict": "plan", "pair": f"{pair['coll_sym']}/{pair['loan_sym']}", "est_usd": pl["est_usd"],
                            "dust_value": dust, "n_pairs": len(shot.cand_pairs(c))}
            out.write(json.dumps(rec) + "\n")
            out.flush()
        print(f"[rest-plan] N+{blk - n}: {len(bs)} заёмщиков", flush=True)
    out.close()
    print(f"[rest-plan] готово за {time.time() - t0:.0f} с", flush=True)


if __name__ == "__main__":
    sys.exit(main())
