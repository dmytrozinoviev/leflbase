#!/usr/bin/env python3
"""MW-GOV п.4 (18.10.2026) — взял бы наш реактивный путь Moonwell разлок 15.02.2026 (setFeed cbETH −99.95%)? Реплей, только чтение.

Событие: предложение TemporalGovernor (очередь 42151384) исполнено в блоке N = 42194663, setFeed×14; у cbETH новый фид дал
цену −99.95% → 163 ликвидации ≈ $185k (по оракулу) на +1…+28 блоков, ботами 0x4de9…/0xf4cd…/0x1d76…

На каждого заёмщика, ликвидированного в [N, N+FOLLOW]:
  1. shortfall Comptroller на N−1 и N (ончейн getAccountLiquidity): переход 0 → >0 в N = виден тиком воркера на N;
  2. книга на N (рынки, цены, CF после исполнения) → `moonwell_worker._candidates` (тот же отбор, что реактивный путь,
     ts = ts(N)+2) → пара, квота контракта (limit: close factor / залог / кэш), премия по оракулу;
  3. `moonwell_shot.plan` боевым кодом на состоянии пулов v5 (и тиках, MORPHO_V5_TICK_MODEL прода) на архивном блоке N:
     маршрут свопа залога → est_usd по рынку или NoRoute (no_route / no_profit_route / zero_size);
  4. против победителей: первый чужой LiquidateBorrow заёмщика (блок − N, txIndex). Наша tx — не раньше N+1 (тик видит
     запечатанный N), «гонка» — победитель в N+1, «успели бы первыми» — победитель ≥ N+2, «поздно» — в N.
  5. каскад (BR9d consume_legs): планы по убыванию оценки, каждый — на пулах после ног предыдущих и с кэшем рынка
     залога за вычетом выкупленного; два прохода — все кандидаты и только «первыми» (победитель ≥ N+2).
Ограничения: контракта V1 в
феврале не было — предпроверка = ончейн shortfall; газ — base fee блока N + ставка MOONWELL_PRIORITY (нет — 0.01 gwei).
Сбой RPC — третий исход (`rpc_fail`), не вердикт.

    python scripts/mw_gov_feb_replay.py --out probe.jsonl [--block 42194663] [--follow 30]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import types
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.getcwd())                     # раннер прода: cd /opt/le-base
_ks = types.ModuleType("core.kill_switch")          # как mw_l4_replay: стенду нужен только KILL_EVENT
_ks.KILL_EVENT = threading.Event()
sys.modules.setdefault("core.kill_switch", _ks)

from eth_abi import decode, encode  # noqa: E402
from eth_utils import keccak  # noqa: E402

import config  # noqa: E402
from analysis.moonwell_hf import usd  # noqa: E402
from dataclasses import replace  # noqa: E402

from core.adapters import morpho_v5_router as router  # noqa: E402
from core.adapters.v5_pools import V5_POOLS  # noqa: E402
from services import v5_pool_state as ps  # noqa: E402
from services.moonwell_book import COMPTROLLER, MULTICALL3, MoonwellBook, S_LIQUIDITY, _addr_arg  # noqa: E402
from workers import moonwell_gov as gov  # noqa: E402
from workers import moonwell_shot as shot  # noqa: E402
from workers import moonwell_worker as mw  # noqa: E402

ARCH = ["https://base.gateway.tenderly.co", "https://gateway.tenderly.co/public/base",
        "https://base-mainnet.public.blastapi.io", "https://base.drpc.org"]
S_AGG3 = keccak(text="aggregate3((address,bool,bytes)[])")[:4]


def rpc(method, params, tries=10):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    last = None
    for k in range(tries):
        url = ARCH[k % len(ARCH)]
        try:
            req = urllib.request.Request(url, body, {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
            d = json.loads(urllib.request.urlopen(req, timeout=40).read())
            if d.get("result") is not None:
                return d["result"]
            last = str(d.get("error"))[:160]
        except Exception as e:  # noqa: BLE001
            last = str(e)[:160]
        time.sleep(min(10, 0.7 * (k + 1)))
    raise RuntimeError(f"{method}: {last}")


def caller(block):
    """eth_call на архивном блоке; реверт — сразу ValueError (книга считает «не прочитано»)."""
    def call(to, data, _b=None, *_a, **_k):
        body = [{"to": to, "data": "0x" + bytes(data).hex()}, hex(block)]
        for k in range(len(ARCH) * 3):
            url = ARCH[k % len(ARCH)]
            try:
                req = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                                                              "params": body}).encode(),
                                             {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
                d = json.loads(urllib.request.urlopen(req, timeout=40).read())
                if d.get("result") is not None:
                    return bytes.fromhex(d["result"][2:])
                msg = str((d.get("error") or {}).get("message", d.get("error"))).lower()
                if "revert" in msg or "execution" in msg:
                    raise ValueError(f"revert: {msg[:80]}")
            except ValueError:
                raise
            except Exception:  # noqa: BLE001
                pass
            time.sleep(min(8, 0.5 * (k + 1)))
        raise RuntimeError(f"eth_call {to} @ {block}")
    return call


def agg3(call):
    def run(calls):
        data = S_AGG3 + encode(["(address,bool,bytes)[]"], [[(str(t), bool(f), bytes(d)) for t, f, d in calls]])
        return decode(["(bool,bytes)[]"], call(MULTICALL3, data))[0]
    return run


def load_pools(block) -> tuple[int, int]:
    """Состояние пулов v5 (и тики) на блоке N → в кэш v5_pool_state, как его держит воркер прода."""
    run = agg3(caller(block))
    calls = ps._calls()
    res = []
    for i in range(0, len(calls), 200):
        res += list(run([(c[0], c[1], c[2]) for c in calls[i:i + 200]]))
    now = time.time()
    states = ps.parse_results(res, now)
    for p, st in states.items():
        ps.set_state(p, st)
    nt = 0
    if ps.tick_mode() == "on":
        ticks = ps.read_ticks(run, states, now)
        for p, tk in ticks.items():
            ps.set_ticks(p, tk)
        nt = len(ticks)
    return len(states), nt


def shortfall_chain(call, borrower) -> int | None:
    try:
        r = call(COMPTROLLER, S_LIQUIDITY + _addr_arg(borrower))
        return int.from_bytes(r[64:96], "big")
    except Exception:  # noqa: BLE001
        return None


def cascade(book, cands: list, *, gas_gwei: float, eth_usd: float) -> list[dict]:
    """Выстрелы один за другим в одном блоке: пулы — наложение после ног предыдущих, кэш залога — минус redeem."""
    overlay: dict = {}
    get_ticks = ps.get_ticks if ps.tick_mode() == "on" else None
    markets = dict(book.markets)
    out = []
    for c in cands:
        acc = book.accounts[c["borrower"]]
        ranked = shot.rank_pairs(acc, markets, close_factor=book.close_factor,
                                 liquidation_incentive=book.liquidation_incentive, ts=c["ts"])
        row = {"borrower": c["borrower"], "est_alone": c["est"]}
        pair = next((r for r in ranked if r["m_loan"] == c["pair"]["m_loan"] and r["m_coll"] == c["pair"]["m_coll"]), None)
        if pair is None:
            row.update(est=0.0, why="кэш залога выбран")
            out.append(row)
            continue
        try:
            pl = shot.plan(pair, markets, get_state=router.overlaid(ps.get_state, overlay), get_ticks=get_ticks,
                           now=time.time(), gas_gwei=gas_gwei, eth_usd=eth_usd)
        except shot.NoRoute as e:
            row.update(est=0.0, why=e.reason)
            out.append(row)
            continue
        router.consume_legs(pl["legs"], ps.get_state, time.time(), get_ticks, overlay)
        mc = markets[pair["m_coll"]]
        markets[mc.m] = replace(mc, cash=max(0, mc.cash - int(pl["redeem"])))
        row.update(est=pl["est_usd"])
        out.append(row)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--block", type=int, default=42194663)
    ap.add_argument("--follow", type=int, default=30)
    a = ap.parse_args()
    n = a.block
    t0 = time.time()
    out = open(a.out, "w")
    blk = rpc("eth_getBlockByNumber", [hex(n), False])
    ts_n, base_fee = int(blk["timestamp"], 16), int(blk.get("baseFeePerGas") or "0x0", 16)
    ex = rpc("eth_getLogs", [{"address": gov.GOVERNOR, "topics": [gov.EV_EXEC], "fromBlock": hex(n), "toBlock": hex(n)}])
    exec_tx = ex[0]["transactionHash"].lower() if ex else ""
    exec_idx = int(ex[0]["transactionIndex"], 16) if ex else -1
    print(f"[feb] N={n} exec tx {exec_tx[:12]} #{exec_idx} calls={len(ex)} base_fee={base_fee / 1e9:.4f} gwei", flush=True)

    book_n = MoonwellBook(caller(n), log=lambda x: None)
    book_n.load_markets(n)
    book_n.tick(n)
    mks = list(book_n.markets)
    liqs = []
    for f in range(n, n + a.follow + 1, 10):
        liqs += rpc("eth_getLogs", [{"address": mks, "topics": [shot.LIQUIDATE_BORROW_TOPIC],
                                     "fromBlock": hex(f), "toBlock": hex(min(n + a.follow, f + 9))}])
    rows = sorted((shot.parse_liquidate_borrow(l) for l in liqs), key=lambda x: (x["block"], x["tx_index"]))
    first: dict = {}
    for x in rows:
        first.setdefault(x["borrower"], x)
    print(f"[feb] ликвидаций {len(rows)}, заёмщиков {len(first)}", flush=True)

    np_, nt = load_pools(n)
    print(f"[feb] пулы v5 на N: {np_}/{len(V5_POOLS)}, тики {nt} (tick_model={ps.tick_mode()})", flush=True)

    borrowers = list(first)
    book_n.add(borrowers)
    book_n.refresh(borrowers, n)
    call_prev = caller(n - 1)
    weth = next((m for m in book_n.markets.values() if m.symbol == "WETH"), None)
    eth_usd = usd(10 ** 18, weth.price) if weth else 0.0
    prio = float(getattr(config, "MOONWELL_PRIORITY_GWEI", 0.01) or 0.01)
    gas_gwei = base_fee / 1e9 + prio
    cands = {c["borrower"]: c for c in mw._candidates(book_n, ts=ts_n + 2, only=set(borrowers))}
    plans = []
    for b in borrowers:
        w = first[b]
        sf_prev = shortfall_chain(call_prev, b)
        sf_n = shortfall_chain(caller(n), b)
        mine = [x for x in rows if x["borrower"] == b]
        rec = {"borrower": b, "winner": w["liquidator"], "w_dn": w["block"] - n, "w_idx": w["tx_index"],
               "w_tx_is_exec": w["tx"] == exec_tx, "n_liqs": len(mine),
               "sf_prev_usd": None if sf_prev is None else sf_prev / 1e18,
               "sf_n_usd": None if sf_n is None else sf_n / 1e18,
               "liq_in_n": any(x["block"] == n for x in mine)}
        c = cands.get(b)
        if sf_prev is None or sf_n is None:
            rec["verdict"] = "rpc_fail"
        elif c is None:
            rec["verdict"] = "not_candidate"
            try:
                rec["hf_book"] = book_n.hf_of(b)
            except Exception as e:  # noqa: BLE001
                rec["hf_book"] = f"{type(e).__name__}"
        else:
            pair = c["pair"]
            q = pair["quote"]
            rec.update(pair=f"{pair['coll_sym']}/{pair['loan_sym']}", limit=q["limit"],
                       repay_usd=pair["repay_usd"], redeem_usd_oracle=pair["redeem_usd"], gross_oracle=pair["gross_usd"],
                       coll_cash=book_n.markets[pair["m_coll"]].cash)
            try:
                pl = shot.plan(pair, book_n.markets, now=time.time(), gas_gwei=gas_gwei, eth_usd=eth_usd)
                rec.update(verdict="plan", est_usd=pl["est_usd"], gas_usd=pl["gas_usd"], legs=len(pl["legs"]),
                           plan_repay_usd=usd(pl["repay"], pair["p_loan"]),
                           cut=pl["redeem"] < int(q["redeem"]))
                plans.append(rec)
            except shot.NoRoute as e:
                rec.update(verdict="no_route", reason=getattr(e, "reason", "") or str(e)[:120])
            except Exception as e:  # noqa: BLE001
                rec.update(verdict="plan_error", reason=f"{type(e).__name__}: {str(e)[:120]}")
        out.write(json.dumps(rec) + "\n")
        out.flush()
        print(f"[feb] {b[:10]} {rec['verdict']} {rec.get('pair', '')} est={rec.get('est_usd', 0):,.0f} "
              f"winner=N+{rec['w_dn']}#{rec['w_idx']}", flush=True)
    for name, keep in (("all", lambda r: True), ("first", lambda r: r["w_dn"] >= 2)):
        cs = sorted(({"borrower": r["borrower"], "est": r["est_usd"], "pair": cands[r["borrower"]]["pair"],
                      "ts": ts_n + 2} for r in plans if keep(r) and r["est_usd"] > 0), key=lambda c: -c["est"])
        res = cascade(book_n, cs, gas_gwei=gas_gwei, eth_usd=eth_usd)
        tot = sum(max(0.0, x["est"]) for x in res)
        out.write(json.dumps({"kind": "cascade", "set": name, "n": len(res), "est_alone": sum(c["est"] for c in cs),
                              "est_cascade": tot, "rows": res}) + "\n")
        print(f"[feb] каскад {name}: {len(res)} выстрелов, отдельно ${sum(c['est'] for c in cs):,.0f} → "
              f"каскадом ${tot:,.0f}", flush=True)
    out.write(json.dumps({"kind": "meta", "block": n, "exec_tx": exec_tx, "exec_idx": exec_idx, "liqs": len(rows),
                          "liq_rows": rows, "pools": np_, "ticks": nt, "gas_gwei": gas_gwei, "eth_usd": eth_usd}) + "\n")
    out.close()
    print(f"[feb] готово за {time.time() - t0:.0f} с", flush=True)


if __name__ == "__main__":
    sys.exit(main())
