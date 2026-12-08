#!/usr/bin/env python3
"""R2 W2 G3a-2 — «ликвидация процентом» на Morpho Robinhood Chain (USDe/USDG, оракул-константа).

Воспроизводит рынок по событиям Morpho от создания (Borrow/Repay/Liquidate/AccrueInterest + залог) и отвечает:
  1) сколько раз позиции пересекали LLTV и чем кончалось: ликвидация или действие владельца (Repay/SupplyCollateral);
  2) через сколько секунд и блоков после расчётного пересечения пришла ликвидация (момент пересечения решается внутри
     интервала между начислениями по prevBorrowRate следующего AccrueInterest — Morpho начисляет по block.timestamp);
  3) кто ещё стрелял рядом: tx в блоках b−3…b+3 крупных ликвидаций, у которых во входе есть заёмщик или id рынка;
  4) как ведут себя крупные позиции: действия владельца, последнее действие, текущий LTV, дни до пересечения процентом.

Только чтение RPC, ключей нет. Цена залога — `price()` оракула на последнем блоке (для оракула-константы она точна;
для оракула с меняющейся ценой расчёт пересечений неверен — флаг --market только для рынков с константой).

    python g3a2_morpho_creep.py --out DIR [--market 0xc845…] [--big-usd 5000]
"""
import argparse
import collections
import json
import math
import os
import sys
import threading
import time
import urllib.request

from eth_utils import keccak

RPCS = ["https://rpc.mainnet.chain.robinhood.com", "https://robinhood.drpc.org"]
MORPHO = "0x9d53d5e3bd5e8d4cbfa6db1ca238aea02e651010"
USDE_USDG = "0xc845da65a020ddca5f132efa8fea79676d8edfdea504226a4c01e7a9e34cddd6"
API = "https://blue-api.morpho.org/graphql"
WAD = 10 ** 18
VIRTUAL_SHARES, VIRTUAL_ASSETS = 10 ** 6, 1


def topic(sig):
    return "0x" + keccak(text=sig).hex()


EV = {
    topic("SupplyCollateral(bytes32,address,address,uint256)"): "supply_coll",
    topic("WithdrawCollateral(bytes32,address,address,address,uint256)"): "withdraw_coll",
    topic("Borrow(bytes32,address,address,address,uint256,uint256)"): "borrow",
    topic("Repay(bytes32,address,address,uint256,uint256)"): "repay",
    topic("Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)"): "liquidate",
    topic("AccrueInterest(bytes32,uint256,uint256,uint256)"): "accrue",
}


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


class Rpc:
    def __init__(self, urls):
        self.urls, self.i, self.lock = urls, 0, threading.Lock()
        self.err = collections.Counter()

    def raw(self, m, p, url=None):
        u = url or self.urls[self.i % len(self.urls)]
        req = urllib.request.Request(u, json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode(),
                                     {"Content-Type": "application/json", "User-Agent": "radar-research"})
        with urllib.request.urlopen(req, timeout=90) as r:
            return json.load(r)

    def __call__(self, m, p, tries=8):
        for k in range(tries):
            with self.lock:
                u = self.urls[self.i % len(self.urls)]
                self.i += 1
            try:
                r = self.raw(m, p, u)
                if "result" in r and r["result"] is not None:
                    return r["result"]
                self.err[u] += 1
            except Exception:                            # noqa: BLE001
                self.err[u] += 1
            time.sleep(0.5 * (k + 1))
        return None


def get_logs(rpc, head, market, start=1):
    """Все события рынка: getLogs по адресу Morpho + topic1 = id; шаг делится пополам на «exceeds limit»."""
    out, a, step = [], start, 2_000_000
    url = RPCS[0]                                        # лимиты официального узла известны (≤ 10M блоков, ≤ 10k логов)
    while a <= head:
        b = min(head, a + step - 1)
        try:
            r = rpc.raw("eth_getLogs", [{"fromBlock": hex(a), "toBlock": hex(b), "address": MORPHO,
                                         "topics": [None, market]}], url)
        except Exception as e:                           # noqa: BLE001
            log("getLogs сбой", a, b, e)
            time.sleep(5)
            continue
        if "error" in r:
            if step > 1000:
                step //= 2
                continue
            log("getLogs ошибка", a, b, r["error"])
            time.sleep(5)
            continue
        out += r["result"]
        a = b + 1
        if len(r["result"]) < 2500:
            step = min(step * 2, 9_000_000)
        time.sleep(0.3)
    return out


def words(data):
    d = data[2:]
    return [int(d[i:i + 64], 16) for i in range(0, len(d), 64)]


def addr_t(t):
    return "0x" + t[-40:]


def gql(q):
    req = urllib.request.Request(API, json.dumps({"query": q}).encode(),
                                 {"Content-Type": "application/json", "User-Agent": "radar-research"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def market_info(market):
    d = gql('{ markets(first: 1, where: {uniqueKey_in: ["%s"], chainId_in: [4663]}) { items { lltv oracle { address } '
            'loanAsset { symbol decimals } collateralAsset { symbol decimals } state { borrowApy } } } }' % market)
    return d["data"]["markets"]["items"][0]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--market", default=USDE_USDG)
    ap.add_argument("--big-usd", type=float, default=5000, help="ликвидации от этой суммы — разбор соседних блоков")
    ap.add_argument("--logs", help="готовый logs.json прошлого прогона (не тянуть события заново)")
    ap.add_argument("--min-debt", type=float, default=100_000, help="позиции от этого долга — в таблицу владельцев")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    rpc = Rpc(RPCS)
    mi = market_info(a.market)
    lltv = int(mi["lltv"])
    ldec = mi["loanAsset"]["decimals"]
    oracle = mi["oracle"]["address"]
    price = int(rpc("eth_call", [{"to": oracle, "data": "0xa035b1fe"}, "latest"]), 16)
    code = rpc("eth_getCode", [oracle, "latest"]) or "0x"
    head = int(rpc("eth_blockNumber", []), 16)
    lif = min(1.15, 1 / (0.3 * lltv / WAD + 0.7))
    log(f"рынок {mi['collateralAsset']['symbol']}/{mi['loanAsset']['symbol']} lltv {lltv / WAD} оракул {oracle} "
        f"код {len(code) // 2 - 1} байт price {price} head {head}")

    fn = f"{a.out}/logs.json"
    if a.logs:
        logs = json.load(open(os.path.expanduser(a.logs)))
    elif os.path.exists(fn):
        logs = json.load(open(fn))
    else:
        logs = get_logs(rpc, head, a.market)
        json.dump(logs, open(fn, "w"))
    logs.sort(key=lambda l: (int(l["blockNumber"], 16), int(l["logIndex"], 16)))
    kinds = collections.Counter(EV.get(l["topics"][0], "other") for l in logs)
    log("событий", len(logs), dict(kinds))

    # ---- реплей
    TBA = TBS = 0
    sh = collections.defaultdict(int)                    # borrowShares
    col = collections.defaultdict(int)
    acts = collections.defaultdict(list)                 # (block, kind, assets) — действия владельца
    liqs = []
    open_cross = {}                                      # borrower → пересечение, ещё не закрытое
    crosses = []
    prev = {"b": None, "TBA": 0, "TBS": 0}               # состояние на конец предыдущего блока с событиями

    def debt(u, tba, tbs):
        return sh[u] * (tba + VIRTUAL_ASSETS) / (tbs + VIRTUAL_SHARES)

    def max_borrow(u):
        return col[u] * price / 10 ** 36 * lltv / WAD

    by_block = collections.OrderedDict()
    for lg in logs:
        by_block.setdefault(int(lg["blockNumber"], 16), []).append(lg)

    def check(b, rate, touched, at_accrual):
        """Пересечение: после начисления (до действий в блоке) или в конце блока (действия владельца)."""
        for u in [x for x in sh if sh[x] > 0]:
            bad = debt(u, TBA, TBS) > max_borrow(u)
            if bad and u not in open_cross and prev["b"] is not None:
                c = {"u": u, "b_prev": prev["b"], "b_seen": b, "rate": rate, "debt": debt(u, TBA, TBS) / 10 ** ldec,
                     "by_owner": not at_accrual and u in touched,
                     "g": max_borrow(u) * (prev["TBS"] + VIRTUAL_SHARES) / max(1, sh[u] * (prev["TBA"] + VIRTUAL_ASSETS))}
                open_cross[u] = c
                crosses.append(c)
            elif not bad and u in open_cross and not at_accrual:
                c = open_cross.pop(u)
                c["closed_b"] = b
                c["closed_by"] = "liq" if any(l["u"] == u and l["b"] == b for l in liqs) else "owner"

    for b, evs in by_block.items():
        rate = None
        touched = set()
        for lg in evs:
            k = EV.get(lg["topics"][0])
            w = words(lg["data"])
            if k == "accrue":
                rate = rate if rate is not None else w[0]
                TBA += w[1]                              # feeShares — доли supply, borrow-доли не меняют
                check(b, w[0], touched, True)
            elif k == "borrow":
                u = addr_t(lg["topics"][2])
                TBA += w[1]
                TBS += w[2]
                sh[u] += w[2]
                acts[u].append((b, "borrow", w[1]))
                touched.add(u)
            elif k == "repay":
                u = addr_t(lg["topics"][3])
                TBA -= w[0]
                TBS -= w[1]
                sh[u] -= w[1]
                acts[u].append((b, "repay", w[0]))
                touched.add(u)
            elif k == "supply_coll":
                u = addr_t(lg["topics"][3])
                col[u] += w[0]
                acts[u].append((b, "supply_coll", w[0]))
                touched.add(u)
            elif k == "withdraw_coll":
                u = addr_t(lg["topics"][2])
                col[u] -= w[1]
                acts[u].append((b, "withdraw_coll", w[1]))
                touched.add(u)
            elif k == "liquidate":
                u = addr_t(lg["topics"][3])
                rep, rsh, seized, bd_a, bd_s = w[:5]
                TBA -= rep + bd_a
                TBS -= rsh + bd_s
                sh[u] -= rsh + bd_s
                col[u] -= seized
                liqs.append({"b": b, "u": u, "caller": addr_t(lg["topics"][2]), "rep": rep / 10 ** ldec,
                             "tx": lg["transactionHash"], "cross": open_cross.get(u)})
                touched.add(u)
        check(b, rate, touched, False)
        prev = {"b": b, "TBA": TBA, "TBS": TBS}

    # ---- время пересечения и задержка ликвидации
    ts_cache = {}

    def ts(b):
        if b not in ts_cache:
            h = rpc("eth_getBlockByNumber", [hex(b), False])
            ts_cache[b] = int(h["timestamp"], 16) if h else None
        return ts_cache[b]

    for c in crosses:
        c["t_prev"] = ts(c["b_prev"])
        r = (c["rate"] or 0) / WAD
        if c["g"] <= 1:                                  # уже на начале интервала (событие владельца/рост ставки в блоке)
            c["t_cross"] = c["t_prev"]
        elif r > 0 and c["t_prev"] is not None:
            c["t_cross"] = c["t_prev"] + math.log(c["g"]) / r
        else:
            c["t_cross"] = None
    for lq in liqs:
        lq["t"] = ts(lq["b"])
        c = lq["cross"]
        lq["lag_s"] = (lq["t"] - c["t_cross"]) if c and c.get("t_cross") and lq["t"] else None

    # ---- соседние блоки крупных ликвидаций: кто ещё целился
    nb = {}
    for lq in [x for x in liqs if x["rep"] >= a.big_usd]:
        needle_u = lq["u"][2:].lower()                  # только заёмщик: id рынка во входе у любого пользователя рынка
        rows = []
        for bb in range(lq["b"] - 3, lq["b"] + 4):
            blk = rpc("eth_getBlockByNumber", [hex(bb), True]) or {"transactions": []}
            rcs = {r["transactionHash"]: r for r in (rpc("eth_getBlockReceipts", [hex(bb)]) or [])}
            for tx in blk["transactions"]:
                inp = (tx.get("input") or "").lower()
                if needle_u in inp:
                    rc = rcs.get(tx["hash"], {})
                    rows.append({"db": bb - lq["b"], "idx": int(tx["transactionIndex"], 16), "from": tx["from"],
                                 "to": tx.get("to"), "ok": rc.get("status") == "0x1", "hash": tx["hash"],
                                 "gas": int(rc.get("gasUsed", "0x0"), 16)})
        nb[lq["tx"]] = rows
        lq["idx"] = next((r["idx"] for r in rows if r["hash"] == lq["tx"]), None)
        time.sleep(0.2)

    json.dump({"crosses": crosses, "liqs": liqs, "neighbours": nb}, open(f"{a.out}/result.json", "w"), default=str)

    # ---- отчёт
    P = print
    sym = f"{mi['collateralAsset']['symbol']}/{mi['loanAsset']['symbol']}"
    P(f"G3a-2 Morpho Robinhood {sym}: событий {len(logs)}, пересечений LLTV {len(crosses)}, ликвидаций {len(liqs)} "
      f"(≥ ${a.big_usd:,.0f}: {sum(l['rep'] >= a.big_usd for l in liqs)}); LIF {lif:.4f}")
    P(f"оракул {oracle}: код {len(code) // 2 - 1} байт, price {price} — {'константа' if len(code) // 2 - 1 < 100 else '⚠️ НЕ константа, пересечения неточны'}")
    P(f"событий по типам: {dict(kinds)}; ошибки RPC {dict(rpc.err)}")
    closed = collections.Counter(c.get("closed_by", "открыто") for c in crosses)
    P(f"\n1) пересечения LLTV: всего {len(crosses)}, закрыты ликвидацией {closed['liq']}, владельцем {closed['owner']}, "
      f"открыто сейчас {closed['открыто']}; долг в пересечениях ${sum(c['debt'] for c in crosses):,.0f}")
    big = sorted(crosses, key=lambda c: -c["debt"])[:15]
    P("   крупнейшие: долг $ | заёмщик | закрыто | блоков до закрытия")
    for c in big:
        P(f"   {c['debt']:>14,.0f} | {c['u']} | {c.get('closed_by', 'открыто')} | "
          f"{(c.get('closed_b') or head) - c['b_seen']}")
    P("\n2) задержка ликвидации от расчётного пересечения (с):")
    for lq in sorted(liqs, key=lambda x: -x["rep"])[:15]:
        P(f"   ${lq['rep']:>12,.0f} {lq['tx'][:12]} caller {lq['caller'][:10]} idx {lq.get('idx')} "
          f"lag {lq['lag_s'] if lq['lag_s'] is None else round(lq['lag_s'], 1)}")
    lags = sorted(l["lag_s"] for l in liqs if l["lag_s"] is not None and l["rep"] >= a.big_usd)
    if lags:
        P(f"   крупные: p50 {lags[len(lags) // 2]:.1f} с, min {lags[0]:.1f}, max {lags[-1]:.1f}")
    P("\n3) соседние блоки крупных ликвидаций (tx с адресом заёмщика во входе):")
    for tx, rows in nb.items():
        P(f"   {tx[:12]}: попыток {len(rows)}, успешных {sum(r['ok'] for r in rows)}, отправителей {len({r['from'] for r in rows})}, "
          f"контрактов {len({r['to'] for r in rows})}")
        for r in rows[:12]:
            P(f"      Δb {r['db']:+d} idx {r['idx']} {r['from'][:10]}→{(r['to'] or '')[:10]} {'ok' if r['ok'] else 'ревёрт'} газ {r['gas']}")
    P(f"\n4) позиции с долгом ≥ ${a.min_debt:,.0f}: действия владельца и дни до пересечения процентом (APY {mi['state']['borrowApy']:.2%})")
    P("   долг $ | LTV/LLTV | дней | действий (borrow/repay/supply/withdraw/доливка без займа) | последнее действие, блоков назад | ликвидаций | пересечений")
    apy = mi["state"]["borrowApy"]
    rows = []
    for u in sh:
        d = debt(u, TBA, TBS) / 10 ** ldec
        if d < a.min_debt:
            continue
        mb = max_borrow(u) / 10 ** ldec
        hf = mb / d if d else 0
        days = math.log(hf) / math.log(1 + apy) * 365 if hf > 1 and apy > 0 else 0
        c = collections.Counter(k for _, k, _ in acts[u])
        bb = {x for x, k, _ in acts[u] if k == "borrow"}
        c["topup"] = sum(1 for x, k, _ in acts[u] if k == "supply_coll" and x not in bb)
        rows.append((days, d, hf, c, acts[u][-1][0] if acts[u] else 0, sum(l["u"] == u for l in liqs),
                     sum(x["u"] == u for x in crosses), u))
    for days, d, hf, c, lb, nl, nc, u in sorted(rows)[:25]:
        P(f"   {d:>13,.0f} | {1 / hf:.4f} | {days:5.0f} | {c['borrow']}/{c['repay']}/{c['supply_coll']}/{c['withdraw_coll']}/{c['topup']} | "
          f"{head - lb:,} | {nl} | {nc} | {u}")
    managed = [r for r in rows if r[3]["repay"] + r[3]["topup"] > 0]
    P(f"   из {len(rows)} позиций хоть раз снижали LTV (repay или доливка залога без займа): {len(managed)}, "
      f"долг ${sum(r[1] for r in managed):,.0f} из ${sum(r[1] for r in rows):,.0f}")


if __name__ == "__main__":
    main()
