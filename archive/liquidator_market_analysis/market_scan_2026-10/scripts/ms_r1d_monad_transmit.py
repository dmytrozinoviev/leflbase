#!/usr/bin/env python3
"""R1d (11.10): когда снаружи виден апдейт Chainlink на Monad и сколько остаётся до следующего блока.

monadNewHeads (стадии Proposed / Voted / Finalized / Verified) на нескольких официальных WS-узлах + подписка на логи
агрегаторов Neverland (monadLogs; если нет — logs). Для каждого блока b0 с transmit: время, когда мы увидели его лог
и заголовок Proposed(b0), и когда увидели Proposed(b0+1) — окно, за которое надо доставить ликвидацию лидеру b0+1.

    python ms_r1d_monad_transmit.py --minutes 120 > report.txt
"""
import argparse, asyncio, json, statistics as st, sys, time
from collections import defaultdict, Counter
import websockets

AGG = ["0x14ef5938cb0d1164516dd71fc656a8294570ca7e", "0x2a347b30e1da22ec136142cda88bec59fdb6e9d3",
       "0x3d21e2e680e2a60b440da427820aee2391375eb7", "0x7a0ec994daec8dc342c101e9bd5337a14fb39001",
       "0xc6d6f57efe5ce2769af0e0d8708477e4819f92d0", "0xdb749d445b34a2730490550ac8f3084b3ab0cf4a",
       "0xfeccbf9c82ff5231073580334dc605740309ebce", "0xff41ec24809387bdc239c2bb64299c3324f67ac6"]
WS = ["wss://rpc.monad.xyz", "wss://rpc1.monad.xyz", "wss://rpc3.monad.xyz"]
hd = defaultdict(dict)        # (number, state) → {node: t}
miner = {}
lg = defaultdict(dict)        # number → {node: t}  (лог transmit, первая стадия)
lg_state = {}
sub_kind = {}
errs = Counter()


def log(m):
    print(f"[{time.strftime('%H:%M:%S', time.gmtime())}Z] {m}", file=sys.stderr, flush=True)


async def heads(url, stop):
    while time.time() < stop:
        try:
            async with websockets.connect(url, open_timeout=10, max_size=2 ** 24, ping_interval=20) as ws:
                await ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_subscribe", "params": ["monadNewHeads"]}))
                await ws.recv()
                while time.time() < stop:
                    m = json.loads(await asyncio.wait_for(ws.recv(), max(1, min(30, stop - time.time()))))
                    t = time.time()
                    h = m["params"]["result"]
                    n = int(h["number"], 16)
                    hd[(n, h.get("commitState"))].setdefault(url, t)
                    miner.setdefault(n, h.get("miner"))
        except Exception as e:                          # noqa: BLE001
            errs[url] += 1
            log(f"heads {url}: {str(e)[:80]}")
            await asyncio.sleep(2)


async def logs(url, stop):
    while time.time() < stop:
        try:
            async with websockets.connect(url, open_timeout=10, max_size=2 ** 24, ping_interval=20) as ws:
                kind = None
                for k in ("monadLogs", "logs"):
                    await ws.send(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "eth_subscribe", "params": [k, {"address": AGG}]}))
                    r = json.loads(await ws.recv())
                    if "result" in r:
                        kind = k
                        break
                sub_kind[url] = kind
                log(f"logs {url}: {kind}")
                while time.time() < stop:
                    m = json.loads(await asyncio.wait_for(ws.recv(), max(1, min(600, stop - time.time()))))
                    t = time.time()
                    x = m["params"]["result"]
                    n = int(x["blockNumber"], 16)
                    lg[n].setdefault(url, t)
                    lg_state.setdefault(n, x.get("commitState"))
        except asyncio.TimeoutError:
            continue
        except Exception as e:                          # noqa: BLE001
            errs["logs " + url] += 1
            log(f"logs {url}: {str(e)[:80]}")
            await asyncio.sleep(2)


def first(d):
    return min(d.values()) if d else None


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=120)
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    stop = time.time() + a.minutes * 60
    await asyncio.gather(*[heads(u, stop) for u in WS], *[logs(u, stop) for u in WS])

    if a.out:
        import gzip
        json.dump({"hd": [[n, s, v] for (n, s), v in hd.items()], "miner": miner, "lg": lg, "lg_state": lg_state},
                  gzip.open(a.out, "wt"))
    ns = sorted({n for n, s in hd if s == "Proposed"})
    gaps = [first(hd[(n + 1, "Proposed")]) - first(hd[(n, "Proposed")]) for n in ns if hd.get((n + 1, "Proposed"))]
    print(f"R1d Monad, {a.minutes:.0f} мин: Proposed-блоков {len(ns)}, подписки логов {sub_kind}, ошибки {dict(errs)}")
    q = lambda l, p: sorted(l)[min(len(l) - 1, int(p * len(l)))] * 1000  # noqa: E731
    if gaps:
        print(f"интервал Proposed(n) → Proposed(n+1) у нас, мс: p10 {q(gaps, .1):.0f} p50 {q(gaps, .5):.0f} p90 {q(gaps, .9):.0f}")
    for s in ("Voted", "Finalized", "Verified"):
        dl = [first(hd[(n, s)]) - first(hd[(n, "Proposed")]) for n in ns if hd.get((n, s))]
        if dl:
            print(f"Proposed → {s}: p50 {q(dl, .5):.0f} мс")
    # разброс узлов по Proposed
    for u in WS:
        d = [hd[(n, "Proposed")][u] - first(hd[(n, "Proposed")]) for n in ns if u in hd[(n, "Proposed")]]
        if d:
            print(f"  {u.split('//')[1]:<16} Proposed первым {sum(1 for x in d if x == 0) / len(d):5.1%}, отставание p50 {q(d, .5):.0f} p90 {q(d, .9):.0f} мс, видел {len(d) / len(ns):.1%}")
    print(f"\ntransmit-блоков: {len(lg)} (стадия лога: {Counter(lg_state.values())})")
    W, L = [], []
    for n in sorted(lg):
        tl, tp = first(lg[n]), first(hd.get((n, "Proposed"), {}))
        tn = first(hd.get((n + 1, "Proposed"), {}))
        if tl and tn:
            W.append(tn - tl)
        if tl and tp:
            L.append(tl - tp)
        print(f"  b0={n} лидер b0 {str(miner.get(n))[:10]} лидер b0+1 {str(miner.get(n + 1))[:10]} лог−Proposed(b0) "
              f"{(tl - tp) * 1000 if tl and tp else float('nan'):.0f} мс, Proposed(b0+1)−лог {(tn - tl) * 1000 if tl and tn else float('nan'):.0f} мс")
    if W:
        print(f"\nокно «увидели лог transmit → увидели предложение b0+1», мс: p10 {q(W, .1):.0f} p50 {q(W, .5):.0f} p90 {q(W, .9):.0f}; "
              f"отрицательное (b0+1 уже предложен) {sum(1 for x in W if x < 0) / len(W):.0%}")
    if L:
        print(f"лог transmit после Proposed(b0), мс: p50 {q(L, .5):.0f} p90 {q(L, .9):.0f}")

asyncio.run(main())
