"""MW-GOV-CAL (09.11.2026): календарь governance Moonwell Base — когда ставят и исполняют, какие классы, сколько денег.

Вопрос владельца 09.11: есть ли закономерность (день недели / час UTC), чтобы держать полосу пути 8 наготове.
Только публичные узлы (Tenderly / mainnet.base.org / dRPC / publicnode), без ключей и без RPC движка. Запуск — Hetzner
через ~/research/bin/run_probe.sh (итог в TG).

  • QueuedTransaction / ExecutedTransaction TemporalGovernor окнами getLogs; начало окна — бинпоиск блока по времени
    (после Denim 05.11 блоки 200 мс — «блоков в сутках» больше не константа);
  • у каждой постановки и исполнения — timestamp блока, вызовы (селекторы), класс:
      risk_cf_down — _setCollateralFactor с понижением (по NewCollateralFactor в tx исполнения),
      risk_feed    — setFeed / setUnderlyingPrice / _setPriceOracle,
      risk_other   — LI / close factor / пауза seize,
      other        — награды, капы, ставки, казна, Merkl;
  • для risk-исполнений: LiquidateBorrow в [N, N + FOLLOW_SEC] — число и сумма repay по цене оракула на N.
Отчёт (stdout): распределение постановок и исполнений по дню недели и часу UTC, задержка очередь → исполнение,
кто исполняет (EOA / контракт, txIndex), risk-события списком.

    mw_gov_calendar.py --out @DIR@/cal.jsonl [--days 400] [--follow-sec 60]
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import threading
import time
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from eth_abi import decode, encode
from eth_utils import keccak

TG = "0x8b621804a7637b781e2bbd58e256a591f2df7d51"           # TemporalGovernor (admin Comptroller)
CMP = "0xfbb21d0380bee3312b33c4353c8936a0f13ef26c"
ORA = "0xec942be8a8114bfd0396a5052c36027f2ca6a9d0"
# 09.11: без ключа на архиве — Tenderly ≤ 1000 блоков, publicnode требует токен, dRPC/blastapi/1rpc ещё меньше,
# Blockscout за Cloudflare-челленджем (и с Hetzner). Остаётся Tenderly ×2 окнами по 1000.
LOG_NODES = ["https://gateway.tenderly.co/public/base", "https://base.gateway.tenderly.co"]
CALL_NODES = ["https://mainnet.base.org", "https://base.drpc.org", "https://base.gateway.tenderly.co",
              "https://base-rpc.publicnode.com"]
LOG_WIN = 1000
LOG_GAP = 0.2
DOW = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]


def T(sig: str) -> str:
    return "0x" + keccak(text=sig).hex()


def S(sig: str) -> str:
    return keccak(text=sig)[:4].hex()


EV_EXEC = T("ExecutedTransaction(address,uint256,bytes)")
EV_QUEUE = T("QueuedTransaction(address,address[],uint256[],bytes[])")
EV_NEW_CF = T("NewCollateralFactor(address,uint256,uint256)")
EV_LIQ = T("LiquidateBorrow(address,address,uint256,address,uint256)")
NAMES = {S(s): s.split("(")[0] for s in (
    "_setCollateralFactor(address,uint256)", "_setReserveFactor(uint256)", "_setInterestRateModel(address)",
    "_setMarketBorrowCaps(address[],uint256[])", "_setMarketSupplyCaps(address[],uint256[])",
    "_setLiquidationIncentive(uint256)", "_setCloseFactor(uint256)", "_supportMarket(address)",
    "_setPriceOracle(address)", "setFeed(string,address)", "_setBorrowPaused(address,bool)",
    "_setMintPaused(address,bool)", "_setSeizePaused(bool)", "_setProtocolSeizeShare(uint256)",
    "setUnderlyingPrice(address,uint256)", "_setRewardDistributor(address)",
    "_updateEndTime(address,address,uint256)", "_updateSupplySpeed(address,address,uint256)",
    "_updateBorrowSpeed(address,address,uint256)", "approve(address,uint256)", "transfer(address,uint256)",
    "acceptConditions()", "_addEmissionConfig(address,address,address,uint256,uint256,uint256)")}
FEED = {"setFeed", "setUnderlyingPrice", "_setPriceOracle"}
RISK_OTHER = {"_setLiquidationIncentive", "_setCloseFactor", "_setSeizePaused", "_setProtocolSeizeShare"}

class RangeError(RuntimeError):
    """Узел режет диапазон getLogs (без ключа ≤ 1000 блоков) — дробить окно, не ретраить."""


_last: dict = {}
_lock = threading.Lock()


def _post(url: str, method: str, params: list, timeout: float = 40):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(url, body, {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
    d = json.loads(urllib.request.urlopen(req, timeout=timeout).read())
    if d.get("error"):
        raise RuntimeError(str(d["error"])[:160])
    return d.get("result")


def rpc(nodes: list, method: str, params: list, tries: int = 14):
    last = None
    for k in range(tries):
        url = nodes[k % len(nodes)]
        with _lock:
            t = max(time.time(), _last.get(url, 0) + LOG_GAP)
            _last[url] = t
        time.sleep(max(0.0, t - time.time()))
        try:
            res = _post(url, method, params)
            if res is not None:
                return res
            last = "null result"                 # пустой ответ = отказ узла, не «нет данных»
        except Exception as e:                    # noqa: BLE001
            last = str(e)[:160]
            if method == "eth_getLogs" and "range" in last.lower() and "large" in last.lower():
                raise RangeError(last) from e
        time.sleep(random.uniform(1, 3) if k < 4 else min(30, 2 ** (k - 2)))
    raise RuntimeError(f"{method}: {last}")


_ts_cache: dict = {}


def block_ts(n: int) -> int:
    if n not in _ts_cache:
        _ts_cache[n] = int(rpc(CALL_NODES, "eth_getBlockByNumber", [hex(n), False])["timestamp"], 16)
    return _ts_cache[n]


def block_at(ts: int, hi: int) -> int:
    lo = 1
    while lo < hi:
        mid = (lo + hi) // 2
        if block_ts(mid) < ts:
            lo = mid + 1
        else:
            hi = mid
    return lo


def scan(frm: int, to: int) -> list:
    wins = list(range(frm, to + 1, LOG_WIN))
    out: list = []
    done = [0]

    def one(i_a):
        i, a = i_a
        q = {"address": TG, "topics": [[EV_EXEC, EV_QUEUE]], "fromBlock": hex(a), "toBlock": hex(min(to, a + LOG_WIN - 1))}
        node = LOG_NODES[i % len(LOG_NODES)]
        order = [node] + [n for n in LOG_NODES if n != node]
        try:
            rows = rpc(order, "eth_getLogs", [q])
        except RangeError:
            rows, b_to = [], min(to, a + LOG_WIN - 1)
            for k, b in enumerate(range(a, b_to + 1, 1000)):
                sq = {**q, "fromBlock": hex(b), "toBlock": hex(min(b_to, b + 999))}
                part = None
                for j in range(len(order) * 3):
                    try:
                        part = rpc([order[(k + j) % len(order)]], "eth_getLogs", [sq], tries=4)
                        break
                    except RuntimeError:                  # RangeError или сбой узла — следующий узел
                        continue
                if part is None:
                    raise RuntimeError(f"getLogs {b}: все узлы режут 1000 блоков")
                rows.extend(part)
        if not isinstance(rows, list):
            raise RuntimeError(f"getLogs {a}: не список")
        with _lock:
            out.extend(rows)
            done[0] += 1
            if done[0] % 2000 == 0:
                print(f"[cal] окон {done[0]}/{len(wins)} логов {len(out)}", file=sys.stderr, flush=True)

    with ThreadPoolExecutor(max_workers=2 * len(LOG_NODES)) as ex:
        list(ex.map(one, enumerate(wins)))
    return sorted(out, key=lambda l: (int(l["blockNumber"], 16), int(l["logIndex"], 16)))


def call(to: str, data: bytes, block: int) -> bytes:
    res = rpc(CALL_NODES, "eth_call", [{"to": to, "data": "0x" + data.hex()}, hex(block)])
    return bytes.fromhex(res[2:])


def fn(sel: str) -> str:
    return NAMES.get(sel, "0x" + sel)


def klass(fns: list, cf: list) -> str:
    if any(c["new"] < c["old"] for c in cf):
        return "risk_cf_down"
    if FEED & set(fns):
        return "risk_feed"
    if RISK_OTHER & set(fns):
        return "risk_other"
    return "other"


def dt(ts: int) -> datetime:
    return datetime.fromtimestamp(ts, tz=timezone.utc)


def hist(rows: list, title: str) -> list:
    out = [f"{title}: {len(rows)}"]
    d = Counter(dt(r["ts"]).weekday() for r in rows)
    out.append("  день: " + "  ".join(f"{DOW[i]} {d.get(i, 0)}" for i in range(7)))
    h = Counter(dt(r["ts"]).hour for r in rows)
    out.append("  час UTC: " + "  ".join(f"{i:02d}:{h[i]}" for i in range(24) if h.get(i)))
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--days", type=float, default=400)
    ap.add_argument("--follow-sec", type=int, default=60)
    a = ap.parse_args()
    t0 = time.time()
    head = int(rpc(CALL_NODES, "eth_blockNumber", []), 16)
    head_ts = block_ts(head)
    frm = block_at(head_ts - int(a.days * 86400), head)
    print(f"[cal] окно {frm}..{head} ({a.days} сут, с {dt(block_ts(frm)):%Y-%m-%d})", file=sys.stderr, flush=True)
    logs = scan(frm, head)
    print(f"[cal] логов {len(logs)} за {time.time() - t0:.0f} с", file=sys.stderr, flush=True)

    queued, execs = [], {}
    for l in logs:
        n = int(l["blockNumber"], 16)
        if l["topics"][0] == EV_QUEUE:
            _r, targets, _v, datas = decode(["address", "address[]", "uint256[]", "bytes[]"], bytes.fromhex(l["data"][2:]))
            fns = [fn(d[:4].hex()) for d in datas]
            queued.append({"kind": "queued", "block": n, "ts": block_ts(n), "tx": l["transactionHash"], "fns": fns})
        else:
            target, _v, data = decode(["address", "uint256", "bytes"], bytes.fromhex(l["data"][2:]))
            e = execs.setdefault(l["transactionHash"], {"kind": "executed", "block": n, "tx": l["transactionHash"],
                                                        "fns": []})
            e["fns"].append(fn(data[:4].hex()))
    li = None
    out = open(a.out, "w")
    for q in queued:
        out.write(json.dumps(q) + "\n")
    for e in execs.values():
        n = e["block"]
        e["ts"] = block_ts(n)
        tx = rpc(CALL_NODES, "eth_getTransactionByHash", [e["tx"]])
        rc = rpc(CALL_NODES, "eth_getTransactionReceipt", [e["tx"]])
        e.update({"from": tx["from"].lower(), "to": (tx.get("to") or "").lower(),
                  "direct": (tx.get("to") or "").lower() == TG, "idx": int(tx["transactionIndex"], 16),
                  "tip_gwei": int(tx.get("maxPriorityFeePerGas") or "0x0", 16) / 1e9})
        cf = []
        for l in rc["logs"]:
            if l["topics"][0] == EV_NEW_CF and l["address"].lower() == CMP:
                m, old, new = decode(["address", "uint256", "uint256"], bytes.fromhex(l["data"][2:]))
                cf.append({"m": m.lower(), "old": old / 1e18, "new": new / 1e18})
        e["cf"] = cf
        e["class"] = klass(e["fns"], cf)
        e["liqs"], e["repay_usd"], e["premium_usd"] = 0, 0.0, 0.0
        if e["class"] != "other":
            end = block_at(e["ts"] + a.follow_sec, head)
            mks = [x.lower() for x in decode(["address[]"], call(CMP, keccak(text="getAllMarkets()")[:4], n))[0]]
            liqs = rpc(LOG_NODES, "eth_getLogs", [{"address": mks, "topics": [EV_LIQ], "fromBlock": hex(n),
                                                   "toBlock": hex(end)}])
            if li is None:
                li = int.from_bytes(call(CMP, keccak(text="liquidationIncentiveMantissa()")[:4], n)[:32], "big") / 1e18
            prices: dict = {}
            for l in liqs:
                _liq, _bor, rep, _mc, _s = decode(["address", "address", "uint256", "address", "uint256"],
                                                  bytes.fromhex(l["data"][2:]))
                ml = l["address"].lower()
                if ml not in prices:
                    prices[ml] = int.from_bytes(call(ORA, keccak(text="getUnderlyingPrice(address)")[:4]
                                                     + encode(["address"], [ml]), n)[:32], "big")
                e["repay_usd"] += rep * prices[ml] / 1e36
            e["liqs"] = len(liqs)
            e["premium_usd"] = e["repay_usd"] * (li * 0.97 - 1)
        out.write(json.dumps(e) + "\n")
        out.flush()
        print(f"[cal] exec {n} {dt(e['ts']):%Y-%m-%d %H:%M} {e['class']} liqs={e['liqs']}", file=sys.stderr, flush=True)
    out.close()

    ex = sorted(execs.values(), key=lambda e: e["ts"])
    qmap = {}
    for q in queued:
        qmap.setdefault(tuple(q["fns"]), []).append(q)
    delays = []
    for e in ex:                                             # пара: та же сигнатура вызовов, последняя постановка до
        cands = [q for q in qmap.get(tuple(e["fns"]), []) if q["ts"] <= e["ts"]]
        if cands:
            delays.append((e["ts"] - cands[-1]["ts"]) / 3600)
    risk = [e for e in ex if e["class"] != "other"]
    rq = [q for q in queued if (FEED | RISK_OTHER | {"_setCollateralFactor"}) & set(q["fns"])]

    days = (head_ts - block_ts(frm)) / 86400
    rep = [f"MW-GOV календарь Moonwell Base: {days:.0f} сут ({dt(block_ts(frm)):%Y-%m-%d} → {dt(head_ts):%Y-%m-%d}), "
           f"{time.time() - t0:.0f} с",
           f"Постановок {len(queued)}, исполнений {len(ex)}; классы исполнений: "
           + ", ".join(f"{k} {v}" for k, v in Counter(e["class"] for e in ex).most_common())]
    rep += hist(queued, "Постановки (все)")
    rep += hist(rq, "Постановки с CF/фидом/рисками")
    rep += hist(ex, "Исполнения (все)")
    rep += hist(risk, "Исполнения risk")
    if delays:
        ds = sorted(delays)
        rep.append(f"Очередь → исполнение, ч: мин {ds[0]:.2f}, медиана {ds[len(ds) // 2]:.2f}, макс {ds[-1]:.2f} "
                   f"(в пределах +5 мин от 24 ч: {sum(1 for d in ds if 24 <= d <= 24 + 5 / 60)}/{len(ds)})")
    gaps = [(b["ts"] - a_["ts"]) / 86400 for a_, b in zip(risk, risk[1:])]
    if gaps:
        rep.append(f"Между risk-исполнениями, сут: медиана {sorted(gaps)[len(gaps) // 2]:.1f}, мин {min(gaps):.1f}, "
                   f"макс {max(gaps):.1f}")
    by = Counter(e["from"] for e in ex)
    rep.append("Исполнители: " + ", ".join(f"{a_[:10]}×{n}" for a_, n in by.most_common(6))
               + f"; напрямую в TemporalGovernor {sum(1 for e in ex if e['direct'])}/{len(ex)}")
    rep.append("Risk-исполнения (дата UTC, класс, ликвидаций за "
               f"{a.follow_sec} с, repay $, премия $, исполнитель, #, tip):")
    for e in risk:
        rep.append(f"  {dt(e['ts']):%Y-%m-%d %a %H:%M} {e['class']} liqs={e['liqs']} repay=${e['repay_usd']:,.0f} "
                   f"prem≈${e['premium_usd']:,.0f} by={e['from'][:10]}{'(TG)' if e['direct'] else ''} "
                   f"#{e['idx']} tip={e['tip_gwei']:.3f} | " + ", ".join(f"{k}×{v}" for k, v in Counter(e["fns"]).items()))
    print("\n".join(rep), flush=True)


if __name__ == "__main__":
    sys.exit(main())
