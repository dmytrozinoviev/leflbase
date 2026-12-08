#!/usr/bin/env python3
"""R2 W1 С6 — запись потока флешблоков Base mainnet до Denim (05.11.2026 18:00 UTC): база «до» для бэкранеров.

После Denim флешблоков не будет, поэтому «в каком флешблоке встаёт бэкран относительно цели» можно записать только сейчас.
Сырые tx не храним: на кадр — строка [блок, index, число tx в кадре, gas_used кадра, время приёма мс, payload_id[:10]].
Кадры одного блока идут подряд и дописывают tx в конец, значит номер флешблока любой tx = по её transactionIndex и
накопленным числам tx (c6_profile.py сверяет сумму с квитанциями блока; неполные блоки отбрасывает).

Файлы — по часам UTC `<out>/fb_YYYYmmdd_HH.jsonl`, закрытый час сжимается в .gz. В stderr — строка раз в 10 мин.

    python c6_fb.py --out ~/research/data/w1_c6/fb --until 1793905200
"""
import argparse
import asyncio
import faulthandler
import gzip
import json
import os
import shutil
import signal
import sys
import time

import brotli
import websockets

WS = "wss://mainnet.flashblocks.base.org/ws"


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, file=sys.stderr, flush=True)


class Hourly:
    def __init__(self, out):
        self.out, self.key, self.fo = out, None, None

    def w(self, row):
        key = time.strftime("%Y%m%d_%H", time.gmtime())
        if key != self.key:
            self.close()
            self.key = key
            self.fo = open(f"{self.out}/fb_{key}.jsonl", "a", buffering=1)   # построчно: файл виден по ходу
        self.fo.write(json.dumps(row, separators=(",", ":")) + "\n")

    def close(self):
        if self.fo is None:
            return
        self.fo.close()
        fn = self.fo.name
        with open(fn, "rb") as fi, gzip.open(fn + ".gz", "wb") as fz:
            shutil.copyfileobj(fi, fz)
        os.remove(fn)
        self.fo = None


async def run(out, until):
    w = Hourly(out)
    st = {"frames": 0, "blocks": 0, "reconnects": 0, "bad": 0}
    last_log, last_b = time.time(), 0
    try:
        while time.time() < until:
            try:
                async with websockets.connect(WS, max_size=None, ping_interval=20, open_timeout=15) as ws:
                    while time.time() < until:
                        raw = await asyncio.wait_for(ws.recv(), timeout=10)   # кадр каждые ≈200 мс; тишина = мёртвый сокет
                        t_ms = int(time.time() * 1000)
                        try:
                            if isinstance(raw, (bytes, bytearray)):
                                raw = brotli.decompress(raw)
                            msg = json.loads(raw)
                            d = msg.get("diff") or {}
                            b = int((msg.get("metadata") or {}).get("block_number") or 0)
                            g = d.get("gas_used")
                            g = int(g, 16) if isinstance(g, str) else int(g or 0)
                            w.w([b, int(msg.get("index", -1)), len(d.get("transactions") or []), g, t_ms,
                                 str(msg.get("payload_id") or "")[:10]])
                        except Exception as e:                     # noqa: BLE001
                            st["bad"] += 1
                            if st["bad"] < 20:
                                log("кадр не разобран", type(e).__name__, str(e)[:120])
                            continue
                        st["frames"] += 1
                        if st["frames"] <= 2:
                            log("кадр", b, msg.get("index"), "tx", len(d.get("transactions") or []))
                        if b != last_b:
                            st["blocks"] += 1
                            last_b = b
                        if time.time() - last_log >= (60 if st["frames"] < 20000 else 600):
                            last_log = time.time()
                            log(f"кадров {st['frames']} блоков {st['blocks']} блок {b} переподключений {st['reconnects']} "
                                f"не разобрано {st['bad']}")
            except Exception as e:                                 # noqa: BLE001
                st["reconnects"] += 1
                log("сокет:", type(e).__name__, str(e)[:160])
                await asyncio.sleep(min(30, 2 * st["reconnects"]) if st["frames"] == 0 else 2)
    finally:
        w.close()
    print(f"флешблоки записаны: кадров {st['frames']}, блоков {st['blocks']}, переподключений {st['reconnects']}, "
          f"не разобрано {st['bad']}, последний блок {last_b}; каталог {out}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.expanduser("~/research/data/w1_c6/fb"))
    ap.add_argument("--until", type=int, default=1793905200, help="unix-время остановки (по умолч. 05.11 19:00 UTC)")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    faulthandler.register(signal.SIGUSR1)          # kill -USR1 <pid> → стек в stderr
    log("старт", WS, "до", time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(a.until)))
    asyncio.run(run(a.out, a.until))


if __name__ == "__main__":
    main()
