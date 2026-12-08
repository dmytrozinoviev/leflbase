#!/usr/bin/env python3
"""EB2 (08.11.2026): сбор фактов по КАЖДОЙ tx ликвидации Ethereum за окно скана — из цепи, без допущений.

На каждую tx (открытые события скана ms_scan, премия по протоколу ≥ --min-prem):
  - блок: miner (= билдер), baseFee, индекс tx, число tx;
  - квитанция: gasUsed, effectiveGasPrice → газ и чаевые приоритета;
  - трасса callTracer: все переводы натива (кто → кому), в т.ч. перевод билдеру (coinbase) внутри tx;
  - Transfer / WETH Deposit / Withdrawal из квитанции, касающиеся адресов победителя (from, to, liquidator) —
    из них в EB3 считается валовая прибыль победителя ДО платы за место;
  - платёжная tx бандла: тот же отправитель, перевод натива в том же блоке;
  - кто стоит перед нами в блоке (idx-1, idx-2): адрес, селектор, события оракула в их квитанциях
    (AnswerUpdated / NewTransmission / SVR SecondaryRoundIdUpdated) и typeAndVersion агрегатора (DualAggregator = SVR);
  - tx от miner в этом блоке (возвраты MEV-Share / SVR-кикбэки);
  - цены DefiLlama на час события для всех токенов переводов (+ ETH).
Ничего не агрегирует — сырьё для eb_curve.py. Только чтение публичных узлов; платные ключи le-base не трогаем.

    python eb_collect.py --chains chains_u.json --out ~/research/eb/out --min-prem 5 --save @DIR@/eb2.json.gz
"""
import argparse
import gzip
import json
import os
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ms_u_bribe import Nodes, log  # noqa: E402
from ms_scan import Prices, T, SECONDARY  # noqa: E402
from ms_bonus import key as bkey  # noqa: E402

TRANSFER = T("Transfer(address,address,uint256)")
DEPOSIT = T("Deposit(address,uint256)")
WITHDRAWAL = T("Withdrawal(address,uint256)")
# по сети: обёрнутый натив (Deposit/Withdrawal), ключи цен DefiLlama, узлы трасс
NET = {1: {"wrap": "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2", "llama": "ethereum", "native": "coingecko:ethereum",
           "trace": ["https://eth.drpc.org"], "trace_only": False},
       # BSC: debug_traceTransaction из публичных отдаёт только nodereal (демо-ключ chainlist, проверено 08.11);
       # dataseed — missing trie node, publicnode/1rpc/blockrazor/meow — метод закрыт → трассы только туда
       56: {"wrap": "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c", "llama": "bsc", "native": "coingecko:binancecoin",
            "trace": ["https://bsc.drpc.org"], "trace_only": True}}
ORACLE = {T("AnswerUpdated(int256,uint256,uint256)"): "answer_updated",
          T("NewTransmission(uint32,int192,address,uint32,int192[],bytes,int192,bytes32,uint40)"): "new_transmission",
          SECONDARY: "svr_secondary"}


def a40(topic):
    return "0x" + topic[-40:].lower()


def walk2(call, out, depth=0):
    v = int(call.get("value") or "0x0", 16)
    if v and call.get("type") in ("CALL", "CALLCODE", "SELFDESTRUCT", None) and not call.get("error"):
        out.append(((call.get("from") or "").lower(), (call.get("to") or "").lower(), v))
    if call.get("error") and depth:                # откатившийся подвызов — его переводы не состоялись
        return
    for c in call.get("calls") or []:
        walk2(c, out, depth + 1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chains", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--chain", type=int, default=1)
    ap.add_argument("--min-prem", type=float, default=5)
    ap.add_argument("--threads", type=int, default=6)
    ap.add_argument("--limit", type=int, default=0, help="для отладки: первые N tx")
    ap.add_argument("--save", required=True)
    a = ap.parse_args()

    net = NET[a.chain]
    WETH = net["wrap"]
    cfg = json.load(open(a.chains))[str(a.chain)]
    urls = [n["url"] for n in sorted(cfg["nodes"], key=lambda n: n.get("lat_ms", 9e9))
            if "head" in n and n.get("lat_ms", 9e9) < 2000]
    if net["trace_only"]:
        N = Nodes([u for u in urls if "nodereal" not in u] + net["trace"])
        NT = Nodes([u for u in urls if "nodereal" in u] + net["trace"])
    else:
        N = NT = Nodes(net["trace"] + urls)
    d = json.load(gzip.open(f"{a.out}/{a.chain}.json.gz"))
    bonus = json.load(open(f"{a.out}/bonus.json")).get(str(a.chain), {}) if os.path.exists(f"{a.out}/bonus.json") else {}
    evs = d["events"]
    for e in evs:                                   # премия «по протоколу» — как ms_report.proto_table
        k = bkey(e)
        r = bonus.get(k) if k else None
        e["prem_proto"] = e.get("premium_usd")
        if r is not None and e.get("debt_usd"):
            pp = e["debt_usd"] * r
            if e["protocol"] == "euler_v2" and e.get("premium_usd") is not None:
                pp = min(max(e["premium_usd"], 0), pp)
            e["prem_proto"] = pp
    by_tx = {}
    for e in evs:
        if e.get("segment") != "open":
            continue
        by_tx.setdefault(e["tx"], []).append(e)
    txs = [(h, es) for h, es in by_tx.items() if sum(max(0, x.get("prem_proto") or 0) for x in es) >= a.min_prem]
    txs.sort(key=lambda x: x[1][0]["block"])
    if a.limit:
        txs = txs[-a.limit:]
    log(f"окно {time.strftime('%Y-%m-%d', time.gmtime(d['lo_ts']))} … {time.strftime('%Y-%m-%d', time.gmtime(d['hi_ts']))}; "
        f"событий {len(evs)}, open tx {len(by_tx)}, с премией ≥ ${a.min_prem}: {len(txs)}; узлы {len(N.urls)}")

    lock = threading.Lock()
    tsem = threading.Semaphore(int(os.environ.get("EB_TRACE_PAR", "2")))

    def rpc(m, p, nodes=None, **kw):
        """Nodes навсегда снимает узел после 3 отказов метода — на многочасовом прогоне это выжгло бы все узлы:
        при полном отказе счётчики метода обнуляются и одна повторная попытка после паузы."""
        X = nodes or N
        try:
            return X.rpc(m, p, **kw)
        except RuntimeError:
            with lock:
                for k in [k for k in X.bad if k[1] == m]:
                    X.bad[k] = 0
            time.sleep(3)
            return X.rpc(m, p, **kw)
    blocks, rcpt, code, tav = {}, {}, {}, {}

    def block(b):
        with lock:
            if b in blocks:
                return blocks[b]
        x = rpc("eth_getBlockByNumber", [hex(b), True], need=lambda r: bool(r.get("transactions")))
        with lock:
            blocks[b] = x
            if len(blocks) > 400:
                blocks.pop(next(iter(blocks)))
        return x

    def receipt(h):
        return rpc("eth_getTransactionReceipt", [h], need=lambda r: "logs" in r)

    def is_eoa(x):
        if x not in code:
            try:
                code[x] = rpc("eth_getCode", [x, "latest"]) in ("0x", "0x0")
            except Exception:                       # noqa: BLE001
                code[x] = None
        return code[x]

    def type_and_version(x, b):
        if x not in tav:
            try:
                r = rpc("eth_call", [{"to": x, "data": "0x181f5a77"}, hex(b)])
                raw = bytes.fromhex(r[2:])
                n = int.from_bytes(raw[32:64], "big")
                tav[x] = raw[64:64 + n].decode(errors="replace")
            except Exception:                       # noqa: BLE001
                tav[x] = None
        return tav[x]

    def one(item):
        h, es = item
        e0 = es[0]
        r = {"tx": h, "block": e0["block"], "ts": e0["ts"], "protocols": sorted({x["protocol"] for x in es}),
             "events": [{k: x.get(k) for k in ("protocol", "emitter", "coll", "debt", "coll_sym", "debt_sym",
                                                "coll_usd", "debt_usd", "premium_usd", "prem_proto", "liquidator",
                                                "borrower", "market")} for x in es],
             "premium": sum(max(0, x.get("prem_proto") or 0) for x in es)}
        try:
            blk = block(e0["block"])
            miner = (blk.get("miner") or "").lower()
            base = int(blk.get("baseFeePerGas") or "0x0", 16)
            tl = blk["transactions"]
            me = next(t for t in tl if t["hash"].lower() == h.lower())
            idx = int(me["transactionIndex"], 16)
            fr, to = me["from"].lower(), (me.get("to") or "").lower()
            r.update(miner=miner, base_fee=base, idx=idx, ntx=len(tl), frm=fr, to=to, sel=(me.get("input") or "0x")[:10])
            rc = receipt(h)
            gu = int(rc["gasUsed"], 16)
            egp = int(rc.get("effectiveGasPrice") or me.get("gasPrice") or "0x0", 16)
            r.update(gas_used=gu, egp=egp, fee_wei=gu * egp, tip_wei=gu * max(0, egp - base), status=int(rc.get("status") or "0x1", 16))
            A = {fr, to} | {(x.get("liquidator") or "").lower() for x in es if x.get("liquidator")}
            A.discard("")
            r["A"] = sorted(A)
            # токены: все Transfer / WETH Deposit / Withdrawal, где участвует победитель
            tok = []
            for lg in rc["logs"]:
                tp = lg.get("topics") or []
                if not tp:
                    continue
                ad = lg["address"].lower()
                if tp[0] == TRANSFER and len(tp) == 3:
                    s, t_ = a40(tp[1]), a40(tp[2])
                    if s in A or t_ in A:
                        tok.append([ad, s, t_, int(lg["data"][:66] or "0x0", 16)])
                elif ad == WETH and tp[0] in (DEPOSIT, WITHDRAWAL) and len(tp) == 2:
                    w = a40(tp[1])
                    if w in A:
                        v = int(lg["data"][:66] or "0x0", 16)
                        tok.append([WETH, "0x0", w, v] if tp[0] == DEPOSIT else [WETH, w, "0x0", v])
            r["tok"] = tok
            # получатели токенов от победителя без кода (кандидаты «вывод прибыли»; билдеров отсеет EB3)
            r["eoa_out"] = sorted({t_ for _, s, t_, _ in tok if s in A and t_ not in A and int(t_, 16) != 0 and is_eoa(t_)})
            # натив по трассе: отдельная очередь (≤ 2 одновременно), повторы с паузой; отказ трассы не губит строку
            tr = None
            for k in range(int(os.environ.get("EB_TRACE_TRIES", "4"))):
                try:
                    with tsem:
                        tr = rpc("debug_traceTransaction", [h, {"tracer": "callTracer"}], nodes=NT, timeout=90,
                                 need=lambda x: isinstance(x, dict) and "type" in x)
                    break
                except Exception as ex:             # noqa: BLE001
                    r["trace_err"] = str(ex)[:100]
                    time.sleep(min(30, 2 * 2 ** k))
            if tr is not None:
                r.pop("trace_err", None)
                nat = []
                walk2(tr, nat)
                r["nat"] = [[s, t_, v] for s, t_, v in nat if s in A or t_ in A or t_ == miner]
                r["nat_eoa_out"] = sorted({t_ for s, t_, _ in nat if s in A and t_ not in A and t_ != miner and is_eoa(t_)})
            else:
                r["nat"], r["nat_eoa_out"] = [], []
            # платёжная tx бандла того же отправителя
            r["pay"] = [[(t.get("to") or "").lower(), int(t["value"], 16), int(t["transactionIndex"], 16), (t.get("input") or "0x")[:10]]
                        for t in tl if t["from"].lower() == fr and t["hash"] != me["hash"] and int(t.get("value") or "0x0", 16)]
            # tx от miner в блоке (возвраты/кикбэки)
            r["miner_out"] = [[(t.get("to") or "").lower(), int(t.get("value") or "0x0", 16), int(t["transactionIndex"], 16)]
                              for t in tl if t["from"].lower() == miner]
            # что стоит перед нами
            prev = []
            for j in (idx - 1, idx - 2, idx - 3):
                if j < 0:
                    continue
                t = tl[j]
                p = {"idx": j, "from": t["from"].lower(), "to": (t.get("to") or "").lower(),
                     "sel": (t.get("input") or "0x")[:10], "same_from": t["from"].lower() == fr}
                try:
                    pr = receipt(t["hash"])
                    ok = []
                    for lg in pr["logs"]:
                        tp = lg.get("topics") or []
                        if tp and tp[0] in ORACLE:
                            ag = lg["address"].lower()
                            ok.append([ORACLE[tp[0]], ag, type_and_version(ag, e0["block"])])
                    p["oracle"] = ok
                except Exception as ex:             # noqa: BLE001
                    p["err"] = str(ex)[:80]
                prev.append(p)
            r["prev"] = prev
        except Exception as ex:                     # noqa: BLE001
            r["err"] = str(ex)[:160]
        return r

    res, t0 = [], time.time()
    with ThreadPoolExecutor(a.threads) as ex:
        for i, r in enumerate(ex.map(one, txs)):
            res.append(r)
            if (i + 1) % 200 == 0:
                log(f"  {i + 1}/{len(txs)}  ошибок {sum(1 for x in res if 'err' in x)}  {time.time() - t0:.0f} с")

    # цены на час события: все токены переводов + ETH
    keys = set()
    for r in res:
        hh = r["ts"] // 3600 * 3600
        keys.add((net["native"], hh))
        for ad, *_ in r.get("tok") or []:
            keys.add((f"{net['llama']}:{ad}", hh))
    P = Prices(log)
    P.fetch(keys)
    dec = {}
    for ad in {k.split(":")[1] for k, _ in keys if k.startswith(net["llama"] + ":")}:
        try:
            dec[ad] = int(rpc("eth_call", [{"to": ad, "data": "0x313ce567"}, "latest"]), 16)
        except Exception:                           # noqa: BLE001
            dec[ad] = None
    for r in res:
        hh = r["ts"] // 3600 * 3600
        r["eth_usd"] = P.px.get((net["native"], hh))          # цена натива сети (ETH / BNB)
        r["px"] = {ad: P.px.get((f"{net['llama']}:{ad}", hh)) for ad in {x[0] for x in r.get("tok") or []}}
    out = {"chain": a.chain, "window": [d["lo_ts"], d["hi_ts"]], "min_prem": a.min_prem, "decimals": dec,
           "builders_seen": Counter(r.get("miner") for r in res if r.get("miner")).most_common(), "rows": res}
    json.dump(out, gzip.open(a.save, "wt"))
    err = Counter((r.get("err") or "")[:60] for r in res if "err" in r)
    print(f"EB2 [{cfg['name']}]: tx {len(res)}, с ошибкой {sum(err.values())} {dict(err.most_common(5))}; "
          f"узлы с отказами { {k[0].split('//')[1][:24] + ' ' + k[1]: v for X in {id(N): N, id(NT): NT}.values() for k, v in X.bad.items() if v} }; "
          f"цен нет у {sum(1 for k in keys if P.px.get(k) is None)}/{len(keys)} (токен×час); {time.time() - t0:.0f} с")
    print(f"сохранено: {a.save}")


if __name__ == "__main__":
    main()
