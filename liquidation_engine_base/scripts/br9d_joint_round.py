"""BR9d (2026-10-05) — совместная продажа выстрелов одного N*: приёмка на реальных раундах каскада.

Вопрос. Реплей BR9a симулировал каждую нашу tx первой в блоке НЕЗАВИСИМО. В раундах каскада 15.09 в одном
N* по 12, 20 и 36 целей cbXRP/USDC — все наши выстрелы продают один залог в одни пулы, и 2-й…K-й получат хуже.
Здесь — те же цели раунда, план боевым кодом (MorphoAdapter.plan_liquidation) двумя способами:
  indep — как сейчас: каждый план на одном и том же состоянии пулов N*−1;
  joint — BR9d: по убыванию приза, каждый на пулах ПОСЛЕ предыдущих (morpho_v5_router.consume_legs);
и исполнение наших tx ПОДРЯД, верхом блока N*: один eth_call Multicall3.aggregate3 → зонд BR6.run × K
(состояние между подвызовами одного eth_call сохраняется), state N*−1, контекст N* (blockOverrides).
Итог по каждому способу и потолку: исполнено / ProfitTooLow / skip, сумма прироста owner'а.

Вход — probe.jsonl реплея BR9a (цели раунда: L, рынок, заёмщик). Только чтение; узел — Infura (как BR9a).
  venv/bin/python scripts/br9d_joint_round.py --jsonl br9a.jsonl --round 51357120 --tops 3,12,36
  MORPHO_V5_TICK_MODEL=on … — модель пулов по тикам (BR9c), иначе CP (как на проде сейчас).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.path.insert(0, ROOT)

import br9_market_replay as R  # noqa: E402  (грузит .env, config)
from eth_abi import decode, encode  # noqa: E402

import config  # noqa: E402


def targets(path: str, L: int, pair: str | None) -> list[dict]:
    out = []
    for line in open(path):
        if not line.strip():
            continue
        e = json.loads(line)
        if e.get("k") == "ev" and e.get("path") == "shot" and e.get("L") == L and (not pair or e["pair"] == pair) \
                and e.get("cls") in ("would_take", "race_same_block", "lost_late", "sim_revert", "sim_skip"):
            out.append(e)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--jsonl", required=True)
    ap.add_argument("--round", type=int, required=True, help="L = N* раунда (поле L в jsonl BR9a)")
    ap.add_argument("--pair")
    ap.add_argument("--tops", default="3,12,36")
    ap.add_argument("--gas", type=int, default=120_000_000)
    a = ap.parse_args()
    tops = [int(x) for x in a.tops.split(",")]

    url = config.RPC_INFURA
    rpc = R.Rpc([url])
    head = int(rpc("eth_blockNumber", []), 16)
    v5code = rpc("eth_getCode", [R.V5, "latest"])
    probe_code = open(os.path.join(ROOT, "scripts", "br6", "BR6Probe.runtime.hex")).read().strip()
    rp = R.Replay(rpc, v5code, probe_code)
    rp.head = head

    evs = targets(a.jsonl, a.round, a.pair)
    if not evs:
        sys.exit("нет целей раунда в jsonl")
    L = a.round
    blk = rpc("eth_getBlockByNumber", [hex(L), False])
    tsL = int(blk["timestamp"], 16)
    from cache.gas_cache import update_gas_price
    from cache.price_cache import update_price
    from core.adapters import morpho_v5_router as router
    from services import v5_pool_state as ps
    pxs = rp.chainlink(L - 1, L, tsL)
    for s, p in pxs.items():
        update_price(s, p)
    update_gas_price(max(0.001, int(blk.get("baseFeePerGas", "0x0"), 16) / 1e9))

    # цели: состояние на N*−1 в контексте N* (цена раунда уже применена по времени) — как BR9a
    recs = []
    for e in evs:
        m = rp.market(e["market"])
        cs, ls = config._symbol_for_address(m["coll"]), config._symbol_for_address(m["loan"])
        ldec = rp.decimals(m["loan"])
        coll_raw, borrow_raw, oracle_price = rp.position(e["market"], e["borrower"], L - 1, L, tsL)
        loan_usd = 1.0 if ls in config.STABLECOINS else pxs.get(ls or "", 0.0)
        lif = min(1.15, 1 / (0.3 * m["lltv"] / 1e18 + 0.7))
        rec = {"market_params": {"loanToken": m["loan"], "collateralToken": m["coll"], "oracle": m["oracle"],
                                 "irm": m["irm"], "lltv_wad": m["lltv"]},
               "collateral_symbol": cs, "debt_symbol": ls, "loan_decimals": ldec,
               "oracle_price": oracle_price, "collateral_raw": coll_raw, "borrow_raw": borrow_raw}
        recs.append({"b": e["borrower"], "m": m, "rec": rec, "prize": borrow_raw / 10 ** ldec * loan_usd * (lif - 1),
                     "loan_usd": loan_usd, "ldec": ldec, "cdec": rp.decimals(m["coll"]),
                     "coll_usd": pxs.get(cs or "", 0.0), "br9a_sim": e.get("sim_usd")})
    recs.sort(key=lambda r: -r["prize"])        # порядок движка: по убыванию приза
    rp.pools(L - 1, recs[0]["rec"]["collateral_symbol"], recs[0]["rec"]["debt_symbol"])
    mode = ps.tick_mode()
    get_ticks = ps.get_ticks if mode == "on" else None
    print(f"[BR9d] N*={L} целей {len(recs)} {evs[0]['pair']} модель пулов={mode} "
          f"призы ${sum(r['prize'] for r in recs):,.0f}", flush=True)

    def plans(n: int, joint: bool) -> list:
        overlay: dict = {}
        out = []
        for r in recs[:n]:
            try:
                p = rp.ad.plan_liquidation(r["rec"], None, pool_overlay=overlay if joint else None)
                est = rp.ad.estimate_net_profit_usd(r["rec"], p)
            except Exception as ex:     # noqa: BLE001
                out.append((r, None, 0.0, f"plan: {str(ex)[:60]}"))
                continue
            if est < config.MORPHO_MIN_PROFIT_USD:
                out.append((r, None, est, "low_profit"))
                continue
            cd = rp.ad.build_liquidation(r["rec"], r["b"], None, p)
            out.append((r, cd, est, ""))
            if joint:
                router.consume_legs(p.get("legs") or [], ps.get_state, time.time(), get_ticks, overlay)
        return out

    def run_seq(items: list) -> list:
        calls = []
        idx = []
        for i, (r, cd, _est, _why) in enumerate(items):
            if cd is None:
                continue
            data = R.sel("run(address,bytes,address,address,address)") + encode(
                ["address", "bytes", "address", "address", "address"], [R.V5, cd, r["m"]["loan"], r["m"]["coll"], rp.owner])
            calls.append((R.PROBE, True, data))
            idx.append(i)
        res = [None] * len(items)
        if not calls:
            return res
        mc = R.sel("aggregate3((address,bool,bytes)[])") + encode(["(address,bool,bytes)[]"], [calls])
        tx = {"to": R.MC3, "data": "0x" + mc.hex(), "gas": hex(a.gas), "from": "0x000000000000000000000000000000000000dEaD"}
        raw = rpc("eth_call", [tx, hex(L - 1), rp.sim_state, {"number": hex(L), "time": hex(tsL)}])
        if raw is None:
            raise R.RpcFail("aggregate3 reverted")
        for i, (okc, rd) in zip(idx, decode(["(bool,bytes)[]"], bytes.fromhex(raw[2:]))[0]):
            if not okc:
                res[i] = ("call_fail", 0.0, 0)
                continue
            ok, d_loan, d_coll, gas, ret = decode(["bool", "uint256", "uint256", "uint256", "bytes"], rd)
            r = items[i][0]
            usd = d_loan / 10 ** r["ldec"] * r["loan_usd"] + d_coll / 10 ** r["cdec"] * r["coll_usd"]
            if not ok:
                res[i] = (R.ERRORS.get(ret[:4].hex(), "0x" + ret[:4].hex() if ret else "empty"), 0.0, gas)
            elif d_loan == 0 and d_coll == 0:
                res[i] = ("skip", 0.0, gas)
            else:
                res[i] = ("ok", usd, gas)
        return res

    summary = []
    for n in tops:
        n = min(n, len(recs))
        for joint in (False, True):
            items = plans(n, joint)
            res = run_seq(items)
            cnt: dict = {}
            got = est_sum = 0.0
            gas_rev = 0
            for (r, cd, est, why), x in zip(items, res):
                k = x[0] if x else (why.split(":")[0] or "none")
                cnt[k] = cnt.get(k, 0) + 1
                if x and x[0] == "ok":
                    got += x[1]
                    est_sum += est
                elif x and x[0] not in ("skip",):
                    gas_rev += x[2]
            tag = "joint" if joint else "indep"
            row = {"top": n, "mode": tag, "model": mode, "counts": cnt, "usd": round(got, 2),
                   "est_ok": round(est_sum, 2), "est_all": round(sum(i[2] for i in items if i[1] is not None), 2),
                   "revert_gas": gas_rev}
            summary.append(row)
            print(f"[BR9d] top={n:>2} {tag:5} исполнено/итог {cnt} owner +${got:,.2f} "
                  f"(оценка подписанных ${row['est_all']:,.2f}, газ ревертов {gas_rev:,})", flush=True)
            if joint and n == max(min(t, len(recs)) for t in tops):
                # время планирования (без RPC — то, что добавит подготовке выстрела совместный режим)
                t0 = time.time()
                plans(n, True)
                plan_ms = (time.time() - t0) * 1000
                # капитал под ставку текущей политики (15% оценки на ожидаемый газ, баланс неизвестен = без урезания)
                from cache.gas_cache import get_fire_fee_params_wei
                from workers.morpho_gate import v5_gas_for_plan
                eth = pxs.get("WETH", 0.0)
                reserve, tips = [], []
                ov: dict = {}
                for r in recs[:n]:
                    try:
                        p = rp.ad.plan_liquidation(r["rec"], None, pool_overlay=ov)
                        est = rp.ad.estimate_net_profit_usd(r["rec"], p)
                    except Exception:   # noqa: BLE001
                        continue
                    if est < config.MORPHO_MIN_PROFIT_USD:
                        continue
                    router.consume_legs(p.get("legs") or [], ps.get_state, time.time(), get_ticks, ov)
                    gl, eg = v5_gas_for_plan(p)
                    f = get_fire_fee_params_wei(config.GAS_MULTIPLIER_ATTACK, est_profit_usd=est, gas_limit=gl,
                                                balance_wei=0, race=True, tip_cap_wei=tips[-1] - 1 if tips else None,
                                                expected_gas=eg)
                    tips.append(int(f["maxPriorityFeePerGas"]))
                    reserve.append(gl * int(f["maxFeePerGas"]) / 1e18)
                win = sorted((e["tip_gwei"] for e in evs), reverse=True)
                print(f"[BR9d] план {n} целей совместно: {plan_ms:.0f} мс; ставка политики: чаевые "
                      f"{tips[0] / 1e9 if tips else 0:.2f}…{tips[-1] / 1e9 if tips else 0:.4f} gwei, резерв на выстрел "
                      f"max {max(reserve, default=0):.4f} ETH, сумма {sum(reserve):.4f} ETH (${sum(reserve) * eth:,.0f}); "
                      f"чаевые победителей раунда: {', '.join(f'{w:.2f}' for w in win[:5])} gwei", flush=True)
                for (r, cd, est, why), x in zip(items, res):
                    print(f"   {r['b'][:10]} prize≈${r['prize']:,.0f} est=${est:,.2f} → "
                          f"{(x[0] + f' ${x[1]:,.2f}') if x else why} (BR9a indep ${r['br9a_sim'] or 0:,.2f})")
    print(json.dumps({"k": "br9d", "round": L, "targets": len(recs), "model": mode, "rows": summary,
                      "rpc": rpc.n}), flush=True)


if __name__ == "__main__":
    main()
