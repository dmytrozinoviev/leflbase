#!/usr/bin/env python3
"""A3 — что запускает ликвидацию на Avalanche и как её берут (README §3, H10 + K2).

Факт A1/A1b (09.10): Aave V3 и Benqi Core (режим CL_ONLY) — стандартный Chainlink OCR2 (AVAX/USD ≈ раз в 85 с).
Avalanche C-Chain — публичный мемпул, блок ≈ 1 с. Вопрос: победитель бэкранит transmit Chainlink в том же блоке
(увидел его в мемпуле, встал следом), или бьёт в следующем блоке (увидел цену в блоке), или позиция висела долго
(рост долга процентами / медленная гонка)?

По каждому открытому событию с премией по протоколу ≥ --min:
  1. квитанция ликвидации: индекс в блоке, effectiveGasPrice, gasUsed, from/to;
  2. логи AnswerUpdated агрегаторов всех фаз прокси AVAX/BTC/ETH/USDC/USDT (--feeds, один проход за год) → последний
     апдейт фида семейства залога/долга (у стейбл/стейбл — USDC/USDT) в [N − --back, N] до ликвидации; Δ блоков;
  3. Δ = 0: та же tx (самопуш/OEV) или бэкран: индекс transmit vs ликвидации, цена газа transmit vs победителя.

    python a3_trigger.py --chains ../../../data/chains.json --events ../data/43114.json.gz \
        --bonus ../../../data/bonus.json --feeds ../data/a3_feeds.json --out ../data/a3_trigger.json.gz > ../data/a3_trigger.txt
"""
import argparse
import bisect
import gzip
import json
import os
import statistics as st
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in ("../../../scripts", "../../hyperevm/scripts", "..", "../hyperevm"):    # локально / Hetzner ~/research/ms/avalanche
    sys.path.insert(0, os.path.join(HERE, _p))
from ms_scan import Chain, T  # noqa: E402
from ms_bonus import key  # noqa: E402

TENDERLY = "https://avalanche-mainnet.gateway.tenderly.co"
ANSWER = T("AnswerUpdated(int256,uint256,uint256)")
STABLE = ("USD", "DAI", "FRAX", "MAI", "GHO", "EURC")


def fam(sym):
    s = (sym or "").upper()
    if s in ("?", "QIAVAX") or "AVAX" in s:        # «?» в скане = qiAVAX (родной AVAX)
        return "AVAX"
    if "BTC" in s:
        return "BTC"
    if "ETH" in s:
        return "ETH"
    if any(k in s for k in STABLE):
        return "USD:" + ("USDC" if "USDC" in s else "USDT" if "USDT" in s else s)
    return "OTHER:" + s


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chains", required=True)
    ap.add_argument("--events", required=True)
    ap.add_argument("--bonus", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--min", type=float, default=100)
    ap.add_argument("--back", type=int, default=600)
    ap.add_argument("--threads", type=int, default=2)
    ap.add_argument("--feeds", required=True, help="{семейство: [агрегаторы всех фаз прокси]} (a3_feeds.json)")
    ap.add_argument("--log-window", type=int, default=400000)
    ap.add_argument("--gap", type=float, default=0.3, help="пауза между запросами к одному узлу, с")
    ap.add_argument("--upd-cache", help="кэш апдейтов фидов (json.gz): есть — читать, нет — записать")
    ap.add_argument("--log-gap", type=float, default=0.3, help="пауза между getLogs")
    a = ap.parse_args()
    cfg = json.load(open(a.chains))["43114"]

    def log(m):
        print(f"[{time.strftime('%H:%M:%S', time.gmtime())}Z] {m}", file=sys.stderr, flush=True)
    c = Chain(43114, cfg, log)
    # api.avax.network режет IP при общей нагрузке (Cloudflare 1015) → логи: Tenderly-гейтвей (адрес обязателен,
    # окно ≥ 500k, вся история), квитанции: drpc/publicnode/Tenderly
    # AV 08.11: AV_NODES (через запятую) — узлы вызовов вместо drpc/publicnode (общие с пробами ETH/BSC)
    c.call_nodes = os.environ["AV_NODES"].split(",") if os.environ.get("AV_NODES") else [u for u in c.call_nodes if "drpc" in u or "publicnode" in u] + [TENDERLY]
    c.log_nodes = [(TENDERLY, a.log_window)]
    pace = c._pace
    c._pace = lambda url, gap=a.gap: pace(url, gap)
    feeds = json.load(open(a.feeds))
    ag2fam = {x: ("USD:" + k if k in ("USDC", "USDT") else k) for k, v in feeds.items() for x in v}
    d = json.load(gzip.open(a.events))
    br = json.load(open(a.bonus)).get("43114", {})
    ev = []
    for e in d["events"]:
        r = br.get(key(e))
        pp = e["debt_usd"] * r if r is not None and e.get("debt_usd") else (e.get("premium_usd") or 0)
        if e.get("segment") == "open" and pp >= a.min:
            e["pp"] = pp
            ev.append(e)
    log(f"событий с премией ≥ ${a.min:.0f}: {len(ev)}")
    # все апдейты фидов за окно скана одним проходом (≈ 140 запросов вместо одного на событие)
    lo, hi = min(e["block"] for e in ev) - a.back, max(e["block"] for e in ev)
    upd = defaultdict(list)
    if a.upd_cache and os.path.exists(a.upd_cache):
        upd.update({k: [tuple(x) for x in v] for k, v in json.load(gzip.open(a.upd_cache)).items()})
    for i, b in enumerate(range(lo, hi + 1, a.log_window) if not upd else []):
        lg = c.rpc("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(min(hi, b + a.log_window - 1)),
                                    "address": list(ag2fam), "topics": [ANSWER]}],
                   nodes=[u for u, _ in c.log_nodes], tries=12, timeout=90)
        for x in lg:
            ag = x["address"].lower()
            upd[ag2fam[ag]].append((int(x["blockNumber"], 16), int(x["transactionIndex"], 16), x["transactionHash"], ag))
        if i % 20 == 0:
            log(f"апдейты фидов: окно {i}, блок {b:,}, всего {sum(map(len, upd.values()))}")
        time.sleep(a.log_gap)
    for k in upd:
        upd[k].sort()
    if a.upd_cache and not os.path.exists(a.upd_cache):
        json.dump(upd, gzip.open(a.upd_cache, "wt"))
    upd_b = {k: [x[0] for x in v] for k, v in upd.items()}
    log("апдейтов по семействам: " + ", ".join(f"{k} {len(v)}" for k, v in upd.items()))

    def one(e):
        N = e["block"]
        try:
            rc = c.rpc("eth_getTransactionReceipt", [e["tx"]], nonnull=True)
            tx = c.rpc("eth_getTransactionByHash", [e["tx"]], nonnull=True)
            blk = c.rpc("eth_getBlockByNumber", [hex(N), False], nonnull=True)
        except Exception as ex:                         # noqa: BLE001
            return {"tx": e["tx"], "error": str(ex)[:120]}
        idx = int(rc["transactionIndex"], 16)
        fams = {fam(e.get("coll_sym")), fam(e.get("debt_sym"))}
        vol = {f for f in fams if not f.startswith("USD") and not f.startswith("OTHER")}
        want = vol or {f for f in fams if f.startswith("USD")}
        ups = []
        for ff in want:
            for b, ti, th, ag in upd.get(ff, [])[max(0, bisect.bisect_left(upd_b.get(ff, []), N - a.back)):
                                                 bisect.bisect_right(upd_b.get(ff, []), N)]:
                if b == N and ti > idx:
                    continue
                ups.append((b, ti, th, ff, ag))
        o = {"tx": e["tx"], "block": N, "ts": e["ts"], "pp": e["pp"], "protocol": e["protocol"], "emitter": e["emitter"],
             "liquidator": e["liquidator"], "from": tx["from"].lower(), "to": (tx.get("to") or "").lower(), "idx": idx,
             "ntx": len(blk["transactions"]), "base": int(blk.get("baseFeePerGas") or "0x0", 16),
             "egp": int(rc.get("effectiveGasPrice") or tx.get("gasPrice") or "0x0", 16), "gas": int(rc["gasUsed"], 16),
             "fams": sorted(fams), "want": sorted(want), "pair": f"{e.get('coll_sym')}/{e.get('debt_sym')}"}
        if ups:
            b, ti, th, ff, ag = max(ups)
            o.update({"up_block": b, "up_idx": ti, "up_fam": ff, "dblk": N - b, "same_tx": th == e["tx"]})
            if b == N and th != e["tx"]:
                try:
                    ut = c.rpc("eth_getTransactionByHash", [th], nonnull=True)
                    o["up_from"] = ut["from"].lower()
                    o["up_gp"] = int(ut.get("gasPrice") or "0x0", 16)
                    o["up_prio"] = int(ut.get("maxPriorityFeePerGas") or ut.get("gasPrice") or "0x0", 16)
                except Exception:                       # noqa: BLE001 — узел не отдал tx transmit: без цены газа
                    pass
            o["n_up_back"] = len(ups)
        return o

    out = []
    with ThreadPoolExecutor(a.threads) as ex:
        for i, o in enumerate(ex.map(one, ev)):
            out.append(o)
            if i % 50 == 0:
                log(f"{i}/{len(ev)}")
    json.dump({"generated": time.strftime("%F %T UTC", time.gmtime()), "min": a.min, "back": a.back, "rows": out},
              gzip.open(a.out, "wt"))

    ok = [o for o in out if "error" not in o]
    q90 = d["hi_ts"] - 90 * 86400
    print(f"A3 триггер ликвидаций Avalanche, {len(ok)} событий с премией ≥ ${a.min:.0f} (ошибок {len(out) - len(ok)}), "
          f"окно поиска апдейта {a.back} блоков")

    def cls(o):
        if "dblk" not in o:
            return f"нет апдейта ≤{a.back} бл"
        if o["same_tx"]:
            return "апдейт в той же tx"
        if o["dblk"] == 0:
            return "тот же блок (бэкран)"
        if o["dblk"] <= 2:
            return "N+1…N+2"
        if o["dblk"] <= 30:
            return "3…30 бл"
        return f"31…{a.back} бл"
    order = ["апдейт в той же tx", "тот же блок (бэкран)", "N+1…N+2", "3…30 бл", f"31…{a.back} бл", f"нет апдейта ≤{a.back} бл"]
    for lab, rows in (("год", ok), ("90 сут", [o for o in ok if o["ts"] >= q90])):
        P = sum(o["pp"] for o in rows) or 1
        cnt = Counter(cls(o) for o in rows)
        ps = defaultdict(float)
        for o in rows:
            ps[cls(o)] += o["pp"]
        print(f"\n{lab}: событий {len(rows)}, премия ${P:,.0f}")
        for k in order:
            print(f"  {k:<26} событий {cnt.get(k, 0):>5}  премии {ps.get(k, 0) / P:6.1%}")
    bk = [o for o in ok if o.get("dblk") == 0 and not o.get("same_tx")]
    if bk:
        gaps = [o["idx"] - o["up_idx"] for o in bk]
        rat = [o["egp"] / o["up_gp"] for o in bk if o.get("up_gp")]
        print(f"\nбэкран в том же блоке ({len(bk)}): индекс ликвидации − индекс transmit p50 {st.median(gaps)}, "
              f"=1 у {sum(1 for g in gaps if g == 1) / len(gaps):.0%}; газ победителя / газ transmit p50 "
              f"{st.median(rat):.3f} (=1 у {sum(1 for r in rat if abs(r - 1) < 1e-9) / max(1, len(rat)):.0%})")
        fw = Counter(o["liquidator"] for o in bk)
        print("  победители бэкрана: " + ", ".join(f"{x[:10]} {n}" for x, n in fw.most_common(6)))
    nx = [o for o in ok if o.get("dblk") in (1, 2)]
    if nx:
        print(f"N+1…2 ({len(nx)}): индекс ликвидации p50 {st.median(o['idx'] for o in nx)}, "
              f"=0 у {sum(1 for o in nx if o['idx'] == 0) / len(nx):.0%}; приоритет/база p50 "
              f"{st.median((o['egp'] - o['base']) / max(1, o['base']) for o in nx):.2f}")
    print("\nпо победителям (год, событий ≥ $min): класс → событий")
    pw = defaultdict(Counter)
    for o in ok:
        pw[o["liquidator"]][cls(o)] += 1
    for x, cc in sorted(pw.items(), key=lambda kv: -sum(kv[1].values()))[:10]:
        print(f"  {x[:10]} всего {sum(cc.values()):>4}: " + ", ".join(f"{k} {cc[k]}" for k in order if cc.get(k)))
    print("\nкрупные 90 сут:")
    for o in sorted([o for o in ok if o["ts"] >= q90], key=lambda o: -o["pp"])[:20]:
        print(f"  {time.strftime('%m-%d %H:%M', time.gmtime(o['ts']))} ${o['pp']:>7,.0f} {o['pair']:<16} {o['liquidator'][:10]} "
              f"idx {o['idx']}/{o['ntx']} {cls(o)} Δ{o.get('dblk')} up_idx {o.get('up_idx')} "
              f"газ {o['egp'] / 1e9:.2f} gwei (база {o['base'] / 1e9:.3f})"
              + (f" transmit {o['up_gp'] / 1e9:.2f}" if o.get("up_gp") else ""))


if __name__ == "__main__":
    main()
