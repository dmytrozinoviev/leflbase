"""R2 W1 С3 — Base Sepolia: включение своих tx в 200-мс блоки (Denim). Ключи только тестнета (84532), свои на каждом сервере.

  keygen --keys K                    — создать ключи A/B (chmod 600), напечатать адреса
  run --keys K --out DIR --server S --hours 3 [--fund ADDR …]
        ждёт баланс A (кран владельца или перевод с ведущего сервера), переводит часть на B, на ведущем — по
        0.012 ETH на --fund адреса; TG «стартовал»; дальше циклы экспериментов до --hours:
  E1 отсечка — на каждый новый блок N: self-transfer с фазой φ ∈ [0, 400) мс от timestampMs(N), путь отправки по кругу
     (sepolia.base.org / publicnode / tenderly / drpc) → блок включения M: доля +1/+2 по фазе = где отсечка следующего блока;
  E2 tip против времени — A (tip 1.5e6) в фазе φ, B (tip 2e7) через Δ мс тем же путём: если в одном блоке B раньше A,
     порядок по tip «за всё окно блока», а не по приходу;
  E3 ничья — A и B с равным tip 2e6 через Δ: решает ли время прихода (FIFO) при равных tip.
Подпись — заранее, до момента отправки; отправка — тёплые keep-alive HTTPS-соединения в потоках; квитанции — publicnode.
"""
import argparse
import asyncio
import gzip
import http.client
import json
import os
import random
import secrets
import subprocess
import sys
import threading
import time

import websockets
from eth_account import Account

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from c3_heads import UA, WS, Out, now_ms, send_tg  # noqa: E402

CHAIN = 84532
SEND = {"base": "sepolia.base.org", "publicnode": "base-sepolia-rpc.publicnode.com",
        "tenderly": "base-sepolia.gateway.tenderly.co", "drpc": "base-sepolia.drpc.org"}
READ = "base-sepolia-rpc.publicnode.com"
BASEFEE_CAP = 50_000_000          # maxFee = cap + tip; min base fee Base 5e6
E2_DL = [0, 10, 25, 50, 75, 100, 150]
E3_DL = [0, 5, 10, 25, 50]


class Conn:
    """Тёплое HTTPS-соединение (один поток на раз — под замком)."""
    def __init__(self, host):
        self.host, self.c, self.lock, self.err = host, None, threading.Lock(), 0

    def call(self, method, params, stamp=None):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        with self.lock:
            for attempt in range(2):
                try:
                    if self.c is None:
                        self.c = http.client.HTTPSConnection(self.host, timeout=8)
                        self.c.connect()
                    t0 = now_ms()
                    if stamp is not None:
                        stamp["send"] = t0
                    self.c.request("POST", "/", body, UA)
                    r = self.c.getresponse()
                    data = r.read()
                    if stamp is not None:
                        stamp["resp"] = round(now_ms() - t0, 1)
                    if r.status != 200:
                        return {"error": {"http": r.status, "body": data[:200].decode(errors="replace")}}
                    return json.loads(data)
                except Exception as e:
                    self.c = None
                    if attempt:
                        return {"error": {"exc": f"{type(e).__name__} {str(e)[:100]}"}}


def load_keys(path):
    return json.load(open(path))


def keygen(a):
    if not os.path.exists(a.keys):
        k = {r: "0x" + secrets.token_hex(32) for r in ("A", "B")}
        fd = os.open(a.keys, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, json.dumps(k).encode())
        os.close(fd)
    k = load_keys(a.keys)
    for r in ("A", "B"):
        print(r, Account.from_key(k[r]).address)


class Runner:
    def __init__(self, a):
        self.a = a
        k = load_keys(a.keys)
        self.acct = {r: Account.from_key(k[r]) for r in ("A", "B")}
        self.conns = {ep: Conn(h) for ep, h in SEND.items()}
        self.read = Conn(READ)
        self.read2 = Conn(READ)
        self.out = Out(os.path.join(a.out, "incl.jsonl.gz"))
        self.head = None                  # (n, tsMs, rx)
        self.ts = {}                      # n → tsMs
        self.new_head = asyncio.Event()
        self.nonce = {}
        self.ep_err = {ep: 0 for ep in SEND}
        self.pair = 0

    # --- чтение -----------------------------------------------------------------------------------------------
    def bal(self, addr):
        r = self.read.call("eth_getBalance", [addr, "latest"])
        return int(r["result"], 16) / 1e18 if "result" in r else None

    def sync_nonce(self, role):
        r = self.read.call("eth_getTransactionCount", [self.acct[role].address, "pending"])
        self.nonce[role] = int(r["result"], 16)

    async def heads(self, prov, url):
        while True:
            try:
                async with websockets.connect(url, open_timeout=10, max_size=2 ** 24, ping_interval=20) as w:
                    await w.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_subscribe", "params": ["newHeads"]}))
                    json.loads(await asyncio.wait_for(w.recv(), 10))
                    async for raw in w:
                        rx = now_ms()
                        h = json.loads(raw)["params"]["result"]
                        n = int(h["number"], 16)
                        if h.get("timestampMs"):
                            self.ts[n] = int(h["timestampMs"], 16)
                        if self.head is None or n > self.head[0]:
                            ts = self.ts.get(n)
                            if ts is None and self.head and self.head[1]:
                                ts = self.head[1] + 200 * (n - self.head[0])
                            self.head = (n, ts, rx, prov)
                            self.new_head.set()
                        if len(self.ts) > 20000:
                            for k in sorted(self.ts)[:5000]:
                                del self.ts[k]
            except Exception as e:
                print(f"{prov} reconnect {type(e).__name__} {str(e)[:100]}", file=sys.stderr)
                await asyncio.sleep(1)

    async def keepalive(self):
        while True:
            await asyncio.sleep(15)
            for c in self.conns.values():
                await asyncio.to_thread(c.call, "eth_chainId", [])

    # --- tx ---------------------------------------------------------------------------------------------------
    def sign(self, role, tip, to=None, value=0):
        tx = {"chainId": CHAIN, "nonce": self.nonce[role], "to": to or self.acct[role].address, "value": value,
              "gas": 21000, "maxPriorityFeePerGas": tip, "maxFeePerGas": BASEFEE_CAP + tip, "type": 2}
        s = self.acct[role].sign_transaction(tx)
        raw = s.raw_transaction if hasattr(s, "raw_transaction") else s.rawTransaction
        return "0x" + raw.hex().removeprefix("0x"), "0x" + s.hash.hex().removeprefix("0x")

    def send(self, ep, raw):
        st = {}
        r = self.conns[ep].call("eth_sendRawTransaction", [raw], stamp=st)
        return st.get("send"), st.get("resp"), (r.get("error") if r else {"exc": "none"})

    def receipt(self, h, timeout=8.0):
        t_end = time.time() + timeout
        while time.time() < t_end:
            r = self.read2.call("eth_getTransactionReceipt", [h])
            if r and r.get("result"):
                return int(r["result"]["blockNumber"], 16), int(r["result"]["transactionIndex"], 16)
            time.sleep(0.15)
        return None, None

    def block_ts(self, n):
        if n in self.ts:
            return self.ts[n]
        r = self.read2.call("eth_getBlockByNumber", [hex(n), False])
        if r and r.get("result") and r["result"].get("timestampMs"):
            self.ts[n] = int(r["result"]["timestampMs"], 16)
            return self.ts[n]
        return None

    async def wait_head(self):
        self.new_head.clear()
        await self.new_head.wait()
        return self.head

    async def sleep_until(self, t_ms):
        d = (t_ms - now_ms()) / 1000
        if d > 0.003:
            await asyncio.sleep(d - 0.002)
        while now_ms() < t_ms:             # дожать последние 2 мс
            pass

    def eps(self):
        return [ep for ep in SEND if self.ep_err[ep] < 30]

    async def fire(self, rows):
        """Отправить подготовленные строки (sign заранее) в их моменты; потом квитанции."""
        for r in rows:
            await self.sleep_until(r["t_target"])
            send, resp, err = await asyncio.to_thread(self.send, r["ep"], r["raw"])
            r.update(send=round(send, 2) if send else None, resp=resp, err=err)
            if err:
                self.ep_err[r["ep"]] += 1
        for r in rows:
            if r["err"] and "already known" not in json.dumps(r["err"]):
                blk = idx = None
            else:
                blk, idx = await asyncio.to_thread(self.receipt, r["hash"])
            r.update(blk=blk, idx=idx)
            r["blk_ts"] = await asyncio.to_thread(self.block_ts, blk) if blk else None
            if r.get("send") and r.get("ts_n"):
                r["ph"] = round(r["send"] - r["ts_n"], 1)
            raw = r.pop("raw")
            r.pop("t_target")
            self.out.w(r)
            del raw
        bad = any(r["blk"] is None for r in rows)
        for role in {r["role_key"] for r in rows}:
            if bad:
                await asyncio.to_thread(self.sync_nonce, role)

    async def e1(self):
        n, ts, rx, prov = await self.wait_head()
        if ts is None:
            return
        ep = random.choice(self.eps())
        ph = random.uniform(0, 400)
        raw, h = self.sign("A", 2_000_000)
        self.nonce["A"] += 1
        await self.fire([{"exp": "e1", "role": "A", "role_key": "A", "ep": ep, "n": n, "ts_n": ts, "rx_n": round(rx, 2),
                          "head_p": prov, "tip": 2_000_000, "hash": h, "raw": raw, "t_target": max(ts + ph, now_ms())}])

    async def e23(self, exp):
        n, ts, rx, prov = await self.wait_head()
        if ts is None:
            return
        self.pair += 1
        ep = random.choice([e for e in ("base", "publicnode") if e in self.eps()] or self.eps())
        dl = random.choice(E2_DL if exp == "e2" else E3_DL)
        tips = (1_500_000, 20_000_000) if exp == "e2" else (2_000_000, 2_000_000)
        ph = random.uniform(0, 200)
        rows = []
        for role, tip, off in (("A", tips[0], 0), ("B", tips[1], dl)):
            raw, h = self.sign(role, tip)
            self.nonce[role] += 1
            rows.append({"exp": exp, "pair": self.pair, "role": role, "role_key": role, "ep": ep, "n": n, "ts_n": ts,
                         "rx_n": round(rx, 2), "head_p": prov, "tip": tip, "dl": dl, "hash": h, "raw": raw,
                         "t_target": max(ts + ph, now_ms()) + off})
        await self.fire(rows)

    async def fund(self):
        A = self.acct["A"]
        tgt = list(self.a.fund) + [self.acct["B"].address]
        for addr in tgt:
            b = await asyncio.to_thread(self.bal, addr)
            amt = 0.012 if addr in self.a.fund else 0.004
            if b is not None and b >= amt / 2:
                continue
            await asyncio.to_thread(self.sync_nonce, "A")
            raw, h = self.sign("A", 2_000_000, to=addr, value=int(amt * 1e18))
            _, _, err = await asyncio.to_thread(self.send, "publicnode", raw)
            blk, _ = await asyncio.to_thread(self.receipt, h, 30)
            print(f"fund {addr} {amt} → blk {blk} err {err}", file=sys.stderr)

    async def run(self):
        A = self.acct["A"].address
        t0 = time.time()
        while True:
            b = await asyncio.to_thread(self.bal, A)
            if b is not None and b >= self.a.min_eth:
                break
            if time.time() - t0 > self.a.wait_h * 3600:
                print(f"не дождались баланса {A}", file=sys.stderr)
                sys.exit(2)
            await asyncio.sleep(60)
        await self.fund()
        await asyncio.sleep(3)
        for r in ("A", "B"):
            await asyncio.to_thread(self.sync_nonce, r)
        bB = await asyncio.to_thread(self.bal, self.acct["B"].address)
        tasks = [asyncio.create_task(self.heads(p, u)) for p, u in WS.items()] + [asyncio.create_task(self.keepalive())]
        send_tg(f"🔬 [c3] {self.a.server}: свои tx стартовали ({self.a.hours} ч), A {b:.4f} ETH, B {bB or 0:.4f} ETH")
        t_end = time.time() + self.a.hours * 3600
        t_interim = time.time() + 3600
        k = 0
        while time.time() < t_end:
            x = random.random()
            try:
                if x < 0.5:
                    await self.e1()
                elif x < 0.85:
                    await self.e23("e2")
                else:
                    await self.e23("e3")
            except Exception as e:
                print(f"cycle err {type(e).__name__} {str(e)[:150]}", file=sys.stderr)
                for r in ("A", "B"):
                    await asyncio.to_thread(self.sync_nonce, r)
                await asyncio.sleep(1)
            k += 1
            if k % 200 == 0:
                self.out.f.flush()
            if t_interim and time.time() > t_interim:
                t_interim = None
                self.out.f.flush()
                rep = subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "c3_report.py"),
                                      self.a.out], capture_output=True, text=True, timeout=300)
                send_tg(f"🔬 [c3] {self.a.server} свои tx, промежуточный (+1 ч)\n{rep.stdout or rep.stderr}")
        for t in tasks:
            t.cancel()
        self.out.close()
        json.dump({"ep_err": self.ep_err, "bal_A_end": self.bal(A)}, open(os.path.join(self.a.out, "stats_incl.json"), "w"))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["keygen", "run"])
    ap.add_argument("--keys", required=True)
    ap.add_argument("--out")
    ap.add_argument("--server")
    ap.add_argument("--hours", type=float, default=3)
    ap.add_argument("--min-eth", type=float, default=0.003)
    ap.add_argument("--wait-h", type=float, default=48)
    ap.add_argument("--fund", nargs="*", default=[])
    a = ap.parse_args()
    if a.cmd == "keygen":
        keygen(a)
    else:
        os.makedirs(a.out, exist_ok=True)
        json.dump({"server": a.server, "mode": "incl", "start": time.strftime("%FT%TZ", time.gmtime()), "hours": a.hours},
                  open(os.path.join(a.out, "meta_incl.json"), "w"))
        asyncio.run(Runner(a).run())
