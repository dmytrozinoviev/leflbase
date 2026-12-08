#!/usr/bin/env python3
"""MW-GOV п.5 (18.10.2026) — добор остатка после первой ликвидации на разлоке 15.02.2026 (setFeed cbETH −99.95%). Только чтение.

Реплей п.4 (`mw_gov_feb_replay.py`) считал один выстрел на заёмщика; победители брали позиции повторно (164 ликвидации на 66).
Здесь — сколько стоили повторные (k ≥ 2) и достаёт ли их наш путь:
  1. все LiquidateBorrow на [N, N+FOLLOW] с seizeTokens; оценка: repay по оракулу на N (сторона долга здорова), залог —
     seize × exchangeRate × цена: cbETH — по оракулу N−1 (до setFeed = рынок), прочие — оракул N;
  2. на каждую повторную — разрыв в блоках от предыдущей ликвидации того же заёмщика: 0 — недостижимо, 1 — гонка,
     ≥ 2 — первыми при выстреле в блок после увиденной ликвидации, ≥ 16 — первыми даже с SF раз в 30 с (15 блоков);
  3. фильтр пыли SF (`MOONWELL_STANDING_MIN_USD` по премии ОРАКУЛА): сколько повторных он отрезал бы при рыночной премии ≥ порога;
  4. остаток после последней ликвидации: shortfall и залог по рынку на N+FOLLOW и N+LATE (никто не добрал).

    python scripts/mw_gov_feb_rest.py --out probe.jsonl [--block 42194663] [--follow 30] [--late 150]
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mw_gov_feb_replay as fr  # noqa: E402  (тот же RPC/архив и заглушка kill_switch)

import config  # noqa: E402
from analysis.moonwell_hf import usd  # noqa: E402
from services.moonwell_book import MoonwellBook  # noqa: E402
from workers import moonwell_shot as shot  # noqa: E402


def seize_of(log: dict) -> int:
    data = log["data"]
    return int(data[2 + 64 * 4: 66 + 64 * 4], 16)


def book_at(block: int) -> MoonwellBook:
    b = MoonwellBook(fr.caller(block), log=lambda x: None)
    b.load_markets(block)
    b.tick(block)
    return b


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--block", type=int, default=42194663)
    ap.add_argument("--follow", type=int, default=30)
    ap.add_argument("--late", type=int, default=150)
    a = ap.parse_args()
    n, t0 = a.block, time.time()
    out = open(a.out, "w")
    bn, bp = book_at(n), book_at(n - 1)
    market_px = {m: (bp.markets[m].price if ms.symbol == "cbETH" else ms.price) for m, ms in bn.markets.items()}
    mks = list(bn.markets)
    logs = []
    for f in range(n, n + a.follow + 1, 10):
        logs += fr.rpc("eth_getLogs", [{"address": mks, "topics": [shot.LIQUIDATE_BORROW_TOPIC],
                                        "fromBlock": hex(f), "toBlock": hex(min(n + a.follow, f + 9))}])
    li = bn.liquidation_incentive
    rows = []
    for lg in logs:
        x = shot.parse_liquidate_borrow(lg)
        if x is None:
            continue
        ml, mc = bn.markets[x["m_loan"]], bn.markets[x["m_coll"]]
        coll_raw = seize_of(lg) * mc.exchange_rate // 10 ** 18
        repay_usd = usd(x["repay"], ml.price)
        x.update(dn=x["block"] - n, loan=ml.symbol, coll=mc.symbol, repay_usd=repay_usd,
                 prem_market=usd(coll_raw, market_px[mc.m]) - repay_usd,
                 prem_oracle=usd(coll_raw, mc.price) - repay_usd,
                 nominal=repay_usd * (li / 1e18 - 1))
        rows.append(x)
    rows.sort(key=lambda x: (x["block"], x["tx_index"]))
    by = collections.defaultdict(list)
    for x in rows:
        by[x["borrower"]].append(x)
    min_sf = float(getattr(config, "MOONWELL_STANDING_MIN_USD", 5.0))
    for b, xs in by.items():
        for k, x in enumerate(xs):
            x["k"] = k + 1
            x["gap"] = None if k == 0 else x["block"] - xs[k - 1]["block"]
            x["dust_cut"] = k > 0 and x["prem_oracle"] < min_sf <= x["prem_market"]
            out.write(json.dumps({"kind": "liq", **x}) + "\n")
    print(f"[rest] N={n} ликвидаций {len(rows)}, заёмщиков {len(by)}", flush=True)

    for lag in (a.follow, a.late):
        bk = book_at(n + lag)
        bs = list(by)
        bk.add(bs)
        bk.refresh(bs, n + lag)
        call = fr.caller(n + lag)
        for b in bs:
            sf = fr.shortfall_chain(call, b)
            acc = bk.accounts.get(b)
            coll = {}
            if acc is not None:
                for m, bal in acc.m_balance.items():
                    if bal and m in bk.markets:
                        ms = bk.markets[m]
                        coll[ms.symbol] = usd(bal * ms.exchange_rate // 10 ** 18, market_px.get(m, ms.price))
            debt = sum(usd(v, bk.markets[m].price) for m, v in (acc.borrow.items() if acc else ()) if m in bk.markets)
            out.write(json.dumps({"kind": "rest", "lag": lag, "borrower": b, "sf_usd": None if sf is None else sf / 1e18,
                                  "coll_market": coll, "debt_usd": debt}) + "\n")
        print(f"[rest] остаток на N+{lag} прочитан", flush=True)
    out.close()
    print(f"[rest] готово за {time.time() - t0:.0f} с", flush=True)


if __name__ == "__main__":
    sys.exit(main())
