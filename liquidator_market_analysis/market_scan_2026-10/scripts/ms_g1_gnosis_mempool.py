#!/usr/bin/env python3
"""G1 + G3 (14.10): Gnosis — виден ли мемпул до блока и как поздно блоки доходят до нас.

G1. Источники мемпула (найдены 14.10; WS newPendingTransactions у публичных узлов молчит):
    · блок `pending` у rpc.gnosischain.com и rpc.gnosis.gateway.fm — следующий блок, собранный узлом из своего пула;
    · `txpool_content` у gnosis-rpc.publicnode.com.
    Опрос каждые --poll с → время первого появления tx по источнику. Когда блок приходит — для каждой его tx:
    видели ли заранее и за сколько мс до прихода блока. Классы: transmit Chainlink OCR2 (агрегаторы Aave V3 Gnosis),
    ликвидации Aave (по событиям LiquidationCall за окно), прочие.
G3. Время прихода нового блока по каждому из 4 HTTP-узлов относительно timestamp блока (= начало слота, слот 5 с).

    python ms_g1_gnosis_mempool.py --minutes 180 --out g1.json.gz > report.txt
Только чтение, без ключей.
"""
import argparse, gzip, json, statistics as st, sys, threading, time, urllib.request
from collections import Counter, defaultdict

POOL = "0xb50201558b00496a145fe76f7424749556e326d8"
LIQ_TOPIC = "0xe413a321e8681d831f4dbccbca790d2952b56f977908e45be37335533e005286"
TRANSMIT_TOPIC = "0xc797025feeeaf2cd924c99e9205acb8ec04d5cad21c41ce637a38fb6dee6016a"   # NewTransmission (OCR2)
AGG = {  # Aave V3 Gnosis: источники → AccessControlledOCR2Aggregator (проверено 14.10)
    "0x89baf01d6e78b1f76922096f711430db2defbba2": "ETH/USD",
    "0xe2cd6230a5168932a7908a97e0a84a5e76ac6854": "GNO/USD",
    "0xd24b7ab13ae7cd8871806f0a1b1ae66c0a225ac2": "USDC/USD",
    "0xe034125d3c8cccaff97f498f166ff98cd839ee4c": "DAI/USD",
    "0x0593d34ecb0b490551b8104f93735084b3e1fa49": "EUR/USD",
}
MAIN = "https://rpc.gnosischain.com"
HEADS = ["https://rpc.gnosischain.com", "https://gnosis-rpc.publicnode.com", "https://gnosis.drpc.org",
         "https://rpc.gnosis.gateway.fm"]
POOLSRC = {"pending@gnosischain": ("https://rpc.gnosischain.com", "pending"),
           "pending@gateway": ("https://rpc.gnosis.gateway.fm", "pending"),
           "txpool@publicnode": ("https://gnosis-rpc.publicnode.com", "txpool")}

seen = defaultdict(dict)        # hash → {источник: t}
first_head = {}                 # номер блока → (t, узел)
head_at = defaultdict(dict)     # номер → {узел: t}
errs = Counter()
lock = threading.Lock()


def log(m):
    print(f"[{time.strftime('%H:%M:%S', time.gmtime())}Z] {m}", file=sys.stderr, flush=True)


def rpc(url, m, p, timeout=10):
    r = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode(),
                               {"Content-Type": "application/json", "User-Agent": "g1"})
    d = json.load(urllib.request.urlopen(r, timeout=timeout))
    if "error" in d:
        raise RuntimeError(str(d["error"])[:120])
    return d["result"]


def poll_pool(name, url, kind, stop, every):
    while time.time() < stop:
        t0 = time.time()
        try:
            if kind == "pending":
                b = rpc(url, "eth_getBlockByNumber", ["pending", False])
                hs = b.get("transactions") or []
            else:
                c = rpc(url, "txpool_content", [])
                hs = [tx["hash"] for acc in (c.get("pending") or {}).values() for tx in acc.values()]
            t = time.time()
            with lock:
                for h in hs:
                    seen[h.lower()].setdefault(name, t)
        except Exception as e:      # noqa: BLE001
            errs[name] += 1
            if errs[name] % 50 == 1:
                log(f"{name}: {str(e)[:90]}")
        time.sleep(max(0.0, every - (time.time() - t0)))


def poll_head(url, stop, every):
    last = None
    while time.time() < stop:
        t0 = time.time()
        try:
            n = int(rpc(url, "eth_blockNumber", []), 16)
            t = time.time()
            if last is not None and n > last:
                with lock:
                    for k in range(last + 1, n + 1):
                        head_at[k].setdefault(url, t)
                        if k not in first_head or t < first_head[k][0]:
                            first_head[k] = (t, url)
            last = n if last is None else max(last, n)
        except Exception as e:      # noqa: BLE001
            errs["head " + url] += 1
        time.sleep(max(0.0, every - (time.time() - t0)))


def q(v, p):
    v = sorted(v)
    return f"{v[min(len(v) - 1, int(p * len(v)))]:.0f}" if v else "—"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=180)
    ap.add_argument("--poll", type=float, default=0.5)
    ap.add_argument("--out", default="")
    a = ap.parse_args()

    head0 = int(rpc(MAIN, "eth_blockNumber", []), 16)
    # частота transmit за последние сутки (17 280 блоков)
    rate = Counter()
    for i in range(head0 - 17280, head0, 2000):
        try:
            for lg in rpc(MAIN, "eth_getLogs", [{"fromBlock": hex(i), "toBlock": hex(min(i + 1999, head0)),
                                                  "address": list(AGG), "topics": [TRANSMIT_TOPIC]}], 30):
                rate[AGG[lg["address"].lower()]] += 1
        except Exception as e:      # noqa: BLE001
            errs["rate"] += 1
    log(f"старт: блок {head0}, transmit за сутки {dict(rate)}")

    stop = time.time() + a.minutes * 60
    th = [threading.Thread(target=poll_pool, args=(n, u, k, stop, a.poll), daemon=True) for n, (u, k) in POOLSRC.items()]
    th += [threading.Thread(target=poll_head, args=(u, stop, 0.5), daemon=True) for u in HEADS]
    for t in th:
        t.start()

    rows, blocks = [], {}
    done = head0
    while time.time() < stop + 15:
        time.sleep(2)
        with lock:
            ready = sorted(k for k in first_head if k > done and time.time() - first_head[k][0] > 3)
        for n in ready:
            try:
                b = rpc(MAIN, "eth_getBlockByNumber", [hex(n), True], 15)
            except Exception:       # noqa: BLE001
                errs["block"] += 1
                continue
            th_, node = first_head[n]
            ts = int(b["timestamp"], 16)
            blocks[n] = {"ts": ts, "first": th_, "node": node, "ntx": len(b["transactions"]), "miner": b["miner"]}
            for tx in b["transactions"]:
                to = (tx.get("to") or "").lower()
                cls = "прочие"
                with lock:
                    s = dict(seen.get(tx["hash"].lower(), {}))
                rows.append({"n": n, "idx": int(tx["transactionIndex"], 16), "h": tx["hash"].lower(), "cls": cls,
                             "feed": AGG.get(to), "to": to, "prio": int(tx.get("maxPriorityFeePerGas") or tx.get("gasPrice") or "0x0", 16),
                             "lead": {k: (th_ - v) * 1000 for k, v in s.items()}})
            done = max(done, n)
    end = done
    # ликвидации и transmit за окно → класс. transmit — по логу NewTransmission, не по tx.to: на Gnosis
    # передатчики шлют через forwarder-контракты (forward(address,bytes) 0x6fadcf72), to ≠ агрегатор (G1 14.10)
    liq, trm = set(), {}
    for i in range(head0 + 1, end + 1, 2000):
        try:
            for lg in rpc(MAIN, "eth_getLogs", [{"fromBlock": hex(i), "toBlock": hex(min(i + 1999, end)),
                                                  "address": POOL, "topics": [LIQ_TOPIC]}], 30):
                liq.add(lg["transactionHash"].lower())
            for lg in rpc(MAIN, "eth_getLogs", [{"fromBlock": hex(i), "toBlock": hex(min(i + 1999, end)),
                                                  "address": list(AGG), "topics": [TRANSMIT_TOPIC]}], 30):
                trm[lg["transactionHash"].lower()] = AGG[lg["address"].lower()]
        except Exception:           # noqa: BLE001
            errs["liq"] += 1
    for r in rows:
        if r["h"] in liq:
            r["cls"] = "ликвидация"
        elif r["h"] in trm:
            r["cls"], r["feed"] = "transmit", trm[r["h"]]

    if a.out:
        json.dump({"rows": rows, "blocks": blocks, "head_at": head_at, "errs": errs, "rate": rate},
                  gzip.open(a.out, "wt"))

    print(f"G1/G3 Gnosis, {a.minutes:.0f} мин, блоки {head0 + 1}…{end} ({len(blocks)}), tx {len(rows)}, опрос {a.poll} с")
    print(f"transmit Aave-фидов за сутки до старта: {dict(rate)}; ошибки: {dict(errs)}")
    print("\n── G1: видели ли tx до прихода блока (опережение, мс: p10 / p50 / p90) ──")
    print(f"{'класс':12} {'tx':>6} {'заранее (любой)':>16}   опережение       " + "   ".join(POOLSRC))
    for c in ("transmit", "ликвидация", "прочие"):
        r = [x for x in rows if x["cls"] == c]
        if not r:
            print(f"{c:12} {0:>6}")
            continue
        anyl = [max(x["lead"].values()) for x in r if x["lead"]]
        per = []
        for s in POOLSRC:
            v = [x["lead"][s] for x in r if s in x["lead"]]
            per.append(f"{len(v) / len(r):5.1%}")
        print(f"{c:12} {len(r):>6} {len(anyl) / len(r):>15.1%}   {q(anyl, .1)} / {q(anyl, .5)} / {q(anyl, .9)}   " + "   ".join(per))
    tr = [x for x in rows if x["cls"] == "transmit"]
    if tr:
        print("\ntransmit по фидам: " + ", ".join(f"{k} {v}" for k, v in Counter(x["feed"] for x in tr).items()))
        print("индекс transmit в блоке: p50 " + q([x["idx"] for x in tr], .5) +
              "; что стоит сразу за transmit (to, первые 10): " +
              ", ".join(f"{k[:10]} {v}" for k, v in Counter(
                  next((y["to"] for y in rows if y["n"] == x["n"] and y["idx"] == x["idx"] + 1), "—")
                  for x in tr).most_common(5)))
    print("\n── G3: опоздание блока к Хельсинки относительно начала слота (мс; timestamp блока = начало слота) ──")
    for u in HEADS:
        v = [(head_at[n][u] - blocks[n]["ts"]) * 1000 for n in blocks if u in head_at.get(n, {})]
        print(f"  {u.split('//')[1][:32]:32} n {len(v):5}  p10 {q(v, .1)}  p50 {q(v, .5)}  p90 {q(v, .9)}")
    v = [(blocks[n]["first"] - blocks[n]["ts"]) * 1000 for n in blocks]
    print(f"  {'первый из узлов':32} n {len(v):5}  p10 {q(v, .1)}  p50 {q(v, .5)}  p90 {q(v, .9)}")
    print(f"  первым приходил: " + ", ".join(f"{k.split('//')[1][:24]} {c / max(1, len(blocks)):.0%}"
                                          for k, c in Counter(b["node"] for b in blocks.values()).most_common()))
    print(f"  блоков без tx: {sum(1 for b in blocks.values() if b['ntx'] == 0) / max(1, len(blocks)):.1%}")


if __name__ == "__main__":
    main()
