"""B4b — реплей модели состояния в N* на истории цепи (приёмка без деплоя).

Выстрел по времени подписывает calldata ДО того, как цена раунда применена: берёт свежее
состояние в N*−1 и масштабирует oracle.price() рынка на r = ответ раунда / применённый
ответ фида (workers.svr_shot.round_state). Реплей проверяет ровно это, на cutoff-раундах
(без разлока Atlas) окна:

  • применённый раунд фида в N*−1 < раунда, в N* = раунду (выстрел не опоздал к цене);
  • прогноз oracle.price() в N* против факта — по КАЖДОМУ рынку фида с ликвидациями;
  • по каждой реальной Morpho-ликвидации раунда: HF позиции в N*−1 по модели (×r) —
    подписали бы мы её (HF_round < 1) — и HF по факту в N* (позиция из N*−1, цена из N*).

Запуск (локально; логи — RPC_INFURA из .env, eth_call — mainnet.base.org / drpc):
    venv/bin/python scripts/b4b_replay_round_state.py 2026-09-15T12:00 2026-09-15T21:00
"""
from __future__ import annotations

import sys
from collections import defaultdict

import config
from scripts.b4a_replay_cutoff import (ANSWER_UPDATED, MORPHO_LIQ, SECONDARY_ROUND, block_of,
                                       call, logs)
from services.morpho_positions_fetcher import compute_position_metrics
from workers import svr_shot

_LATEST_ROUND = "0xfeaf968c"
_MARKET = "0x5c60e39a"          # market(bytes32)
_POSITION = "0x93c52062"        # position(bytes32,address)


def _words(hexstr: str) -> list[int]:
    raw = hexstr[2:]
    return [int(raw[i:i + 64], 16) for i in range(0, len(raw), 64)]


def _hf(mid: str, borrower: str, blk: int, oracle_price: int, lltv_wad: int) -> float | None:
    m = _words(call(config.MORPHO_BLUE_ADDRESS, _MARKET + mid[2:], blk))
    p = _words(call(config.MORPHO_BLUE_ADDRESS, _POSITION + mid[2:] + borrower[2:].rjust(64, "0"), blk))
    if p[1] == 0 or p[2] == 0:
        return None
    r = compute_position_metrics(
        collateral_raw=p[2], borrow_shares=p[1], total_borrow_assets=m[2],
        total_borrow_shares=m[3], oracle_price=oracle_price, lltv_wad=lltv_wad,
        collateral_decimals=1, loan_decimals=1, collateral_price_usd=0.0, loan_price_usd=0.0)
    return r["hf"] if r else None


def main(a_iso: str, b_iso: str) -> None:
    a, b = block_of(a_iso), block_of(b_iso)
    print(f"window {a_iso}…{b_iso} UTC = blocks {a}…{b}")
    sym_of_token = {addr.lower(): info["symbol"]
                    for addr, info in {**config.COLLATERAL_WHITELIST, **config.DEBT_TOKENS}.items()
                    if (info or {}).get("symbol")}
    agg_syms, proxy_of = defaultdict(list), {}
    for sym in sorted(config.DUAL_AGGREGATOR_ASSETS):
        proxy = config.CHAINLINK_FEEDS.get(sym)
        if proxy:
            agg = ("0x" + call(proxy, "0x245a7bfc", b)[-40:]).lower()
            agg_syms[agg].append(sym)
            proxy_of[agg] = proxy

    liqs = logs(config.MORPHO_BLUE_ADDRESS, [MORPHO_LIQ], a, b + 8)
    mparams = {}
    for lg in liqs:
        mid = lg["topics"][1]
        if mid not in mparams:
            w = _words(call(config.MORPHO_BLUE_ADDRESS, "0x2c3c9157" + mid[2:], b))
            loan, coll = "0x%040x" % w[0], "0x%040x" % w[1]
            mparams[mid] = (sym_of_token.get(coll, coll[:8]), sym_of_token.get(loan, loan[:8]),
                            "0x%040x" % w[2], w[4])
    ev = logs(list(agg_syms), [[ANSWER_UPDATED, SECONDARY_ROUND]], a, b)
    unlocks = defaultdict(list)
    rounds = []
    for lg in ev:
        blk = int(lg["blockNumber"], 16)
        if lg["topics"][0] == SECONDARY_ROUND:
            unlocks[lg["address"].lower()].append(blk)
        else:
            rounds.append((blk, lg["address"].lower(), int(lg["topics"][2], 16),
                           int(lg["topics"][1], 16)))

    tot = {"rounds": 0, "applied_ok": 0, "markets": 0, "max_err_bp": 0.0,
           "liqs": 0, "would_sign": 0, "fact_liq": 0}
    for blk, agg, rnd, answer in sorted(rounds):
        syms = agg_syms[agg]
        cut = next((config.SVR_CUTOFF_SEC_BY_ASSET[s] for s in syms
                    if s in getattr(config, "SVR_CUTOFF_SEC_BY_ASSET", {})), config.SVR_DEFAULT_CUTOFF_SEC)
        n = svr_shot.apply_block(blk, cut)                       # BR6: cutoff по активу
        if any(blk <= u < n for u in unlocks.get(agg, [])):
            continue                                              # разлок — не наша гонка
        mids = [m for m, (cs, ls, _o, _l) in mparams.items() if cs in syms or ls in syms]
        rl = [lg for lg in liqs if lg["topics"][1] in mids and blk < int(lg["blockNumber"], 16) <= n + 1]
        if not rl:
            continue
        tot["rounds"] += 1
        w_prev = _words(call(proxy_of[agg], _LATEST_ROUND, n - 1))
        w_star = _words(call(proxy_of[agg], _LATEST_ROUND, n))
        rid_prev, rid_star = w_prev[0] & ((1 << 64) - 1), w_star[0] & ((1 << 64) - 1)
        applied_ok = rid_prev < rnd and rid_star == rnd
        tot["applied_ok"] += applied_ok
        ratio = answer / w_prev[1]
        print(f"\n{'+'.join(syms)} round={rnd} ev={blk} N*={n} r={ratio:.6f} "
              f"feed_round N*-1={rid_prev} N*={rid_star} {'ok' if applied_ok else 'MISMATCH'}")
        for mid in sorted({lg['topics'][1] for lg in rl}):
            cs, ls, oracle, lltv = mparams[mid]
            k = ratio if cs in syms else 1.0 / ratio
            p_prev = int(call(oracle, "0xa035b1fe", n - 1), 16)
            p_star = int(call(oracle, "0xa035b1fe", n), 16)
            err_bp = (p_prev * k / p_star - 1) * 1e4
            tot["markets"] += 1
            tot["max_err_bp"] = max(tot["max_err_bp"], abs(err_bp))
            print(f"  market {mid[:10]} {cs}/{ls}: price() N*-1={p_prev} model={int(p_prev * k)} "
                  f"N*={p_star} err={err_bp:+.3f}bp")
            for lg in [x for x in rl if x["topics"][1] == mid]:
                borrower = "0x" + lg["topics"][3][-40:]
                hf_prev = _hf(mid, borrower, n - 1, p_prev, lltv)
                hf_fact = _hf(mid, borrower, n - 1, p_star, lltv)
                tot["liqs"] += 1
                if hf_prev is None:
                    print(f"    {borrower[:10]} @{int(lg['blockNumber'], 16) - n:+d}/idx"
                          f"{int(lg['transactionIndex'], 16)}: позиции в N*-1 нет")
                    continue
                sign = hf_prev * k < 1.0
                tot["would_sign"] += sign
                tot["fact_liq"] += (hf_fact or 9) < 1.0
                print(f"    {borrower[:10]} @{int(lg['blockNumber'], 16) - n:+d}/idx"
                      f"{int(lg['transactionIndex'], 16)}: hf N*-1={hf_prev:.4f} "
                      f"→ model {hf_prev * k:.4f} ({'SIGN' if sign else 'skip'}) · "
                      f"fact at N* price {hf_fact:.4f}")
    print(f"\nитог: cutoff-раундов с ликвидациями={tot['rounds']}; применённый раунд фида "
          f"N*-1<раунд, N*=раунд: {tot['applied_ok']}/{tot['rounds']}; рынков={tot['markets']}, "
          f"макс. ошибка прогноза price()={tot['max_err_bp']:.3f} bp; ликвидаций={tot['liqs']}, "
          f"модель подписала бы {tot['would_sign']}, ликвидируемы по факту цены N* {tot['fact_liq']}")


if __name__ == "__main__":
    main(*(sys.argv[1:3] if len(sys.argv) >= 3 else ("2026-09-15T12:00", "2026-09-15T21:00")))
