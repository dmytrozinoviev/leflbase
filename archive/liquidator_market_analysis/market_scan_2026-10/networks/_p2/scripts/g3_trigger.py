#!/usr/bin/env python3
"""G3 — что запускает ликвидацию и как её берут (H10/A3 обобщённо, K1/K2): по каждому открытому событию с
премией по протоколу ≥ --min — когда перед ним обновилась цена залога/долга в источнике пула.

Источники — из G1 (дерево адаптеров до агрегатора; Pyth — по priceId). Для события: getLogs адресов дерева (любые
topic) в [N − back, N] (+ Pyth PriceFeedUpdate по id) → последнее обновление не позже ликвидации:
  та же tx (самопуш / OEV) · тот же блок раньше (бэкран апдейта) · N+1…2 · 3…30 · дальше · нет в окне.
Плюс квитанция ликвидации: индекс в блоке, газ, отправитель; кто отправляет апдейты (пушеры).

    python g3_trigger.py --chains ../chains.json --chain 143 --events ../out/143.fixed.json.gz \
        --bonus ../out/bonus.json --g1 g1.json --out @DIR@/g3.json.gz --min 100
"""
import argparse
import gzip
import json
import statistics as st
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

from p2lib import NET, T, addrs, chain, kind, log
from ms_bonus import key

PYTH_UPD = T("PriceFeedUpdate(bytes32,uint64,int64,uint64)")
NOISE = {T("Transfer(address,address,uint256)"), T("Approval(address,address,uint256)")}   # RATIO_PROVIDER = сам токен LST


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chains", required=True)
    ap.add_argument("--chain", type=int, required=True)
    ap.add_argument("--events", required=True)
    ap.add_argument("--bonus", required=True)
    ap.add_argument("--g1", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--min", type=float, default=100)
    ap.add_argument("--back-s", type=float, default=900, help="окно поиска апдейта до ликвидации, с")
    ap.add_argument("--threads", type=int, default=3)
    a = ap.parse_args()
    c = chain(a.chains, a.chain)
    net = NET[a.chain]
    g1 = json.load(open(a.g1))
    d = json.load(gzip.open(a.events))
    br = json.load(open(a.bonus)).get(str(a.chain), {})
    back = max(3, int(a.back_s / c.bt))
    win = min(w for _, w in c.log_nodes)

    src = {}                                            # (эмиттер, актив) или (morpho, id) → дерево
    for p in g1["aave"]:
        for r in p["reserves"]:
            src[(p["pool"], r["asset"])] = r.get("source")
    for o in g1.get("morpho", []):
        if "oracle" in o:
            src[("morpho", o["id"])] = o["oracle"]

    ev = []
    for e in d["events"]:
        r = br.get(key(e)) if key(e) else None
        pp = e["debt_usd"] * r if r is not None and e.get("debt_usd") else (e.get("premium_usd") or 0)
        if e.get("segment") in ("open", "oracle_in_tx") and pp >= a.min:
            e["pp"] = pp
            ev.append(e)
    log(f"{c.name}: событий ≥ ${a.min:.0f}: {len(ev)}; окно {back} блоков ({a.back_s:.0f} с), окно логов {win}")

    def trees(e):
        if e["protocol"] == "aave":
            return [t for t in (src.get((e["emitter"], e.get("coll"))), src.get((e["emitter"], e.get("debt")))) if t]
        if e["protocol"] == "morpho":
            t = src.get(("morpho", e.get("market")))
            return [t] if t else []
        return []

    def one(e):
        N = e["block"]
        o = {"tx": e["tx"], "block": N, "ts": e["ts"], "pp": e["pp"], "protocol": e["protocol"], "emitter": e["emitter"],
             "liquidator": e["liquidator"], "pair": f"{e.get('coll_sym')}/{e.get('debt_sym')}", "segment": e["segment"]}
        tt = trees(e)
        o["src_kind"] = "+".join(sorted({kind(t) for t in tt})) or "нет карты"
        try:
            rc = c.rpc("eth_getTransactionReceipt", [e["tx"]], nonnull=True)
            tx = c.rpc("eth_getTransactionByHash", [e["tx"]], nonnull=True)
            blk = c.rpc("eth_getBlockByNumber", [hex(N), False], nonnull=True)
        except Exception as ex:                         # noqa: BLE001
            o["error"] = str(ex)[:120]
            return o
        idx = int(rc["transactionIndex"], 16)
        o.update({"idx": idx, "ntx": len(blk["transactions"]), "from": tx["from"].lower(), "to": (tx.get("to") or "").lower(),
                  "base": int(blk.get("baseFeePerGas") or "0x0", 16),
                  "egp": int(rc.get("effectiveGasPrice") or tx.get("gasPrice") or "0x0", 16), "gas": int(rc["gasUsed"], 16)})
        if not tt:
            return o
        ad, py = set(), []
        for t in tt:
            x, p = addrs(t)
            ad |= x
            py += p
        lo = N - back
        ups = []
        try:
            for b in range(lo, N + 1, win):
                hi = min(N, b + win - 1)
                if ad:
                    for x in c.rpc("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(hi), "address": sorted(ad)}],
                                   nodes=[u for u, _ in c.log_nodes], tries=8, timeout=60):
                        ups.append(x)
                for pa, pid in py:
                    flt = {"fromBlock": hex(b), "toBlock": hex(hi), "address": pa, "topics": [PYTH_UPD] + ([pid] if pid else [])}
                    ups += c.rpc("eth_getLogs", [flt], nodes=[u for u, _ in c.log_nodes], tries=8, timeout=60)
        except Exception as ex:                         # noqa: BLE001
            o["log_error"] = str(ex)[:120]
            return o
        ups = [x for x in ups if not x["topics"] or x["topics"][0] not in NOISE]
        ups = [(int(x["blockNumber"], 16), int(x["transactionIndex"], 16), x["transactionHash"], x["address"].lower())
               for x in ups]
        ups = [u for u in ups if u[0] < N or (u[0] == N and u[1] <= idx)]
        o["n_up"] = len({u[2] for u in ups})
        if ups:
            b, ti, th, ad_ = max(ups)
            o.update({"up_block": b, "up_idx": ti, "up_addr": ad_, "dblk": N - b, "same_tx": th == e["tx"]})
            try:
                ut = c.rpc("eth_getTransactionByHash", [th], nonnull=True)
                o["up_from"], o["up_to"] = ut["from"].lower(), (ut.get("to") or "").lower()
                o["up_gp"] = int(ut.get("gasPrice") or "0x0", 16)
            except Exception:                           # noqa: BLE001
                pass
        return o

    out = []
    with ThreadPoolExecutor(a.threads) as ex:
        for i, o in enumerate(ex.map(one, ev)):
            out.append(o)
            if i % 25 == 0:
                log(f"{i}/{len(ev)}")
    json.dump({"generated": time.strftime("%F %T UTC", time.gmtime()), "min": a.min, "back": back, "rows": out},
              gzip.open(a.out, "wt"))

    ok = [o for o in out if "error" not in o and "log_error" not in o]
    q90 = d["hi_ts"] - 90 * 86400
    print(f"G3 триггер {net['name']}: событий ≥ ${a.min:.0f} {len(out)} (ошибок {len(out) - len(ok)}), окно {back} бл ≈ {a.back_s:.0f} с")

    def cls(o):
        if o["src_kind"] == "нет карты":
            return "нет карты источника"
        if "dblk" not in o:
            return "нет апдейта в окне"
        if o["same_tx"]:
            return "апдейт в той же tx"
        if o["dblk"] == 0:
            return "тот же блок (бэкран)"
        if o["dblk"] <= 2:
            return "N+1…N+2"
        if o["dblk"] <= 30:
            return "3…30 бл"
        return "31+ бл"
    order = ["апдейт в той же tx", "тот же блок (бэкран)", "N+1…N+2", "3…30 бл", "31+ бл", "нет апдейта в окне", "нет карты источника"]
    for lab, rows in (("год", ok), ("90 сут", [o for o in ok if o["ts"] >= q90])):
        P = sum(o["pp"] for o in rows) or 1
        cnt, ps = Counter(cls(o) for o in rows), defaultdict(float)
        for o in rows:
            ps[cls(o)] += o["pp"]
        print(f"\n{lab}: событий {len(rows)}, премия ${P:,.0f}")
        for k in order:
            if cnt.get(k):
                print(f"  {k:<24} событий {cnt[k]:>5}  премии {ps[k] / P:6.1%}")
    print("\nисточники цены событий (премия): " + ", ".join(
        f"{k} ${v:,.0f}" for k, v in Counter({k: sum(o['pp'] for o in ok if o['src_kind'] == k) for k in {o['src_kind'] for o in ok}}).most_common()))
    st_ = [o for o in ok if o.get("same_tx")]
    if st_:
        print(f"самопуш/OEV в той же tx: {len(st_)}, получатели tx: " + ", ".join(f"{x[:10]} {n}" for x, n in Counter(o['to'] for o in st_).most_common(5)))
    bk = [o for o in ok if o.get("dblk") == 0 and not o.get("same_tx")]
    if bk:
        rat = [o["egp"] / o["up_gp"] for o in bk if o.get("up_gp")]
        print(f"бэкран ({len(bk)}): индекс ликв. − индекс апдейта p50 {st.median(o['idx'] - o['up_idx'] for o in bk)}; "
              f"газ победителя / газ апдейта p50 {st.median(rat) if rat else 0:.3f}")
    pu = Counter(o.get("up_from") for o in ok if o.get("up_from"))
    print("кто отправлял последний апдейт: " + ", ".join(f"{x[:10]} {n}" for x, n in pu.most_common(6)))
    print("\nпо победителям (год): класс → событий")
    pw = defaultdict(Counter)
    for o in ok:
        pw[o["liquidator"]][cls(o)] += 1
    for x, cc in sorted(pw.items(), key=lambda kv: -sum(kv[1].values()))[:8]:
        print(f"  {x[:10]} всего {sum(cc.values()):>4}: " + ", ".join(f"{k} {cc[k]}" for k in order if cc.get(k)))
    print("\nкрупные 90 сут:")
    for o in sorted([o for o in ok if o["ts"] >= q90], key=lambda o: -o["pp"])[:15]:
        print(f"  {time.strftime('%m-%d %H:%M', time.gmtime(o['ts']))} ${o['pp']:>7,.0f} {o['pair'][:18]:<18} {o['liquidator'][:10]} "
              f"idx {o['idx']}/{o['ntx']} {cls(o)} Δ{o.get('dblk')} апдейтов в окне {o.get('n_up')} {o['src_kind']}")


if __name__ == "__main__":
    main()
