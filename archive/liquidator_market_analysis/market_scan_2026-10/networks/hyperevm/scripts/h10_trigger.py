#!/usr/bin/env python3
"""H10 — что делает позицию ликвидируемой на HyperEVM: пуш цены RedStone/Pyth и где в нём ликвидация (README §8).

Факт H1/09.10: HYPE, BTC и др. в HyperLend — один адаптер RedStone 0xe4ae8874 (апдейт ~раз в 1 500 блоков, один
релейер 0x4b2b1c69, газ ~6.6 gwei); HypurrFi — Pyth (апдейт кладёт ликвидатор). Блок упорядочен по приоритету
(H3): если ликвидация в одном блоке с пушем и её приоритет выше — она встанет перед пушем и ревертнёт.

  1. Адаптеры: getPriceFeedAdapter() каждого RedStone-фида из H1 (Aave-источники и фиды оракулов Morpho);
     Pyth — эмиттер PriceFeedUpdate в tx событий oracle_in_tx.
  2. По каждому событию выборки H3: логи адаптеров/Pyth в [N − --back, N] → последний апдейт фида события до
     ликвидации; Δ блоков; если Δ = 0 — апдейт и ликвидация в одной tx (самопуш) или разные tx (бэкран: чьи
     приоритеты, порядок индексов). Фид события: Aave — источники залога и долга; Morpho — фиды оракула рынка.
  3. Каденция за последние --cadence-blocks: число апдейтов по адаптеру, интервалы, отправители, газ.

    python h10_trigger.py --chains ../chains.json --events ../out/999.json.gz --h1 h1.json --h3 h3.json.gz --out @DIR@/h10.json.gz
"""
import argparse
import gzip
import json
import os
import statistics as st
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from ms_scan import Chain, S, T, addr  # noqa: E402

PYTH_TOPIC = T("PriceFeedUpdate(bytes32,uint64,int64,uint64)")
MORPHO = "0x68e37de8d93d3496ae143f2e900490f6280c57cd"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chains", required=True)
    ap.add_argument("--events", required=True)
    ap.add_argument("--h1", required=True)
    ap.add_argument("--h3", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--back", type=int, default=3000, help="блоков назад от ликвидации (~50 мин)")
    ap.add_argument("--cadence-blocks", type=int, default=86400)
    ap.add_argument("--nodes", default="sentio,drpc,publicnode")
    a = ap.parse_args()
    cfg = json.load(open(a.chains))["999"]

    def log(m):
        print(f"[{time.strftime('%H:%M:%S', time.gmtime())}Z] {m}", file=sys.stderr, flush=True)
    c = Chain(999, cfg, log)
    c.call_nodes = [x for x in c.call_nodes if any(k in x for k in a.nodes.split(","))]
    lognodes = [x for x, _ in c.log_nodes]
    win = max(w for _, w in c.log_nodes)
    h1 = json.load(open(a.h1))
    h3 = [r for r in json.load(gzip.open(a.h3)) if "error" not in r]
    ev = {e["tx"] + str(e["log_index"]): e for e in json.load(gzip.open(a.events))["events"]}
    evtx = defaultdict(list)
    for e in ev.values():
        evtx[e["tx"]].append(e)

    # 1. адаптеры
    feed2ad = {}

    def adapter(f):
        if not f or f in feed2ad:
            return feed2ad.get(f)
        try:
            feed2ad[f] = addr(c.call(f, S("getPriceFeedAdapter()")))
        except Exception:                               # noqa: BLE001
            feed2ad[f] = None
        return feed2ad[f]
    src = {}                                            # (pool, asset) → [feed]
    for p in h1["aave"]:
        for r in p["reserves"]:
            s = r.get("source") or {}
            fs = [s.get("addr")]
            if isinstance(s.get("aggregator"), dict):
                fs.append(s["aggregator"].get("addr"))
            src[(p["pool"], r["asset"])] = [f for f in fs if f]
    mfeeds = {}
    for m in h1["morpho"]:
        o = m.get("oracle") or {}
        mfeeds[m["id"]] = [v["addr"] for k, v in o.items() if isinstance(v, dict) and "FEED" in k and v.get("addr")]
    for fs in list(src.values()) + list(mfeeds.values()):
        for f in fs:
            adapter(f)
    ads = sorted({x for x in feed2ad.values() if x})
    log(f"RedStone-адаптеров {len(ads)} из {len(feed2ad)} фидов: {ads}")
    pyth = set()
    for r in h3[:200]:
        if r["segment"] == "oracle_in_tx":
            rc = c.rpc("eth_getTransactionReceipt", [r["tx"]], nonnull=True)
            pyth |= {x["address"].lower() for x in rc["logs"] if x["topics"] and x["topics"][0] == PYTH_TOPIC}
    log(f"Pyth: {pyth}")
    watch = ads + sorted(pyth)

    def logs(lo, hi):
        out = []
        for b in range(lo, hi + 1, win):
            out += c.rpc("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(min(hi, b + win - 1)), "address": watch}],
                         nodes=lognodes, tries=8, timeout=60)
        return out

    def feeds_of(e):
        if e["protocol"] == "morpho":
            fs = mfeeds.get(e.get("market"), [])
        else:
            fs = src.get((e["emitter"], e.get("coll")), []) + src.get((e["emitter"], e.get("debt")), [])
        return {feed2ad.get(f) for f in fs if feed2ad.get(f)}

    # 2. по событиям
    def one(r):
        try:
            e = next(iter(evtx[r["tx"]]), None)
            if not e:
                return {"tx": r["tx"], "error": "нет события"}
            N = r["block"]
            lg = logs(N - a.back, N)
            mine = feeds_of(e)
            rel = [x for x in lg if (x["address"].lower() in mine) or (x["address"].lower() in pyth and e["segment"] == "oracle_in_tx")]
            rel = [x for x in rel if int(x["blockNumber"], 16) < N or x["transactionHash"] == r["tx"]
                   or int(x["transactionIndex"], 16) < (r["winner_idx"] if r["winner_idx"] is not None else 10 ** 9)]
            last = max(rel, key=lambda x: (int(x["blockNumber"], 16), int(x["logIndex"], 16))) if rel else None
            o = {"tx": r["tx"], "block": N, "ts": r["ts"], "protocol": e["protocol"], "segment": r["segment"],
                 "debt_usd": r["debt_usd"], "premium_usd": r.get("premium_usd"), "winner_idx": r["winner_idx"],
                 "winner_prio_gwei": r["winner_prio_gwei"], "adapters": sorted(mine), "n_updates_window": len(rel)}
            if last:
                lb = int(last["blockNumber"], 16)
                o.update(last_update_block=lb, delta=N - lb, same_tx=last["transactionHash"] == r["tx"],
                         upd_addr=last["address"].lower(), upd_tx=last["transactionHash"])
                if lb == N and last["transactionHash"] != r["tx"]:
                    t = c.rpc("eth_getTransactionByHash", [last["transactionHash"]], nonnull=True)
                    base = r["base_gwei"] * 1e9
                    pr = (min(int(t["maxPriorityFeePerGas"], 16), int(t["maxFeePerGas"], 16) - base)
                          if t.get("maxPriorityFeePerGas") else int(t["gasPrice"], 16) - base)
                    o.update(upd_idx=int(t["transactionIndex"], 16), upd_prio_gwei=pr / 1e9, upd_from=t["from"].lower())
                elif lb < N:
                    t = c.rpc("eth_getTransactionByHash", [last["transactionHash"]], nonnull=True)
                    o.update(upd_from=t["from"].lower())
            return o
        except Exception as ex:                         # noqa: BLE001
            return {"tx": r["tx"], "error": str(ex)[:120]}
    res = []
    with ThreadPoolExecutor(6) as ex:
        for i, o in enumerate(ex.map(one, h3)):
            res.append(o)
            if i % 50 == 0:
                log(f"события {i}/{len(h3)}")

    # 3. каденция
    hd = c.head()
    cad = logs(hd - a.cadence_blocks, hd)
    by = defaultdict(list)
    for x in cad:
        by[x["address"].lower()].append(int(x["blockNumber"], 16))
    cadence = {}
    for ad_, bl in by.items():
        bl = sorted(set(bl))
        d = [b2 - b1 for b1, b2 in zip(bl, bl[1:])]
        cadence[ad_] = {"updates_blocks": len(bl), "logs": sum(1 for x in cad if x["address"].lower() == ad_),
                        "interval_p50": st.median(d) if d else None, "interval_min": min(d) if d else None,
                        "interval_max": max(d) if d else None}
    senders = Counter()
    for x in cad[-300:]:
        if x["address"].lower() in ads:
            senders[c.rpc("eth_getTransactionByHash", [x["transactionHash"]], nonnull=True)["from"].lower()] += 1
    json.dump({"events": res, "cadence": cadence, "senders": dict(senders), "adapters": ads, "pyth": sorted(pyth),
               "feed2ad": feed2ad}, gzip.open(a.out, "wt"))

    ok = [o for o in res if "error" not in o]
    print(f"H10 триггер ликвидаций HyperEVM: событий {len(ok)} (ошибок {len(res) - len(ok)}); адаптеры RedStone {len(ads)}, Pyth {len(pyth)}")
    for lab, f in (("все", lambda o: True), ("крах 10–11.10.2025", lambda o: 1760054400 <= o["ts"] < 1760227200),
                   ("с 02.2026", lambda o: o["ts"] >= 1769904000)):
        for seg in ("open", "oracle_in_tx", "atlas"):
            R = [o for o in ok if f(o) and o["segment"] == seg]
            if not R:
                continue
            noupd = [o for o in R if "delta" not in o]
            d = [o["delta"] for o in R if "delta" in o]
            same_tx = sum(1 for o in R if o.get("same_tx"))
            same_blk = [o for o in R if o.get("delta") == 0 and not o.get("same_tx")]
            prio_hi = sum(1 for o in same_blk if (o.get("winner_prio_gwei") or 0) > (o.get("upd_prio_gwei") or 0))
            after = sum(1 for o in same_blk if (o.get("upd_idx") or 0) < (o.get("winner_idx") or 0))
            buck = Counter("0" if x == 0 else "1" if x == 1 else "2–5" if x <= 5 else "6–30" if x <= 30 else "31–300" if x <= 300 else ">300" for x in d)
            dol = defaultdict(float)
            for o in R:
                x = o.get("delta")
                k = "нет" if x is None else "0" if x == 0 else "1" if x == 1 else "2–5" if x <= 5 else "6–30" if x <= 30 else "31–300" if x <= 300 else ">300"
                dol[k] += o["debt_usd"]
            print(f"\n[{lab} · {seg}] событий {len(R)}: Δ блоков от апдейта фида до ликвидации {dict(buck)}; без апдейта в окне {len(noupd)}")
            print(f"  долг по Δ: " + ", ".join(f"{k}: ${v / 1e3:,.0f}k" for k, v in sorted(dol.items())))
            print(f"  апдейт в той же tx (самопуш) {same_tx}; в том же блоке другой tx {len(same_blk)} — ликвидация после апдейта "
                  f"{after}, приоритет ликвидации выше апдейта {prio_hi}")
    print("\nКаденция за последние", a.cadence_blocks, "блоков:")
    for ad_, v in cadence.items():
        print(f"  {ad_[:12]} {'Pyth' if ad_ in pyth else 'RedStone'}: блоков с апдейтом {v['updates_blocks']}, логов {v['logs']}, "
              f"интервал p50 {v['interval_p50']} min {v['interval_min']} max {v['interval_max']}")
    print(f"  отправители апдейтов RedStone (последние 300 логов): {[(k[:10], n) for k, n in senders.most_common(5)]}")


if __name__ == "__main__":
    main()
