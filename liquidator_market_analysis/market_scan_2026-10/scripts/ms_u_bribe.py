#!/usr/bin/env python3
"""U3 (11.10): K2 «по полной» для сетей с билдерами (Ethereum, BNB, Polygon) — сколько премии победитель отдаёт
за место в блоке.

Скан (`ms_scan.py`) считает только чаевые приоритета. На Ethereum/BNB ставка — это ещё и платежи:
  (а) перевод нативного токена ВНУТРИ tx ликвидации (coinbase / билдеру) — по `debug_traceTransaction` callTracer;
  (б) отдельная платёжная tx того же отправителя в том же блоке (бандл: liq + pay) — по полному блоку.
Получатели (а) со многими разными отправителями = билдеры/валидаторы (печатаются).

Выборка: топ-N событий по премии (open, премия ≥ --min-prem) + случайные --rand. Цена натива — из события скана
(fee_usd / fee_native).

    python ms_u_bribe.py --chains chains_u.json --out out --chain 1 --top 150 --rand 50 --save @DIR@/bribe_1.json.gz
"""
import argparse, gzip, json, random, statistics as st, sys, time, urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

UA = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0 radar-research"}
EXTRA_TRACE = {1: ["https://eth.drpc.org"], 56: ["https://bsc.drpc.org"], 137: ["https://polygon.drpc.org"]}


def log(m):
    print(f"[{time.strftime('%H:%M:%S', time.gmtime())}Z] {m}", file=sys.stderr, flush=True)


class Nodes:
    def __init__(self, urls):
        self.urls = list(dict.fromkeys(urls))
        self.bad = Counter()                 # отказы метода на узле
        self.last = defaultdict(float)

    def rpc(self, m, p, timeout=40, need=None):
        last = None
        for u in sorted(self.urls, key=lambda x: self.bad[(x, m)]):
            if self.bad[(u, m)] >= 3:
                continue
            w = self.last[u] + 0.15 - time.time()
            if w > 0:
                time.sleep(w)
            self.last[u] = time.time()
            try:
                req = urllib.request.Request(u, json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode(), UA)
                d = json.loads(urllib.request.urlopen(req, timeout=timeout).read())
                if "error" in d or d.get("result") is None or (need and not need(d["result"])):
                    self.bad[(u, m)] += 1
                    last = f"{u}: {str(d.get('error'))[:80]}"
                    continue
                return d["result"]
            except Exception as e:                    # noqa: BLE001
                self.bad[(u, m)] += 1
                last = f"{u}: {str(e)[:80]}"
        raise RuntimeError(f"{m}: {last}")


def walk(call, out):
    """Все переводы натива внутри трассы (callTracer): [(to, value_wei)]."""
    v = int(call.get("value") or "0x0", 16)
    if v and call.get("type") in ("CALL", "CALLCODE", "SELFDESTRUCT", None):
        out.append(((call.get("to") or "").lower(), v))
    for c in call.get("calls") or []:
        walk(c, out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chains", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--chain", type=int, required=True)
    ap.add_argument("--top", type=int, default=150)
    ap.add_argument("--rand", type=int, default=50)
    ap.add_argument("--min-prem", type=float, default=20)
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--save", default="")
    a = ap.parse_args()
    cfg = json.load(open(a.chains))[str(a.chain)]
    urls = [n["url"] for n in sorted(cfg["nodes"], key=lambda n: n.get("lat_ms", 9e9)) if "head" in n][:6]
    N = Nodes(EXTRA_TRACE.get(a.chain, []) + urls)
    evs = json.load(gzip.open(f"{a.out}/{a.chain}.json.gz"))["events"]
    ok = [e for e in evs if e.get("segment") == "open" and (e.get("premium_usd") or 0) >= a.min_prem
          and e.get("fee_native") and e.get("fee_usd")]
    ok.sort(key=lambda e: -e["premium_usd"])
    rest = ok[a.top:]
    sample = ok[:a.top] + random.Random(1).sample(rest, min(a.rand, len(rest)))
    seen, picked = set(), []
    for e in sample:                                   # одна tx — одно измерение (батч-ликвидации)
        if e["tx"] not in seen:
            seen.add(e["tx"])
            picked.append(e)
    prem_tx = defaultdict(float)
    for e in evs:
        if e["tx"] in seen and (e.get("premium_usd") or 0) > 0:
            prem_tx[e["tx"]] += e["premium_usd"]
    log(f"{cfg['name']}: событий {len(evs)}, open ≥ ${a.min_prem}: {len(ok)}, выборка tx {len(picked)}")
    code_cache = {}

    def is_eoa(x):
        if x not in code_cache:
            try:
                code_cache[x] = N.rpc("eth_getCode", [x, "latest"]) in ("0x", "0x0")
            except Exception:                         # noqa: BLE001
                code_cache[x] = None
        return code_cache[x]

    def one(e):
        h = e["tx"]
        r = {"tx": h, "block": e["block"], "premium_usd": prem_tx[h], "protocol": e["protocol"],
             "from": e.get("tx_from"), "to": e.get("tx_to"), "tip_usd": e.get("tip_usd") or 0.0,
             "npx": e["fee_usd"] / e["fee_native"], "fee_usd": e["fee_usd"]}
        try:
            blk = N.rpc("eth_getBlockByNumber", [hex(e["block"]), True], need=lambda x: bool(x.get("transactions")))
            miner = (blk.get("miner") or "").lower()
            r["miner"] = miner
            txs = blk["transactions"]
            me = next(t for t in txs if t["hash"].lower() == h.lower())
            idx = int(me["transactionIndex"], 16)
            r.update(idx=idx, ntx=len(txs))
            # (б) платёжные tx того же отправителя в блоке: перевод без данных или в EOA
            pay = 0
            for t in txs:
                if t["from"].lower() == me["from"].lower() and t["hash"] != me["hash"] and int(t.get("value") or "0x0", 16):
                    to = (t.get("to") or "").lower()
                    if t.get("input") in ("0x", "") or is_eoa(to):
                        pay += int(t["value"], 16)
                        r.setdefault("pay_to", []).append(to)
            r["bundle_pay_native"] = pay / 1e18
        except Exception as ex:                       # noqa: BLE001
            r["block_err"] = str(ex)[:100]
        try:                                          # (а) переводы натива внутри tx
            tr = N.rpc("debug_traceTransaction", [h, {"tracer": "callTracer"}], timeout=60,
                       need=lambda x: isinstance(x, dict) and "type" in x)
            out = []
            walk(tr, out)
            fr, to = (e.get("tx_from") or ""), (e.get("tx_to") or "")
            r["internal"] = [(x, v / 1e18) for x, v in out if x not in (fr, to)]
            cb = sum(v for x, v in out if x == r.get("miner"))
            r["coinbase_native"] = cb / 1e18
        except Exception as ex:                       # noqa: BLE001
            r["trace_err"] = str(ex)[:100]
        return r

    with ThreadPoolExecutor(a.threads) as ex:
        res = list(ex.map(one, picked))

    # получатели внутренних переводов, которых платят многие разные отправители = билдеры
    rcp = defaultdict(set)
    for r in res:
        for x, v in r.get("internal") or []:
            if v > 0:
                rcp[x].add(r["from"])
    # только EOA: WETH (deposit) тоже получает натив от многих ботов, но это обёртка, а не плата за место
    builders = {x for x, s in rcp.items() if len(s) >= 3 and is_eoa(x)} | {r["miner"] for r in res if r.get("miner")}
    for r in res:
        npx = r["npx"]
        internal_b = sum(v for x, v in (r.get("internal") or []) if x in builders)
        r["builder_internal_native"] = internal_b
        r["bribe_usd"] = (internal_b + r.get("bundle_pay_native", 0)) * npx
        r["k2_usd"] = r["bribe_usd"] + r["tip_usd"]
        r["k2_share"] = r["k2_usd"] / r["premium_usd"] if r["premium_usd"] else None

    traced = [r for r in res if "trace_err" not in r]
    print(f"U3 K2 по полной — {cfg['name']} ({a.chain}): tx {len(res)}, с трассой {len(traced)}, "
          f"без блока {sum(1 for r in res if 'block_err' in r)}; методы узлов: "
          f"{ {k[0].split('//')[1][:24] + ' ' + k[1]: v for k, v in N.bad.items() if v} }")
    for name, sub in (("все tx выборки", res), ("только с трассой", traced)):
        sh = [r["k2_share"] for r in sub if r.get("k2_share") is not None]
        if not sh:
            continue
        P = sum(r["premium_usd"] for r in sub)
        K = sum(r["k2_usd"] for r in sub)
        T = sum(r["tip_usd"] for r in sub)
        B = sum(r["bribe_usd"] for r in sub)
        q = lambda p: sorted(sh)[min(len(sh) - 1, int(p * len(sh)))]     # noqa: E731
        print(f"\n{name}: n={len(sub)}, премия ${P:,.0f}; отдано за место ${K:,.0f} = {K / P:.1%} премии "
              f"(приоритет ${T:,.0f}, перевод билдеру/бандл ${B:,.0f})")
        print(f"  доля на tx: p25 {q(.25):.0%}  p50 {q(.5):.0%}  p75 {q(.75):.0%}  p90 {q(.9):.0%}; "
              f"tx с переводом билдеру {sum(1 for r in sub if r['bribe_usd'] > 0) / len(sub):.0%}")
    by = defaultdict(list)
    for r in res:
        if r.get("k2_share") is not None:
            by[r["protocol"]].append(r)
    print("\nпо протоколам:")
    for p, sub in sorted(by.items(), key=lambda x: -sum(r["premium_usd"] for r in x[1])):
        P = sum(r["premium_usd"] for r in sub)
        K = sum(r["k2_usd"] for r in sub)
        print(f"  {p:<12} tx {len(sub):4}  премия ${P:>11,.0f}  отдано {K / P:6.1%}  победителей {len({r['to'] for r in sub})}")
    print("\nполучатели переводов из tx ликвидаций (≥ 3 разных отправителей = билдер/валидатор):")
    for x, s in sorted(rcp.items(), key=lambda kv: -len(kv[1]))[:12]:
        print(f"  {x}  отправителей {len(s)}  {'EOA' if is_eoa(x) else 'контракт'}"
              f"{'  ← miner блока' if any(r.get('miner') == x for r in res) else ''}{'  → билдер' if x in builders else ''}")
    print("\nтоп-15 по премии:")
    for r in sorted(res, key=lambda r: -r["premium_usd"])[:15]:
        print(f"  {r['tx'][:12]} {r['protocol']:<11} премия ${r['premium_usd']:>9,.0f}  приоритет ${r['tip_usd']:>8,.0f}  "
              f"билдеру ${r['bribe_usd']:>9,.0f}  → {r['k2_share'] if r['k2_share'] is None else format(r['k2_share'], '.0%')}"
              f"  idx {r.get('idx')}  {'трасса' if 'trace_err' not in r else 'без трассы'}")
    if a.save:
        json.dump(res, gzip.open(a.save, "wt"), default=str)


if __name__ == "__main__":
    main()
