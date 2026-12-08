"""R2 W1 С3 — Base Sepolia (Denim живой с 21.10.2026 18:00 UTC): задержка newHeads / logs по провайдерам, тело блока, порядок по tip.

Режимы (отдельные процессы, чтобы поток логов не задерживал newHeads в одном цикле):
  heads — newHeads с WS publicnode/drpc/tenderly + опрос eth_blockNumber у sepolia.base.org (у Base нет WS);
          --body: на первый заголовок блока — eth_getBlockByNumber(n, true) по WS publicnode → время тела и
          состав блока для порядка по tip (сырьё в order.jsonl.gz, разбор офлайн в c3_report.py);
  logs  — подписка logs без фильтра у тех же провайдеров: время первого лога блока и полнота (счёт против максимума).

Время приёма — time.time_ns() сразу после recv; задержка = приём − timestampMs блока (часы серверов по chrony,
смещение пишется в clock.jsonl каждые 10 мин). Только чтение, ключей нет.
  python c3_heads.py heads --out DIR --server hetzner --hours 6 --body
  python c3_heads.py logs  --out DIR --server hetzner --hours 6
Через --interim-min (по умолч. 60) — промежуточный отчёт c3_report.py в TG (файл .tg: TOKEN=…/CHAT=…, путь C3_TG).
"""
import argparse
import asyncio
import gzip
import http.client
import json
import os
import re
import subprocess
import sys
import threading
import time

import websockets

WS = {"publicnode": "wss://base-sepolia-rpc.publicnode.com",
      "drpc": "wss://base-sepolia.drpc.org",
      "tenderly": "wss://base-sepolia.gateway.tenderly.co"}
HTTP_POLL = ("base_http", "sepolia.base.org", 0.1)    # имя, хост, период опроса, с
BODY_WS = "publicnode"
UA = {"Content-Type": "application/json", "User-Agent": "curl/8.5"}   # publicnode режет пустой UA (403)
RE_BN = re.compile(r'"blockNumber":"0x([0-9a-f]+)"')


def now_ms():
    return time.time_ns() / 1e6


class Out:
    """jsonl.gz с периодическим сбросом (поток пишет и из asyncio, и из потока опроса)."""
    def __init__(self, path):
        self.f = gzip.open(path, "at", compresslevel=5)
        self.lock = threading.Lock()
        self.n = 0

    def w(self, obj):
        with self.lock:
            self.f.write(json.dumps(obj, separators=(",", ":")) + "\n")
            self.n += 1
            if self.n % 500 == 0:
                self.f.flush()

    def close(self):
        with self.lock:
            self.f.close()


def clock_offset():
    try:
        out = subprocess.run(["chronyc", "tracking"], capture_output=True, text=True, timeout=5).stdout
        m = re.search(r"System time\s*:\s*([\d.]+) seconds (slow|fast)", out)
        if m:
            return float(m.group(1)) * (-1 if m.group(2) == "slow" else 1)
    except Exception:
        pass
    return None


def send_tg(text):
    path = os.environ.get("C3_TG", os.path.expanduser("~/research/.tg"))
    try:
        env = dict(re.findall(r'^(TOKEN|CHAT)="?([^"\n]*)"?', open(path).read(), re.M))
        subprocess.run(["curl", "-4", "-s", "-m", "20", f"https://api.telegram.org/bot{env['TOKEN']}/sendMessage",
                        "--data-urlencode", f"chat_id={env['CHAT']}", "--data-urlencode", f"text={text[:3500]}"],
                       capture_output=True, timeout=30)
    except Exception as e:
        print("tg fail", e, file=sys.stderr)


class Heads:
    def __init__(self, a):
        self.a = a
        self.heads = Out(os.path.join(a.out, "heads.jsonl.gz"))
        self.order = Out(os.path.join(a.out, "order.jsonl.gz")) if a.body else None
        self.first = {}            # n → (rx, tsMs)
        self.last_ts = None        # (n, tsMs) — для провайдера без timestampMs (tenderly)
        self.stats = {"reconnect": {}, "body_fail": 0}
        self.body_q = asyncio.Queue()

    async def sub(self, prov, url):
        while True:
            try:
                async with websockets.connect(url, open_timeout=10, max_size=2 ** 24, ping_interval=20) as w:
                    await w.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_subscribe", "params": ["newHeads"]}))
                    json.loads(await asyncio.wait_for(w.recv(), 10))
                    async for raw in w:
                        rx = now_ms()
                        h = json.loads(raw)["params"]["result"]
                        n = int(h["number"], 16)
                        ts = int(h["timestampMs"], 16) if h.get("timestampMs") else None
                        self.heads.w({"p": prov, "n": n, "ts": ts, "rx": round(rx, 2), "h": h["hash"][:12]})
                        if ts:
                            self.last_ts = (n, ts)
                        if n not in self.first:
                            self.first[n] = (rx, ts)
                            if self.order is not None:
                                self.body_q.put_nowait(n)
                            if len(self.first) > 5000:
                                for k in sorted(self.first)[:1000]:
                                    del self.first[k]
            except Exception as e:
                self.stats["reconnect"][prov] = self.stats["reconnect"].get(prov, 0) + 1
                print(f"{prov} reconnect: {type(e).__name__} {str(e)[:120]}", file=sys.stderr)
                await asyncio.sleep(1)

    def poll_http(self, stop):
        name, host, period = HTTP_POLL
        conn, last, n429 = None, None, 0
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []})
        while not stop.is_set():
            t0 = time.monotonic()
            try:
                if conn is None:
                    conn = http.client.HTTPSConnection(host, timeout=5)
                s = now_ms()
                conn.request("POST", "/", body, UA)
                r = conn.getresponse()
                data = r.read()
                rx = now_ms()
                if r.status == 429:
                    n429 += 1
                    self.heads.w({"p": name, "e": 429, "rx": round(rx, 2)})
                    time.sleep(1)
                    continue
                n = int(json.loads(data)["result"], 16)
                if last is None or n > last:
                    for k in range(n if last is None else last + 1, n + 1):
                        self.heads.w({"p": name, "n": k, "rx": round(rx, 2), "rtt": round(rx - s, 1), "jump": n - (last or n)})
                    last = n
            except Exception as e:
                conn = None
                print(f"{name} err {type(e).__name__} {str(e)[:80]}", file=sys.stderr)
                time.sleep(0.5)
            time.sleep(max(0.0, period - (time.monotonic() - t0)))

    async def body(self):
        """Тело блока по WS: время готовности относительно первого заголовка; состав для порядка по tip."""
        rid = 10
        while True:
            try:
                async with websockets.connect(WS[BODY_WS], open_timeout=10, max_size=2 ** 26, ping_interval=20) as w:
                    while True:
                        n = await self.body_q.get()
                        rx_head, ts = self.first.get(n, (None, None))
                        for attempt in range(12):
                            rid += 1
                            s = now_ms()
                            await w.send(json.dumps({"jsonrpc": "2.0", "id": rid, "method": "eth_getBlockByNumber",
                                                     "params": [hex(n), True]}))
                            while True:
                                r = json.loads(await asyncio.wait_for(w.recv(), 10))
                                if r.get("id") == rid:
                                    break
                            b = r.get("result")
                            if b:
                                break
                            await asyncio.sleep(0.05)
                        rx = now_ms()
                        if not b:
                            self.stats["body_fail"] += 1
                            continue
                        bf = int(b["baseFeePerGas"], 16)
                        txs, dep = [], 0
                        for t in b["transactions"]:
                            ty = int(t["type"], 16)
                            if ty == 0x7e:
                                dep += 1
                                continue
                            if t.get("maxPriorityFeePerGas"):
                                tip = min(int(t["maxPriorityFeePerGas"], 16), int(t["maxFeePerGas"], 16) - bf)
                            else:
                                tip = int(t["gasPrice"], 16) - bf
                            txs.append([ty, t["from"][2:12], (t.get("to") or "0x")[2:12], int(t["nonce"], 16), tip,
                                        int(t["gas"], 16)])
                        tsb = int(b["timestampMs"], 16) if b.get("timestampMs") else ts
                        self.order.w({"n": n, "ts": tsb, "bf": bf, "gl": int(b["gasLimit"], 16), "gu": int(b["gasUsed"], 16),
                                      "dep": dep, "tx": txs, "rxh": round(rx_head, 2) if rx_head else None,
                                      "rxb": round(rx, 2), "rq": round(rx - s, 1), "att": attempt})
            except Exception as e:
                self.stats["reconnect"]["body"] = self.stats["reconnect"].get("body", 0) + 1
                print(f"body reconnect: {type(e).__name__} {str(e)[:120]}", file=sys.stderr)
                await asyncio.sleep(1)


class Logs:
    def __init__(self, a):
        self.out = Out(os.path.join(a.out, "logs_blocks.jsonl.gz"))
        self.agg = {}              # (prov, n) → [first_rx, last_rx, cnt, removed]
        self.stats = {"reconnect": {}}

    async def sub(self, prov, url):
        while True:
            try:
                async with websockets.connect(url, open_timeout=10, max_size=2 ** 24, ping_interval=20) as w:
                    await w.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_subscribe", "params": ["logs", {}]}))
                    json.loads(await asyncio.wait_for(w.recv(), 10))
                    async for raw in w:
                        rx = now_ms()
                        m = RE_BN.search(raw)
                        if not m:
                            continue
                        k = (prov, int(m.group(1), 16))
                        e = self.agg.get(k)
                        if e is None:
                            self.agg[k] = [rx, rx, 1, int('"removed":true' in raw)]
                        else:
                            e[1] = rx
                            e[2] += 1
                            e[3] += '"removed":true' in raw
            except Exception as e:
                self.stats["reconnect"][prov] = self.stats["reconnect"].get(prov, 0) + 1
                print(f"{prov} logs reconnect: {type(e).__name__} {str(e)[:120]}", file=sys.stderr)
                await asyncio.sleep(1)

    async def flusher(self):
        while True:
            await asyncio.sleep(5)
            self.flush(older_ms=10_000)

    def flush(self, older_ms=0):
        cut = now_ms() - older_ms
        for k in [k for k, e in self.agg.items() if e[1] < cut]:
            f, l, c, r = self.agg.pop(k)
            self.out.w({"p": k[0], "n": k[1], "rx0": round(f, 2), "rx1": round(l, 2), "c": c, "rm": r})


async def clock_task(out):
    while True:
        out.w({"t": round(now_ms()), "off_s": clock_offset()})
        await asyncio.sleep(600)


async def main(a):
    os.makedirs(a.out, exist_ok=True)
    meta = {"server": a.server, "mode": a.mode, "start": time.strftime("%FT%TZ", time.gmtime()), "hours": a.hours,
            "body": a.body, "ws": WS, "http_poll": HTTP_POLL}
    json.dump(meta, open(os.path.join(a.out, f"meta_{a.mode}.json"), "w"), indent=1)
    clock = Out(os.path.join(a.out, f"clock_{a.mode}.jsonl.gz"))
    tasks = [asyncio.create_task(clock_task(clock))]
    stop = threading.Event()
    if a.mode == "heads":
        h = Heads(a)
        tasks += [asyncio.create_task(h.sub(p, u)) for p, u in WS.items()]
        if a.body:
            tasks.append(asyncio.create_task(h.body()))
        th = threading.Thread(target=h.poll_http, args=(stop,), daemon=True)
        th.start()
        obj = h
    else:
        lg = Logs(a)
        tasks += [asyncio.create_task(lg.sub(p, u)) for p, u in WS.items()]
        tasks.append(asyncio.create_task(lg.flusher()))
        obj = lg
    t_end = time.time() + a.hours * 3600
    t_interim = time.time() + a.interim_min * 60 if a.interim_min else None
    while time.time() < t_end:
        await asyncio.sleep(5)
        if t_interim and time.time() >= t_interim:
            t_interim = None
            if a.mode == "heads":
                h.heads.f.flush()
                if h.order:
                    h.order.f.flush()
                rep = subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "c3_report.py"),
                                      a.out], capture_output=True, text=True, timeout=600)
                send_tg(f"🔬 [c3] {a.server} промежуточный (+{a.interim_min} мин)\n{rep.stdout or rep.stderr}")
    stop.set()
    for t in tasks:
        t.cancel()
    if a.mode == "heads":
        h.heads.close()
        if h.order:
            h.order.close()
    else:
        lg.flush()
        lg.out.close()
    clock.close()
    json.dump(obj.stats, open(os.path.join(a.out, f"stats_{a.mode}.json"), "w"), indent=1)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["heads", "logs"])
    ap.add_argument("--out", required=True)
    ap.add_argument("--server", required=True)
    ap.add_argument("--hours", type=float, default=6)
    ap.add_argument("--body", action="store_true")
    ap.add_argument("--interim-min", type=int, default=60)
    asyncio.run(main(ap.parse_args()))
