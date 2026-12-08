#!/usr/bin/env python3
"""R2 W1 (Denim) — ежедневный снимок рынка атомарного арбитража Base: база «до» 05.11.2026 18:00 UTC и «после».

Копия `hyperarb_paper/src/s8_atomic_arb.py` (S8, 28.10), заморожена как измерительный инструмент: определения арба,
газа и цен те же, чтобы «до» и «после» мерились одинаково. Отличия от S8:
  - окно — календарные сутки UTC (--day), а не «последние 24 ч»;
  - выборка — доля блоков (--share, по умолчанию 5%), а не число блоков: после Denim блоков в 10 раз больше и
    в каждом в ~10 раз меньше tx, при фиксированном числе блоков выборка tx упала бы в 10 раз;
  - бэкран из предыдущего блока (br1): после Denim событие и арб чаще в разных блоках по 200 мс, поэтому для блоков
    после активации берём и квитанции b−1 (тот же пул у чужой tx среди 5 последних tx блока b−1); br — как в S8 (тот же пул у чужой tx в i−1…i−3 того же блока);
  - метаданные блоков: сек/блок, gasLimit, gasUsed (по каждому 20-му блоку выборки);
  - 29.10: tx с событиями ликвидности (LP_EVENTS) — kind=lp, не арб; дни до 29.10 размечаются в отчёте по контракту;
  - по каждому дню пишем summary_<chain>.json и contracts_<chain>.json в --data-root/<день>/ и печатаем
    тренд по всем дням + «новые» контракты (не встречались ни в одном прошлом дне) и выпавшие из топ-20.

    python s8_daily.py [--day 2026-10-27] [--share 0.05] [--data-root ~/research/data/w1_s8] [--report-only]
"""
import argparse
import collections
import concurrent.futures as cf
import contextlib
import datetime as dt
import glob
import io
import gzip
import json
import os
import statistics
import sys
import threading
import time
import urllib.error
import urllib.request

CHAINS = {
    "base": {"rpc": ["https://mainnet.base.org", "https://base-rpc.publicnode.com", "https://base.drpc.org"],
             "weth": "0x4200000000000000000000000000000000000006", "paprika": "base"},
    "arb": {"rpc": ["https://arb1.arbitrum.io/rpc", "https://arbitrum-one-rpc.publicnode.com", "https://arbitrum.drpc.org"],
            "weth": "0x82af49447d8a07e3bd95bd0d56f35241523fbab1", "paprika": "arbitrum"},
    "rh": {"rpc": ["https://rpc.mainnet.chain.robinhood.com", "https://robinhood.drpc.org"],   # W2 G3a: Robinhood Chain 4663
           "weth": "0x0bd7d308f8e1639fab988df18a8011f41eacad73", "paprika": "robinhood"},
}
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
SWAPS = {
    "0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822": "v2",
    "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67": "v3",       # + Algebra v1, Slipstream
    "0x19b47279256b2a23a1665c810c8d55a1758940ee09377d4f8d26497a3577dc83": "pancake3",
    "0xb3e2773606abfd36b5bd91394b3a54d1398336c65005baf7bf7a05efeffaf75b": "solidly",  # Aerodrome / Velodrome v2
    "0x40e9cecb9f5f1f1c5b9c97dec2917b7ee92e57ba5563708daca94dd84ad7112f": "v4",       # пул = topic1 (id)
    "0x2170c741c41531aec20e7c107c24eecfdd15e69c9bb0a8dd37b1840b9e0b207b": "balancer",  # пул = topic1 (poolId)
    "0x8b3e96f2b889fa771c53c981b40daf005f63f637f1869f707052d15a3dd97140": "curve",
    "0xb2e76ae99761dc136e598d4a629bb347eccb9532a5f8bbd72e18467c3c34cc98": "curve",
    "0xd013ca23e77a65003c2c659c5442c00c805371b7fc1ebd4c206c41d1536bd90b": "curve",
}
POOL_IN_TOPIC = {"v4", "balancer"}
LIQS = {
    "0xe413a321e8681d831f4dbccbca790d2952b56f977908e45be37335533e005286": "aave",
    "0xa4946ede45d0c6f06a0f5ce92c9ad3b4751452d2fe0e25010783bcab57a67e41": "morpho",
    "0x9850ab1af75177e4a9201c65a2cf7976d5d28e40ef63494b44366f86b2f9412e": "comet",
    "0x298637f684da70674f26509b10f07ec2fbc77a335ab1e7d6215a4b2484d8bb52": "compound2",
}
LP_EVENTS = {                    # движение ликвидности позиции: менеджеры LP/харвест (29.10: 38 из 54 «одиночек») — не арб
    "0x7a53080ba414158be7ec69b987b5fb7d07dee101fe85488f0853ae16239d0bde",  # v3/Slipstream пул Mint
    "0x0c396cd989a39f4459b5fa1aed6a9a8dcdbc45908acfd67e028cd568da98982c",  # v3/Slipstream пул Burn
    "0x3067048beee31b25b2f1681f88dac838c8bba36af25bfb2b7cf7473a5847e35f",  # NPM IncreaseLiquidity
    "0x0f8712c47eb813e705bf827a60bdd551e6f2e055b4a1c2004304d52208a5a513",  # Slipstream NPM IncreaseLiquidity
    "0x26f6a048ee9138f2c0ce266f322cb99228e8d619ae2bff30c67f8dcf9d2377b4",  # NPM DecreaseLiquidity
    "0xf208f4912782fd25c7f114ca3723a2d5dd6f3bcc3ac8db5af63baa85f711d5ec",  # v4 ModifyLiquidity
    "0x4c209b5fc8ad50758f13e2e1088ba56a560dff690a1c6fef26394f4c03821c4f",  # v2 Mint
    "0xdccd412f0b1252819cb1fd330b93224ca42612892bb3f4f789976e6d81936496",  # v2 Burn
    "0x2f00e3cdd69a77be7ed215ec7b2a36784dd158f921fca79ac29deffa353fe6ee",  # Solidly Mint
    "0x5d624aa9c148153ab3446c1b154f660ee7701e549fe9b62dab7171b1c80e6fa2",  # Solidly Burn
}
NOT_SEARCHER = {                 # не серчеры: остаток/положительное проскальзывание агрегаторов и солверов (29.10)
    "0x9008d19f58aabd9ed0d60971565aa8510560ab41",  # CoW GPv2Settlement
    "0x1231deb6f5749ef6ce6943a275a1d3e7486f4eae",  # LI.FI Diamond
    "0x24b271d7ce7ee5e5807a68050eb9a7c3cf93dcc0",  # агрегатор Robinhood: USDG → ~15 пулов → токен пользователю + комиссия (29.10)
}
ZERO = "0x" + "0" * 40
TAIL_USD = 100                   # арб-tx ≥ $100 — хвост: в 5%-выборке единицы, ×k раздувает (21.10, 24.10)
CORE_USD = 10                    # ядро: арб-tx < $10 у контрактов с ≥ CORE_MIN_N арб-tx в выборке (31.10: за 30.10
CORE_MIN_N = 3                   #   13 tx по $10–100 ×20 = 39% валового, 4 одиночки — $2.3k) — сравнение до/после Denim
GAS_OUTLIER_WEI = 5 * 10 ** 16   # одиночная tx с газом ≥ 0.05 ETH — выброс (21.10: 5.2 ETH × 20)
MAX_PROFIT_SHARE = 0.25          # прибыль токена ≤ 25% отправленного: отсекает выводы, снятие ликвидности, харвест
STABLE = {"usdc", "usdt", "usdbc", "dai", "usdc.e", "usdt0", "usd₮0", "usdg"}
DENIM_TS = 1793901600                                # 05.11.2026 18:00:00 UTC (base/base v1.5.1)
S7_WHO = os.path.expanduser("~/research/runs/hap_paper_20261027_2119/s7_who.json")


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


def post(url, payload, timeout=30):
    req = urllib.request.Request(url, json.dumps(payload).encode(),
                                 {"Content-Type": "application/json", "User-Agent": "radar-research"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


class Rpc:
    def __init__(self, urls):
        self.urls, self.i, self.lock = urls, 0, threading.Lock()
        self.err = collections.Counter()

    def __call__(self, m, p, tries=6):
        for k in range(tries):
            with self.lock:
                u = self.urls[self.i % len(self.urls)]
                self.i += 1
            try:
                r = post(u, {"jsonrpc": "2.0", "id": 1, "method": m, "params": p})
                if r.get("result") is not None:
                    return r["result"]
                self.err[u] += 1
            except Exception:                            # noqa: BLE001
                self.err[u] += 1
            time.sleep(0.3 * (k + 1))
        return None


def ts_of(rpc, b):
    return int(rpc("eth_getBlockByNumber", [hex(b), False])["timestamp"], 16)


def block_at(rpc, t, hi):
    lo = 1
    while lo < hi:
        mid = (lo + hi) // 2
        if ts_of(rpc, mid) < t:
            lo = mid + 1
        else:
            hi = mid
    return lo


def h2i(x):
    return int(x, 16) if x and x != "0x" else 0


def parse_block(chain, b, recs):
    """→ строки tx (компактно) для блока b."""
    weth = CHAINS[chain]["weth"]
    prices = [h2i(r.get("effectiveGasPrice")) for r in recs]
    base_fee = min((p for p in prices if p > 0), default=0)
    out, pools_by_idx = [], {}
    for r in recs:
        to = (r.get("to") or "").lower()
        if not to:
            continue
        fr = r["from"].lower()
        idx = h2i(r["transactionIndex"])
        egp = h2i(r.get("effectiveGasPrice"))
        if egp == 0:                                     # системные / депозитные tx L2
            continue
        cost = h2i(r["gasUsed"]) * egp + h2i(r.get("l1Fee"))
        B = {fr, to}
        delta, sent = collections.defaultdict(int), collections.defaultdict(int)
        got, gave = collections.defaultdict(set), collections.defaultdict(set)
        pools, nswap, liq, lp = set(), 0, None, False
        for lg in r["logs"]:
            tp = lg["topics"]
            if not tp:
                continue
            t0, addr = tp[0], lg["address"].lower()
            lp = lp or t0 in LP_EVENTS
            if t0 == TRANSFER and len(tp) == 3:
                src, dst = "0x" + tp[1][-40:], "0x" + tp[2][-40:]
                amt = h2i(lg["data"][:66])
                if addr == weth and ZERO in (src, dst):
                    continue
                if dst in B and src not in B:
                    delta[addr] += amt
                elif src in B and dst not in B:
                    delta[addr] -= amt
                    sent[addr] += amt
                got[dst].add(addr)
                gave[src].add(addr)
            elif t0 in SWAPS:
                nswap += 1
                pools.add(tp[1].lower() if SWAPS[t0] in POOL_IN_TOPIC and len(tp) > 1 else addr)
            elif t0 in LIQS:
                liq = LIQS[t0]
        hop = {a for a in got if a not in B and a != ZERO and gave.get(a) and got[a] != gave[a]}
        pools |= hop
        hops = max(nswap, len(hop))
        d = {k: v for k, v in delta.items() if v}
        kind = "other"
        if r["status"] == "0x1" and liq:
            kind = "liq"
        elif lp:
            kind = "lp"
        elif (r["status"] == "0x1" and hops >= 2 and d and all(v > 0 for v in d.values())
              and all(sent[t] and v <= MAX_PROFIT_SHARE * sent[t] for t, v in d.items())):
            kind = "arb"
        elif hops:
            kind = "swap"
        row = {"b": b, "i": idx, "f": fr, "t": to, "s": int(r["status"], 16), "g": str(cost), "h": hops, "k": kind,
               "pf": round((egp - base_fee) / 1e9, 6)}
        if kind in ("arb", "liq"):
            row["d"] = {k: str(v) for k, v in d.items()}
            if kind == "arb":
                row["_pools"] = list(pools)
            row["x"] = r["transactionHash"]
            if liq:
                row["lq"] = liq
        pools_by_idx[idx] = (pools, B)
        out.append(row)
    for row in out:                                       # бэкран: тот же пул у чужой tx в i−1…i−3
        if row["k"] != "arb":
            continue
        mine = pools_by_idx[row["i"]][0]
        row["br"] = any(j in pools_by_idx and (pools_by_idx[j][0] & mine) and not (pools_by_idx[j][1] & {row["f"], row["t"]})
                        for j in range(row["i"] - 3, row["i"]))
    return out, len(recs), pools_by_idx


def collect(chain, out, t0, t1, share, workers, denim_ts=DENIM_TS):
    rpc = Rpc(CHAINS[chain]["rpc"])
    tip = h2i(rpc("eth_blockNumber", []))
    b0, b1 = block_at(rpc, t0, tip), block_at(rpc, t1, tip)
    t_tip = ts_of(rpc, tip)
    b_denim = block_at(rpc, denim_ts, tip) if t_tip >= denim_ts else None
    rng = b1 - b0
    stride = max(1, rng // max(200, int(share * rng)))
    blocks = list(range(b0, b1, stride))
    log(chain, f"блоки {b0}…{b1} ({rng}), шаг {stride}, выборка {len(blocks)}, блок Denim {b_denim}")
    meta = {"chain": chain, "b0": b0, "tip": b1, "t0": t0, "t_tip": t1, "stride": stride, "n_blocks": len(blocks),
            "range": rng, "ok": 0, "tx": 0, "b_denim": b_denim, "sec_per_block": (t1 - t0) / max(1, rng)}
    fn = f"{out}/txs_{chain}.jsonl.gz"
    lock = threading.Lock()
    hdr = []
    with gzip.open(fn, "wt") as fo, cf.ThreadPoolExecutor(workers) as ex:
        def job(k, b):
            recs = rpc("eth_getBlockReceipts", [hex(b)])
            if recs is None:
                return b, None, None
            res = parse_block(chain, b, recs)
            prev = None
            if b_denim is not None and b > b_denim:            # после Denim: пулы чужих tx в блоке b−1
                pr = rpc("eth_getBlockReceipts", [hex(b - 1)])
                if pr is not None:                             # только хвост b−1 (5 последних tx): иначе фон
                    pb = parse_block(chain, b - 1, pr)[2]       # активных пулов даёт «бэкран» почти всегда
                    prev = {i: pb[i] for i in sorted(pb)[-5:]}
            if k % 20 == 0:
                h = rpc("eth_getBlockByNumber", [hex(b), False])
                if h:
                    with lock:
                        hdr.append((h2i(h["gasLimit"]), h2i(h["gasUsed"])))
            return b, res, prev
        futs = [ex.submit(job, k, b) for k, b in enumerate(blocks)]
        for n, fut in enumerate(cf.as_completed(futs), 1):
            b, res, prev = fut.result()
            if res is None:
                continue
            rows, ntx, _ = res
            if prev is not None:
                for row in rows:
                    if row["k"] == "arb":
                        mine = {p for p in row.pop("_pools", ())}
                        row["br1"] = any((pl & mine) and not (bb & {row["f"], row["t"]}) for pl, bb in prev.values())
            for row in rows:
                row.pop("_pools", None)
            with lock:
                meta["ok"] += 1
                meta["tx"] += ntx
                for row in rows:
                    fo.write(json.dumps(row, separators=(",", ":")) + "\n")
            if n % 500 == 0:
                log(chain, f"{n}/{len(blocks)} ошибок RPC {dict(rpc.err)}")
    meta["rpc_err"] = dict(rpc.err)
    meta["gas_limit_p50"] = pct([g for g, _ in hdr], .5)
    meta["gas_used_p50"] = pct([u for _, u in hdr], .5)
    json.dump(meta, open(f"{out}/meta_{chain}.json", "w"))
    log(chain, "готово", meta)


# ------------------------------------------------------------------ отчёт

def paprika(net, addr):
    for k in range(5):                                   # 429 бывает пачками — ждём, а не пишем «без цены»
        try:
            req = urllib.request.Request(f"https://api.dexpaprika.com/networks/{net}/tokens/{addr}",
                                         headers={"User-Agent": "radar-research"})
            d = json.load(urllib.request.urlopen(req, timeout=20))
            p = (d.get("summary") or {}).get("price_usd")
            return {"p": float(p) if p else None, "dec": d.get("decimals"), "sym": d.get("symbol"),
                    "liq": (d.get("summary") or {}).get("liquidity_usd")}
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return {"p": None, "dec": None, "sym": None, "liq": None}
        except Exception:                                # noqa: BLE001
            pass
        time.sleep(3 * (k + 1))
    return None


def prices_for(out, chain, rows):
    fn = f"{out}/prices_{chain}.json"
    cache = json.load(open(fn)) if os.path.exists(fn) else {}
    cnt = collections.Counter(t for r in rows if r["k"] in ("arb", "liq") for t in r["d"])
    need = [t for t, _ in cnt.most_common(250) if not cache.get(t)]
    need.append(CHAINS[chain]["weth"]) if not cache.get(CHAINS[chain]["weth"]) else None
    for t in need:
        cache[t] = paprika(CHAINS[chain]["paprika"], t)
        time.sleep(0.4)
    log(chain, f"цены: запрошено {len(need)}, нет ответа {sum(1 for t in need if cache[t] is None)}")
    json.dump(cache, open(fn, "w"))
    return cache


def usd(px, tok, raw):
    q = px.get(tok)
    if not q or q.get("p") is None or q.get("dec") is None:
        return None
    if (q.get("liq") or 0) < 20_000 and (q.get("sym") or "").lower() not in STABLE:
        return None                                       # цена тонкого токена — не верим
    return int(raw) / 10 ** q["dec"] * q["p"]


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else 0


def lp_contracts(root, chain, sample):
    """Контракты-менеджеры LP: по одной арб-tx на контракт смотрим события ликвидности (LP_EVENTS).
    Нужно для дней, собранных до 29.10 (тогда parse_block ещё не знал kind=lp); кэш — в корне данных, общий для дней."""
    fn = f"{root}/lp_contracts_{chain}.json"
    cache = json.load(open(fn)) if os.path.exists(fn) else {}
    need = [a for a in sample if a not in cache]
    if need:
        rpc = Rpc(CHAINS[chain]["rpc"])
        with cf.ThreadPoolExecutor(4) as ex:
            for a, rc in zip(need, ex.map(lambda a: rpc("eth_getTransactionReceipt", [sample[a]]), need)):
                if rc is not None:
                    cache[a] = any(lg["topics"] and lg["topics"][0] in LP_EVENTS for lg in rc["logs"])
        json.dump(cache, open(fn, "w"))
        log(chain, f"разметка LP: проверено {len(need)}, из них LP {sum(cache.get(a, False) for a in need)}")
    return {a for a in sample if cache.get(a)}


def report(out, chain, s7_keys):
    meta = json.load(open(f"{out}/meta_{chain}.json"))
    fn = f"{out}/txs_{chain}.jsonl.gz"
    arb_to, all_wei, sample = set(), 0, {}              # два прохода: в память — только tx арб-контрактов и S7
    for x in gzip.open(fn, "rt"):
        r = json.loads(x)
        all_wei += int(r["g"])
        if r["k"] == "arb":
            arb_to.add(r["t"])
            sample.setdefault(r["t"], r["x"])
    lp_to = lp_contracts(os.path.dirname(out), chain, sample) | (NOT_SEARCHER & arb_to)
    arb_to -= lp_to
    rows = [r for r in map(json.loads, gzip.open(fn, "rt")) if r["k"] == "liq" or r["t"] in arb_to or r["f"] in s7_keys]
    n_lp = sum(1 for x in gzip.open(fn, "rt") if '"k":"lp"' in x or ('"k":"arb"' in x and json.loads(x)["t"] in lp_to))
    for r in rows:
        if r["k"] == "arb" and r["t"] in lp_to:
            r["k"] = "lp"
    px = prices_for(out, chain, rows)
    eth = (px.get(CHAINS[chain]["weth"]) or {}).get("p") or 0
    hours = (meta["t_tip"] - meta["t0"]) / 3600
    k = meta["range"] / max(1, meta["ok"]) * 24 / hours            # множитель «выборка → сутки»
    P = print
    P(f"\n=== {chain.upper()} === окно {hours:.0f} ч, блоков {meta['range']}, взято {meta['ok']}/{meta['n_blocks']} "
      f"(шаг {meta['stride']}), tx в выборке {meta['tx']}; ETH ${eth:,.0f}; ×{k:.1f} → сутки; ошибки RPC {meta.get('rpc_err')}")

    arbs = [r for r in rows if r["k"] == "arb"]
    unpriced, unpriced_tx = 0, 0
    for r in arbs + [r for r in rows if r["k"] == "liq"]:
        v = [usd(px, t, a) for t, a in r["d"].items()]
        r["usd"] = sum(x for x in v if x is not None)
        if any(x is None for x in v):
            unpriced_tx += 1
            if r["usd"] == 0:
                unpriced += 1
    op = collections.defaultdict(lambda: {"gross": 0.0, "gas_arb": 0, "gas_waste": 0, "n_arb": 0, "n_rev": 0, "n_noop": 0,
                                          "keys": set(), "profits": [], "br": 0, "idx": [], "pf": []})
    for r in rows:
        if r["t"] not in arb_to:
            continue
        o = op[r["t"]]
        o["keys"].add(r["f"])
        g = int(r["g"])
        if r["k"] == "arb":
            o["gross"] += r["usd"]
            o["gas_arb"] += g
            o["n_arb"] += 1
            o["profits"].append(r["usd"])
            o["br"] += r.get("br", False)
            o["idx"].append(r["i"])
            o["pf"].append(r["pf"])
        elif r["s"] == 0:
            o["gas_waste"] += g
            o["n_rev"] += 1
        else:
            o["gas_waste"] += g
            o["n_noop"] += 1
    for o in op.values():
        o["gas_usd"] = (o["gas_arb"] + o["gas_waste"]) / 1e18 * eth
        o["net"] = o["gross"] - o["gas_usd"]
    G = sum(o["gross"] for o in op.values())
    GA = sum(o["gas_arb"] for o in op.values()) / 1e18 * eth
    GW = sum(o["gas_waste"] for o in op.values()) / 1e18 * eth
    all_gas = all_wei / 1e18 * eth
    P(f"арб-tx {len(arbs)} (×k ≈ {len(arbs) * k:,.0f}/сут), контрактов {len(arb_to)}; без цены полностью {unpriced}, частично {unpriced_tx}")
    P(f"исключены как LP (движение ликвидности) и агрегаторы/солверы: tx {n_lp} (×k ≈ {n_lp * k:,.0f}/сут), контрактов-«арбов» до 29.10 {len(lp_to)}")
    P(f"ВАЛОВО ${G * k:,.0f}/сут | газ удачных ${GA * k:,.0f} | газ ревёртов+пустых у тех же контрактов ${GW * k:,.0f} "
      f"| ЧИСТО ${(G - GA - GW) * k:,.0f}/сут   (весь газ сети ${all_gas * k:,.0f}/сут)")
    pr = [r["usd"] for r in arbs]
    body = [r for r in arbs if r["usd"] < TAIL_USD]
    tail = [r for r in arbs if r["usd"] >= TAIL_USD]
    GB = sum(r["usd"] for r in body)
    GAB = sum(int(r["g"]) for r in body if r["t"] in arb_to) / 1e18 * eth
    wrows = [r for r in rows if r["t"] in arb_to and r["k"] != "arb"]
    GWB = sum(int(r["g"]) for r in wrows if int(r["g"]) < GAS_OUTLIER_WEI) / 1e18 * eth
    gout = [r for r in wrows if int(r["g"]) >= GAS_OUTLIER_WEI]
    P(f"ТЕЛО (арб-tx < ${TAIL_USD}, газ без выбросов ≥ {GAS_OUTLIER_WEI / 1e18} ETH): валово ${GB * k:,.0f}/сут, "
      f"чисто ${(GB - GAB - GWB) * k:,.0f}/сут | ХВОСТ: в выборке {len(tail)} арб-tx ≥ ${TAIL_USD} на ${sum(r['usd'] for r in tail):,.0f} "
      f"(без ×k) | выбросов газа {len(gout)} на {sum(int(r['g']) for r in gout) / 1e18:.2f} ETH (без ×k)")
    core_to = {a for a, o in op.items() if o["n_arb"] >= CORE_MIN_N}
    core = [r for r in arbs if r["usd"] < CORE_USD and r["t"] in core_to]
    GC = sum(r["usd"] for r in core)
    GAC = sum(int(r["g"]) for r in core) / 1e18 * eth
    GWC = sum(int(r["g"]) for r in wrows if r["t"] in core_to and int(r["g"]) < GAS_OUTLIER_WEI) / 1e18 * eth
    P(f"ЯДРО (арб-tx < ${CORE_USD} у контрактов с ≥ {CORE_MIN_N} арб-tx в выборке, газ их ревёртов/пустых без выбросов): "
      f"валово ${GC * k:,.0f}/сут, чисто ${(GC - GAC - GWC) * k:,.0f}/сут, контрактов {len(core_to)}")
    pfs = [r["pf"] for r in arbs]
    br1n = [r for r in arbs if "br1" in r]
    P(f"блок: {meta.get('sec_per_block', 0):.2f} с, gasLimit p50 {meta.get('gas_limit_p50', 0) / 1e6:.0f}M, gasUsed p50 "
      f"{meta.get('gas_used_p50', 0) / 1e6:.1f}M; tip арб-tx gwei p50 {pct(pfs, .5):.4f} p90 {pct(pfs, .9):.4f}; "
      f"бэкран из блока b−1 (после Denim): {sum(r['br1'] for r in br1n) / max(1, len(br1n)):.0%} из {len(br1n)}")
    P(f"прибыль на арб-tx: p50 ${pct(pr, .5):.3f} p90 ${pct(pr, .9):.2f} p99 ${pct(pr, .99):.1f} max ${max(pr or [0]):,.0f}; "
      f"бэкран {sum(r.get('br', False) for r in arbs) / max(1, len(arbs)):.0%}")
    bk = collections.Counter()
    bs = collections.Counter()
    for x in pr:
        key = "<$0.1" if x < .1 else "$0.1–1" if x < 1 else "$1–10" if x < 10 else "$10–100" if x < 100 else "≥$100"
        bk[key] += 1
        bs[key] += x
    P("корзины: " + " | ".join(f"{b}: {bk[b]} tx, ${bs[b] * k:,.0f}/сут" for b in ["<$0.1", "$0.1–1", "$1–10", "$10–100", "≥$100"]))
    top = sorted(op.items(), key=lambda kv: -kv[1]["gross"])
    cum = 0
    shares = []
    for _, o in top:
        cum += o["gross"]
        shares.append(cum / G if G else 0)
    P(f"концентрация валового: топ-1 {shares[0] if shares else 0:.0%}, топ-3 {shares[2] if len(shares) > 2 else 1:.0%}, "
      f"топ-10 {shares[9] if len(shares) > 9 else 1:.0%}; контрактов с чистыми > $10/сут: "
      f"{sum(o['net'] * k > 10 for o in op.values())}, > $100/сут: {sum(o['net'] * k > 100 for o in op.values())}")
    P("контракт | доля | валово $/сут | газ $/сут | чисто $/сут | ключей | арб/ревёрт/пустых tx/сут | p50 $/tx | бэкран | idx p50 | tip gwei p50 | S7")
    for a, o in top[:20]:
        s7 = "S7" if o["keys"] & s7_keys else ""
        P(f"{a} | {o['gross'] / G if G else 0:4.0%} | {o['gross'] * k:9,.0f} | {o['gas_usd'] * k:8,.0f} | {o['net'] * k:9,.0f} | "
          f"{len(o['keys']):3d} | {o['n_arb'] * k:,.0f}/{o['n_rev'] * k:,.0f}/{o['n_noop'] * k:,.0f} | "
          f"{pct(o['profits'], .5):.3f} | {o['br'] / max(1, o['n_arb']):.0%} | {pct(o['idx'], .5)} | {pct(o['pf'], .5):.4f} | {s7}")
    s7_rows = [r for r in rows if r["f"] in s7_keys]
    if s7_rows:
        tos = collections.Counter(r["t"] for r in s7_rows)
        P(f"ключи S7 (HyperEVM) здесь: tx {len(s7_rows)} (×k {len(s7_rows) * k:,.0f}/сут), куда: {tos.most_common(3)}, "
          f"арб {sum(r['k'] == 'arb' for r in s7_rows)}")
    else:
        P("ключи S7 (HyperEVM) в выборке не встретились")
    liq = [r for r in rows if r["k"] == "liq"]
    if liq:
        lc = collections.Counter(r["lq"] for r in liq)
        P(f"ликвидации: {len(liq)} tx (×k {len(liq) * k:,.0f}/сут) {dict(lc)}, валово ${sum(r['usd'] for r in liq) * k:,.0f}/сут")
    P("крупнейшие арб-tx (проверить руками): " + ", ".join(f"{r['x']} ${r['usd']:,.0f}" for r in sorted(arbs, key=lambda r: -r["usd"])[:5]))
    contracts = {a: {"gross": round(o["gross"] * k, 2), "net": round(o["net"] * k, 2), "n_arb": round(o["n_arb"] * k),
                     "n_rev": round(o["n_rev"] * k), "keys": len(o["keys"]), "br": round(o["br"] / max(1, o["n_arb"]), 3),
                     "pf50": pct(o["pf"], .5), "s7": bool(o["keys"] & s7_keys),
                     "n_s": o["n_arb"]} for a, o in op.items()}
    json.dump(contracts, open(f"{out}/contracts_{chain}.json", "w"))
    summ = {"chain": chain, "gross_body": GB * k, "net_body": (GB - GAB - GWB) * k, "tail_n": len(tail),
            "tail_usd_raw": sum(r["usd"] for r in tail),
            "gross_core": GC * k, "net_core": (GC - GAC - GWC) * k, "core_ops": len(core_to), "gas_out_n": len(gout), "gross_day": G * k, "net_day": (G - GA - GW) * k, "ops": len(arb_to),
            "gas_waste_day": GW * k, "top1": shares[0] if shares else 0, "top10": shares[9] if len(shares) > 9 else 1,
            "n_net100": sum(o["net"] * k > 100 for o in op.values()), "n_net10": sum(o["net"] * k > 10 for o in op.values()),
            "arb_day": len(arbs) * k, "br": sum(r.get("br", False) for r in arbs) / max(1, len(arbs)),
            "br1": sum(r["br1"] for r in br1n) / max(1, len(br1n)) if br1n else None,
            "pf50": pct(pfs, .5), "pf90": pct(pfs, .9), "sec_per_block": meta.get("sec_per_block"),
            "gas_limit_p50": meta.get("gas_limit_p50"), "tx_sample": meta["tx"], "blocks_ok": meta["ok"],
            "lp_ops": len(lp_to), "lp_tx_day": n_lp * k}
    json.dump(summ, open(f"{out}/summary_{chain}.json", "w"))
    return summ


def s7_keys():
    try:
        return {x["addr"] for x in json.load(open(S7_WHO))["addrs"]}
    except Exception:                                    # noqa: BLE001
        return set()


def trend(root, day, chain, today):
    """Тренд по всем дням + новые/выпавшие контракты против прошлых дней."""
    P = print
    days = sorted(d for d in os.listdir(root) if os.path.exists(f"{root}/{d}/summary_{chain}.json"))
    P(f"--- тренд {chain} (сутки UTC; Denim = 2026-11-05 18:00) ---")
    P(f"день | с/блок | тело валово $ | тело чисто $ | ядро валово $ | ядро чисто $ | хвост ≥${TAIL_USD} (шт / $ в выборке) | контрактов | >$100 | топ-1 | топ-10 | бэкран | br1 | tip p50 gwei")
    cores = []
    for d in days:
        x = json.load(open(f"{root}/{d}/summary_{chain}.json"))
        br1 = "—" if x.get("br1") is None else f"{x['br1']:.0%}"
        core = "— | —" if x.get("net_core") is None else f"{x['gross_core']:,.0f} | {x['net_core']:,.0f}"
        if x.get("net_core") is not None and d < "2026-11-05":
            cores.append(x["net_core"])
        P(f"{d} | {x.get('sec_per_block') or 0:.2f} | {x['gross_body']:,.0f} | {x['net_body']:,.0f} | {core} | "
          f"{x['tail_n']} / {x['tail_usd_raw']:,.0f} | "
          f"{x['ops']} | {x['n_net100']} | {x['top1']:.0%} | {x['top10']:.0%} | {x['br']:.0%} | {br1} | {x['pf50']:.4f}")
    if cores:
        P(f"ядро чисто до Denim: медиана ${pct(cores, .5):,.0f}/сут, min ${min(cores):,.0f}, max ${max(cores):,.0f} ({len(cores)} дн.)")
    prev = [d for d in days if d < day]
    if not prev:
        P("прошлых дней нет — новые/выпавшие не считаем")
        return
    seen, top_prev = set(), set()
    for d in prev:
        c = json.load(open(f"{root}/{d}/contracts_{chain}.json"))
        seen |= set(c)
    last = json.load(open(f"{root}/{prev[-1]}/contracts_{chain}.json"))
    top_prev = {a for a, _ in sorted(last.items(), key=lambda kv: -kv[1]["net"])[:20]}
    new = sorted(((a, o) for a, o in today.items() if a not in seen and o["net"] > 10 and o.get("n_s", 0) >= 3),
                 key=lambda kv: -kv[1]["net"])
    P(f"новые контракты (ни разу за {len(prev)} дн.) с чистыми > $10/сут и ≥ 3 арб-tx в выборке: {len(new)}, на ${sum(o['net'] for _, o in new):,.0f}/сут")
    for a, o in new[:10]:
        P(f"  {a} чисто ${o['net']:,.0f} арб {o['n_arb']}/сут ключей {o['keys']} бэкран {o['br']:.0%} tip {o['pf50']:.4f}")
    gone = [a for a in top_prev if today.get(a, {}).get("net", 0) <= 10]
    P(f"из топ-20 дня {prev[-1]} сегодня ≤ $10 или нет: {len(gone)} " + " ".join(a[:10] for a in gone[:10]))


def main():
    ap = argparse.ArgumentParser()
    y = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)).strftime("%Y-%m-%d")
    ap.add_argument("--day", default=y, help="сутки UTC YYYY-MM-DD (по умолчанию вчера)")
    ap.add_argument("--share", type=float, default=0.05, help="доля блоков суток в выборке")
    ap.add_argument("--data-root", default="~/research/data/w1_s8")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--chains", default="base")
    ap.add_argument("--report-only", action="store_true")
    ap.add_argument("--denim-ts", type=int, default=DENIM_TS, help="только для смоука ветки br1: подменить момент активации")
    a = ap.parse_args()
    root = os.path.expanduser(a.data_root)
    out = f"{root}/{a.day}"
    os.makedirs(out, exist_ok=True)
    t0 = int(dt.datetime.strptime(a.day, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc).timestamp())
    chains = a.chains.split(",")
    if not a.report_only:
        for c in chains:
            collect(c, out, t0, t0 + 86400, a.share, a.workers, a.denim_ts)
    keys = s7_keys()
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        res = [report(out, c, keys) for c in chains]
    print(f"W1 S8 {a.chains} за {a.day} (UTC). " + "; ".join(
        f"{r['chain']}: ядро чисто ${r['net_core']:,.0f}/сут (валово ${r['gross_core']:,.0f}); тело валово ${r['gross_body']:,.0f}, чисто ${r['net_body']:,.0f}/сут; хвост {r['tail_n']} tx "
        f"${r['tail_usd_raw']:,.0f} в выборке; контрактов {r['ops']}, "
        f">$100: {r['n_net100']}, топ-10 {r['top10']:.0%}" for r in res))
    for r in res:
        trend(root, a.day, r["chain"], json.load(open(f"{out}/contracts_{r['chain']}.json")))
    print("\n=== полный отчёт ===")
    print(f"Арб = ≥2 хопа и все дельты from+to ≥ 0, без событий ликвидности (LP-менеджеры исключены с 29.10). Цены DexPaprika на момент отчёта; токены с ликвидностью < $20k не считаем. "
          f"Ключей S7: {len(keys)}")
    print(buf.getvalue())


if __name__ == "__main__":
    main()
