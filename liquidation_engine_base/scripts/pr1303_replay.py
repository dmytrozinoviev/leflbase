#!/usr/bin/env python3
"""PR1303-R (15.10.2026) — взял бы код 7aee575e (FT + SF) сегодняшний пролив? Реплей по цепи, только чтение.

Вход — все чужие ликвидации за окно (по умолчанию с 00:00 UTC сегодня до головы):

A. Morpho Base — событие через BR9 (`br9_market_replay.Replay.event`: окно ликвидируемости K, триггер, наш блок L,
   план/сборка боевым кодом, eth_call исполнения зондом BR6 первой tx блока). Класс BR9 `same_block` (позиция стала
   ликвидируемой ВНУТРИ блока победителя, не Atlas) — ровно бэкраны transmit, которые ускоряет FT, — BR9 не
   симулировал. Здесь (FT):
     1. transmit — последний AnswerUpdated в блоке N раньше победителя по фиду залога/долга рынка;
     2. покрыт ли выстрелом по transmit (`SVR_TRANSMIT_ASSETS`, не Dual) и прогрет ли заёмщик (ончейн-HF на N−1
        по старой цене < SVR_TRANSMIT_WARM_HF);
     3. eth_simulateV1 на состоянии N−1 / контексте N: [transmit (тот же отправитель и calldata), чтение позиции,
        цены оракула, фидов, checkLiquidatable] → план/оценка/calldata боевым кодом по цене ПОСЛЕ transmit →
        eth_simulateV1 [transmit, зонд → v5.liquidate] = «наша tx сразу за transmit» → прибыль owner'а.
   Гонку (кто первый за transmit — мы или бэкранер) цепь не переигрывает: итог FT = «взяли бы, если первые»,
   плюс зазор idx победителя от transmit.
B. Moonwell — LiquidateBorrow: shortfall Comptroller на N−1 (нет → стала ликвидируемой внутри N, путь раунда OCR2);
   есть → окно непрерывного shortfall назад (×2 + бинпоиск) = «стоящая позиция»; книга на N−1 → `_candidates`
   воркера (пара, gross) → SF армит при окне ≥ 15 блоков (MOONWELL_STANDING_RETRY_SEC=30) и gross ≥ MIN_USD.
   Маршрут свопа на архивном блоке не проверяется (как L4) — только наличие пулов пары в таблице v5.

Сбой RPC — третий исход (`rpc_fail`), не вердикт.
    BR9_DOTENV=/opt/le-base/.env python scripts/pr1303_replay.py --out probe.jsonl [--from-block N --to-block M]
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
_spec = importlib.util.spec_from_file_location("br9", os.path.join(ROOT, "scripts", "br9_market_replay.py"))
br9 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(br9)

from eth_abi import decode, encode  # noqa: E402

import config  # noqa: E402

sel, MC3, MORPHO, V5, PROBE, MP_T = br9.sel, br9.MC3, br9.MORPHO, br9.V5, br9.PROBE, br9.MP_T
ANSWER_UPDATED = "0x0559884fd3a460db3073b7fc896cc77986f16e378210ded43186175bf646fc5f"
SECONDARY_ROUND = "0x" + __import__("eth_utils").keccak(text="SecondaryRoundIdUpdated(uint32)").hex()
DEAD = "0x000000000000000000000000000000000000dEaD"
SIM_URLS = ["https://mainnet.base.org", "https://base.drpc.org", "https://base-rpc.publicnode.com"]


# ── eth_simulateV1 ─────────────────────────────────────────────────────────────

def simulate(srpc, block: int, ctx: int, ts: int, state: dict, calls: list) -> list:
    """calls: [(from, to, data_hex, gas)] на состоянии конца block, контекст ctx/ts → [{status, returnData}]."""
    bsc = {"blockOverrides": {"number": hex(ctx), "time": hex(ts)}, "stateOverrides": state,
           "calls": [dict({"from": c[0], "to": c[1], "data": c[2] if c[2].startswith("0x") else "0x" + c[2],
                           "gas": hex(c[3])}, **(c[4] if len(c) > 4 else {})) for c in calls]}
    r = srpc("eth_simulateV1", [{"blockStateCalls": [bsc], "validation": False}, hex(block)])
    if not r:
        raise br9.RpcFail("eth_simulateV1: пустой ответ")
    return r[0]["calls"]


def sim_nodes(urls: list, v5code: str, block: int) -> list:
    """Узлы, где simulateV1 честно исполняет blockOverrides и code override на нужной глубине."""
    good = []
    for u in urls:
        try:
            r = br9.Rpc([u])
            want = int(r("eth_getBlockByNumber", [hex(block), False])["timestamp"], 16) + 7   # > родителя, ≠ +2
            c = simulate(r, block, block + 1, want, {PROBE: {"code": v5code}},
                         [(DEAD, MC3, "0x" + sel("getCurrentBlockTimestamp()").hex(), 100_000),
                          (DEAD, PROBE, "0x" + sel("owner()").hex(), 100_000)])
            ok = (int(c[0]["returnData"], 16) == want and c[1]["status"] in ("0x1", 1)
                  and int(c[1]["returnData"], 16) != 0)
            print(f"[PR1303] sim node {u.split('/')[2]}: {'OK' if ok else 'overrides IGNORED'}", flush=True)
            if ok:
                good.append(u)
        except Exception as e:      # noqa: BLE001
            print(f"[PR1303] sim node {u.split('/')[2]}: {str(e)[:90]} → не используем", flush=True)
    return good


def get_logs(rpc, flt: dict, b: int, e: int) -> list:
    """Окно getLogs; отказ (лимит диапазона у публичных узлов) — пополам."""
    try:
        return rpc("eth_getLogs", [dict(flt, fromBlock=hex(b), toBlock=hex(e))], tries=3) or []
    except br9.RpcFail:
        if e - b < 50:
            return rpc("eth_getLogs", [dict(flt, fromBlock=hex(b), toBlock=hex(e))]) or []
        m = (b + e) // 2
        return get_logs(rpc, flt, b, m) + get_logs(rpc, flt, m + 1, e)


# ── A. Morpho: FT для same_block ───────────────────────────────────────────────

class FT:
    def __init__(self, rp, rpc, srpc):
        self.rp, self.rpc, self.srpc = rp, rpc, srpc
        self.agg_cache: dict = {}

    def aggregators(self, b: int) -> dict:
        """агрегатор(lower) → символ фида (как карта движка: прокси.aggregator())."""
        key = b // 1800
        if key not in self.agg_cache:
            syms = list(self.rp.feeds)
            res = br9.agg3(self.rpc, [(self.rp.feeds[s], True, sel("aggregator()")) for s in syms], b)
            self.agg_cache[key] = {("0x" + rd[12:32].hex()).lower(): s for s, (ok, rd) in zip(syms, res)
                                   if ok and len(rd) >= 32}
        return self.agg_cache[key]

    def run(self, ev: dict) -> None:
        rp, N, ts = self.rp, ev["bn"], ev["ts"]
        m = rp.mkt[ev["market"]]
        cs, ls = config._symbol_for_address(m["coll"]), config._symbol_for_address(m["loan"])
        aggs = self.aggregators(N - 1)
        lst = getattr(config, "LST_FEED_TO_ASSET", {}) or {}
        logs = self.rpc("eth_getLogs", [{"fromBlock": hex(N), "toBlock": hex(N), "topics": [ANSWER_UPDATED]}]) or []
        trig = None
        for lg in sorted(logs, key=lambda x: int(x["transactionIndex"], 16)):
            idx = int(lg["transactionIndex"], 16)
            sym = aggs.get(lg["address"].lower())
            if idx < ev["idx"] and sym and lst.get(sym, sym) in (cs, ls):
                trig = (idx, sym, lg)
        kind = "transmit"
        dual = set(getattr(config, "DUAL_AGGREGATOR_ASSETS", ()))
        if trig is None:
            # Dual (SVR): цену открывает разлок Atlas (SecondaryRoundIdUpdated) в чужой tx — бэкран разлока.
            ul = self.rpc("eth_getLogs", [{"fromBlock": hex(N), "toBlock": hex(N), "topics": [SECONDARY_ROUND]}]) or []
            for lg in sorted(ul, key=lambda x: int(x["transactionIndex"], 16)):
                idx = int(lg["transactionIndex"], 16)
                sym = aggs.get(lg["address"].lower())
                if idx < ev["idx"] and sym and lst.get(sym, sym) in (cs, ls):
                    trig, kind = (idx, sym, lg), "unlock"
        if trig is None:
            ev["ft"] = "no_trigger_in_block"
            return
        t_idx, t_sym, t_log = trig
        asset = lst.get(t_sym, t_sym)
        from workers import svr_shot as _ss
        ev.update(ft_kind=kind, ft_asset=asset, ft_t_idx=t_idx, ft_gap_idx=ev["idx"] - t_idx,
                  ft_t_tx=t_log["transactionHash"],
                  ft_covered=(asset in set(getattr(config, "SVR_TRANSMIT_ASSETS", ())) and asset not in dual)
                  if kind == "transmit" else (asset in dual and _ss._live_enabled()))
        tx = self.rpc("eth_getTransactionByHash", [t_log["transactionHash"]])
        # Atlas сверяет цену газа / value метакола — поля комиссии оригинала (validation=false их не проверяет)
        fee = {k: tx[k] for k in ("maxFeePerGas", "maxPriorityFeePerGas", "value") if tx.get(k)}
        if "maxFeePerGas" not in fee and tx.get("gasPrice"):
            fee["gasPrice"] = tx["gasPrice"]
        tcall = (tx["from"], tx["to"], tx["input"], int(tx["gas"], 16), fee)

        # до transmit: прогрев (ончейн-HF по применённой цене N−1)
        lltv = m["lltv"] / 1e18
        c0, b0, p0 = rp.position(ev["market"], ev["borrower"], N - 1, N, ts)
        ev["ft_hf_pre"] = (c0 * p0 / 1e36 * lltv / b0) if b0 else None
        ev["ft_warm"] = ev["ft_hf_pre"] is not None and ev["ft_hf_pre"] < float(config.SVR_TRANSMIT_WARM_HF)

        # после transmit: позиция, цена оракула, фиды, вердикт v5
        mp = (m["loan"], m["coll"], m["oracle"], m["irm"], m["lltv"])
        mid_b = bytes.fromhex(ev["market"][2:])
        syms = list(rp.feeds)
        view = [(MORPHO, True, sel("position(bytes32,address)") + encode(["bytes32", "address"], [mid_b, ev["borrower"]])),
                (MORPHO, True, sel("market(bytes32)") + mid_b),
                (m["oracle"], True, sel("price()")),
                (V5, True, sel(f"checkLiquidatable({MP_T},address,uint256,uint256)")
                 + encode([MP_T, "address", "uint256", "uint256"], [mp, ev["borrower"], 0, 1]))] + \
               [(rp.feeds[s], True, sel("latestRoundData()")) for s in syms]
        agg_data = "0x" + (sel("aggregate3((address,bool,bytes)[])") + encode(["(address,bool,bytes)[]"], [view])).hex()
        c = simulate(self.srpc, N - 1, N, ts, rp.view_state, [tcall, (DEAD, MC3, agg_data, 30_000_000)])
        ev["ft_t_status"] = c[0]["status"]
        if c[0]["status"] not in ("0x1", 1):
            ev["ft"] = "trigger_reverts_in_sim"
            ev["ft_t_err"] = str(c[0].get("error"))[:160]
            return
        res = decode(["(bool,bytes)[]"], bytes.fromhex(c[1]["returnData"][2:]))[0]
        _ss, bshares, coll = decode(["uint256", "uint128", "uint128"], res[0][1])
        mk = decode(["uint128"] * 6, res[1][1])
        borrow = bshares * mk[2] // mk[3] if mk[3] else 0
        oracle_price = int.from_bytes(res[2][1][:32], "big") if res[2][0] else 0
        ev["ft_liq_code"] = int.from_bytes(res[3][1][:32], "big") if res[3][0] else None
        pxs = {}
        for s, (ok, rd) in zip(syms, res[4:]):
            if ok and len(rd) >= 64:
                a = int.from_bytes(rd[32:64], "big", signed=True)
                if a > 0:
                    pxs[s] = a / config.chainlink_scale(s)
        if ev["ft_liq_code"] != 0:
            ev["ft"] = "not_liquidatable_after_transmit"
            return

        # план/calldata боевым кодом по цене после transmit
        from cache.gas_cache import update_gas_price
        from cache.price_cache import update_price
        for s, p in pxs.items():
            update_price(s, p)
        blk = self.rpc("eth_getBlockByNumber", [hex(N), False])
        update_gas_price(max(0.001, int(blk.get("baseFeePerGas", "0x0"), 16) / 1e9))
        rp.pools(N - 1, cs, ls)
        ldec, cdec = rp.decimals(m["loan"]), rp.decimals(m["coll"])
        loan_usd = 1.0 if ls in config.STABLECOINS else pxs.get(ls or "", 0.0)
        coll_usd = pxs.get(cs or "", 0.0)
        if borrow / 10 ** ldec * loan_usd < config.MORPHO_MIN_DEBT_USD:
            ev["ft"] = "engine_reject:below_min_debt"
            return
        record = {"market_params": {"loanToken": m["loan"], "collateralToken": m["coll"], "oracle": m["oracle"],
                                    "irm": m["irm"], "lltv_wad": m["lltv"]},
                  "collateral_symbol": cs, "debt_symbol": ls, "loan_decimals": ldec,
                  "oracle_price": oracle_price, "collateral_raw": coll, "borrow_raw": borrow}
        try:
            plan = rp.ad.plan_liquidation(record)
            est = rp.ad.estimate_net_profit_usd(record, plan)
            cd = rp.ad.build_liquidation(record, ev["borrower"], None, plan)
        except Exception as e:      # noqa: BLE001
            ev["ft"] = f"engine_reject:plan {str(e)[:100]}"
            return
        ev["ft_est_usd"] = est
        if est < config.MORPHO_MIN_PROFIT_USD:
            ev["ft"] = f"engine_reject:low_profit ${est:.2f}"
            return
        data = "0x" + (sel("run(address,bytes,address,address,address)") + encode(
            ["address", "bytes", "address", "address", "address"], [V5, cd, m["loan"], m["coll"], rp.owner])).hex()
        c = simulate(self.srpc, N - 1, N, ts, rp.sim_state, [tcall, (DEAD, PROBE, data, 30_000_000)])
        if c[1]["status"] not in ("0x1", 1):
            ev["ft"] = "probe_reverted"
            return
        ok, d_loan, d_coll, gas, ret = decode(["bool", "uint256", "uint256", "uint256", "bytes"],
                                              bytes.fromhex(c[1]["returnData"][2:]))
        ev["ft_sim_gas"] = gas
        ev["ft_sim_usd"] = d_loan / 10 ** ldec * loan_usd + d_coll / 10 ** cdec * coll_usd
        if not ok:
            ev["ft"] = "sim_revert:" + br9.ERRORS.get(ret[:4].hex(), "0x" + ret[:4].hex() if ret else "empty")
        elif d_loan == 0 and d_coll == 0:
            ev["ft"] = "sim_skip"
        else:
            ev["ft"] = "would_take_if_first"


def morpho_part(a, out) -> None:
    urls = [u for u in (getattr(config, n, "") for n in ("RPC_INFURA", "RPC_DRPC_KEY", "RPC_BLASTAPI", "RPC_TENDERLY")) if u]
    rpc0 = br9.Rpc(urls)
    head = int(rpc0("eth_blockNumber", []), 16)
    v5code = rpc0("eth_getCode", [V5, "latest"])
    good = br9.node_check(urls, v5code, a.from_block)
    if not good:
        sys.exit("нет узлов с overrides")
    rpc = br9.Rpc(good)
    sgood = sim_nodes(SIM_URLS + [u for u in good if "drpc" in u], v5code, a.from_block)
    srpc = br9.Rpc(sgood) if sgood else None
    probe_code = open(os.path.join(ROOT, "scripts", "br6", "BR6Probe.runtime.hex")).read().strip()
    rp = br9.Replay(rpc, v5code, probe_code)
    rp.head = head
    ft = FT(rp, rpc, srpc) if srpc else None
    logs, b = [], a.from_block
    while b <= a.to_block:
        e = min(b + 2000 - 1, a.to_block)
        logs += get_logs(rpc, {"address": MORPHO, "topics": [br9.LIQ_TOPIC]}, b, e)
        b = e + 1
    print(f"[PR1303] Morpho Liquidate: {len(logs)} в {a.from_block}…{a.to_block}; sim-узлы "
          f"{[u.split('/')[2] for u in sgood]}", flush=True)
    t0, n_cls = time.time(), {}
    for i, lg in enumerate(logs):
        N = int(lg["blockNumber"], 16)
        ev = {"k": "ev", "proto": "morpho", "bn": N, "tx": lg["transactionHash"]}
        try:
            txinfo = rpc("eth_getTransactionByHash", [lg["transactionHash"]]) or {}
            blk = rpc("eth_getBlockByNumber", [hex(N), False])
            ev = rp.event(lg, txinfo, blk, a.min_prem, a.max_back)
            ev["proto"] = "morpho"
            if ev.get("cls") not in ("outside", "dust") and ev["seg"] != "atlas":
                m = rp.mkt[ev["market"]]
                px = rp.chainlink(N - 1, N, int(blk["timestamp"], 16))
                cs, ls = config._symbol_for_address(m["coll"]), config._symbol_for_address(m["loan"])
                rc = rpc("eth_getTransactionReceipt", [lg["transactionHash"]])
                rp.winner(ev, rc, m, px.get(cs or "", 0.0),
                          1.0 if ls in config.STABLECOINS else px.get(ls or "", 0.0), px.get("WETH", 0.0))
            if ev.get("cls") == "same_block" and ft is not None:
                try:
                    ft.run(ev)
                except br9.RpcFail as e:
                    ev["ft"] = f"rpc_fail:{str(e)[:100]}"
                except Exception as e:      # noqa: BLE001
                    ev["ft"] = f"error:{type(e).__name__}: {str(e)[:100]}"
        except br9.RpcFail as e:
            ev.update({"cls": "rpc_fail", "why": str(e)[:160]})
        except Exception as e:      # noqa: BLE001
            ev.update({"cls": "error", "why": f"{type(e).__name__}: {str(e)[:160]}"})
        n_cls[ev.get("cls")] = n_cls.get(ev.get("cls"), 0) + 1
        out.write(json.dumps(ev, default=str) + "\n")
        out.flush()
        if (i + 1) % 20 == 0:
            print(f"[PR1303] morpho {i + 1}/{len(logs)} {n_cls} ({time.time() - t0:.0f} s)", flush=True)


# ── B. Moonwell: SF ────────────────────────────────────────────────────────────

def moonwell_part(a, out) -> None:
    from analysis.moonwell_hf import usd
    from services.moonwell_book import COMPTROLLER, MoonwellBook
    from workers import moonwell_shot as shot
    from workers import moonwell_worker as mw
    urls = [u for u in (getattr(config, n, "") for n in ("RPC_INFURA", "RPC_DRPC_KEY", "RPC_BLASTAPI", "RPC_TENDERLY")) if u]
    rpc = br9.Rpc(urls)

    def call(to, data, block):
        b = int(rpc("eth_blockNumber", []), 16) if block == "latest" else int(block)
        r = rpc.call(to, data, b)
        if r is None:
            raise ValueError("revert")
        return r

    def shortfall(borrower: str, b: int) -> int:
        r = rpc.call(COMPTROLLER, sel("getAccountLiquidity(address)") + encode(["address"], [borrower]), b)
        return decode(["uint256", "uint256", "uint256"], r)[2] if r else 0

    book0 = MoonwellBook(call, log=lambda x: None)
    book0.load_markets(a.to_block)
    mts = list(book0.markets)
    logs, b = [], a.from_block
    while b <= a.to_block:
        e = min(b + 2000 - 1, a.to_block)
        logs += get_logs(rpc, {"address": mts, "topics": [shot.LIQUIDATE_BORROW_TOPIC]}, b, e)
        b = e + 1
    print(f"[PR1303] Moonwell LiquidateBorrow: {len(logs)}", flush=True)
    retry_blocks = max(1, int(float(getattr(config, "MOONWELL_STANDING_RETRY_SEC", 30.0)) / 2))
    for lg in logs:
        lb = shot.parse_liquidate_borrow(lg)
        ev = {"k": "ev", "proto": "moonwell", "bn": lb["block"], "tx": lb["tx"], "idx": lb["tx_index"],
              "borrower": lb["borrower"], "winner": lb["liquidator"]}
        try:
            N, bor = lb["block"], lb["borrower"]
            book = MoonwellBook(call, log=lambda x: None)
            book.load_markets(N - 1)
            book.tick(N - 1)
            book.add([bor])
            book.refresh([bor], N - 1)
            ml = book.markets.get(lb["m_loan"])
            theirs = usd(lb["repay"], ml.price) if ml else 0.0
            li = (book.liquidation_incentive or 0) / 1e18
            ev.update(theirs_usd=round(theirs, 2), prem_usd=round(theirs * max(0.0, li - 1), 2),
                      pair=f"{getattr(ml, 'symbol', '?')}->{getattr(book.markets.get(lb['m_coll'].lower()), 'symbol', '?')}")
            if shortfall(bor, N - 1) == 0:
                ev["cls"], ev["window"] = "mw_inblock", 0         # стала ликвидируемой внутри N
            else:
                hi, d, lo = N - 1, 1, None
                while d <= a.max_back:
                    bb = N - 1 - d
                    if shortfall(bor, bb) == 0:
                        lo = bb
                        break
                    hi, d = bb, d * 2
                if lo is None:
                    ev["window"], ev["old"] = a.max_back, True
                else:
                    while hi - lo > 1:
                        mid_b = (hi + lo) // 2
                        if shortfall(bor, mid_b) > 0:
                            hi = mid_b
                        else:
                            lo = mid_b
                    ev["window"] = N - hi
                ev["K"] = N - ev["window"]
                cands = mw._candidates(book, ts=(book.markets_ts or 0) + 2, only={bor})
                c = cands[0] if cands else None
                if c:
                    p = c["pair"]
                    ev.update(our_pair=f"{p.get('loan_sym')}/{p.get('coll_sym')}", our_gross=round(p["gross_usd"], 2),
                              our_repay_usd=round(p.get("repay_usd", 0.0), 2), our_limit=(p.get("quote") or {}).get("limit"),
                              loan_excluded=p.get("loan_sym") in config.MOONWELL_EXCLUDED_LOAN)
                    try:
                        from core.adapters.morpho_v5_router import route_pools
                        ev["route_in_table"] = bool(route_pools(p.get("coll_sym"), p.get("loan_sym")))
                    except Exception:
                        ev["route_in_table"] = None
                if c is None:
                    ev["cls"] = "mw_standing_no_candidate"
                elif ev["window"] < retry_blocks:
                    ev["cls"] = "mw_standing_short"                   # переход ≤ 30 с до победителя — путь reactive
                elif c["pair"]["gross_usd"] < float(getattr(config, "MOONWELL_STANDING_MIN_USD", 5.0)):
                    # limit 2 — кэш рынка залога: redeem изъятого mToken невозможен (рынок выбран), схема
                    # флеш → redeem → своп не работает; конкурент гасит своим капиталом и держит mToken
                    ev["cls"] = ("mw_standing_cash_limited" if ev.get("our_limit") == 2 and ev["theirs_usd"] > 50
                                 else "mw_standing_dust")
                else:
                    ev["cls"] = "mw_sf_would_arm"
        except br9.RpcFail as e:
            ev.update(cls="rpc_fail", why=str(e)[:160])
        except Exception as e:      # noqa: BLE001
            ev.update(cls="error", why=f"{type(e).__name__}: {str(e)[:160]}")
        out.write(json.dumps(ev, default=str) + "\n")
        out.flush()
        print(f"[PR1303] mw N={ev['bn']} {ev.get('pair')} ${ev.get('prem_usd')} {ev.get('cls')} "
              f"window={ev.get('window')}", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--from-block", type=int)
    ap.add_argument("--to-block", type=int)
    ap.add_argument("--min-prem", type=float, default=1.0)
    ap.add_argument("--max-back", type=int, default=1800)
    ap.add_argument("--only", choices=("morpho", "moonwell"))
    a = ap.parse_args()
    urls = [u for u in (getattr(config, n, "") for n in ("RPC_INFURA", "RPC_DRPC_KEY", "RPC_BLASTAPI", "RPC_TENDERLY")) if u]
    r = br9.Rpc(urls)
    hb = r("eth_getBlockByNumber", ["latest", False])
    head, hts = int(hb["number"], 16), int(hb["timestamp"], 16)
    a.to_block = a.to_block or head
    a.from_block = a.from_block or head - (hts - hts // 86400 * 86400) // 2      # 00:00 UTC сегодня
    print(f"[PR1303] окно {a.from_block}…{a.to_block} (с 00:00 UTC), код {os.environ.get('PR1303_CODE', '?')}", flush=True)
    with open(a.out, "w") as out:
        out.write(json.dumps({"k": "meta", "from": a.from_block, "to": a.to_block, "head_ts": hts,
                              "transmit_assets": sorted(getattr(config, "SVR_TRANSMIT_ASSETS", ())),
                              "warm_hf": config.SVR_TRANSMIT_WARM_HF,
                              "standing_sec": getattr(config, "MOONWELL_STANDING_RETRY_SEC", None)}) + "\n")
        if a.only in (None, "moonwell"):
            moonwell_part(a, out)
        if a.only in (None, "morpho"):
            morpho_part(a, out)


if __name__ == "__main__":
    main()
