#!/usr/bin/env python3
"""AV4 (08.11.2026): живой наблюдатель Avalanche C-Chain, по каждому блоку, `--hours` ч (по умолчанию 48).

Только чтение, без ключей. Нагрузка: 1 WS-соединение на узел + блок целиком (≤ 1 вызов / `--gap` с на хост,
ротация «тяжёлых» хостов) + раз в `--log-every` блоков один getLogs (Tenderly, с адресами).

Пишет (`--dir`): blocks-YYYYmmddHH.jsonl.gz — по блоку: номер, ts_ms, base fee, газ, все tx коротко
(хэш, from, to, селектор, цена газа, tip, цель forward()); events.jsonl — логи ликвидаций и NewTransmission;
pending.jsonl.gz — первое появление tx в pending на каждом WS. Отчёт — `--report DIR` (в любой момент);
TG: через 1 ч, ежедневно в 06:00 UTC и в конце.

Что отвечает: (1) каденция и цена газа transmit по фидам; (2) где стоят tx ботов относительно transmit,
шлют ли они в блоках без transmit (спрей), сколько tx на блок; (3) ликвидации вживую и их порядок;
(4) видит ли хоть один публичный WS чужие tx до блока; (5) время блока (мс) и base fee.
"""
import argparse
import asyncio
import glob
import gzip
import json
import os
import sys
import threading
import time
from collections import Counter, defaultdict

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from av_common import (AAVE_POOL, FEEDS, SEL_FORWARD, SEL_OCR2_TRANSMIT, T_AAVE_LIQ, T_COMP_LIQ,  # noqa: E402
                       T_NEW_TRANSMISSION, Pool, host, hx, pct, tg)

TENDERLY = "https://avalanche.gateway.tenderly.co"   # алиас: основной хост Tenderly занят пакетом (08.11)
WS = ["wss://api.avax.network/ext/bc/C/ws", "wss://avalanche-mainnet.gateway.tenderly.co",
      "wss://avalanche-c-chain-rpc.publicnode.com", "wss://avalanche.drpc.org"]
BOTS = {  # лидеры и ревертеры (A0/K2 09.10 + AV3); пополняется из --bots json
    "0xbb9a3b86da851f5fa7f13dab1a2f06291a774d75", "0x777e0fc6d730cc42b853dc66e9fa1d8700000000",
    "0x9759fa90eb87b915dabcc312d6a59ecff8067334", "0xe44eea4c6c2085d590a4a6bea01cf83e87a37be5",
    "0xf32175d17c6250b857c666b98fd00fe0564f0c16", "0x9d9f3953c38e33ad9833a8453df46b3885aef1f6",
    "0xd1f6ca075b345c3532ee3957f0a32a0a0c881449", "0xa6b9572156147e1ee9f3ccd3d1ad0b8b0c3d064b",
    "0x5083404f6045ed69dd1fe8a85aa10605c54415b8", "0x925f76a7d284eb5b5e7270305151460943f309ee",
    "0x23f17a30becd3f8a21bec70708f1d3b614876881", "0x49709773e45dd18be71c51e88e6404cf55a929fb",   # AV0 08.11
    "0x342d3827754a6ab053da09c00d0c77435a91deab", "0xc548d4fc43d67b1da6a715722593960bb9ce0085",
    "0x857aabb1a499b71e402fe575b0d4101755236f00", "0x9dbd8131a0a4642de8a57107fbcbaf72ffdd3034",
    "0x571b4a24", "0x5c7c1330", "0xb3e80cef", "0xfa4b059c"}   # префиксы — сопоставление по началу адреса
BENQI_QI = ["0xb715808a78f6041e46d61cb123c9b4a27056ae9c", "0xd8fcda6ec4bdc547c0827b8804e89acd817d56ef",
            "0x5c0401e81bc07ca70fad469b451682c0d747ef1c", "0xc9e5999b8e75c3feb117f6f73e664b9f3c8ca65c",
            "0xbeb5d47a3f720ec0a390d04b4d41ed7d9688bc7f", "0x6b35eb18bca06bd7d66a428eeb45ac7d200c1e4e",
            "0x835866d37afb8cb8f8334dccdaf66cf01832ff5d", "0x89a415b3d20098e6a6c8f7a59001c67bd3129821",
            "0x334ad834cd4481bb02d09615e7c11a00579a7909", "0xce095a9657a02025081e0607c8d8b081c76a75ea",
            "0x872670ccae8c19557cc9443eff587d7086b8043a", "0x8b650e26404ac6837539ca96812f0123601e4448",
            "0xed6aaf91a2b084bd594dbd1245be3691f9f637ac", "0xb7cfb8ae67e20059021a0d20fc30311a6c67c734",
            "0x190d94613a09ad7931fcd17cd6a8f9b6b47ad414", "0xf362fea9659cf036792c9cb02f8ff8198e21b4cb"]


def log(m):
    print(f"{time.strftime('%H:%M:%S', time.gmtime())} {m}", file=sys.stderr, flush=True)


def is_bot(to):
    return bool(to) and (to in BOTS or any(to.startswith(p) for p in BOTS if len(p) < 42))


class Live:
    def __init__(self, a):
        self.a = a
        self.dir = a.dir
        os.makedirs(self.dir, exist_ok=True)
        self.heads = {}             # num → первое время заголовка
        self.pend = defaultdict(dict)
        self.pend_f = gzip.open(os.path.join(self.dir, f"pending-{time.strftime('%Y%m%d%H%M', time.gmtime())}.jsonl.gz"), "at")
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.pool = Pool(a.nodes.split(","), gap=a.gap, log=log)
        self.logpool = Pool([TENDERLY], gap=2.0, log=log)
        self.aggs = [x for k in ("AVAX", "BTC", "ETH", "USDC", "USDT") for x in FEEDS[k]] + a.extra_aggs.split(",")
        self.aggs = [x for x in dict.fromkeys(self.aggs) if x]

    async def ws(self, url, until):
        import websockets
        while time.time() < until and not self.stop.is_set():
            try:
                async with websockets.connect(url, open_timeout=15, max_size=2 ** 24, ping_interval=20,
                                              user_agent_header="Mozilla/5.0 (research probe)") as w:
                    await w.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_subscribe", "params": ["newHeads"]}))
                    await w.send(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "eth_subscribe",
                                             "params": ["newPendingTransactions"]}))
                    ids = {}
                    while time.time() < until:
                        try:
                            raw = await asyncio.wait_for(w.recv(), timeout=60)
                        except asyncio.TimeoutError:
                            continue
                        t = time.time()
                        d = json.loads(raw)
                        if d.get("id") in (1, 2):
                            if "result" in d:
                                ids[d["result"]] = d["id"]
                            continue
                        p = d.get("params") or {}
                        k = ids.get(p.get("subscription"))
                        r = p.get("result")
                        if k == 1 and isinstance(r, dict):
                            n = hx(r["number"])
                            with self.lock:
                                if n not in self.heads:
                                    self.heads[n] = (t, host(url))
                        elif k == 2:
                            h = r if isinstance(r, str) else (r or {}).get("hash")
                            if h and h not in self.pend[url]:
                                self.pend[url][h] = t
                                self.pend_f.write(json.dumps([host(url), h[:18], round(t, 3)]) + "\n")
            except Exception as e:                  # noqa: BLE001
                log(f"WS {host(url)}: {type(e).__name__} {str(e)[:80]}")
                await asyncio.sleep(15)

    def fetcher(self, until):
        done = -1
        f = None
        cur_hour = None
        last_logs = None
        ev_f = open(os.path.join(self.dir, "events.jsonl"), "a")
        while time.time() < until + 30:
            with self.lock:
                nums = sorted(self.heads)
            if not nums:
                time.sleep(0.5)
                continue
            if done < 0:
                done = nums[-1] - 1
                last_logs = done
            hi = nums[-1]
            if hi - done > 600:          # отстали (узлы в паузе) — пропуск с отметкой, не копим долг
                log(f"отставание {hi - done} блоков → пропуск до {hi - 50}")
                done = hi - 50
            for n in range(done + 1, hi + 1):
                try:
                    b = self.pool.call("eth_getBlockByNumber", [hex(n), True], nonnull=True, tries=8)
                except Exception as e:              # noqa: BLE001
                    log(f"блок {n}: {e}")
                    continue
                th = self.heads.get(n, (None, None))
                hour = time.strftime("%Y%m%d%H", time.gmtime())
                if hour != cur_hour:
                    if f:
                        f.close()
                    f = gzip.open(os.path.join(self.dir, f"blocks-{hour}.jsonl.gz"), "at")
                    cur_hour = hour
                txs = []
                for i, x in enumerate(b["transactions"]):
                    inp = x["input"]
                    txs.append([x["hash"][:18], x["from"].lower(), (x.get("to") or "").lower(), inp[:10],
                                hx(x.get("gasPrice") or "0x0"),
                                hx(x["maxPriorityFeePerGas"]) if x.get("maxPriorityFeePerGas") else None,
                                ("0x" + inp[34:74]).lower() if inp[:10] == SEL_FORWARD else None,
                                hx(x.get("gas") or "0x0")])
                f.write(json.dumps({"n": n, "ts": hx(b["timestamp"]), "ms": hx(b.get("timestampMilliseconds") or "0x0"),
                                    "base": hx(b.get("baseFeePerGas") or "0x0"), "gu": hx(b["gasUsed"]),
                                    "miner": b.get("miner"), "head_t": th[0], "head_src": th[1], "fetch_t": time.time(),
                                    "txs": txs}) + "\n")
                done = n
            if done - last_logs >= self.a.log_every:
                try:
                    r = self.logpool.call("eth_getLogs", [{"address": [AAVE_POOL] + BENQI_QI + self.aggs,
                                                           "fromBlock": hex(last_logs + 1), "toBlock": hex(done),
                                                           "topics": [[T_AAVE_LIQ, T_COMP_LIQ, T_NEW_TRANSMISSION]]}], tries=6)
                    for x in r:
                        ev_f.write(json.dumps({"n": hx(x["blockNumber"]), "i": hx(x["transactionIndex"]),
                                               "h": x["transactionHash"][:18], "addr": x["address"].lower(),
                                               "t0": x["topics"][0][:10], "topics": x["topics"], "data": x["data"][:600]}) + "\n")
                    ev_f.flush()
                    last_logs = done
                except Exception as e:              # noqa: BLE001
                    log(f"логи {last_logs}..{done}: {e}")
            if f:
                f.flush()
            self.pend_f.flush()
            time.sleep(0.2)
        if f:
            f.close()
        ev_f.close()

    def run(self):
        until = time.time() + self.a.hours * 3600
        th = threading.Thread(target=self.fetcher, args=(until,), daemon=True)
        th.start()
        rep = threading.Thread(target=self.reporter, args=(until,), daemon=True)
        rep.start()

        async def m():
            await asyncio.gather(*(self.ws(u, until) for u in WS))
        asyncio.run(m())
        th.join(timeout=600)
        self.pend_f.close()

    def reporter(self, until):
        t0 = time.time()
        sent_1h = False
        last_day = None
        while time.time() < until:
            time.sleep(60)
            now = time.gmtime()
            try:
                if not sent_1h and time.time() - t0 > 3600:
                    sent_1h = True
                    tg("🔬 [research] AV4 Avalanche live — 1 ч\n" + report(self.dir, short=True))
                if now.tm_hour == 6 and last_day != now.tm_yday and time.time() - t0 > 3 * 3600:
                    last_day = now.tm_yday
                    tg("🔬 [research] AV4 Avalanche live — сутки\n" + report(self.dir, short=True))
            except Exception as e:                  # noqa: BLE001
                log(f"report: {e}")


def load(d):
    blocks = []
    for p in sorted(glob.glob(os.path.join(d, "blocks-*.jsonl.gz"))):
        try:
            with gzip.open(p, "rt") as f:
                for line in f:
                    try:
                        blocks.append(json.loads(line))
                    except Exception:               # noqa: BLE001
                        break
        except (EOFError, OSError):
            pass
    ev = []
    p = os.path.join(d, "events.jsonl")
    if os.path.exists(p):
        for line in open(p):
            try:
                ev.append(json.loads(line))
            except Exception:                       # noqa: BLE001
                pass
    pend = defaultdict(dict)
    for p in sorted(glob.glob(os.path.join(d, "pending-*.jsonl.gz"))):
        try:
            with gzip.open(p, "rt") as f:
                for line in f:
                    try:
                        u, h, t = json.loads(line)
                        pend[u].setdefault(h, t)
                    except Exception:               # noqa: BLE001
                        break
        except (EOFError, OSError):
            pass
    return blocks, ev, pend


def report(d, short=False):
    blocks, ev, pend = load(d)
    if not blocks:
        return "нет блоков"
    blocks.sort(key=lambda b: b["n"])
    a2f = {x: k for k, v in FEEDS.items() for x in v}
    tr_by_block = defaultdict(list)          # из логов NewTransmission
    for e in ev:
        if e["t0"] == T_NEW_TRANSMISSION[:10]:
            tr_by_block[e["n"]].append((e["i"], a2f.get(e["addr"], e["addr"][:10])))
    hours = (blocks[-1]["ts"] - blocks[0]["ts"]) / 3600 or 1e-9
    L = []
    P = L.append
    P(f"AV4 live · блоки {blocks[0]['n']:,}…{blocks[-1]['n']:,} ({len(blocks):,} шт., {hours:.1f} ч)")
    dms = [b2["ms"] - b1["ms"] for b1, b2 in zip(blocks, blocks[1:]) if b2["n"] == b1["n"] + 1 and b1["ms"] and b2["ms"]]
    P(f"время блока мс p10/50/90: {pct(dms, .1)}/{pct(dms, .5)}/{pct(dms, .9)}; base fee gwei p50 "
      f"{(pct([b['base'] for b in blocks], .5) or 0) / 1e9:.3f}; tx/блок p50 {pct([len(b['txs']) for b in blocks], .5)}")
    # порядок в блоке после Helicon: по убыванию эффективной цены (PGA) или нет
    pairs = desc = 0
    full = 0
    for b in blocks:
        eff = [min(x[4], b["base"] + x[5]) if x[5] is not None else x[4] for x in b["txs"]]
        if len(eff) >= 3:
            ok = sum(1 for p, q in zip(eff, eff[1:]) if p >= q)
            pairs += len(eff) - 1
            desc += ok
            full += ok == len(eff) - 1
    nb3 = sum(1 for b in blocks if len(b["txs"]) >= 3)
    P(f"порядок по цене газа: соседних пар по убыванию {100 * desc / max(1, pairs):.0f}%; блоков (≥3 tx) целиком по убыванию "
      f"{100 * full / max(1, nb3):.0f}% из {nb3}")
    # transmit: по селектору forward/transmit в блоке (цена газа) + фид по логам
    fw = []
    for b in blocks:
        for i, x in enumerate(b["txs"]):
            if x[3] in (SEL_FORWARD, SEL_OCR2_TRANSMIT):
                fw.append((b, i, x))
    feed_gp = defaultdict(list)
    for b, i, x in fw:
        f = next((ff for ii, ff in tr_by_block.get(b["n"], []) if ii == i), None)
        feed_gp[f or "другие фиды"].append(x[4] / 1e9)
    P(f"forward/transmit tx: {len(fw)} ({len(fw) / hours:.0f}/ч); по фидам (логи): " +
      ", ".join(f"{k} {len(v)} gp p50 {pct(v, .5):.3f}" for k, v in sorted(feed_gp.items(), key=lambda kv: -len(kv[1]))[:6]))
    tip_over = [x[4] / 1e9 - b["base"] / 1e9 for b, i, x in fw]
    P(f"  превышение цены transmit над base, gwei p10/50/90: {pct(tip_over, .1):.3f}/{pct(tip_over, .5):.3f}/{pct(tip_over, .9):.3f}; "
      f"индекс transmit в блоке p50 {pct([i for _, i, _ in fw], .5)}; различных gp {len(set(x[4] for _, _, x in fw))}")
    # боты
    btx = defaultdict(list)
    for b in blocks:
        fidx = [i for i, x in enumerate(b["txs"]) if x[3] in (SEL_FORWARD, SEL_OCR2_TRANSMIT)]
        for i, x in enumerate(b["txs"]):
            if is_bot(x[2]):
                prev = [j for j in fidx if j < i]
                rel = ("нет tr" if not fidx else "до tr" if not prev else f"+{i - prev[-1]}" if i - prev[-1] <= 2 else "+3..")
                eq = bool(prev) and b["txs"][prev[-1]][4] == x[4]
                btx[x[2]].append((b["n"], i, rel, eq, x[4]))
    P(f"\nБоты (tx на контракты лидеров/ревертеров, {len(btx)} активных):")
    for k, v in sorted(btx.items(), key=lambda kv: -len(kv[1]))[:12]:
        rc = Counter(r for _, _, r, _, _ in v)
        perb = Counter(n for n, _, _, _, _ in v)
        P(f"  {k[:12]} tx {len(v)} ({len(v) / hours:.1f}/ч) · {dict(rc)} · =gp transmit {sum(e for *_, e, _ in v)} · "
          f"tx/блок max {max(perb.values())} · gp p50 {pct([g for *_, g in v], .5) / 1e9:.3f}")
    # ликвидации
    liq = [e for e in ev if e["t0"] in (T_AAVE_LIQ[:10], T_COMP_LIQ[:10])]
    P(f"\nЛиквидаций в логах: {len(liq)}")
    bmap = {b["n"]: b for b in blocks}
    for e in liq[-15:]:
        b = bmap.get(e["n"])
        tx = b["txs"][e["i"]] if b and e["i"] < len(b["txs"]) else None
        trs = tr_by_block.get(e["n"], [])
        P(f"  блок {e['n']} idx {e['i']} {'aave' if e['t0'] == T_AAVE_LIQ[:10] else 'benqi'} to {tx[2][:12] if tx else '?'} "
          f"gp {tx[4] / 1e9 if tx else '?'} · transmit в блоке {trs}")
    # мемпул
    heads = {b["n"]: b.get("head_t") for b in blocks if b.get("head_t")}
    P("\nМемпул публичных WS: доля tx блоков, увиденных в pending до заголовка:")
    for u, seen in pend.items():
        tot = early = fe = ft = 0
        for b in blocks:
            th = heads.get(b["n"])
            if not th:
                continue
            for x in b["txs"]:
                isf = x[3] in (SEL_FORWARD, SEL_OCR2_TRANSMIT)
                tot += 1
                ft += isf
                t = seen.get(x[0])
                if t is not None and t < th:
                    early += 1
                    fe += isf
        P(f"  {u}: pending {len(seen):,}; рано {early}/{tot} ({100 * early / max(1, tot):.2f}%); transmit рано {fe}/{ft}")
    return "\n".join(L[:40] if short else L)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--hours", type=float, default=48)
    ap.add_argument("--nodes", default="https://api.avax.network/ext/bc/C/rpc,https://avalanche-mainnet.gateway.tenderly.co")
    ap.add_argument("--gap", type=float, default=1.0)
    ap.add_argument("--log-every", type=int, default=60)
    ap.add_argument("--extra-aggs", default="")
    ap.add_argument("--bots", help="json AV3 (ключи bots) — добавить в список ботов")
    ap.add_argument("--report", action="store_true")
    a = ap.parse_args()
    if a.bots and os.path.exists(a.bots):
        BOTS.update(json.load(open(a.bots)).get("bots", {}).keys())
    if a.report:
        print(report(a.dir))
        return
    Live(a).run()
    print(report(a.dir))


if __name__ == "__main__":
    main()
