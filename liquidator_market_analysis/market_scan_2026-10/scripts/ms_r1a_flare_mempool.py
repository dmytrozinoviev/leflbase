#!/usr/bin/env python3
"""R1a (11.10): видим ли мы мемпул Flare через публичные узлы и как рано.

newPendingTransactions (хэши) на нескольких WS-узлах → время первого появления; newHeads → блок целиком (HTTP) →
для каждой tx: видели ли её до включения и за сколько мс до прихода заголовка. Классы: Submission.submitAndPass
(fast updates FTSO — то, за чем идёт бэкран), известные ликвидаторы (из R1), прочие.

    python ms_r1a_flare_mempool.py --minutes 60 --liq ../networks/flare/data/r1_morpho.json.gz > report.txt
"""
import argparse, asyncio, gzip, json, statistics as st, sys, time, urllib.request
from collections import defaultdict, Counter
import websockets

SUBMISSION = "0x2ca6571daa15ce734bbd0bf27d5c9d16787fc33f"
FASTUPD = "0xdbf71d7840934eb82fa10173103d4e9fd4054dd1"
WS = ["wss://flare-api.flare.network/ext/bc/C/ws", "wss://flare.public-rpc.com", "wss://flare.drpc.org"]
HTTP = "https://flare-api.flare.network/ext/C/rpc"
seen = defaultdict(dict)          # hash → {node: t}
msgs = Counter(); errs = Counter(); rows = []


def log(m):
    print(f"[{time.strftime('%H:%M:%S', time.gmtime())}Z] {m}", file=sys.stderr, flush=True)


def http(m, p):
    r = urllib.request.Request(HTTP, json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode(),
                               {"Content-Type": "application/json", "User-Agent": "r1a"})
    return json.load(urllib.request.urlopen(r, timeout=15))["result"]


async def pending(url, stop):
    while time.time() < stop:
        try:
            async with websockets.connect(url, open_timeout=10, max_size=2 ** 24, ping_interval=20) as ws:
                await ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_subscribe", "params": ["newPendingTransactions"]}))
                log(f"{url}: {str(json.loads(await ws.recv()))[:90]}")
                while time.time() < stop:
                    m = json.loads(await asyncio.wait_for(ws.recv(), max(1, min(60, stop - time.time()))))
                    t = time.time()
                    h = m.get("params", {}).get("result")
                    if isinstance(h, dict):
                        h = h.get("hash")
                    if h:
                        msgs[url] += 1
                        seen[h.lower()].setdefault(url, t)
        except asyncio.TimeoutError:
            continue
        except Exception as e:                          # noqa: BLE001
            errs[url] += 1
            log(f"{url}: {str(e)[:80]}")
            await asyncio.sleep(3)


async def heads(stop, liq_to):
    loop = asyncio.get_running_loop()
    while time.time() < stop:
        try:
            async with websockets.connect(WS[0], open_timeout=10, max_size=2 ** 24, ping_interval=20) as ws:
                await ws.send(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "eth_subscribe", "params": ["newHeads"]}))
                await ws.recv()
                while time.time() < stop:
                    m = json.loads(await asyncio.wait_for(ws.recv(), max(1, min(60, stop - time.time()))))
                    th = time.time()
                    hd = m["params"]["result"]
                    n = int(hd["number"], 16)
                    try:
                        b = await loop.run_in_executor(None, http, "eth_getBlockByNumber", [hex(n), True])
                    except Exception as e:      # noqa: BLE001
                        errs["block"] += 1
                        continue
                    for t in b["transactions"]:
                        to = (t.get("to") or "").lower()
                        cls = "submitAndPass" if to == SUBMISSION and t["input"][:10] == "0x833bf6c0" else \
                              "Submission(прочее)" if to == SUBMISSION else "FastUpdater" if to == FASTUPD else \
                              "ликвидатор" if to in liq_to else "прочие"
                        s = seen.get(t["hash"].lower(), {})
                        first = min(s.values()) if s else None
                        rows.append({"n": n, "idx": int(t["transactionIndex"], 16), "cls": cls, "th": th,
                                     "lead_ms": (th - first) * 1000 if first else None, "nodes": sorted(s)})
        except asyncio.TimeoutError:
            continue
        except Exception as e:                          # noqa: BLE001
            errs["heads"] += 1
            log(f"heads: {str(e)[:80]}")
            await asyncio.sleep(3)


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=60)
    ap.add_argument("--liq", required=True)
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    d = json.load(gzip.open(a.liq))
    liq_to = {o["to"] for o in d["rows"] if o.get("to")}
    stop = time.time() + a.minutes * 60
    log(f"старт на {a.minutes} мин; контрактов ликвидаторов {len(liq_to)}")
    await asyncio.gather(heads(stop, liq_to), *[pending(u, stop) for u in WS])
    if a.out:
        json.dump({"rows": rows, "msgs": msgs, "errs": errs}, gzip.open(a.out, "wt"))
    blocks = len({r["n"] for r in rows})
    print(f"R1a мемпул Flare, {a.minutes:.0f} мин: блоков {blocks}, tx {len(rows)}; ошибки {dict(errs)}")
    print("сообщений newPendingTransactions по узлам: " + ", ".join(f"{u.split('//')[1][:28]} {n} ({n / a.minutes:.0f}/мин)" for u, n in msgs.items()))
    print("\nкласс                 tx    видели заранее   опережение заголовка, мс p10 / p50 / p90")
    for c in ("submitAndPass", "Submission(прочее)", "FastUpdater", "ликвидатор", "прочие"):
        r = [x for x in rows if x["cls"] == c]
        if not r:
            continue
        l = sorted(x["lead_ms"] for x in r if x["lead_ms"] is not None)
        q = (lambda p: f"{l[min(len(l) - 1, int(p * len(l)))]:.0f}") if l else (lambda p: "-")
        print(f"  {c:<20} {len(r):>6}  {len(l) / len(r):6.1%}         {q(.1)} / {q(.5)} / {q(.9)}")
    by = Counter(n for x in rows if x["cls"] == "submitAndPass" for n in x["nodes"])
    sp = sum(1 for x in rows if x["cls"] == "submitAndPass") or 1
    print("submitAndPass — какой узел видел: " + ", ".join(f"{u.split('//')[1][:28]} {v / sp:.1%}" for u, v in by.most_common()))
    bl = defaultdict(list)
    for x in rows:
        if x["cls"] == "submitAndPass":
            bl[x["n"]].append(x["lead_ms"] is not None)
    if bl:
        print(f"блоков с submitAndPass {len(bl)}: хотя бы одну видели заранее — {sum(any(v) for v in bl.values()) / len(bl):.1%}, все — {sum(all(v) for v in bl.values()) / len(bl):.1%}")

asyncio.run(main())
