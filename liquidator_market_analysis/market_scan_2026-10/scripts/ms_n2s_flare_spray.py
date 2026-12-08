#!/usr/bin/env python3
"""N2s (26.10): спрей-проба Flare Morpho без узла — УЗЛЫ_2026-10-26.md §6a.

Вопрос: можно ли брать «бэкран»-класс Flare (44% премии) стрельбой вслепую за апдейтом FTSO, как лидер 0x17b56818,
и сколько это стоит. Только чтение: ни ключей, ни отправки.

  replay — 99 событий R1 (90 сут): HF позиции на блоках N−20…N по архиву (ankr / public-rpc), шаг цены оракула в N →
           поймал бы спрей с порогом HF < 1 + m и сколько блоков стрелял бы до события;
  live   — каждый блок (flare-api, пакетом): цены всех оракулов Morpho, ставки submitAndPass, ликвидации, HF всей книги,
           биржа XRP (Binance) / FLR (Bybit); на старте — TCP-пинг до валидаторов (порт 9651). В конце сам вызывает report;
  report — разбор записи live (работает на любой части записи).

    python ms_n2s_flare_spray.py replay --markets f1_morpho_markets.json --events r1_flare_cls.json.gz --out DIR
    python ms_n2s_flare_spray.py live --markets f1_morpho_markets.json --hours 24 --out DIR
    python ms_n2s_flare_spray.py report --out DIR
"""
import argparse
import gzip
import json
import math
import os
import socket
import statistics as st
import sys
import threading
import time
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

from eth_utils import keccak

T = lambda s: "0x" + keccak(text=s).hex()                  # noqa: E731
S = lambda s: "0x" + keccak(text=s).hex()[:8]              # noqa: E731

MORPHO = "0xf4346f5132e810f80a28487a79c7559d9797e8b0"
MORPHO_DEPLOY = 52378788
SUBMISSION, SUBSEL = "0x2ca6571daa15ce734bbd0bf27d5c9d16787fc33f", "0x833bf6c0"
LIQ = T("Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)")
BORROW = T("Borrow(bytes32,address,address,address,uint256,uint256)")
POS, MKT, MPAR = S("position(bytes32,address)"), S("market(bytes32)"), S("idToMarketParams(bytes32)")
PRICE, DEC, SYM = S("price()"), S("decimals()"), S("symbol()")
RATE = S("borrowRateView((address,address,address,address,uint256),(uint128,uint128,uint128,uint128,uint128,uint128))")
LIVE = "https://flare-api.flare.network/ext/C/rpc"
ARCH = ["https://rpc.ankr.com/flare", "https://flare.public-rpc.com"]
P_API, INFO_API = "https://flare-api.flare.network/ext/P", "https://flare-api.flare.network/ext/info"
BINANCE_WS = "wss://stream.binance.com:9443/stream?streams=xrpusdt@bookTicker"
BYBIT_WS = "wss://stream.bybit.com/v5/public/spot"           # FLR на Binance не торгуется (26.10) — FLRUSDT с Bybit
MARGINS_BP = (5, 10, 20, 50, 100)
SPRAY_GAS = 250_000                                             # реверт/skip лидера 0x17b56818: 200–250k


def log(m):
    print(f"[{time.strftime('%H:%M:%S', time.gmtime())}Z] {m}", file=sys.stderr, flush=True)


def w(h, i):
    return int(h[2 + 64 * i: 66 + 64 * i], 16)


def p32(x):
    return x[2:].lower().rjust(64, "0") if isinstance(x, str) else hex(x)[2:].rjust(64, "0")


def post(url, body, timeout=20):
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json", "User-Agent": "n2s/1"})
    return json.load(urllib.request.urlopen(req, timeout=timeout))


class Rpc:
    def __init__(self, nodes):
        self.nodes, self.i, self.err, self.lock = nodes, 0, Counter(), threading.Lock()

    def call(self, m, p, tries=8, timeout=30):
        for k in range(tries):
            with self.lock:
                u = self.nodes[(self.i + k) % len(self.nodes)]
                self.i += 1
            try:
                r = post(u, {"jsonrpc": "2.0", "id": 1, "method": m, "params": p}, timeout)
                if "error" in r:
                    if "revert" in str(r["error"]).lower():
                        return None
                    raise RuntimeError(str(r["error"])[:160])
                return r["result"]
            except Exception as e:                      # noqa: BLE001
                with self.lock:
                    self.err[u.split("/")[2] + " " + type(e).__name__] += 1
                time.sleep(0.4 * (k + 1))
        raise RuntimeError(f"{m} {str(p)[:120]}: все попытки")

    def batch(self, calls, url=LIVE, tries=4):
        body = [{"jsonrpc": "2.0", "id": i, "method": m, "params": p} for i, (m, p) in enumerate(calls)]
        for k in range(tries):
            try:
                r = post(url, body)
                if not isinstance(r, list):
                    raise RuntimeError(str(r)[:160])
                by = {x.get("id"): x for x in r}
                return [by.get(i, {}).get("result") for i in range(len(calls))]
            except Exception as e:                      # noqa: BLE001
                self.err[url.split("/")[2] + " batch " + type(e).__name__] += 1
                time.sleep(0.3 * (k + 1))
        return None


def ecall(to, data, b="latest"):
    return ("eth_call", [{"to": to, "data": data}, b if isinstance(b, str) else hex(b)])


def dec_str(h):
    try:
        n = w(h, 1)
        return bytes.fromhex(h[130:130 + 2 * n]).decode()
    except Exception:                                   # noqa: BLE001
        return ""


def usd_key(sym):
    s = sym.upper()
    return "usd" if "USD" in s else "xrp" if "XRP" in s else "flr" if "FLR" in s else None


def load_markets(r, path, ids=None):
    mk, tok = [], {}
    for mid in ids or [m["id"] for m in json.load(open(path))["markets"]]:
        h = r.call(*ecall(MORPHO, MPAR + p32(mid)))
        if not h or w(h, 4) == 0:
            continue
        mp = dict(id=mid, loan="0x" + h[26:66], coll="0x" + h[90:130], oracle="0x" + h[154:194], irm="0x" + h[218:258],
                  lltv=w(h, 4))
        for t in (mp["loan"], mp["coll"]):
            if t not in tok:
                tok[t] = dict(dec=w(r.call(*ecall(t, DEC)), 0), sym=dec_str(r.call(*ecall(t, SYM)) or "0x"))
        mp["name"] = f"{tok[mp['loan']]['sym']}/{tok[mp['coll']]['sym']}"
        mp["dl"], mp["dc"] = tok[mp["loan"]]["dec"], tok[mp["coll"]]["dec"]
        mp["kl"], mp["kc"] = usd_key(tok[mp["loan"]]["sym"]), usd_key(tok[mp["coll"]]["sym"])
        mk.append(mp)
    return mk


# ── математика Morpho ──────────────────────────────────────────────────────────────────────────────────────────────

LIQ_EV = {T("Borrow(bytes32,address,address,address,uint256,uint256)"): 2,
          T("Repay(bytes32,address,address,uint256,uint256)"): 3,
          T("SupplyCollateral(bytes32,address,address,uint256)"): 3,
          T("WithdrawCollateral(bytes32,address,address,address,uint256)"): 2,
          LIQ: 3}                                       # topic0 → индекс topics с заёмщиком
WATCH = {"0x17b568187bcbd562f3e086c1b929a20118537de6", "0x74eef783fb389ae939bdabd138fd3d543da2c612",
         "0xbfea9a3f8ff7d677ceae3871fdc8e7d74eadcf6c", "0xfb7aecc791076904ca270c25f95b4622df8bac37",
         "0x6c4c59101fcd7dc8bf869d1bde93e7cd37bfce21", "0xd0d06067d97c5f5c8e0cd520570516c552220007",
         "0xde333301e13edfaeccdc83e19e2ffabdccb80586", "0xde3333012754ae1cfe098515ac2c166345ba2f06"}
SPRAY_TIP = 999                                         # gwei: на 1 ниже типичного submitAndPass (1 000)


def mstate(h):
    return [w(h, i) for i in range(6)] if h and len(h) >= 2 + 64 * 6 else None


def pstate(h):
    return (w(h, 1), w(h, 2)) if h and len(h) >= 2 + 64 * 3 else None    # borrowShares, collateral


def hf_of(pos, ms, price, lltv, rate=0, ts=0):
    bs, coll = pos
    if not bs or not ms or not price:
        return None
    tba, tbs, last = ms[2], ms[3], ms[4]
    if rate and ts > last:                              # начисление процентов с lastUpdate (wTaylorCompounded)
        x = rate * (ts - last) / 1e18
        tba = int(tba * (1 + x + x * x / 2 + x ** 3 / 6))
    debt = -(-bs * (tba + 1) // (tbs + 10 ** 6))
    return coll * price // 10 ** 36 * lltv / 1e18 / debt if debt else None, debt


def rate_call(mp, ms):
    data = RATE + "".join(p32(x) for x in (mp["loan"], mp["coll"], mp["oracle"], mp["irm"], mp["lltv"])) + \
        "".join(p32(x) for x in ms)
    return mp["irm"], data


def px_usd(k, x):
    return 1.0 if k == "usd" else x.get(k) if k else None


# ── книга: все (рынок, заёмщик) по Borrow с деплоя ─────────────────────────────────────────────────────────────────

def scan_book(r, out, head, step=1000, threads=6):
    path = os.path.join(out, "book.json")
    bk = json.load(open(path)) if os.path.exists(path) else {"to": MORPHO_DEPLOY - 1, "pairs": []}
    pairs, lo = {tuple(p) for p in bk["pairs"]}, bk["to"] + 1
    wins = [(a, min(a + step - 1, head)) for a in range(lo, head + 1, step)]
    log(f"книга: {len(pairs)} пар в кеше, сканирую {lo}…{head} ({len(wins)} окон)")
    drops, done = [], [0]

    def one(win):
        try:
            res = r.call("eth_getLogs", [{"address": MORPHO, "topics": [list(LIQ_EV)],
                                          "fromBlock": hex(win[0]), "toBlock": hex(win[1])}])
        except Exception:                               # noqa: BLE001
            drops.append(win)
            return []
        done[0] += 1
        if done[0] % 2000 == 0:
            log(f"  книга {done[0]}/{len(wins)}, ошибки {dict(r.err)}")
        return [(x["topics"][1], "0x" + x["topics"][LIQ_EV[x["topics"][0]]][-40:]) for x in res or []
                if x["topics"][0] in LIQ_EV]

    for _ in range(3):
        with ThreadPoolExecutor(threads) as ex:
            for got in ex.map(one, wins):
                pairs.update(got)
        if not drops:
            break
        wins, drops = drops, []
        log(f"  книга: повтор {len(wins)} окон")
    if drops:
        log(f"🔴 книга: потеряно окон {len(drops)} — книга неполная")
    json.dump({"to": head if not drops else min(d[0] for d in drops) - 1, "pairs": sorted(pairs),
               "lost_windows": len(drops)}, open(path, "w"))
    return sorted(pairs), len(drops)


# ── replay: 99 событий R1 по архиву ────────────────────────────────────────────────────────────────────────────────

def replay(a):
    r = Rpc(ARCH)
    evs = json.load(gzip.open(a.events))
    ids = sorted({e["market"] for e in evs} | {m["id"] for m in json.load(open(a.markets))["markets"]})
    mk = {m["id"]: m for m in load_markets(r, None, ids)}
    K = a.window

    def one(e):
        mp, b0, u = mk[e["market"]], e["b0"], e["borrower"]
        rows = []
        for b in range(b0 - K, b0 + 1):
            src = b if b < b0 else b0 - 1               # в b0 позиция уже может быть ликвидирована → состояние b0−1
            pos = pstate(r.call(*ecall(MORPHO, POS + p32(e["market"]) + p32(u), src)))
            ms = mstate(r.call(*ecall(MORPHO, MKT + p32(e["market"]), src)))
            pr = r.call(*ecall(mp["oracle"], PRICE, b))
            rows.append([b, pos, ms, w(pr, 0) if pr else None])
        ms1 = rows[-2][2]
        rt = r.call(*ecall(*rate_call(mp, ms1), b0 - 1)) if ms1 else None
        rate = w(rt, 0) if rt else 0
        hf, lp = [], []
        for b, pos, ms, pr in rows:
            ts = e["ts"] - (e["block"] - b) * 1.8
            h = hf_of(pos, ms, pr, mp["lltv"], rate, ts) if pos else None
            hf.append(round(h[0], 6) if h and h[0] else None)
            lp.append(pr)
        dl = [round(1e4 * math.log(lp[i] / lp[i - 1]), 3) if lp[i] and lp[i - 1] else None for i in range(1, len(lp))]
        o = dict(tx=e["tx"], block=e["block"], b0=b0, cls=e["cls"], pp=e["pp"], name=mp["name"], liquidator=e["from"],
                 hf=hf, dlp_bp=dl, rate=rate)
        for m in MARGINS_BP:
            thr = 1 + m / 1e4
            pre = hf[:-1]
            o[f"c{m}"] = bool(pre[-1] and pre[-1] < thr)
            run = 0
            for x in reversed(pre):
                if x and x < thr:
                    run += 1
                else:
                    break
            o[f"r{m}"] = run
        return o

    def safe(e):
        try:
            return one(e)
        except Exception as ex_:                        # noqa: BLE001 — 429 у публичных узлов: событие на повтор
            log(f"replay: {e['tx'][:12]} {str(ex_)[:100]}")
            return None

    out, todo = [], evs
    for k in range(4):
        failed = []
        with ThreadPoolExecutor(a.threads) as ex:
            for i, (e, o) in enumerate(zip(todo, ex.map(safe, todo))):
                (out.append(o) if o else failed.append(e))
                if i % 20 == 0:
                    log(f"replay проход {k + 1}: {i}/{len(todo)} ошибки {dict(r.err)}")
        if not failed:
            break
        todo = failed
        log(f"replay: на повтор {len(todo)} событий")
        time.sleep(30)
    if failed:
        print(f"🔴 replay: не посчитано {len(failed)} событий (${sum(e['pp'] for e in failed):,.0f}) — итог неполный")
    os.makedirs(a.out, exist_ok=True)
    json.dump({"K": K, "events": out}, open(os.path.join(a.out, "replay.json"), "w"))
    replay_summary(out, K)


def replay_summary(ev, K):
    print(f"\n== replay: {len(ev)} событий R1 (90 сут, ${sum(e['pp'] for e in ev):,.0f}), окно {K} блоков до b0 ==")
    ok = [e for e in ev if e["hf"][-1] is not None]
    bad = sum(1 for e in ok if e["hf"][-1] >= 1.0005)
    print(f"сверка: HF(b0) посчитан у {len(ok)}/{len(ev)}; из них HF(b0) ≥ 1.0005 (модель расходится) — {bad}")
    st0 = [abs(e["dlp_bp"][-1]) for e in ev if e["dlp_bp"] and e["dlp_bp"][-1] is not None]
    if st0:
        print(f"шаг цены оракула в b0, |bp|: p50 {st.median(st0):.1f}, p90 {sorted(st0)[int(.9 * len(st0))]:.1f}, "
              f"max {max(st0):.1f}")
    allst = [abs(x) for e in ev for x in e["dlp_bp"][:-1] if x is not None]
    if allst:
        nz = [x for x in allst if x > 0]
        print(f"шаг в окнах до b0 (фон): блоков {len(allst)}, ≠0 {len(nz) / len(allst):.0%}; |bp| ≠0 p50 "
              f"{st.median(nz) if nz else 0:.1f} p99 {sorted(nz)[int(.99 * len(nz))] if nz else 0:.1f}")
    for cls in sorted({e["cls"] for e in ev}) + ["ВСЕ"]:
        g = [e for e in ev if cls in ("ВСЕ", e["cls"])]
        P = sum(e["pp"] for e in g)
        cells = []
        for m in MARGINS_BP:
            c = [e for e in g if e[f"c{m}"]]
            runs = [e[f"r{m}"] for e in c]
            cells.append(f"{m}bp {len(c)}/{len(g)} ${sum(e['pp'] for e in c):,.0f} ({sum(e['pp'] for e in c) / P:.0%})"
                         f" серия p50 {st.median(runs) if runs else 0:.0f}{'+' if runs and st.median(runs) >= K else ''}")
        print(f"  {cls:34s} ${P:7,.0f} | " + " | ".join(cells))
    print("  (серия — сколько блоков подряд до b0 позиция уже была под порогом: столько выстрелов спрей сделал бы "
          f"впустую; {K}+ = дольше окна)")


# ── live: каждый блок ──────────────────────────────────────────────────────────────────────────────────────────────

def ping_validators(n0, out):
    rows = json.load(gzip.open(n0))["rows"]

    def one(rw):
        best = None
        for _ in range(3):
            t = time.time()
            try:
                socket.create_connection((rw["ip"], 9651), timeout=1.5).close()
                d = (time.time() - t) * 1000
                best = d if best is None else min(best, d)
            except Exception:                           # noqa: BLE001
                pass
        return dict(ip=rw["ip"], weight=rw["weight"], city=(rw.get("geo") or {}).get("city"), ms=best)

    with ThreadPoolExecutor(32) as ex:
        res = list(ex.map(one, [x for x in rows if x.get("ip")]))
    rpc = {}
    for u in [LIVE] + ARCH:
        host = u.split("/")[2]
        ds = []
        for _ in range(5):
            t = time.time()
            try:
                socket.create_connection((host, 443), timeout=3).close()
                ds.append((time.time() - t) * 1000)
            except Exception:                           # noqa: BLE001
                pass
        rpc[host] = min(ds) if ds else None
    json.dump({"validators": res, "rpc": rpc}, open(os.path.join(out, "pings.json"), "w"))
    log(f"пинг: валидаторов {len(res)}, ответили {sum(1 for x in res if x['ms'] is not None)}; rpc {rpc}")


class Binance(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.px, self.n, self.reconn = {}, 0, 0

    def run(self):
        import asyncio
        import websockets

        async def binance():
            while True:
                try:
                    async with websockets.connect(BINANCE_WS, ping_interval=20) as ws:
                        async for msg in ws:
                            d = json.loads(msg)
                            self.px[d["stream"][:3]] = (float(d["data"]["b"]) + float(d["data"]["a"])) / 2
                            self.n += 1
                except Exception as e:                  # noqa: BLE001
                    self.reconn += 1
                    log(f"binance: {type(e).__name__} {str(e)[:80]}")
                    await asyncio.sleep(2)

        async def bybit():
            bid = ask = None
            while True:
                try:
                    async with websockets.connect(BYBIT_WS, ping_interval=None) as ws:
                        await ws.send(json.dumps({"op": "subscribe", "args": ["orderbook.1.FLRUSDT"]}))

                        async def hb():
                            while True:
                                await asyncio.sleep(18)
                                await ws.send('{"op":"ping"}')
                        t = asyncio.create_task(hb())
                        try:
                            async for msg in ws:
                                d = json.loads(msg).get("data")
                                if not isinstance(d, dict):
                                    continue
                                if d.get("b"):
                                    bid = float(d["b"][0][0])
                                if d.get("a"):
                                    ask = float(d["a"][0][0])
                                if bid and ask:
                                    self.px["flr"] = (bid + ask) / 2
                                    self.n += 1
                        finally:
                            t.cancel()
                except Exception as e:                  # noqa: BLE001
                    self.reconn += 1
                    log(f"bybit: {type(e).__name__} {str(e)[:80]}")
                    await asyncio.sleep(2)

        async def go():
            await asyncio.gather(binance(), bybit())
        asyncio.run(go())


def live(a):
    os.makedirs(a.out, exist_ok=True)
    ra, rl = Rpc(ARCH), Rpc([LIVE])
    head = int(rl.call("eth_blockNumber", []), 16)
    pairs, lost = scan_book(ra, a.out, head)
    ids = sorted({p[0] for p in pairs} | {m["id"] for m in json.load(open(a.markets))["markets"]})
    mk = load_markets(ra, None, ids)
    mi = {m["id"]: i for i, m in enumerate(mk)}
    oracles = sorted({m["oracle"] for m in mk})
    json.dump({"markets": mk, "oracles": oracles, "book_pairs": len(pairs), "book_lost_windows": lost},
              open(os.path.join(a.out, "markets.json"), "w"))
    threading.Thread(target=ping_validators, args=(a.n0, a.out), daemon=True).start()
    bn = Binance()
    bn.start()

    pos = {}                                            # (id, user) → (borrowShares, collateral)

    def refresh(keys, b):
        keys = list(keys)
        for i in range(0, len(keys), 50):
            ch = keys[i:i + 50]
            res = rl.batch([ecall(MORPHO, POS + p32(k[0]) + p32(k[1]), b) for k in ch])
            for k, h in zip(ch, res or [None] * len(ch)):
                p = pstate(h)
                if p and p[0]:
                    pos[k] = p
                else:
                    pos.pop(k, None)

    book_keys = [p for p in pairs if p[0] in mi]
    refresh(book_keys, "latest")                        # flare-api не архив: блок head старше скана книги на ~25 мин
    log(f"книга: пар {len(pairs)}, с долгом {len(pos)}, рынков {len(mk)}, оракулов {len(oracles)}")
    rates, rate_t = {}, 0
    f = open(os.path.join(a.out, "blocks.jsonl"), "a")
    t_end, last, t_hb = time.time() + a.hours * 3600, head, time.time()
    gaps = nblk = 0
    while time.time() < t_end:
        try:
            n = int(rl.call("eth_blockNumber", [], tries=3, timeout=5), 16)
        except Exception:                               # noqa: BLE001
            time.sleep(1)
            continue
        if n - last > 30:
            gaps += n - last - 1
            log(f"🔴 отстали на {n - last} блоков — пропускаю")
            last = n - 1
        for b in range(last + 1, n + 1):
            tr = time.time()
            calls = [("eth_getBlockByNumber", [hex(b), True]),
                     ("eth_getLogs", [{"address": MORPHO, "fromBlock": hex(b), "toBlock": hex(b)}])] + \
                [ecall(o, PRICE, b) for o in oracles] + [ecall(MORPHO, MKT + p32(m["id"]), b) for m in mk]
            res = rl.batch(calls)
            if not res or not res[0]:
                gaps += 1
                continue
            blk, logs = res[0], res[1] or []
            prices = {o: (w(h, 0) if h else None) for o, h in zip(oracles, res[2:2 + len(oracles)])}
            mst = [mstate(h) for h in res[2 + len(oracles):]]
            ts, base = int(blk["timestamp"], 16), int(blk.get("baseFeePerGas", "0x0"), 16)
            if time.time() - rate_t > 600:
                rr = rl.batch([ecall(*rate_call(m, s or [0] * 6), b) for m, s in zip(mk, mst)])
                rates = {m["id"]: (w(h, 0) if h else 0) for m, h in zip(mk, rr or [])}
                rate_t = time.time()
            dirty, liq = set(), []
            for x in logs:
                t0 = x["topics"][0]
                if t0 not in LIQ_EV:
                    continue
                k = (x["topics"][1], "0x" + x["topics"][LIQ_EV[t0]][-40:])
                dirty.add(k)
                if t0 == LIQ:
                    tx = blk["transactions"][int(x["transactionIndex"], 16)]
                    liq.append([mi.get(k[0], -1), k[1][:10], int(x["transactionIndex"], 16), tx["from"][:10],
                                w(x["data"], 0), w(x["data"], 2)])
            if dirty:
                refresh(dirty, hex(b))
            sub, wt = [], []
            for i, tx in enumerate(blk["transactions"]):
                if "maxPriorityFeePerGas" in tx:
                    tip = min(int(tx["maxPriorityFeePerGas"], 16), int(tx["maxFeePerGas"], 16) - base)
                else:
                    tip = int(tx["gasPrice"], 16) - base
                if (tx.get("to") or "").lower() == SUBMISSION and tx["input"][:10] == SUBSEL:
                    sub.append([i, round(tip / 1e9, 1)])
                elif tx["from"].lower() in WATCH:
                    wt.append([i, tx["from"][:10], (tx.get("to") or "")[:10], round(tip / 1e9, 1), tx["input"][:10]])
            x = dict(bn.px)
            near = []
            for k, p in pos.items():
                j = mi.get(k[0])
                if j is None or not mst[j]:
                    continue
                m = mk[j]
                h = hf_of(p, mst[j], prices.get(m["oracle"]), m["lltv"], rates.get(k[0], 0), ts)
                if h and h[0] is not None and h[0] < 1.02:
                    pu = px_usd(m["kl"], x)
                    near.append([j, k[1][:10], round(h[0], 6), round(h[1] / 10 ** m["dl"] * pu, 1) if pu else None])
            f.write(json.dumps({"b": b, "ts": ts, "tr": round(tr, 3), "base": round(base / 1e9, 1),
                                "ntx": len(blk["transactions"]), "sub": sub, "w": wt,
                                "p": [str(prices[o]) if prices[o] else None for o in oracles],
                                "x": [x.get("xrp"), x.get("flr")], "near": near, "liq": liq},
                               separators=(",", ":")) + "\n")
            nblk += 1
        last = n
        if time.time() - t_hb > 3600:
            refresh(book_keys, "latest")                # страховка: полный снимок книги раз в час
            f.flush()
            log(f"блоков {nblk}, пропущено {gaps}, позиций {len(pos)}, binance сообщ {bn.n} переподкл {bn.reconn}, "
                f"ошибки {dict(rl.err)}")
            t_hb = time.time()
        time.sleep(0.2)
    f.close()
    json.dump({"blocks": nblk, "gaps": gaps}, open(os.path.join(a.out, "live_meta.json"), "w"))
    log(f"live готов: блоков {nblk}, пропущено {gaps}")
    report(a)


# ── report ─────────────────────────────────────────────────────────────────────────────────────────────────────────

def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else float("nan")


def corr(xs, ys):
    if len(xs) < 30:
        return float("nan")
    mx, my = st.fmean(xs), st.fmean(ys)
    sx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    sy = math.sqrt(sum((y - my) ** 2 for y in ys))
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (sx * sy) if sx and sy else float("nan")


def report(a):
    out = a.out
    rp = getattr(a, "replay", None) or os.path.join(out, "replay.json")
    if os.path.exists(rp):
        R = json.load(open(rp))
        replay_summary(R["events"], R["K"])
    meta_p = os.path.join(out, "markets.json")
    if not os.path.exists(meta_p):
        return
    meta = json.load(open(meta_p))
    mk, oracles = meta["markets"], meta["oracles"]
    print(f"\n== live: рынков {len(mk)}, пар в книге {meta['book_pairs']}, потеряно окон книги {meta['book_lost_windows']} ==")
    pp = os.path.join(out, "pings.json")
    if os.path.exists(pp):
        P = json.load(open(pp))
        V = [v for v in P["validators"]]
        W = sum(v["weight"] for v in V)
        ok = sorted((v["ms"], v["weight"], v["city"]) for v in V if v["ms"] is not None)
        print(f"пинг TCP:9651 с этого хоста: ответили {len(ok)}/{len(V)} ({sum(x[1] for x in ok) / W:.0%} веса)")
        for lim in (2, 5, 10, 25, 50):
            print(f"  ≤{lim:>2} мс: {sum(x[1] for x in ok if x[0] <= lim) / W:5.1%} веса")
        cum, med = 0, None
        for ms, wt, _ in ok:
            cum += wt
            if med is None and cum >= W / 2:
                med = ms
        print(f"  медиана по весу {med:.1f} мс; RPC TCP:443 {P['rpc']}")
    B = []
    with open(os.path.join(out, "blocks.jsonl")) as f:
        for ln in f:
            try:
                B.append(json.loads(ln))
            except Exception:                           # noqa: BLE001
                pass
    if len(B) < 10:
        print("блоков мало")
        return
    hrs = (B[-1]["ts"] - B[0]["ts"]) / 3600
    dts = [B[i]["ts"] - B[i - 1]["ts"] for i in range(1, len(B)) if B[i]["b"] == B[i - 1]["b"] + 1]
    print(f"блоков {len(B)} за {hrs:.1f} ч (пропусков {B[-1]['b'] - B[0]['b'] + 1 - len(B)}), интервал p50 "
          f"{st.median(dts) if dts else 0:.1f} с")
    ns = [len(b["sub"]) for b in B]
    mins = [min(t for _, t in b["sub"]) for b in B if b["sub"]]
    print(f"submitAndPass в блоке: p50 {st.median(ns):.0f}, max {max(ns)}; блоков с апдейтом {sum(1 for n in ns if n) / len(B):.0%}; "
          f"мин. tip апдейта p10/p50 {pct(mins, .1):.0f}/{pct(mins, .5):.0f} gwei")
    base = [b["base"] for b in B]
    print(f"base fee p50 {st.median(base):.0f} gwei")
    wc = Counter()
    for b in B:
        for t in b["w"]:
            wc[t[1]] += 1
    if wc:
        print("боты из R1 (tx за прогон → в сутки): " + ", ".join(f"{k} {v} ({v / hrs * 24:.0f}/сут)" for k, v in wc.most_common()))

    # модель шага FTSO: Δlog цены оракула за блок и связь с Binance
    print("\nшаг оракула за блок (bp) и биржа (XRP — Binance, FLR — Bybit):")
    xr = {"xrp": 0, "flr": 1}
    for j, o in enumerate(oracles):
        ms = [m for m in mk if m["oracle"] == o]
        m = ms[0]
        lp = [(b["b"], math.log(int(b["p"][j])) if b["p"][j] else None, b["x"]) for b in B]
        d = [(lp[i][0], 1e4 * (lp[i][1] - lp[i - 1][1]), lp[i][2], lp[i - 1][2]) for i in range(1, len(lp))
             if lp[i][1] is not None and lp[i - 1][1] is not None and lp[i][0] == lp[i - 1][0] + 1]
        if not d:
            continue
        nz = [abs(x[1]) for x in d if x[1] != 0]
        cum5 = [abs(sum(x[1] for x in d[i:i + 5])) for i in range(0, len(d) - 5)]
        line = (f"  {m['name']:28s} ≠0 {len(nz) / len(d):4.0%} |Δ| p50 {pct(nz, .5):5.2f} p99 {pct(nz, .99):6.2f} "
                f"max {max(nz) if nz else 0:6.2f}; за 5 блоков p99 {pct(cum5, .99):6.2f}")
        kc, kl = m["kc"], m["kl"]
        if kc in xr or kl in xr:
            def imp(x):
                c = 1.0 if kc == "usd" else x[xr[kc]] if kc in xr else None
                l_ = 1.0 if kl == "usd" else x[xr[kl]] if kl in xr else None
                return math.log(c / l_) if c and l_ else None
            I = [imp(b["x"]) for b in B]
            L = [x[1] for x in lp]
            ok = [i for i in range(len(B)) if I[i] is not None and L[i] is not None]
            cs = []
            for lag in range(0, 9):                     # corr(Δоракула_b, Δбиржи_{b−lag})
                xs, ys = [], []
                for i in range(lag + 1, len(B)):
                    if None in (L[i], L[i - 1], I[i - lag], I[i - lag - 1]):
                        continue
                    ys.append(L[i] - L[i - 1])
                    xs.append(I[i - lag] - I[i - lag - 1])
                cs.append(corr(xs, ys))
            gap = []                                    # отклонение оракула от Binance минус скользящая медиана (600 блоков)
            win = []
            for i in ok:
                win.append(L[i] - I[i])
                if len(win) > 600:
                    win.pop(0)
                if len(win) >= 100:
                    gap.append((i, 1e4 * (L[i] - I[i] - st.median(win))))
            gx, gy = [], []
            hit = Counter()
            for i, g in gap:
                if i + 3 < len(B) and L[i + 3] is not None and L[i] is not None:
                    fut = 1e4 * (L[i + 3] - L[i])
                    gx.append(g)
                    gy.append(fut)
                    if abs(g) >= 10:
                        hit["n"] += 1
                        hit["ok"] += (fut * g < 0)
            line += (f"\n      corr(Δоракул, Δбиржа) лаг 0..8 блоков: {' '.join(f'{c:+.2f}' for c in cs)}; "
                     f"гэп→Δ за 3 блока corr {corr(gx, gy):+.2f}; |гэп|≥10bp: {hit['n']} раз, оракул пошёл к бирже "
                     f"{hit['ok'] / hit['n'] if hit['n'] else float('nan'):.0%}")
            if len(ms) > 1:
                line += f" (рынков на оракуле {len(ms)})"
        print(line)

    # спрей: в b+1 стреляем по каждой позиции с 1 ≤ HF_b < 1+m
    near = {}
    for b in B:
        near[b["b"]] = {(n[0], n[1]): n for n in b["near"]}
    liq = {(b["b"], l_[0], l_[1]): l_ for b in B for l_ in b["liq"]}
    flr = [b["x"][1] for b in B if b["x"][1]]
    flr = st.median(flr) if flr else 0.0061
    bi = {b["b"]: b for b in B}
    cross = []                                          # позиции, ушедшие под 1 в b+1 (опорные события спрея)
    for b in B:
        nb = near.get(b["b"] + 1)
        if nb is None:
            continue
        for k, n in near[b["b"]].items():
            if n[2] >= 1 and k in nb and nb[k][2] < 1:
                cross.append((b["b"], k, n[2], nb[k][3], (b["b"] + 1, k[0], k[1]) in liq))
    print(f"\nпереходы HF≥1 → <1 за блок: {len(cross)} (ликвидированы в том же блоке {sum(1 for c in cross if c[4])}); "
          f"ликвидаций всего {len(liq)}")
    for c in cross[:15]:
        print(f"   блок {c[0] + 1} {mk[c[1][0]]['name']} {c[1][1]} HF {c[2]:.5f}→<1 долг ${c[3]} ликв. в блоке {c[4]}")
    print("\nспрей по порогу (стрельба в b+1 по каждой позиции с 1 ≤ HF_b < 1+m), газ "
          f"{SPRAY_GAS // 1000}k × (base + {SPRAY_TIP} gwei), FLR ${flr:.4f}:")
    for dmin in (0, 10, 100):
        for m in MARGINS_BP:
            thr = 1 + m / 1e4
            fires = cost = 0.0
            for b in B:
                nb = bi.get(b["b"] + 1)
                if not nb:
                    continue
                k = sum(1 for n in b["near"] if 1 <= n[2] < thr and (n[3] or 0) >= dmin)
                fires += k
                cost += k * SPRAY_GAS * (nb["base"] + SPRAY_TIP) * 1e-9 * flr
            got = [c for c in cross if c[2] < thr and (c[3] or 0) >= dmin]
            print(f"  долг ≥${dmin:<3} {m:>3}bp: выстрелов {fires:7.0f} ({fires / hrs * 24:7.0f}/сут) ${cost / hrs * 24 * 30:7.2f}/мес; "
                  f"пойманных переходов {len(got)}/{len([c for c in cross if (c[3] or 0) >= dmin])}")
    if os.path.exists(rp):
        ev = R["events"]
        for m in MARGINS_BP:
            got = sum(e["pp"] for e in ev if e[f"c{m}"])
            print(f"  потолок по replay {m:>3}bp: ${got / 3:,.0f}/мес премии в пойманных событиях (90 сут → мес, победа во всех — "
                  "верхняя граница; делится с 0x17b56818)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["replay", "live", "report"])
    ap.add_argument("--markets", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "f1_morpho_markets.json"))
    ap.add_argument("--events", default="r1_flare_cls.json.gz")
    ap.add_argument("--n0", default="n0/n0_flare.json.gz")
    ap.add_argument("--replay", help="report/live: путь к replay.json другого прогона")
    ap.add_argument("--window", type=int, default=30)
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    {"replay": replay, "live": live, "report": report}[a.mode](a)


if __name__ == "__main__":
    main()
