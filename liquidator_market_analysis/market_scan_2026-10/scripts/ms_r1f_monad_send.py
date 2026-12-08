#!/usr/bin/env python3
"""R1f (11.10): тест отправки на Monad — попадает ли наша tx в b0+1 после transmit Chainlink (R1 §6.8 п. 2).

На каждый блок b0 с логом transmit агрегаторов Neverland (monadLogs, первый из узлов) — заранее подписанная пустая
tx себе (21000 газа, Monad списывает газ по лимиту). Контроль — такие же tx в случайные моменты (без привязки к
transmit): по ним видно, до какой точки интервала блока tx ещё успевает в следующий блок. Пути отправки по кругу:
каждый узел отдельно и все сразу (`--arms`). В полёте не больше одной tx (nonce без дыр); триггер во время полёта
пропускается и считается.

Мера: d = блок включения − b0 (b0 — блок transmit; у контроля — последний Proposed, который мы видели при отправке).
d = 1 — успели в следующий блок. Плюс индекс в блоке, задержка лог → отправка, ответ узлов.

    python ms_r1f_monad_send.py --genkey ~/research/ms/.env.monad_probe     # печатает только адрес
    python ms_r1f_monad_send.py --dry --minutes 2                           # без ключа и отправки (смоук)
    python ms_r1f_monad_send.py --keyfile ~/research/ms/.env.monad_probe --minutes 120 --out @DIR@/r1f.json.gz
"""
import argparse, asyncio, gzip, itertools, json, os, random, sys, time, urllib.request
from collections import Counter, defaultdict
import websockets

CHAIN_ID = 143
AGG = ["0x14ef5938cb0d1164516dd71fc656a8294570ca7e", "0x2a347b30e1da22ec136142cda88bec59fdb6e9d3",
       "0x3d21e2e680e2a60b440da427820aee2391375eb7", "0x7a0ec994daec8dc342c101e9bd5337a14fb39001",
       "0xc6d6f57efe5ce2769af0e0d8708477e4819f92d0", "0xdb749d445b34a2730490550ac8f3084b3ab0cf4a",
       "0xfeccbf9c82ff5231073580334dc605740309ebce", "0xff41ec24809387bdc239c2bb64299c3324f67ac6"]
WS = {"rpc": "wss://rpc.monad.xyz", "rpc1": "wss://rpc1.monad.xyz", "rpc3": "wss://rpc3.monad.xyz"}
HTTP = "https://rpc1.monad.xyz"
GWEI = 10 ** 9

prop = {}                     # number → первое время Proposed у нас
miner = {}
latest = [0]                  # последний Proposed (номер)
seen_log = set()
recs = []
skipped = Counter()
errs = Counter()


def log(m):
    print(f"[{time.strftime('%H:%M:%S', time.gmtime())}Z] {m}", file=sys.stderr, flush=True)


def http(method, params, timeout=10):
    req = urllib.request.Request(HTTP, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
                                 {"content-type": "application/json", "user-agent": "r1f/1"})
    r = json.loads(urllib.request.urlopen(req, timeout=timeout).read())
    if "error" in r:
        raise RuntimeError(r["error"])
    return r["result"]


async def ahttp(method, params):
    return await asyncio.to_thread(http, method, params)


def genkey(path):
    from eth_account import Account
    path = os.path.expanduser(path)
    if os.path.exists(path):
        sys.exit(f"{path} уже есть — не перезаписываю")
    acct = Account.create()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(f"MONAD_PROBE_KEY=0x{acct.key.hex().removeprefix('0x')}\n")
    print(acct.address)


def loadkey(path):
    for ln in open(os.path.expanduser(path)):
        if ln.startswith("MONAD_PROBE_KEY="):
            return ln.split("=", 1)[1].strip()
    sys.exit(f"нет MONAD_PROBE_KEY в {path}")


class Conn:
    """Постоянное WS-соединение для eth_sendRawTransaction: ответ сопоставляется по id."""
    ids = itertools.count(100)

    def __init__(self, name, url):
        self.name, self.url, self.ws, self.wait = name, url, None, {}

    async def run(self, stop):
        while time.time() < stop:
            try:
                async with websockets.connect(self.url, open_timeout=10, max_size=2 ** 22, ping_interval=15) as ws:
                    self.ws = ws
                    async for m in ws:
                        r = json.loads(m)
                        f = self.wait.pop(r.get("id"), None)
                        if f and not f.done():
                            f.set_result((time.time(), r))
            except Exception as e:                      # noqa: BLE001
                errs["send-ws " + self.name] += 1
                log(f"send-ws {self.name}: {str(e)[:80]}")
            self.ws = None
            await asyncio.sleep(1)

    async def send(self, raw):
        if self.ws is None:
            return None, {"error": "нет соединения"}
        i = next(self.ids)
        f = asyncio.get_running_loop().create_future()
        self.wait[i] = f
        await self.ws.send(json.dumps({"jsonrpc": "2.0", "id": i, "method": "eth_sendRawTransaction", "params": [raw]}))
        try:
            return await asyncio.wait_for(f, 3)
        except asyncio.TimeoutError:
            self.wait.pop(i, None)
            return None, {"error": "таймаут ответа"}


class Sender:
    def __init__(self, a, conns):
        self.a, self.conns = a, conns
        self.dry = a.dry
        self.busy = False
        self.arms = a.arms.split(",")
        # R1h (12.10): перебор ставки — на каждый уровень своя заранее подписанная tx, уровни по кругу
        self.prios = [int(float(x) * GWEI) for x in a.prio_list.split(",")] if a.prio_list else None
        self.rp = 0
        self.rr = defaultdict(int)      # kind → счётчик круга
        self.spent = 0
        self.n = 0
        if not self.dry:
            from eth_account import Account
            self.acct = Account.from_key(loadkey(a.keyfile))
            self.addr = self.acct.address
        self.raw = None

    async def init(self):
        if self.dry:
            return
        cid = int(await ahttp("eth_chainId", []), 16)
        assert cid == CHAIN_ID, cid
        self.nonce = int(await ahttp("eth_getTransactionCount", [self.addr, "latest"]), 16)
        bal = int(await ahttp("eth_getBalance", [self.addr, "latest"]), 16)
        await self.refresh_fee()
        per = 21000 * (self.base + self.prio)
        log(f"адрес {self.addr}, nonce {self.nonce}, баланс {bal / 1e18:.4f} MON, base {self.base / GWEI:.1f} gwei, "
            f"prio {self.prio / GWEI:.1f}, ≈ {per / 1e18:.6f} MON на tx, хватит на {bal // max(per, 1)} tx")
        if bal < per * 20:
            sys.exit("баланса меньше чем на 20 tx — пополни адрес")
        self.sign()

    async def refresh_fee(self):
        b = await ahttp("eth_getBlockByNumber", ["latest", False])
        self.base = int(b.get("baseFeePerGas", "0x0"), 16)
        self.prio = int(self.a.prio_gwei * GWEI) if not self.prios else max(self.prios)

    def _one(self, prio, bump):
        tx = {"type": 2, "chainId": CHAIN_ID, "nonce": self.nonce, "to": self.addr, "value": 0, "gas": 21000, "data": b"",
              "maxPriorityFeePerGas": prio * bump, "maxFeePerGas": (2 * self.base + prio) * bump}
        s = self.acct.sign_transaction(tx)
        raw = getattr(s, "raw_transaction", None) or s.rawTransaction
        return "0x" + raw.hex().removeprefix("0x"), "0x" + s.hash.hex().removeprefix("0x")

    def sign(self, bump=1):
        if self.prios:
            self.signed = {p: self._one(p, bump) for p in self.prios}
            self.cur_prio = self.prios[self.rp % len(self.prios)]
            self.raw, self.txh = self.signed[self.cur_prio]
        else:
            self.cur_prio = self.prio
            self.raw, self.txh = self._one(self.prio, bump)

    async def fee_loop(self, stop):
        while not self.dry and time.time() < stop:
            await asyncio.sleep(30)
            try:
                await self.refresh_fee()
                if not self.busy:
                    self.sign()
            except Exception as e:                      # noqa: BLE001
                errs["fee"] += 1
                log(f"fee: {str(e)[:80]}")

    async def fire(self, kind, b0, t_log=None, node=None):
        if self.busy:
            skipped[kind] += 1
            return
        if self.n >= self.a.max_tx:
            skipped["max_tx " + kind] += 1
            return
        self.busy = True
        arm = self.arms[self.rr[kind] % len(self.arms)]
        self.rr[kind] += 1
        targets = list(self.conns) if arm == "all" else [arm]
        t_send = time.time()
        rec = {"kind": kind, "arm": arm, "b0": b0, "t_log": t_log, "log_node": node, "t_send": t_send,
               "t_prop_b0": prop.get(b0), "latest_at_send": latest[0]}
        if self.dry:
            rec["dry"] = True
            recs.append(rec)
            self.busy = False
            return
        self.n += 1
        if self.prios:
            self.cur_prio = self.prios[self.rp % len(self.prios)]
            self.rp += 1
            self.raw, self.txh = self.signed[self.cur_prio]
        rec["tx"], rec["nonce"], rec["prio_gwei"] = self.txh, self.nonce, self.cur_prio / GWEI
        res = await asyncio.gather(*[self.conns[t].send(self.raw) for t in targets])
        rec["acks"] = {t: [(ta - t_send) * 1000 if ta else None, str(r.get("error", ""))[:120]] for t, (ta, r) in zip(targets, res)}
        recs.append(rec)
        if all(e for _, e in rec["acks"].values()):       # ни один узел не принял — nonce не занят
            rec["not_sent"] = True
            self.n -= 1
            self.busy = False
            return
        asyncio.create_task(self.track(rec))

    async def track(self, rec):
        t_end = time.time() + 60
        r = None
        while time.time() < t_end:
            await asyncio.sleep(0.4)
            try:
                r = await ahttp("eth_getTransactionReceipt", [rec["tx"]])
            except Exception as e:                      # noqa: BLE001
                errs["receipt"] += 1
                log(f"receipt: {str(e)[:80]}")
            if r:
                break
        if r:
            rec["t_receipt"] = time.time()
            rec["blk"] = int(r["blockNumber"], 16)
            rec["idx"] = int(r["transactionIndex"], 16)
            rec["status"] = int(r["status"], 16)
            self.spent += int(r["gasUsed"], 16) * int(r.get("effectiveGasPrice", "0x0"), 16)
            try:
                b = await ahttp("eth_getBlockByNumber", [r["blockNumber"], False])
                rec["ntx"] = len(b["transactions"])
                rec["miner"] = b.get("miner")
            except Exception:                           # noqa: BLE001
                errs["block"] += 1
            self.nonce += 1
            self.sign()
        else:
            rec["lost"] = True
            log(f"tx {rec['tx']} не включена за 60 с — пересинхронизирую nonce")
            try:
                self.nonce = int(await ahttp("eth_getTransactionCount", [self.addr, "latest"]), 16)
                self.sign(bump=2)               # если старая ещё в пуле — замена с удвоенной ставкой
            except Exception as e:                      # noqa: BLE001
                log(f"nonce: {str(e)[:80]} — останов")
                report(self.a, self)
                sys.stdout.flush()
                os._exit(2)
        self.busy = False


async def heads(name, url, stop):
    while time.time() < stop:
        try:
            async with websockets.connect(url, open_timeout=10, max_size=2 ** 24, ping_interval=20) as ws:
                await ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_subscribe", "params": ["monadNewHeads"]}))
                await ws.recv()
                while time.time() < stop:
                    m = json.loads(await asyncio.wait_for(ws.recv(), max(1, min(30, stop - time.time()))))
                    t = time.time()
                    h = m["params"]["result"]
                    if h.get("commitState") != "Proposed":
                        continue
                    n = int(h["number"], 16)
                    if n not in prop:
                        prop[n] = t
                        miner.setdefault(n, h.get("miner"))
                        latest[0] = max(latest[0], n)
        except Exception as e:                          # noqa: BLE001
            errs["heads " + name] += 1
            log(f"heads {name}: {str(e)[:80]}")
            await asyncio.sleep(2)


async def logs(name, url, stop, sender):
    while time.time() < stop:
        try:
            async with websockets.connect(url, open_timeout=10, max_size=2 ** 24, ping_interval=20) as ws:
                await ws.send(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "eth_subscribe", "params": ["monadLogs", {"address": AGG}]}))
                r = json.loads(await ws.recv())
                if "result" not in r:
                    raise RuntimeError(f"monadLogs: {r}")
                while time.time() < stop:
                    m = json.loads(await asyncio.wait_for(ws.recv(), max(1, min(600, stop - time.time()))))
                    t = time.time()
                    n = int(m["params"]["result"]["blockNumber"], 16)
                    if n in seen_log:
                        continue
                    seen_log.add(n)
                    await sender.fire("T", n, t, name)
        except asyncio.TimeoutError:
            continue
        except Exception as e:                          # noqa: BLE001
            errs["logs " + name] += 1
            log(f"logs {name}: {str(e)[:80]}")
            await asyncio.sleep(2)


async def control(stop, sender, lo, hi):
    await asyncio.sleep(5)
    while time.time() < stop:
        await asyncio.sleep(random.uniform(lo, hi))
        if latest[0]:
            await sender.fire("C", latest[0])


def q(l, p):
    return sorted(l)[min(len(l) - 1, int(p * len(l)))] if l else float("nan")


def report(a, sender):
    done = [r for r in recs if "blk" in r]
    print(f"R1f Monad, {a.minutes:.0f} мин{' (DRY)' if a.dry else ''}: transmit-блоков {len(seen_log)}, отправлено {sender.n}, "
          f"включено {len(done)}, потеряно {sum(1 for r in recs if r.get('lost'))}, не приняты узлами {sum(1 for r in recs if r.get('not_sent'))}, пропуски (в полёте) {dict(skipped)}, "
          f"ошибки {dict(errs)}")
    if not a.dry:
        print(f"потрачено {sender.spent / 1e18:.6f} MON; prio {a.prio_gwei} gwei")
    T = [r for r in recs if r["kind"] == "T"]
    lat = [(r["t_send"] - r["t_log"]) * 1000 for r in T]
    if lat:
        print(f"лог transmit → отправка, мс: p50 {q(lat, .5):.1f} p90 {q(lat, .9):.1f}; узел лога первым {dict(Counter(r['log_node'] for r in T))}")
    inprop = [(r["t_send"] - r["t_prop_b0"]) * 1000 for r in recs if r.get("t_prop_b0")]
    if inprop:
        print(f"отправка после Proposed(b0) у нас, мс: p50 {q(inprop, .5):.0f} p90 {q(inprop, .9):.0f}")

    for kind, title in (("T", "ТРИГГЕР (transmit)"), ("C", "КОНТРОЛЬ (случайный момент)")):
        rs = [r for r in done if r["kind"] == kind]
        if not rs:
            continue
        print(f"\n{title}: n={len(rs)}")
        for arm in sorted({r["arm"] for r in rs}) + ["ВСЕ"]:
            sub = rs if arm == "ВСЕ" else [r for r in rs if r["arm"] == arm]
            d = Counter(r["blk"] - r["b0"] for r in sub)
            print(f"  {arm:<5} n={len(sub):<4} d: " + ", ".join(f"{k}: {v / len(sub):.0%}" for k, v in sorted(d.items())) +
                  f"   → в b0+1: {d.get(1, 0) / len(sub):.0%}")
        # кривая: момент отправки внутри интервала блока → успели в следующий
        bk = defaultdict(list)
        for r in rs:
            if r.get("t_prop_b0"):
                x = (r["t_send"] - r["t_prop_b0"]) * 1000
                bk[min(int(x // 50) * 50, 400)].append(r["blk"] - r["b0"] == 1)
        if bk:
            print("  отправка после Proposed(b0), мс → доля в b0+1:")
            for k in sorted(bk):
                print(f"    {k:>3}–{k + 50 if k < 400 else '∞':<4} n={len(bk[k]):<4} {sum(bk[k]) / len(bk[k]):.0%}")
        if any("prio_gwei" in r for r in rs):
            print("  по ставке приоритета (gwei): в b0+1, индекс p50, индекс ≤ 1")
            for pr in sorted({r.get("prio_gwei") for r in rs}):
                sub = [r for r in rs if r.get("prio_gwei") == pr]
                ix = [r["idx"] for r in sub if r["blk"] - r["b0"] == 1]
                print(f"    {pr:>6g}  n={len(sub):<4} в b0+1 {sum(1 for r in sub if r['blk'] - r['b0'] == 1) / len(sub):4.0%}  "
                      f"индекс p50 {q(ix, .5) if ix else '-'}  ≤1 {sum(1 for i in ix if i <= 1) / max(1, len(ix)):4.0%}  0 {sum(1 for i in ix if i == 0) / max(1, len(ix)):4.0%}")
        one = [r for r in rs if r["blk"] - r["b0"] == 1]
        if one:
            ix = [r["idx"] for r in one]
            print(f"  индекс в b0+1: p50 {q(ix, .5)} p90 {q(ix, .9)}; ≤1 — {sum(1 for i in ix if i <= 1) / len(ix):.0%}; "
                  f"tx в блоке p50 {q([r.get('ntx', 0) for r in one], .5)}")
    acks = defaultdict(list)
    aerr = Counter()
    for r in recs:
        for t, (ms, e) in (r.get("acks") or {}).items():
            if ms is not None and not e:
                acks[t].append(ms)
            if e:
                aerr[(t, e[:50])] += 1
    for t, l in sorted(acks.items()):
        print(f"ответ узла {t:<5}: p50 {q(l, .5):.1f} p90 {q(l, .9):.1f} мс (n={len(l)})")
    if aerr:
        print(f"ошибки отправки: {dict(aerr)}")


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--genkey", default="")
    ap.add_argument("--keyfile", default="~/research/ms/.env.monad_probe")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--minutes", type=float, default=120)
    ap.add_argument("--arms", default="all,rpc1,rpc3,rpc")
    ap.add_argument("--prio-gwei", type=float, default=2.0)
    ap.add_argument("--prio-list", default="", help="R1h: перебор ставок, gwei через запятую (по кругу)")
    ap.add_argument("--max-tx", type=int, default=800)
    ap.add_argument("--ctl", default="10,40", help="интервал контрольных tx, с (равномерно)")
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    if a.genkey:
        return genkey(a.genkey)
    stop = time.time() + a.minutes * 60
    conns = {k: Conn(k, u) for k, u in WS.items()}
    sender = Sender(a, conns)
    await sender.init()
    lo, hi = map(float, a.ctl.split(","))
    bg = [asyncio.create_task(c.run(stop + 70)) for c in conns.values()] + [asyncio.create_task(sender.fee_loop(stop))]
    await asyncio.sleep(2)
    await asyncio.gather(*[heads(k, u, stop) for k, u in WS.items()], *[logs(k, u, stop, sender) for k, u in WS.items()],
                         control(stop, sender, lo, hi))
    t_end = time.time() + 65                            # дождаться квитанций последних tx
    while sender.busy and time.time() < t_end:
        await asyncio.sleep(0.5)
    for t in bg:
        t.cancel()
    if a.out:
        json.dump({"recs": recs, "prop": prop, "miner": miner}, gzip.open(a.out, "wt"))
    report(a, sender)
    sys.stdout.flush()
    os._exit(0)                                         # не ждать закрытия WS

asyncio.run(main())
