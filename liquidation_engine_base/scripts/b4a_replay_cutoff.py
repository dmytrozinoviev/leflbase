"""B4a — реплей модели «выстрела по времени» на истории цепи (приёмка без деплоя).

Для каждого AnswerUpdated Dual-фидов в окне:
  • N* по формуле workers.svr_shot.apply_block;
  • был ли разлок Atlas (SecondaryRoundIdUpdated) между transmit и N*;
  • в каком блоке реально сменился oracle.price() Morpho-рынка этого фида (N*−2 … N*+1);
  • Morpho Liquidate на рынках фида в (transmit, N*+1]: блок относительно N*, idx, Atlas ли.

Запуск (локально, логи через RPC_INFURA из .env, eth_call — mainnet.base.org / drpc):
    venv/bin/python scripts/b4a_replay_cutoff.py 2026-09-15T12:00 2026-09-15T21:00
Ключи провайдеров в вывод не попадают.
"""
from __future__ import annotations

import sys
import time
from collections import defaultdict
from datetime import datetime, timezone

import requests
from web3 import Web3

import config
from workers import svr_shot

ANSWER_UPDATED = "0x0559884fd3a460db3073b7fc896cc77986f16e378210ded43186175bf646fc5f"
SECONDARY_ROUND = "0x8d530b9ddc4b318d28fdd4c3a21fcfecece54c1a72a824f262985b99afef009b"
MORPHO_LIQ = Web3.keccak(text="Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)").hex()
MORPHO_LIQ = "0x" + MORPHO_LIQ.removeprefix("0x")
ATLAS = "0x583dcfef0d240dc80753f0f0b26513fee27d9b77"
METACALL = "0x4317ca01"
LOGS_URL = config.RPC_INFURA or "https://mainnet.base.org"
STATE_URLS = ["https://mainnet.base.org", "https://base.drpc.org"]
CHUNK = 5_000


def rpc(url, method, params, tries=4):
    for i in range(tries):
        try:
            j = requests.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method,
                                         "params": params}, timeout=20).json()
            if "error" in j:
                raise RuntimeError(str(j["error"])[:120])
            return j["result"]
        except Exception as e:
            if i == tries - 1:
                raise
            time.sleep(1.5 * (i + 1))


def state(method, params):
    last = None
    for u in STATE_URLS:
        try:
            return rpc(u, method, params, tries=2)
        except Exception as e:
            last = e
    raise RuntimeError(last)


def logs(addr, topics, a, b):
    out = []
    for s in range(a, b + 1, CHUNK):
        out += rpc(LOGS_URL, "eth_getLogs", [{"fromBlock": hex(s), "toBlock": hex(min(b, s + CHUNK - 1)),
                                              "address": addr, "topics": topics}]) or []
    return out


def block_of(iso: str) -> int:
    ts = datetime.fromisoformat(iso).replace(tzinfo=timezone.utc).timestamp()
    return int((ts - config.BASE_GENESIS_TS) // config.BASE_BLOCK_TIME_SEC)


def call(to, data, blk):
    return state("eth_call", [{"to": to, "data": data}, hex(blk)])


def main(a_iso, b_iso):
    a, b = block_of(a_iso), block_of(b_iso)
    print(f"window {a_iso}…{b_iso} UTC = blocks {a}…{b}")
    sym_of_token = {}
    for addr, info in {**config.COLLATERAL_WHITELIST, **config.DEBT_TOKENS}.items():
        if (info or {}).get("symbol"):
            sym_of_token[addr.lower()] = info["symbol"]

    # фид → агрегатор (через proxy.aggregator(), как bootstrap планировщика)
    agg_syms = defaultdict(list)
    for sym in sorted(config.DUAL_AGGREGATOR_ASSETS):
        proxy = config.CHAINLINK_FEEDS.get(sym)
        if not proxy:
            continue
        try:
            agg = "0x" + call(proxy, "0x245a7bfc", b)[-40:]            # aggregator()
            agg_syms[agg.lower()].append(sym)
        except Exception as e:
            print(f"  {sym}: aggregator() failed {e}")
    print("feeds:", {k[:10]: v for k, v in agg_syms.items()})

    # рынки Morpho, ликвидированные в окне → параметры
    liqs = logs(config.MORPHO_BLUE_ADDRESS, [MORPHO_LIQ], a, b + 8)
    mparams = {}
    for lg in liqs:
        mid = lg["topics"][1]
        if mid in mparams:
            continue
        r = call(config.MORPHO_BLUE_ADDRESS, "0x2c3c9157" + mid[2:], b)   # idToMarketParams
        w = [r[2 + 64 * i: 2 + 64 * (i + 1)] for i in range(5)]
        loan, coll, oracle = ("0x" + w[0][-40:]).lower(), ("0x" + w[1][-40:]).lower(), "0x" + w[2][-40:]
        mparams[mid] = (sym_of_token.get(coll, coll[:8]), sym_of_token.get(loan, loan[:8]), oracle)
    by_feed_markets = defaultdict(list)                            # agg → [mid] (любая нога)
    for mid, (cs, ls, _o) in mparams.items():
        for agg, syms in agg_syms.items():
            if cs in syms or ls in syms:
                by_feed_markets[agg].append(mid)

    # события фидов
    ev = logs(list(Web3.to_checksum_address(x) for x in agg_syms), [[ANSWER_UPDATED, SECONDARY_ROUND]], a, b)
    unlocks = defaultdict(list)
    rounds = []
    for lg in ev:
        blk = int(lg["blockNumber"], 16)
        if lg["topics"][0] == SECONDARY_ROUND:
            unlocks[lg["address"].lower()].append(blk)
        else:
            rounds.append((blk, lg["address"].lower(), int(lg["topics"][2], 16),
                           int(lg["topics"][1], 16) / 1e8))
    print(f"AnswerUpdated={len(rounds)} Secondary={sum(map(len, unlocks.values()))} "
          f"Morpho Liquidate={len(liqs)} markets={len(mparams)}")

    tx_to = {}
    rows = []
    for blk, agg, rnd, price in sorted(rounds):
        mids = by_feed_markets.get(agg, [])
        n_star = svr_shot.apply_block(blk, config.SVR_DEFAULT_CUTOFF_SEC)
        ul = [u for u in unlocks.get(agg, []) if blk <= u < n_star]
        feed_liqs = [lg for lg in liqs if lg["topics"][1] in mids
                     and blk < int(lg["blockNumber"], 16) <= n_star + 1]
        if not feed_liqs:
            continue                                                  # проверяем раунды с деньгами
        oracle = mparams[mids[0]][2]
        prices = {k: int(call(oracle, "0xa035b1fe", n_star + k), 16) for k in (-2, -1, 0, 1)}
        changed = [k for k in (-1, 0, 1) if prices[k] != prices[k - 1]]
        liq_txt = []
        for lg in feed_liqs:
            h = lg["transactionHash"]
            if h not in tx_to:
                t = state("eth_getTransactionByHash", [h])
                tx_to[h] = ((t.get("to") or "").lower() == ATLAS or (t.get("input") or "").startswith(METACALL))
            liq_txt.append(f"{int(lg['blockNumber'], 16) - n_star:+d}/idx{int(lg['transactionIndex'], 16)}"
                           f"{'A' if tx_to[h] else ''}")
        rows.append((blk, agg, rnd, price, n_star, ul, changed, liq_txt))
        print(f"{'+'.join(agg_syms[agg])} round={rnd} price={price:.5f} ev={blk} N*={n_star} "
              f"unlock={'@' + ','.join(str(u - n_star) for u in ul) if ul else '—'} "
              f"price()_changed_at={','.join(f'N*{k:+d}' for k in changed) or 'none'} "
              f"| liq(blk−N*/idx, A=Atlas): {' '.join(liq_txt)}")

    cut = [r for r in rows if not r[5]]
    ok = [r for r in cut if r[6] == [0]]
    in_star = sum(1 for r in cut for t in r[7] if t.startswith("+0/"))
    all_l = sum(len(r[7]) for r in cut)
    print(f"\nитог: раундов с ликвидациями={len(rows)}, из них cutoff (без разлока)={len(cut)}; "
          f"N* совпал с блоком смены price()={len(ok)}/{len(cut)}; "
          f"ликвидаций cutoff-раундов в самом N*={in_star}/{all_l}")


if __name__ == "__main__":
    main(*(sys.argv[1:3] if len(sys.argv) >= 3 else ("2026-09-15T12:00", "2026-09-15T21:00")))
