#!/usr/bin/env python3
"""R2 W2 G3b — кто берёт у prop AMM на Base (Tessera, Metric V1, ElfomoFi, BaiBai).

Разовый снимок, не проба: события сделок prop AMM за окно → tx и квитанции → по каждой tx:
  - верхний контракт (`to`) и ключ (`from`), селектор, tip, позиция в блоке;
  - сколько свопов обычных пулов (S8 `SWAPS`) в той же tx — признак арба «пул ↔ prop AMM» (E1);
  - чистые дельты токенов у `to` и у `from` (Transfer) — арб (всё ≥ 0, что-то > 0) или односторонний своп;
  - ключ из S7 (HyperEVM CEX-DEX, s7_who.json) или нет.
Сводка по `to`: tx, ключей, площадки, доля tx со свопами пулов, доля «арб по дельтам», объём в USD (USDC/WETH-нога).

Адреса — адаптеры DefiLlama dimension-adapters (dexs/tessera, dexs/elfomofi, dexs/baibai.ts, dexs/metric-v1), 29.10.

    python g3b_propamm.py --out DIR [--hours 2] [--s7 s7_who.json]
"""
import argparse
import collections
import concurrent.futures as cf
import gzip
import json
import os
import sys
import threading
import time
import urllib.request

from eth_utils import keccak

RPCS = ["https://base-rpc.publicnode.com", "https://mainnet.base.org", "https://base.drpc.org"]
LOGS_RPCS = ["https://base-rpc.publicnode.com"]           # mainnet.base.org режет getLogs (-32011), drpc free — диапазон
TESSERA = "0x55555522005bcae1c2424d474bfd5ed477749e3e"
ELFOMO = "0xf0f0f0f0fb0d738452efd03a28e8be14c76d5f73"
BAIBAI = "0x98c1d9e102eb2806d902b13186bdc7892ac4ffba"
METRIC_FACTORY = "0x2a53833cc95548cf52c7b159110e22d3a9018f32"
METRIC_FROM = 51352088                                  # первый блок с кодом фабрики (адаптер DefiLlama)
USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
WETH = "0x4200000000000000000000000000000000000006"


def topic(sig):
    return "0x" + keccak(text=sig).hex()


TRADE = {
    topic("TesseraTrade(address,address,uint256,uint256,address)"): "tessera",
    topic("ElfomoTrade(uint256,uint256,address,address,address,address,uint256,uint256)"): "elfomo",
    topic("Fill(address,uint64,address,address,uint256,uint256)"): "baibai",
    topic("Fill(address,uint64,address,address,uint256,uint256,uint256)"): "baibai",
    topic("Swap(address,address,uint256,uint256,uint256)"): "metric",
}
POOL_CREATED = topic("PoolCreated(address,address,address,uint256,address,address,address,address[],"
                     "(uint256,uint256,uint256,uint256,uint256,uint256),uint256,uint256,uint256,uint256,"
                     "uint24,uint24,uint24,uint24,address,int24,uint256[],uint256[])")
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
SWAPS = {                                               # как в w1_denim/src/s8_daily.py
    "0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822": "v2",
    "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67": "v3",
    "0x19b47279256b2a23a1665c810c8d55a1758940ee09377d4f8d26497a3577dc83": "pancake3",
    "0xb3e2773606abfd36b5bd91394b3a54d1398336c65005baf7bf7a05efeffaf75b": "solidly",
    "0x40e9cecb9f5f1f1c5b9c97dec2917b7ee92e57ba5563708daca94dd84ad7112f": "v4",
    "0x2170c741c41531aec20e7c107c24eecfdd15e69c9bb0a8dd37b1840b9e0b207b": "balancer",
    "0x8b3e96f2b889fa771c53c981b40daf005f63f637f1869f707052d15a3dd97140": "curve",
}


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


class Rpc:
    def __init__(self, urls):
        self.urls, self.i, self.lock = urls, 0, threading.Lock()
        self.err = collections.Counter()

    def __call__(self, m, p, tries=8):
        for k in range(tries):
            with self.lock:
                u = self.urls[self.i % len(self.urls)]
                self.i += 1
            try:
                req = urllib.request.Request(u, json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode(),
                                             {"Content-Type": "application/json", "User-Agent": "radar-research"})
                with urllib.request.urlopen(req, timeout=60) as r:
                    res = json.load(r)
                if res.get("result") is not None:
                    return res["result"]
                self.err[u] += 1
            except Exception:                            # noqa: BLE001
                self.err[u] += 1
            time.sleep(0.4 * (k + 1))
        return None


def h2i(x):
    return int(x, 16) if x and x != "0x" else 0


def a32(w):
    return "0x" + w[-40:].lower()


LOST = []                                               # диапазоны, где getLogs так и не ответил — в meta, не молча


def get_logs(rpc, addrs, topics0, b0, b1, step):
    out, b, n = [], b0, 0
    while b <= b1:
        n += 1
        if n % 10 == 0:
            log(f"  getLogs {b}/{b1} шаг {step}, событий {len(out)}")
        e = min(b + step - 1, b1)
        r = rpc("eth_getLogs", [{"address": addrs, "topics": [topics0], "fromBlock": hex(b), "toBlock": hex(e)}])
        if r is None:
            if step > 50:
                step //= 2
                continue
            log(f"getLogs {b}-{e} пусто после ретраев")
            LOST.append((b, e, len(addrs)))
            r = []
        out += r
        b = e + 1
    return out


def metric_pools(rpc, head):
    logs = get_logs(rpc, [METRIC_FACTORY], [POOL_CREATED], METRIC_FROM, head, 200_000)
    pools = {}
    for lg in logs:
        pools[a32(lg["topics"][1])] = (a32(lg["topics"][2]), a32(lg["topics"][3]))
    return pools


def trade_leg(lg, venue, pools):
    """→ (token_in, amount_in, token_out, amount_out) или None."""
    d = lg["data"][2:]
    w = [d[i:i + 64] for i in range(0, len(d), 64)]
    if venue == "tessera":
        return a32(w[0]), int(w[2], 16), a32(w[1]), int(w[3], 16)
    if venue == "elfomo":
        return a32(w[2]), int(w[4], 16), a32(w[3]), int(w[5], 16)
    if venue == "baibai":                                # base (topic1), taker (topic3); data: tokenIn, amountIn, amountOut[, fee]
        base, tin = a32(lg["topics"][1]), a32(w[0])
        return tin, int(w[1], 16), None, int(w[2], 16)
    if venue == "metric":
        t0, t1 = pools[lg["address"].lower()]
        deltas = int(w[1], 16)
        d0, d1 = deltas >> 128, deltas & ((1 << 128) - 1)
        d0 -= (1 << 128) if d0 >> 127 else 0
        d1 -= (1 << 128) if d1 >> 127 else 0
        return (t0, d0, t1, -d1) if d0 > 0 else (t1, d1, t0, -d0)  # «+ = пул получил токен»
    return None


def usd_of(leg, eth_usd):
    tin, ain, tout, aout = leg
    for t, a in ((tin, ain), (tout, aout)):
        if t == USDC:
            return abs(a) / 1e6
        if t == WETH:
            return abs(a) / 1e18 * eth_usd
    return 0.0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--hours", type=float, default=2)
    ap.add_argument("--s7", default=os.path.expanduser("~/research/runs/hap_paper_20261027_2119/s7_who.json"))
    ap.add_argument("--eth-usd", type=float, default=0, help="0 → берём из Chainlink ETH/USD на Base")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    rpc, lrpc = Rpc(RPCS), Rpc(LOGS_RPCS)
    head = h2i(rpc("eth_blockNumber", []))
    b0 = head - int(a.hours * 1800)                      # 2 с блок
    eth = a.eth_usd or h2i(rpc("eth_call", [{"to": "0x71041dddad3595f9ced3dccfbe3d1f4b0a16bb70",
                                              "data": "0xfeaf968c"}, "latest"])[2 + 64:2 + 128]) / 1e8
    s7 = {x["addr"].lower() for x in json.load(open(a.s7))["addrs"]} if os.path.exists(a.s7) else set()
    log(f"окно {b0}..{head} ({a.hours} ч), ETH ${eth:,.0f}, ключей S7 {len(s7)}")

    cache = os.path.join(a.out, "metric_pools.json")
    if os.path.exists(cache):
        pools = {k: tuple(v) for k, v in json.load(open(cache)).items()}
    else:
        pools = metric_pools(lrpc, head)
        json.dump(pools, open(cache, "w"))
    log(f"пулов Metric: {len(pools)}")
    addrs = [TESSERA, ELFOMO, BAIBAI] + sorted(pools)
    logs = []
    for i in range(0, len(addrs), 8):                    # publicnode не тянет 40 адресов в одном getLogs (29.10)
        logs += get_logs(lrpc, addrs[i:i + 8], sorted(TRADE), b0, head, 1800)
        log(f"  адреса {i + 8}/{len(addrs)}, событий {len(logs)}")
    logs = [lg for lg in logs if not (TRADE[lg["topics"][0]] == "metric" and lg["address"].lower() not in pools)]
    log(f"событий сделок: {len(logs)}")

    by_tx = collections.defaultdict(list)
    for lg in logs:
        v = TRADE[lg["topics"][0]]
        by_tx[lg["transactionHash"]].append((v, trade_leg(lg, v, pools), lg))

    def fetch(h):
        return h, rpc("eth_getTransactionByHash", [h]), rpc("eth_getTransactionReceipt", [h])

    rows = []
    with cf.ThreadPoolExecutor(12) as ex:
        for n, (h, tx, rc) in enumerate(ex.map(fetch, by_tx)):
            if n % 500 == 0:
                log(f"tx {n}/{len(by_tx)}")
            if not tx or not rc:
                continue
            to, fr = (tx.get("to") or "").lower(), tx["from"].lower()
            pool_swaps = collections.Counter(SWAPS[lg["topics"][0]] for lg in rc["logs"]
                                             if lg["topics"] and lg["topics"][0] in SWAPS)
            delta = {to: collections.Counter(), fr: collections.Counter()}
            for lg in rc["logs"]:
                if lg["topics"] and lg["topics"][0] == TRANSFER and len(lg["topics"]) == 3:
                    src, dst, amt = a32(lg["topics"][1]), a32(lg["topics"][2]), h2i(lg["data"])
                    tok = lg["address"].lower()
                    if src in delta:
                        delta[src][tok] -= amt
                    if dst in delta:
                        delta[dst][tok] += amt
            venues = [v for v, _, _ in by_tx[h]]
            usd = sum(usd_of(leg, eth) for _, leg, _ in by_tx[h] if leg)
            prio = h2i(tx.get("maxPriorityFeePerGas") or "0x0")
            gas_wei = h2i(rc["gasUsed"]) * h2i(rc.get("effectiveGasPrice") or "0x0") + h2i(rc.get("l1Fee") or "0x0")
            rows.append({"h": h, "b": h2i(tx["blockNumber"]), "i": h2i(tx["transactionIndex"]), "from": fr, "to": to,
                         "sel": tx["input"][:10], "ok": rc["status"] == "0x1", "venues": venues, "usd": round(usd, 2),
                         "pool_swaps": dict(pool_swaps), "prio_gwei": prio / 1e9, "gas_usd": gas_wei / 1e18 * eth,
                         "d_to": {k: v for k, v in delta[to].items() if v}, "d_from": {k: v for k, v in delta[fr].items() if v},
                         "s7": fr in s7, "taker_ev": [a32(lg["topics"][3]) if v == "baibai" else
                                                      (a32(lg["topics"][1]) if v == "metric" else
                                                       ("0x" + lg["data"][2 + 24:2 + 64]) if v == "elfomo"
                                                       else None) for v, _, lg in by_tx[h]]})
    with gzip.open(os.path.join(a.out, "txs.jsonl.gz"), "wt") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    json.dump({"b0": b0, "head": head, "hours": a.hours, "eth": eth, "pools": pools, "rpc_err": dict(rpc.err), "logs_rpc_err": dict(lrpc.err), "lost": LOST},
              open(os.path.join(a.out, "meta.json"), "w"))

    # сводка по верхнему контракту
    agg = collections.defaultdict(lambda: {"tx": 0, "keys": set(), "venues": collections.Counter(), "usd": 0.0,
                                           "with_pool": 0, "arb_like": 0, "s7": 0, "sel": collections.Counter(),
                                           "prio": [], "gas_usd": 0.0})
    for r in rows:
        o = agg[r["to"]]
        o["tx"] += 1
        o["keys"].add(r["from"])
        o["venues"].update(set(r["venues"]))
        o["usd"] += r["usd"]
        o["with_pool"] += bool(r["pool_swaps"])
        d = r["d_to"] or r["d_from"]
        o["arb_like"] += bool(d) and all(v >= 0 for v in d.values())
        o["s7"] += r["s7"]
        o["sel"][r["sel"]] += 1
        o["prio"].append(r["prio_gwei"])
        o["gas_usd"] += r["gas_usd"]
    k = 24 / a.hours
    tot = sum(o["usd"] for o in agg.values())
    venue_usd = collections.Counter()
    for r in rows:
        for v in set(r["venues"]):
            venue_usd[v] += r["usd"] / len(set(r["venues"]))
    print(f"G3b prop AMM Base: блоки {b0}..{head} ({a.hours} ч), tx {len(rows)}, событий {len(logs)}, "
          f"объём ≈ ${tot * k / 1e6:,.1f}M/сут (по USDC/WETH-ноге), ETH ${eth:,.0f}")
    print("по площадкам, $M/сут:", {v: round(x * k / 1e6, 1) for v, x in venue_usd.most_common()})
    print("to | tx/сут | ключей | площадки | $M/сут | доля | с пулом | арб по дельтам | S7 | селектор | tip p50 gwei | газ $/сут")
    for to, o in sorted(agg.items(), key=lambda x: -x[1]["usd"])[:40]:
        pr = sorted(o["prio"])[len(o["prio"]) // 2]
        print(f"{to} | {o['tx'] * k:,.0f} | {len(o['keys'])} | {dict(o['venues'])} | {o['usd'] * k / 1e6:.2f} | "
              f"{o['usd'] / tot:.1%} | {o['with_pool'] / o['tx']:.0%} | {o['arb_like'] / o['tx']:.0%} | {o['s7']} | "
              f"{o['sel'].most_common(1)[0][0]} | {pr:.4f} | {o['gas_usd'] * k:,.0f}")
    print("ключи S7:", sum(r["s7"] for r in rows), "tx;",
          collections.Counter(r["to"] for r in rows if r["s7"]).most_common(5))
    print("ошибки RPC:", dict(rpc.err), "getLogs:", dict(lrpc.err), "потеряно диапазонов:", LOST)


if __name__ == "__main__":
    main()
