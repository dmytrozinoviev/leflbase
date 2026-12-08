#!/usr/bin/env python3
"""MW-CRASH (14.10.2026) — стресс-тест книги Moonwell: что станет ликвидным при падении ETH/BTC/альтов и через какой
класс фида придёт цена (docs/2026-10_MOONWELL/2026-10-14_MW_CRASH.md).

Вопрос владельца: урезанный MW-L следит только за OCR2-обёртками (альты); WETH/cbBTC/cbXRP — Dual-обёртки, LST/LBTC —
композиты на сыром Dual. Сколько денег в крах приходит через каждый класс и сколько их съедают кэш рынка и флеш?

Только чтение, бесплатные узлы. Один блок B: рынки → посев из снимка курсора воркера (data/moonwell_state.json.gz)
→ refresh всех живых → классы фидов (MoonwellFeeds.resolve) → флеш Morpho (balanceOf underlying у Morpho Blue).
Шоки — подмена цены рынка в той же целочисленной модели, что принята L2 (analysis/moonwell_hf.py):
  majors — ETH-группа и BTC-группа −d; all — плюс альты −min(1.5·d, 80%); стейблы без изменений.
По каждой позиции, впервые получившей shortfall: лучшая пара (долг, залог) по премии первого выстрела
(close factor → залог → кэш, как MoonwellLiquidatorV1._size), «спрос» той же пары без кэша, флеш долга,
платный путь (ликвидатору 30% излишка) для залога на обёртке.

    python scripts/mw_crash_stress.py --out probe.jsonl [--state data/moonwell_state.json.gz] [--block N]
"""
import argparse
import json
import os
import sys
import time
from dataclasses import replace

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from analysis.moonwell_hf import liquidation_quote, liquidity, seize_tokens  # noqa: E402
from services.moonwell_book import MoonwellBook, _addr_arg, _sel, _u, rpc_caller  # noqa: E402
from services.moonwell_feeds import MoonwellFeeds  # noqa: E402

NODES = ["https://mainnet.base.org", "https://base.drpc.org", "https://base-mainnet.public.blastapi.io"]
MORPHO = "0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb"
ETH = {"WETH", "cbETH", "wstETH", "rETH", "weETH", "wrsETH"}
BTC = {"cbBTC", "LBTC", "tBTC"}
STABLE = {"USDC", "USDbC", "EURC", "DAI", "USDS"}
DROPS = [5, 10, 15, 20, 30, 40]
EXP = 10 ** 18
BIG = 10 ** 40


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def group(sym):
    return "eth" if sym in ETH else "btc" if sym in BTC else "stable" if sym in STABLE else "alt"


def shocked_prices(book, scen, d):
    out = {}
    for m, mk in book.markets.items():
        g = group(mk.symbol)
        if g in ("eth", "btc"):
            k = d
        elif g == "alt" and scen == "all":
            k = min(1.5 * d, 80)
        else:
            continue
        out[m] = mk.price * int(round((100 - k) * 100)) // 10000
    return out


def best_pair(book, acc, prices, flash, klass):
    """Пара (долг, залог) с максимальной премией первого выстрела при ценах шока."""
    best = None
    li, cf = book.liquidation_incentive, book.close_factor
    for ml in acc.borrow:
        mkl = book.markets[ml]
        pl = prices.get(ml, mkl.price)
        for mc in acc.m_balance:
            mkc = book.markets[mc]
            if mkc.cf == 0 and mc != ml:
                pass                                   # залог без CF всё равно изымается — Compound не запрещает
            pc = prices.get(mc, mkc.price)
            q = liquidation_quote(acc, mkl, mkc, close_factor=cf, liquidation_incentive=li, prices=prices)
            qd = liquidation_quote(acc, mkl, replace(mkc, cash=BIG), close_factor=cf, liquidation_incentive=li,
                                   prices=prices)
            rep_usd = q["repay"] * pl / 1e36
            prem = q["redeem"] * pc / 1e36 - rep_usd
            rep_d = qd["repay"] * pl / 1e36
            prem_d = qd["redeem"] * pc / 1e36 - rep_d
            # платный путь: изымается полный seize, ликвидатору — погашение + 30% излишка по ценам Chainlink
            s_full = seize_tokens(qd["repay"], mkl, mkc, li, prices)
            paid = 0.3 * (s_full * mkc.exchange_rate // EXP * pc / 1e36 - rep_d) if klass.get(mc, "").endswith(
                "wrapper") else 0.0
            row = {"loan": mkl.symbol, "coll": mkc.symbol, "coll_class": klass.get(mc, "unknown"),
                   "repay_usd": round(rep_usd, 2), "prem_usd": round(prem, 2), "limit": q["limit"],
                   "repay_demand_usd": round(rep_d, 2), "prem_demand_usd": round(prem_d, 2),
                   "redeem_demand": qd["redeem"], "coll_m": mc, "loan_m": ml,
                   "flash_ok": flash.get(ml, 0) >= qd["repay"], "paid_usd": round(max(0.0, paid), 2)}
            if best is None or (row["prem_demand_usd"], row["prem_usd"]) > (best["prem_demand_usd"], best["prem_usd"]):
                best = row
    return best


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--state", default="data/moonwell_state.json.gz")
    ap.add_argument("--block", type=int, default=0)
    a = ap.parse_args()
    out = open(a.out, "w")

    def emit(row):
        out.write(json.dumps(row, separators=(",", ":")) + "\n")
        out.flush()

    call = rpc_caller(NODES, gap=0.05)
    if a.block:
        B = a.block
    else:
        mc_block = _u(call("0xca11bde05977b3631167028862be2a173976ca11", _sel("getBlockNumber()"), "latest"))
        B = mc_block - 10
    t0 = time.time()
    book = MoonwellBook(call, log=log)
    n_mk = book.load_markets(B)
    live, dead, snap = book.seed_compact(a.state)
    log(f"блок {B}: рынков {n_mk}, посев {live} живых / {dead} мёртвых (снимок {snap})")
    n = book.refresh(list(book.accounts), B)
    log(f"refresh {n} за {time.time() - t0:.1f} с")
    feeds = MoonwellFeeds(call, log=log)
    cnt = feeds.resolve(book.markets, book.feeds, B)
    klass = {m: fi.klass for m, fi in feeds.by_market.items()}
    log(f"классы фидов {cnt}")
    unds = [(m, mk.underlying) for m, mk in book.markets.items() if mk.underlying]
    r = book._mc([(u, _sel("balanceOf(address)") + _addr_arg(MORPHO)) for _, u in unds], B)
    flash = {m: (_u(x) or 0) for (m, _), x in zip(unds, r)}

    markets = []
    for m, mk in book.markets.items():
        markets.append({"m": m, "sym": mk.symbol, "group": group(mk.symbol), "class": klass.get(m, "unknown"),
                        "price": mk.price / 10 ** (36 - mk.decimals),
                        "cash_usd": round(mk.cash * mk.price / 1e36, 0),
                        "flash_usd": round(flash.get(m, 0) * mk.price / 1e36, 0),
                        "borrows_usd": round(mk.total_borrows * mk.price / 1e36, 0), "cf": mk.cf / 1e18})
    emit({"kind": "meta", "block": B, "markets": markets, "accounts": n, "dead": dead,
          "close_factor": book.close_factor / 1e18, "li": book.liquidation_incentive / 1e18, "classes": cnt})

    base = {}
    for addr, acc in book.accounts.items():
        if not acc.borrow:
            continue
        try:
            base[addr] = liquidity(acc, book.markets)[1]
        except ValueError:
            continue
    under = [x for x, sf in base.items() if sf > 0]
    emit({"kind": "baseline", "with_debt": len(base), "underwater": len(under),
          "underwater_debt_usd": round(sum(book.debt_usd(x) for x in under), 0)})
    log(f"с долгом {len(base)}, уже в shortfall {len(under)}")

    for scen in ("majors", "all"):
        for d in DROPS:
            prices = shocked_prices(book, scen, d)
            rows = []
            for addr, sf0 in base.items():
                if sf0 > 0:
                    continue
                acc = book.accounts[addr]
                try:
                    sf = liquidity(acc, book.markets, prices=prices)[1]
                except ValueError:
                    continue
                if sf == 0:
                    continue
                bp = best_pair(book, acc, prices, flash, klass)
                if not bp:
                    continue
                bp["a"] = addr
                bp["debt_usd"] = round(sum(b * prices.get(m, book.markets[m].price) / 1e36
                                           for m, b in acc.borrow.items()), 2)
                rows.append(bp)
            emit({"kind": "scenario", "scen": scen, "drop": d, "rows": rows})
            log(f"{scen} −{d}%: новых ликвидных {len(rows)}, премия спроса ${sum(x['prem_demand_usd'] for x in rows):,.0f}")
    emit({"kind": "done", "sec": round(time.time() - t0, 1)})


if __name__ == "__main__":
    main()
