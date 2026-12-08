"""BR22 С1+С3 (30.10): независимый приём потока флешблоков рядом с движком — до Denim 05.11.

Отдельный процесс (свой GIL), то же соединение wss://mainnet.flashblocks.base.org/ws, что у потока звонка
движка. На каждый кадр — t_recv, блок, номер, число tx (base.timestamp у кадра 0). Для кадров-триггеров —
метакол Atlas (разлок Dual) и forward → агрегатор cbETH/AERO (transmit OCR2 без SVR) — и TAIL следующих
кадров пишется порядок tx (префиксы хэшей): из него разбор определяет кадр каждой ликвидации (тот же / k+1 /
k+2 …), а время приёма сравнивается со строками кадров движка (наш процесс опоздал или источник).
Переподключение при обрыве; только чтение.

  venv/bin/python3 scripts/br22_frames_probe.py --out probe.jsonl --until 2026-11-05T17:50
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime, timezone

import brotli
from eth_utils import keccak
from websockets.sync.client import connect

URL = "wss://mainnet.flashblocks.base.org/ws"
METACALL = "4317ca01"                               # Atlas metacall (разлок Dual)
FORWARD = "6fadcf72"                                # forward(target, data) keeper'а OCR2
TARGETS = {"71e021bc2e8a709b72ac7b6036e5b2bf30f263d0": "cbETH",   # CBETH/USD OCR2
           "fcddfb2294beba43987516371febb2e677eb403e": "AERO"}    # AERO/USD OCR2
TAIL = 3                                            # кадров после триггера с полным порядком tx


def _h(tx: str) -> str:
    return "0x" + keccak(hexstr=tx).hex().removeprefix("0x")[:16]


def _triggers(txs: list) -> list:
    out = []
    for tx in txs:
        if not isinstance(tx, str):
            continue
        low = tx.lower()
        if METACALL in low:
            out.append(["unlock", _h(tx)])
        elif FORWARD in low:
            for addr, asset in TARGETS.items():
                if addr in low:
                    out.append(["transmit:" + asset, _h(tx)])
    return out


def run(out: str, until: float) -> None:
    tail = 0
    with open(out, "a", buffering=1) as f:
        while time.time() < until:
            try:
                with connect(URL, open_timeout=8.0, max_size=2 ** 25) as ws:
                    f.write(json.dumps({"connect": time.time()}) + "\n")
                    while time.time() < until:
                        raw = ws.recv(timeout=10.0)
                        t_recv = time.time()
                        if isinstance(raw, (bytes, bytearray)):
                            raw = brotli.decompress(raw)
                        msg = json.loads(raw)
                        txs = (msg.get("diff") or {}).get("transactions") or []
                        trig = _triggers(txs)
                        tail = TAIL + 1 if trig else max(0, tail - 1)
                        rec = {"t": round(t_recv, 4),
                               "blk": int((msg.get("metadata") or {}).get("block_number") or 0),
                               "idx": int(msg.get("index", -1)), "ntx": len(txs)}
                        base = msg.get("base") or {}
                        if base.get("timestamp"):
                            v = base["timestamp"]
                            rec["ts"] = int(v, 16) if isinstance(v, str) else int(v)
                        if trig:
                            rec["trig"] = trig
                        if tail:
                            rec["all"] = [_h(tx) for tx in txs if isinstance(tx, str)]
                        f.write(json.dumps(rec, separators=(",", ":")) + "\n")
            except Exception as e:                  # обрыв/таймаут — переподключение, пробу не роняем
                f.write(json.dumps({"err": time.time(), "e": f"{type(e).__name__}: {str(e)[:120]}"}) + "\n")
                time.sleep(1.0)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--until", required=True, help="UTC, напр. 2026-11-05T17:50")
    a = ap.parse_args()
    run(a.out, datetime.fromisoformat(a.until).replace(tzinfo=timezone.utc).timestamp())
