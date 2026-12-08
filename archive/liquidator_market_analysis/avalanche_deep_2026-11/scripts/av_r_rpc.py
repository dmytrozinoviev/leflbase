#!/usr/bin/env python3
"""AV-R (08.11.2026): перепись публичных RPC Avalanche C-Chain + проверка «отдаёт ли кто-то мемпул».

Фаза 1 (HTTP, по одному узлу, ≤ 1 вызов/с на хост): chainId, клиент, задержка, голова, архив (баланс/eth_call
на head−2M и head−20M), getLogs без адреса (окна 100…100k) и с адресом (10k…500k), трассы (debug/trace),
eth_getBlockReceipts, старая tx по хэшу. Хосты из DENY_HEAVY (общие с пробами Ethereum/BSC) — только
лёгкие проверки (без больших окон getLogs).

Фаза 2 (WS, `--ws-min` минут): на всех WS подписка newHeads + newPendingTransactions. Каждый новый блок
забираем целиком (ротация «тяжёлых» узлов, ≤ 1 вызов/с на хост) и считаем по каждому WS-узлу: какая доля tx
блока была видна в pending ДО заголовка блока на этом же узле, отдельно — forward()/transmit Chainlink,
и запас (мс). Плюс опоздание newHeads узла относительно самого быстрого.

Выход: report (stdout), `--out` json, `--chains-out` — chains_av.json в формате ms_scan (только «тяжёлые» хосты).
"""
import argparse
import asyncio
import gzip
import json
import sys
import threading
import time
from collections import defaultdict

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from av_common import (AAVE_POOL, AGG2FEED, DENY_HEAVY, HTTP_CANDIDATES, SEL_FORWARD, SEL_OCR2_TRANSMIT,  # noqa: E402
                       T_AAVE_LIQ, T_COMP_LIQ, WS_CANDIDATES, Pool, RpcError, host, hx, pct)

WAVAX = "0xb31f66aa3c1e785363f0875a1b74e27b85fd66c7"
KNOWN_TX = None   # ставится из --tx


def log(m):
    print(f"{time.strftime('%H:%M:%S', time.gmtime())} {m}", file=sys.stderr, flush=True)


def phase1(urls, tx_hash, gap):
    pool = Pool(urls, gap=gap, log=log, heavy=False)
    res = {}
    heads = {}
    for u in urls:
        r = {"url": u, "heavy_ok": not any(d in u for d in DENY_HEAVY)}
        res[u] = r
        try:
            t0 = time.time()
            cid = pool.call1(u, "eth_chainId", [], 10)
            r["lat_ms"] = round((time.time() - t0) * 1000)
            if hx(cid) != 43114:
                r["error"] = f"chainId {cid}"
                continue
        except Exception as e:                      # noqa: BLE001
            r["error"] = str(e)[:140]
            log(f"✗ {host(u)}: {r['error']}")
            continue
        lats = []
        for _ in range(3):
            try:
                t0 = time.time()
                h = hx(pool.call1(u, "eth_blockNumber", [], 10))
                lats.append((time.time() - t0) * 1000)
                heads[u] = (h, time.time())
            except Exception as e:                  # noqa: BLE001
                r["bn_err"] = str(e)[:100]
        r["lat_p50_ms"] = round(pct(lats, .5)) if lats else None
        try:
            r["client"] = pool.call1(u, "web3_clientVersion", [], 10)
        except Exception as e:                      # noqa: BLE001
            r["client"] = f"err {str(e)[:60]}"
        log(f"✓ {host(u)} lat {r.get('lat_p50_ms')} мс, {r.get('client')}")
    hmax = max((h for h, _ in heads.values()), default=0)
    for u, (h, _) in heads.items():
        res[u]["head"] = h
        res[u]["lag_blocks"] = hmax - h
    # архив, логи, трассы — только для живых
    for u, r in res.items():
        if "head" not in r:
            continue
        hd = r["head"]
        for name, back in (("hist_2m", 2_000_000), ("hist_20m", 20_000_000)):
            try:
                pool.call1(u, "eth_getBalance", [WAVAX, hex(hd - back)], 15)
                r[name] = True
            except Exception as e:                  # noqa: BLE001
                r[name] = False
                r[name + "_err"] = str(e)[:100]
        # getLogs без адреса (только тема)
        r["logs_noaddr_window"] = 0
        wins = [100, 2000, 10000, 100000] if r["heavy_ok"] else [100, 2000]
        for w in wins:
            try:
                lo = hd - 3_000_000 - w + 1
                x = pool.call1(u, "eth_getLogs", [{"fromBlock": hex(lo), "toBlock": hex(lo + w - 1),
                                                   "topics": [[T_AAVE_LIQ, T_COMP_LIQ]]}], 40)
                if isinstance(x, list):
                    r["logs_noaddr_window"] = w
                else:
                    break
            except Exception as e:                  # noqa: BLE001
                r["logs_noaddr_err"] = str(e)[:120]
                break
        r["logs_addr_window"] = 0
        wins = [10000, 100000, 500000] if r["heavy_ok"] else [10000]
        for w in wins:
            try:
                lo = hd - 3_000_000 - w + 1
                x = pool.call1(u, "eth_getLogs", [{"address": AAVE_POOL, "fromBlock": hex(lo), "toBlock": hex(lo + w - 1),
                                                   "topics": [T_AAVE_LIQ]}], 40)
                if isinstance(x, list):
                    r["logs_addr_window"] = w
                else:
                    break
            except Exception as e:                  # noqa: BLE001
                r["logs_addr_err"] = str(e)[:120]
                break
        if tx_hash:
            try:
                x = pool.call1(u, "eth_getTransactionByHash", [tx_hash], 15)
                r["old_tx"] = x is not None
            except Exception as e:                  # noqa: BLE001
                r["old_tx"] = False
                r["old_tx_err"] = str(e)[:80]
            for m, p in (("debug_traceTransaction", [tx_hash, {"tracer": "callTracer"}]), ("trace_transaction", [tx_hash])):
                try:
                    x = pool.call1(u, m, p, 30)
                    r[m] = bool(x)
                except Exception as e:              # noqa: BLE001
                    r[m] = False
                    r[m + "_err"] = str(e)[:80]
        try:
            x = pool.call1(u, "eth_getBlockReceipts", [hex(hd - 5)], 20)
            r["block_receipts"] = isinstance(x, list)
        except Exception as e:                      # noqa: BLE001
            r["block_receipts"] = False
        for m in ("txpool_status", "txpool_content"):
            try:
                x = pool.call1(u, m, [], 15)
                r[m] = (str(x)[:120] if m == "txpool_status" else (len(json.dumps(x)) if x else 0))
            except Exception as e:                  # noqa: BLE001
                r[m] = f"err {str(e)[:60]}"
        log(f"  {host(u)}: arch2m {r.get('hist_2m')} arch20m {r.get('hist_20m')} logs noaddr {r['logs_noaddr_window']} "
            f"addr {r['logs_addr_window']} trace {r.get('debug_traceTransaction')}/{r.get('trace_transaction')} "
            f"txpool {r.get('txpool_status')}")
    return res


# ── фаза 2: WS ──

class WsState:
    def __init__(self):
        self.pending = defaultdict(dict)    # url → {hash: t}
        self.pending_full = defaultdict(int)
        self.heads = defaultdict(dict)      # url → {num: t}
        self.err = defaultdict(list)
        self.msgs = defaultdict(int)
        self.subs = {}


async def ws_worker(url, st, until):
    import websockets
    while time.time() < until:
        try:
            async with websockets.connect(url, open_timeout=15, max_size=2 ** 24, ping_interval=20,
                                          user_agent_header="Mozilla/5.0 (research probe)") as ws:
                await ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_subscribe", "params": ["newHeads"]}))
                await ws.send(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "eth_subscribe",
                                          "params": ["newPendingTransactions"]}))
                ids = {}
                while time.time() < until:
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=max(1, min(30, until - time.time())))
                    except asyncio.TimeoutError:
                        continue
                    t = time.time()
                    d = json.loads(raw)
                    if "id" in d and d.get("id") in (1, 2):
                        if "error" in d:
                            st.err[url].append(f"sub{d['id']}: {str(d['error'])[:100]}")
                        else:
                            ids[d["result"]] = "heads" if d["id"] == 1 else "pending"
                            st.subs[(url, ids[d["result"]])] = True
                        continue
                    p = d.get("params") or {}
                    kind = ids.get(p.get("subscription"))
                    res = p.get("result")
                    st.msgs[url] += 1
                    if kind == "heads" and isinstance(res, dict):
                        st.heads[url].setdefault(hx(res["number"]), t)
                    elif kind == "pending":
                        h = res if isinstance(res, str) else (res or {}).get("hash")
                        if isinstance(res, dict):
                            st.pending_full[url] += 1
                        if h:
                            st.pending[url].setdefault(h.lower(), t)
        except Exception as e:                      # noqa: BLE001
            st.err[url].append(f"{time.strftime('%H:%M:%S', time.gmtime())} {type(e).__name__}: {str(e)[:100]}")
            await asyncio.sleep(10)


def block_fetcher(pool, st, until, blocks, stop):
    """Забирает каждый новый блок целиком (по первому увиденному номеру), ≤ 1 вызов/с на хост."""
    done = set()
    while not stop.is_set():
        nums = set()
        for d in list(st.heads.values()):
            nums.update(d.keys())
        todo = sorted(n for n in nums if n not in done)[-50:]
        if not todo:
            time.sleep(0.5)
            continue
        for n in todo:
            try:
                b = pool.call("eth_getBlockByNumber", [hex(n), True], nonnull=True, tries=6)
                blocks[n] = {"ts": hx(b["timestamp"]), "keys": sorted(b.keys()),
                             "ts_ms": b.get("timestampMilliseconds") or b.get("timeMilliseconds"),
                             "base_gwei": hx(b.get("baseFeePerGas") or "0x0") / 1e9, "gas_used": hx(b["gasUsed"]),
                             "txs": [{"h": x["hash"].lower(), "from": x["from"].lower(), "to": (x.get("to") or "").lower(),
                                      "sel": x["input"][:10], "gp": hx(x.get("gasPrice") or "0x0"),
                                      "tip": hx(x["maxPriorityFeePerGas"]) if x.get("maxPriorityFeePerGas") else None,
                                      "type": hx(x.get("type") or "0x0"),
                                      "fwd_to": ("0x" + x["input"][34:74]).lower() if x["input"][:10] == SEL_FORWARD else None}
                                     for x in b["transactions"]]}
            except Exception as e:                  # noqa: BLE001
                blocks[n] = {"err": str(e)[:100]}
            done.add(n)
        if time.time() > until + 60:
            break


def phase2(ws_urls, heavy_urls, minutes):
    st = WsState()
    until = time.time() + minutes * 60
    pool = Pool(heavy_urls, gap=1.0, log=log, heavy=True)
    blocks, stop = {}, threading.Event()
    th = threading.Thread(target=block_fetcher, args=(pool, st, until, blocks, stop), daemon=True)
    th.start()

    async def main():
        await asyncio.gather(*(ws_worker(u, st, until) for u in ws_urls))
    asyncio.run(main())
    time.sleep(30)   # дозабрать последние блоки
    stop.set()
    th.join(timeout=120)
    return st, blocks, pool


def analyze(st, blocks):
    heads_first = {}
    for u, d in st.heads.items():
        for n, t in d.items():
            heads_first[n] = min(heads_first.get(n, 9e18), t)
    out = {}
    all_tx = 0
    fwd_tx = 0
    for u in set(list(st.heads) + list(st.pending) + list(st.err)):
        seen = st.pending.get(u, {})
        hd = st.heads.get(u, {})
        r = {"pending_msgs": len(seen), "pending_full_objs": st.pending_full.get(u, 0), "heads": len(hd),
             "errors": st.err.get(u, [])[:5], "n_err": len(st.err.get(u, []))}
        lag = [(t - heads_first[n]) * 1000 for n, t in hd.items() if n in heads_first]
        r["head_lag_ms_p50"], r["head_lag_ms_p90"] = (round(pct(lag, .5) or 0), round(pct(lag, .9) or 0)) if lag else (None, None)
        tot = early = 0
        ftot = fearly = 0
        leads = []
        fleads = []
        in_blocks = 0
        for n, b in blocks.items():
            if "txs" not in b or n not in heads_first:
                continue
            tb = heads_first[n]
            for x in b["txs"]:
                isf = x["sel"] in (SEL_FORWARD, SEL_OCR2_TRANSMIT)
                tot += 1
                ftot += isf
                ts = seen.get(x["h"])
                if ts is not None:
                    in_blocks += 1
                if ts is not None and ts < tb:
                    early += 1
                    leads.append((tb - ts) * 1000)
                    if isf:
                        fearly += 1
                        fleads.append((tb - ts) * 1000)
        all_tx, fwd_tx = tot, ftot
        r.update(block_tx=tot, early_share=round(early / tot, 4) if tot else None,
                 seen_in_blocks=in_blocks, lead_ms_p50=round(pct(leads, .5)) if leads else None,
                 fwd_tx=ftot, fwd_early=fearly, fwd_early_share=round(fearly / ftot, 4) if ftot else None,
                 fwd_lead_ms_p50=round(pct(fleads, .5)) if fleads else None)
        out[u] = r
    return out, all_tx, fwd_tx


def block_stats(blocks):
    ok = sorted((n, b) for n, b in blocks.items() if "txs" in b)
    if len(ok) < 3:
        return {}
    dts = []
    ms = [b.get("ts_ms") for _, b in ok]
    for (n1, b1), (n2, b2) in zip(ok, ok[1:]):
        if n2 == n1 + 1:
            if b1.get("ts_ms") and b2.get("ts_ms"):
                dts.append(hx(b2["ts_ms"]) - hx(b1["ts_ms"]))
            else:
                dts.append((b2["ts"] - b1["ts"]) * 1000)
    fwd = [(n, x) for n, b in ok for x in b["txs"] if x["sel"] == SEL_FORWARD]
    feeds = defaultdict(list)
    for n, x in fwd:
        feeds[AGG2FEED.get(x["fwd_to"], "other")].append(x["gp"] / 1e9)
    return {"blocks": len(ok), "keys": ok[-1][1]["keys"], "has_ms": any(ms),
            "block_ms_p10_50_90": [pct(dts, .1), pct(dts, .5), pct(dts, .9)],
            "tx_per_block_p50": pct([len(b["txs"]) for _, b in ok], .5),
            "base_gwei_p50": pct([b["base_gwei"] for _, b in ok], .5),
            "forward_tx": len(fwd),
            "forward_by_feed": {k: {"n": len(v), "gp_gwei_p10_50_90": [pct(v, .1), pct(v, .5), pct(v, .9)],
                                    "distinct_gp": len(set(round(g, 9) for g in v))} for k, v in feeds.items()}}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tx", default="0x18aec4afbe32466bd2dcaf7f6ae6b35beb73001de3764cd6ece09a5c88b739ad")
    ap.add_argument("--ws-min", type=float, default=30)
    ap.add_argument("--gap", type=float, default=1.0)
    ap.add_argument("--out", required=True)
    ap.add_argument("--chains-out")
    ap.add_argument("--skip-p1", action="store_true")
    a = ap.parse_args()
    t0 = time.time()
    p1 = {} if a.skip_p1 else phase1(HTTP_CANDIDATES, a.tx, a.gap)
    alive = [u for u, r in p1.items() if r.get("head") and r.get("lag_blocks", 99) <= 5] or \
        ["https://api.avax.network/ext/bc/C/rpc", "https://avalanche-mainnet.gateway.tenderly.co"]
    heavy = [u for u in alive if not any(d in u for d in DENY_HEAVY)]
    log(f"фаза 2: WS {len(WS_CANDIDATES)} узлов, {a.ws_min} мин; блоки через {[host(u) for u in heavy]}")
    st, blocks, pool = phase2(WS_CANDIDATES, heavy, a.ws_min)
    p2, ntx, nfwd = analyze(st, blocks)
    bs = block_stats(blocks)
    json.dump({"p1": p1, "p2": p2, "blocks_stats": bs, "pool_stats": pool.stats, "subs": [list(k) for k in st.subs]},
              open(a.out, "w"), indent=1, default=str)
    json.dump({"blocks": blocks, "pending": {u: d for u, d in st.pending.items()}, "heads": st.heads},
              gzip.open(a.out.replace(".json", "_raw.json.gz"), "wt"))
    # chains_av.json для ms_scan (только хосты без DENY_HEAVY)
    if a.chains_out:
        nodes = []
        for u, r in p1.items():
            # lag_blocks не фильтр: голова узла снята в момент его проверки (фаза 1 идёт ~2 ч), а отсчёт — от
            # головы в конце → «отставание» 600+ у всех, кроме последнего (баг 08.11, chains_av.json из 1 узла)
            if not r.get("head") or not r["heavy_ok"]:
                continue
            nodes.append({"url": u, "lat_ms": r.get("lat_p50_ms") or 999, "head": r["head"], "block_time": 1.0,
                          "hist": bool(r.get("hist_20m")), "logs_window": r.get("logs_noaddr_window", 0),
                          "logs_hist": bool(r.get("hist_20m")) and r.get("logs_noaddr_window", 0) > 0})
        json.dump({"43114": {"name": "Avalanche", "llama": "avax", "native_cg": "avalanche-2", "block_time": 1.0,
                             "pace_s": 0.7, "nodes": nodes}}, open(a.chains_out, "w"), indent=1)

    # отчёт
    print(f"AV-R перепись RPC Avalanche C-Chain · {time.strftime('%F %H:%M UTC', time.gmtime())} · {time.time() - t0:.0f} с\n")
    print("1. HTTP (лат = p50 eth_blockNumber с pylnist hel1; logs = макс. окно, блоков; ✱ = общий с пробами ETH/BSC)")
    print(f"{'хост':44} {'лат':>5} {'отст':>4} {'арх2M':>5} {'арх20M':>6} {'logs∅':>7} {'logsA':>7} {'dbg':>4} {'trc':>4} {'bRcp':>4} {'oldTx':>5}  клиент / ошибка")
    for u, r in sorted(p1.items(), key=lambda kv: (kv[1].get("head") is None, kv[1].get("lat_p50_ms") or 9e9)):
        h = host(u)[:42] + ("✱" if not r["heavy_ok"] else "")
        if not r.get("head"):
            print(f"{h:44} {'—':>5}  ✗ {r.get('error') or r.get('bn_err') or ''}"[:200])
            continue
        b = lambda k: "✓" if r.get(k) else "✗"     # noqa: E731
        print(f"{h:44} {r.get('lat_p50_ms') or '':>5} {r.get('lag_blocks'):>4} {b('hist_2m'):>5} {b('hist_20m'):>6} "
              f"{r.get('logs_noaddr_window', 0):>7} {r.get('logs_addr_window', 0):>7} {b('debug_traceTransaction'):>4} "
              f"{b('trace_transaction'):>4} {b('block_receipts'):>4} {b('old_tx'):>5}  {str(r.get('client'))[:40]}")
    print(f"\n2. Блоки за окно WS ({a.ws_min} мин): {json.dumps(bs, ensure_ascii=False)}")
    print(f"\n3. WS: видно ли tx до блока (всего tx в блоках {ntx}, из них forward/transmit {nfwd})")
    print(f"{'WS':52} {'pend':>7} {'full':>6} {'heads':>6} {'лаг50':>6} {'рано%':>7} {'лид50':>6} {'fwd рано':>9} {'лид50':>6}  ошибки")
    for u, r in sorted(p2.items(), key=lambda kv: -(kv[1].get("pending_msgs") or 0)):
        es = r.get("early_share")
        print(f"{host(u)[:50] + u.split(host(u))[1][:0]:52} {r['pending_msgs']:>7} {r['pending_full_objs']:>6} {r['heads']:>6} "
              f"{str(r.get('head_lag_ms_p50')):>6} {('%.1f' % (100 * es)) if es is not None else '—':>7} {str(r.get('lead_ms_p50')):>6} "
              f"{r.get('fwd_early')}/{r.get('fwd_tx'):<6} {str(r.get('fwd_lead_ms_p50')):>6}  {r['n_err']} {(r['errors'][:1] or [''])[0][:70]}")
    print("\nЧтение: «рано%» — доля tx блоков, которые узел показал в pending до первого заголовка блока (по всем WS).")
    print("Если у всех ≈ 0–5% (свои tx узла), публичного мемпула на Avalanche нет; forward() — transmit Chainlink.")


if __name__ == "__main__":
    main()
