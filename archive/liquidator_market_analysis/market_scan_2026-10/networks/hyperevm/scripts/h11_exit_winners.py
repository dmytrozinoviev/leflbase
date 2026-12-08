#!/usr/bin/env python3
"""H11 — как победители выходят из залога на HyperEVM и сколько теряют (README §8; метод N2c Arbitrum без цен DefiLlama).

По квитанции каждой tx выборки H3: чистые потоки ERC20 стороны бота (tx.from, tx.to, liquidator события) по Transfer,
плюс WHYPE Deposit/Withdrawal. Курс протокола берётся из самой ликвидации: залог изъят по цене оракула с бонусом,
поэтому стоимость изъятого залога в токене долга = repaid × (1 + бонус) (бонус — H2: LIF Morpho / бонус резерва).
  • залог продан в tx (чистый залог ≈ 0): выход = 1 − (чистый приток долга + repaid) / (repaid × (1 + бонус));
    чистая премия бота в токене долга = чистый приток токена долга (уже за вычетом выхода, флеш-комиссий);
  • залог оставлен (чистый залог > 50% изъятого) — «держит» (выход вне tx: CEX/позже/погашение LST);
  • прочее (продажа в третий токен, вывод на другой адрес) — «смешано».
Плюс: флеш-источник (Morpho FlashLoan / Aave FlashLoan / UniV3 Flash), площадки свопа (Swap-топики UniV3/UniV2/
Algebra/Curve/Balancer) и их адреса.

    python h11_exit_winners.py --chains ../chains.json --events ../out/999.json.gz --h1 h1.json --h3 h3.json.gz --out @DIR@/h11.json.gz
"""
import argparse
import gzip
import json
import os
import statistics as st
import sys
import time
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from ms_scan import Chain, T, addr  # noqa: E402

TRANSFER = T("Transfer(address,address,uint256)")
DEPOSIT, WITHDRAWAL = T("Deposit(address,uint256)"), T("Withdrawal(address,uint256)")
WHYPE = "0x5555555555555555555555555555555555555555"
SWAPS = {T("Swap(address,address,int256,int256,uint160,uint128,int24)"): "univ3",
         T("Swap(address,uint256,uint256,uint256,uint256,address)"): "univ2",
         T("Swap(address,address,int256,int256,uint160,uint128,int24,uint128,uint128)"): "pancake/algebra-v3",
         T("Swap(address,address,int256,int256,uint160,uint128,int24,uint24)"): "algebra",
         T("TokenExchange(address,int128,uint256,int128,uint256)"): "curve",
         T("Swap(bytes32,address,address,uint256,uint256)"): "balancer"}
FLASH = {T("FlashLoan(address,address,uint256)"): "morpho",
         T("FlashLoan(address,address,address,uint256,uint8,uint256,uint16)"): "aave",
         T("Flash(address,address,uint256,uint256,uint256,uint256)"): "univ3"}
MORPHO = "0x68e37de8d93d3496ae143f2e900490f6280c57cd"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chains", required=True)
    ap.add_argument("--events", required=True)
    ap.add_argument("--h1", required=True)
    ap.add_argument("--h3", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--nodes", default="sentio,drpc,publicnode,stakely")
    a = ap.parse_args()
    cfg = json.load(open(a.chains))["999"]

    def log(m):
        print(f"[{time.strftime('%H:%M:%S', time.gmtime())}Z] {m}", file=sys.stderr, flush=True)
    c = Chain(999, cfg, log)
    c.call_nodes = [x for x in c.call_nodes if any(k in x for k in a.nodes.split(","))]
    h1 = json.load(open(a.h1))
    bonus = {(p["pool"], r["asset"]): r["bonus"] / 1e4 - 1 for p in h1["aave"] for r in p["reserves"] if r["bonus"]}
    lif = {m["id"]: m["lif"] - 1 for m in h1["morpho"] if "lif" in m}
    lif_med = st.median(lif.values())
    h3 = [r for r in json.load(gzip.open(a.h3)) if "error" not in r]
    evtx = defaultdict(list)
    for e in json.load(gzip.open(a.events))["events"]:
        evtx[e["tx"]].append(e)

    pcache = {}

    def prices(ts, toks):
        key = (ts // 3600, tuple(toks))
        if key not in pcache:
            url = f"https://coins.llama.fi/prices/historical/{ts}/" + ",".join(f"hyperliquid:{t}" for t in toks) + "?searchWidth=6h"
            for i in range(4):
                try:
                    d = json.loads(urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "radar-research"}), timeout=30).read())["coins"]
                    pcache[key] = {k.split(":")[1].lower(): v["price"] for k, v in d.items()}
                    break
                except Exception:                       # noqa: BLE001
                    time.sleep(2 + 3 * i)
            else:
                pcache[key] = {}
        return pcache[key]

    def dec(t):
        return c.tok_meta(t)[0]

    def one(r):
        try:
            E = evtx[r["tx"]]
            e = max(E, key=lambda x: x.get("debt_usd") or 0)
            rc = c.rpc("eth_getTransactionReceipt", [r["tx"]], nonnull=True)
            t = c.rpc("eth_getTransactionByHash", [r["tx"]], nonnull=True)
            side = {t["from"].lower(), (t.get("to") or "").lower(), (e.get("liquidator") or "").lower()} - {""}
            coll, debt = e.get("coll"), e.get("debt")
            swaps, flash, pools = Counter(), Counter(), set()
            tr = []
            for x in rc["logs"]:
                tp = x["topics"][0] if x["topics"] else None
                em = x["address"].lower()
                if tp == TRANSFER and len(x["topics"]) == 3 and x["data"] not in ("0x", ""):
                    tr.append((em, addr(x["topics"][1]), addr(x["topics"][2]), int(x["data"][:66], 16)))
                elif tp in SWAPS:
                    swaps[SWAPS[tp]] += 1
                    pools.add(em)
                elif tp in FLASH:
                    flash[FLASH[tp]] += 1
            # контрагенты: пулы свопа, Morpho, у Aave — кто отдал залог стороне бота и кто принял погашение долга;
            # всё прочее (казна, EOA, роутеры) — сторона бота: прибыль, отправленная на другой адрес, не теряется
            cp = set(pools) | {MORPHO}
            if e["protocol"] != "morpho":
                cp |= {fr for tk, fr, to, v in tr if tk == coll and to in side}
                cp |= {to for tk, fr, to, v in tr if tk == debt and fr in side}
            cp -= side
            net = defaultdict(int)
            for tk, fr, to, v in tr:
                if fr in cp and to not in cp:
                    net[tk] += v
                elif to in cp and fr not in cp:
                    net[tk] -= v
            b = lif.get(e.get("market"), lif_med) if e["protocol"] == "morpho" else bonus.get((e["emitter"], e.get("coll")))
            rep = sum(int(x["debt_raw"]) for x in E if x.get("debt") == debt) if all(x.get("debt") == debt for x in E) else int(e["debt_raw"])
            seized = sum(int(x["coll_raw"]) for x in E if x.get("coll") == coll)
            nc, nd = net.get(coll, 0), net.get(debt, 0)
            o = {"tx": r["tx"], "ts": r["ts"], "protocol": e["protocol"], "segment": r["segment"],
                 "pair": f"{e.get('coll_sym')}/{e.get('debt_sym')}", "debt_usd": r["debt_usd"], "bonus": b,
                 "n_liq": len(E), "swaps": dict(swaps), "pools": sorted(pools), "flash": dict(flash),
                 "fee_usd": r.get("fee_usd"), "to": (t.get("to") or "").lower()}
            if b is None or not rep or not seized:
                o["kind"] = "нет данных"
                return o
            o["coll_left_frac"] = nc / seized
            o["net_raw"] = {k: str(v) for k, v in net.items() if v}
            o["kind"] = ("продал в tx" if abs(nc) <= 0.02 * seized else "держит залог" if nc > 0.5 * seized else "смешано")
            # всё, что осталось у стороны бота, — в токене долга по часовой цене DefiLlama (WHYPE = HYPE)
            toks = sorted(set(k for k, v in net.items() if v) | {debt})
            px = prices(r["ts"], toks)
            if debt in px and all(k in px for k, v in net.items() if v):
                dd = dec(debt)
                val = sum(v / 10 ** dec(k) * px[k] for k, v in net.items() if v) / px[debt] * 10 ** dd
                realized = rep + val
                theo = rep * (1 + b)
                o["exit_cost"] = 1 - realized / theo
                o["net_bonus_frac"] = (realized - rep) / (rep * b) if b else None
                o["profit_usd"] = val / 10 ** dd * px[debt]
                o["profit_tokens"] = [c.tok_meta(k)[1] for k, v in net.items() if v > 0]
            else:
                o["no_price"] = [k for k in toks if k not in px]
            return o
        except Exception as ex:                         # noqa: BLE001
            return {"tx": r["tx"], "error": str(ex)[:120]}
    res = []
    with ThreadPoolExecutor(6) as ex:
        for i, o in enumerate(ex.map(one, h3)):
            res.append(o)
            if i % 100 == 0:
                log(f"{i}/{len(h3)}")
    json.dump(res, gzip.open(a.out, "wt"))

    ok = [o for o in res if "error" not in o]
    print(f"H11 выход победителей HyperEVM: tx {len(ok)} (ошибок {len(res) - len(ok)})")
    for lab, f in (("все", lambda o: True), ("крах 10–11.10.2025", lambda o: 1760054400 <= o["ts"] < 1760227200),
                   ("с 02.2026", lambda o: o["ts"] >= 1769904000)):
        R = [o for o in ok if f(o)]
        if not R:
            continue
        k = Counter(o["kind"] for o in R)
        kd = defaultdict(float)
        for o in R:
            kd[o["kind"]] += o["debt_usd"]
        sold = [o for o in R if "exit_cost" in o]
        ec = sorted(o["exit_cost"] for o in sold)
        w = sum(o["debt_usd"] for o in sold)
        wec = sum(o["exit_cost"] * o["debt_usd"] for o in sold) / w if w else 0
        nb = sorted(o["net_bonus_frac"] for o in sold if o.get("net_bonus_frac") is not None)
        print(f"\n[{lab}] tx {len(R)}: " + ", ".join(f"{kk} {v} (${kd[kk] / 1e3:,.0f}k долга)" for kk, v in k.most_common()))
        if ec:
            print(f"  с ценой {len(sold)} из {len(R)}; прибыль в: {Counter(t for o in sold for t in o.get('profit_tokens', [])).most_common(4)}")
            print(f"  выход p50 {ec[len(ec) // 2]:.2%} p90 {ec[int(.9 * len(ec))]:.2%}, взвеш. по долгу {wec:.2%}; "
                  f"боту остаётся бонуса p50 {nb[len(nb) // 2]:.0%} p10 {nb[int(.1 * len(nb))]:.0%}" if nb else "")
        print(f"  флеш: {Counter(kk for o in R for kk in o['flash'])}; без флеша {sum(1 for o in R if not o['flash'])}; "
              f"площадки свопа: {Counter(kk for o in R for kk in o['swaps'])}")
        pc = Counter(p for o in R for p in o["pools"])
        print(f"  топ пулов: {[(p[:10], n) for p, n in pc.most_common(6)]}")
        for pr, n in Counter(o["pair"] for o in sold).most_common(5):
            v = sorted(o["exit_cost"] for o in sold if o["pair"] == pr)
            print(f"    {pr}: продаж {n}, выход p50 {v[len(v) // 2]:.2%}, max {v[-1]:.2%}")


if __name__ == "__main__":
    main()
