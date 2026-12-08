"""FBLAT (18.10): когда к нам приходит кадр флешблока относительно времени блока.

Своё соединение с wss://mainnet.flashblocks.base.org/ws (как у движка), на каждый кадр:
t_recv (сразу после recv), блок, индекс, размер, время brotli+json, число tx; у кадра index 0 —
base.timestamp блока (ts(N), сборка блока N идёт в [ts(N)−2; ts(N)]). Плюс хэши tx с селекторами
transmit/forward/metacall Atlas → сверка с журналом движка (на сколько позже кадра движок их увидел);
для кадра с метаколом Atlas и двух следующих — все tx по порядку: бэкранеры в том же кадре или в следующем.

Запуск на хосте le-base:  venv/bin/python scripts/fb_frame_latency_probe.py <секунд> <out.jsonl>
"""
from __future__ import annotations

import json
import sys
import time

import brotli
from eth_utils import keccak
from websockets.sync.client import connect

URL = "wss://mainnet.flashblocks.base.org/ws"
SELS = ("6fadcf72", "b1dc65a4", "4317ca01")      # forward, OCR2 transmit, Atlas metacall


def main(dur: float, out: str) -> None:
    end = time.time() + dur
    n = 0
    tail = 0                                          # кадров после метакола Atlas — пишем все tx
    with open(out, "w") as f, connect(URL, open_timeout=8.0, max_size=2 ** 25) as ws:
        while time.time() < end:
            raw = ws.recv(timeout=10.0)
            t_recv = time.time()
            p0 = time.perf_counter()
            if isinstance(raw, (bytes, bytearray)):
                size = len(raw)
                raw = brotli.decompress(raw)
            else:
                size = len(raw)
            p1 = time.perf_counter()
            msg = json.loads(raw)
            p2 = time.perf_counter()
            txs = (msg.get("diff") or {}).get("transactions") or []
            hits = []
            meta = False
            for tx in txs:
                if isinstance(tx, str) and any(s in tx for s in SELS):
                    hits.append("0x" + keccak(hexstr=tx).hex()[:10])
                    meta = meta or "4317ca01" in tx
            tail = 3 if meta else max(0, tail - 1)
            allh = ["0x" + keccak(hexstr=tx).hex()[:10] for tx in txs if isinstance(tx, str)] if tail else None
            p3 = time.perf_counter()
            base = msg.get("base") or {}
            rec = {"t": t_recv, "blk": int((msg.get("metadata") or {}).get("block_number") or 0),
                   "idx": int(msg.get("index", -1)), "size": size, "ntx": len(txs),
                   "decomp_ms": (p1 - p0) * 1e3, "json_ms": (p2 - p1) * 1e3, "scan_ms": (p3 - p2) * 1e3,
                   "hits": hits}
            if allh is not None:
                rec["all"] = allh                       # кадр с метаколом Atlas и 2 следующих: порядок tx
            if base.get("timestamp"):
                rec["ts"] = int(base["timestamp"], 16) if isinstance(base["timestamp"], str) else int(base["timestamp"])
            f.write(json.dumps(rec) + "\n")
            n += 1
    print(f"frames={n} → {out}")


if __name__ == "__main__":
    main(float(sys.argv[1]), sys.argv[2])
