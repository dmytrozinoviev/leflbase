"""SP1 (30.10): от прихода кадра флешблока до попадания нашей tx — где граница и какой вход быстрее.

Разбор 18:53 (cbBTC, блок 53298519): разлок во кадре 7 (принят 04.335), наши выстрелы ушли через 49–117 мс
после него и легли в кадр 10; 0x20f6 — в кадр 9. Неизвестно главное: сколько мс после приёма кадра k
есть, чтобы tx попала в k+1 (k+2), и отличается ли вход (секвенсер / preconf / балансировщик).

Пробник: свой поток кадров (как движок), на кадр — через задержку d ∈ DELAYS отправка перевода самому
себе (кошелёк владельца PRIVATE_KEY, 21000 газа, tip TIP_GWEI) на вход по кругу ENDPOINTS по тёплому
HTTPS keep-alive (как seq_sender). Потом ищем хэш в кадрах: в какой кадр легла (сколько кадров после
кадра-триггера) и когда этот кадр пришёл. Итог — таблица вход × задержка → кадров после, ack мс; TG.

  venv/bin/python scripts/sp1_inclusion_probe.py <число tx> <out.jsonl>
"""
from __future__ import annotations

import http.client
import json
import os
import queue
import random
import sys
import threading
import time
from urllib.parse import urlsplit

import brotli
from dotenv import load_dotenv
from eth_account import Account
from eth_utils import keccak
from websockets.sync.client import connect

load_dotenv("/opt/le-base/.env")
URL_FB = "wss://mainnet.flashblocks.base.org/ws"
ENDPOINTS = ["https://mainnet-sequencer.base.org", "https://mainnet-preconf.base.org", "https://mainnet.base.org"]
DELAYS = [0, 25, 50, 75, 100, 125, 150, 175]
TIP_GWEI = 0.002
CHAIN_ID = 8453

frames: list = []                 # (t_recv, blk, idx, set(hash))
frames_lock = threading.Lock()
trigger = queue.Queue()


class Conn:
    def __init__(self, url: str):
        u = urlsplit(url)
        self.host, self.path = u.hostname, u.path or "/"
        self.c = None

    def post(self, body: bytes) -> tuple[float, str]:
        for attempt in range(2):
            try:
                if self.c is None:
                    self.c = http.client.HTTPSConnection(self.host, timeout=5)
                    self.c.connect()
                t0 = time.time()
                self.c.request("POST", self.path, body, {"Content-Type": "application/json"})
                r = self.c.getresponse().read().decode()
                return (time.time() - t0) * 1000, r
            except Exception:
                self.c = None
        return -1.0, "error"


def rpc(conn: Conn, method: str, params: list):
    _, r = conn.post(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode())
    return json.loads(r).get("result")


def ws_loop(stop: threading.Event) -> None:
    with connect(URL_FB, open_timeout=8.0, max_size=2 ** 25) as ws:
        while not stop.is_set():
            raw = ws.recv(timeout=10.0)
            t = time.time()
            if isinstance(raw, (bytes, bytearray)):
                raw = brotli.decompress(raw)
            m = json.loads(raw)
            txs = (m.get("diff") or {}).get("transactions") or []
            hs = {"0x" + keccak(hexstr=x).hex() for x in txs if isinstance(x, str)}
            blk = int((m.get("metadata") or {}).get("block_number") or 0)
            with frames_lock:
                frames.append((t, blk, int(m.get("index", -1)), hs))
            trigger.put((t, blk, int(m.get("index", -1))))


def main(n: int, out: str) -> None:
    pk = os.environ["PRIVATE_KEY"]
    acct = Account.from_key(pk)
    conns = {u: Conn(u) for u in ENDPOINTS}
    for c in conns.values():                     # тёплые соединения
        rpc(c, "eth_chainId", [])
    reader = Conn("https://base-rpc.publicnode.com")
    nonce = int(rpc(reader, "eth_getTransactionCount", [acct.address, "pending"]), 16)
    base = int(rpc(reader, "eth_gasPrice", []), 16)
    stop = threading.Event()
    threading.Thread(target=ws_loop, args=(stop,), daemon=True).start()
    sent = []
    plan = [(ENDPOINTS[i % len(ENDPOINTS)], DELAYS[(i // len(ENDPOINTS)) % len(DELAYS)]) for i in range(n)]
    random.shuffle(plan)
    i = 0
    last_send = 0.0
    while i < n:
        t_frame, blk, idx = trigger.get(timeout=10)
        if time.time() - t_frame > 0.02 or time.time() - last_send < 0.9:
            continue                             # кадр из очереди устарел / не чаще ~1 tx/с
        ep, d = plan[i]
        while time.time() < t_frame + d / 1000.0:
            time.sleep(0.001)
        tx = {"to": acct.address, "value": 0, "gas": 21000, "nonce": nonce, "chainId": CHAIN_ID, "type": 2,
              "maxPriorityFeePerGas": int(TIP_GWEI * 1e9), "maxFeePerGas": base * 3 + int(TIP_GWEI * 1e9)}
        raw = acct.sign_transaction(tx).raw_transaction
        h = "0x" + keccak(raw).hex()
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_sendRawTransaction",
                           "params": ["0x" + bytes(raw).hex()]}).encode()
        t_send = time.time()
        ack_ms, resp = conns[ep].post(body)
        ok = '"result"' in resp
        sent.append({"h": h, "ep": ep, "d": d, "t_frame": t_frame, "blk": blk, "idx": idx, "t_send": t_send,
                     "ack_ms": ack_ms, "ok": ok, "resp": resp[:120] if not ok else ""})
        if ok:
            nonce += 1
            i += 1
        last_send = time.time()
    time.sleep(6)
    stop.set()
    with frames_lock:
        fr = list(frames)
    order = {(b, ix): k for k, (_t, b, ix, _h) in enumerate(fr)}
    rows = []
    for s in sent:
        land = next(((t, b, ix) for t, b, ix, hs in fr if s["h"] in hs), None)
        k0 = order.get((s["blk"], s["idx"]))
        r = dict(s)
        if land and k0 is not None:
            r.update(land_blk=land[1], land_idx=land[2], frames_after=order[(land[1], land[2])] - k0,
                     land_recv_ms=(land[0] - s["t_send"]) * 1000, send_off_ms=(s["t_send"] - s["t_frame"]) * 1000)
        rows.append(r)
    with open(out, "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    report(rows, out)


def report(rows: list, out: str) -> None:
    from collections import defaultdict
    agg = defaultdict(list)
    for r in rows:
        if r.get("frames_after") is not None:
            agg[(r["ep"].split("//")[1].split(".")[0], r["d"])].append(r)
    lines = ["SP1 вход × задержка после кадра → кадров после триггера (медиана, разброс), ack p50 мс"]
    for (ep, d), rs in sorted(agg.items()):
        fa = sorted(x["frames_after"] for x in rs)
        ack = sorted(x["ack_ms"] for x in rs)
        lines.append(f"  {ep:22s} d={d:3d}ms n={len(rs):2d} frames_after med={fa[len(fa)//2]} "
                     f"[{fa[0]}..{fa[-1]}] dist={dict((v, fa.count(v)) for v in sorted(set(fa)))} ack={ack[len(ack)//2]:.0f}")
    miss = sum(1 for r in rows if r.get("frames_after") is None)
    lines.append(f"  не найдено в кадрах: {miss}/{len(rows)} | {out}")
    txt = "\n".join(lines)
    print(txt)
    try:
        sys.path.insert(0, "/opt/le-base")
        import requests
        tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
        if tok and chat:
            requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                          data={"chat_id": chat, "text": txt[:3900]}, timeout=10)
    except Exception:
        pass


if __name__ == "__main__":
    main(int(sys.argv[1]), sys.argv[2])
