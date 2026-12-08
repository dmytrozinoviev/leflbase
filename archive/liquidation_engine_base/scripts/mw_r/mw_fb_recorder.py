#!/usr/bin/env python3
"""MW-R3b (12.10.2026): живой регистратор флешблоков Base — чтобы знать, в каком флешблоке (200 мс) пришла любая tx.

По истории номер флешблока не восстановить (в запечатанном блоке границ нет). Публичный поток
wss://mainnet.flashblocks.base.org/ws (без ключа, кадры brotli-JSON: payload_id, index, diff.transactions, metadata.block_number)
даёт порядок: запечатанный блок = конкатенация diff.transactions флешблоков 0..k. Пишем на блок:
  {"b": N, "fb": [[index, cum_tx_после_флешблока, t_прихода_мс_unix, первые 8 знаков хэша первой tx флешблока], ...]}
→ флешблок любой tx = первый k, где её transactionIndex < cum_k. Хэш первой tx — сверка с запечатанным блоком (реорги /
выброшенные хвостовые флешблоки). Время прихода — на Hetzner (Германия), абсолютное смещено, относительное внутри блока годно.

    python mw_fb_recorder.py <out.jsonl> <секунд>
"""
import asyncio
import json
import sys
import time

import brotli
import websockets
from eth_utils import keccak

OUT, DUR = sys.argv[1], float(sys.argv[2])
URL = "wss://mainnet.flashblocks.base.org/ws"
t_end = time.time() + DUR
stats = {"frames": 0, "blocks": 0, "reconnects": 0, "gaps": 0}
cur = {"b": None, "fb": [], "cum": 0}


def flush(fh):
    if cur["b"] is not None:
        fh.write(json.dumps({"b": cur["b"], "fb": cur["fb"]}, separators=(",", ":")) + "\n")
        stats["blocks"] += 1


async def run():
    fh = open(OUT, "a", buffering=1)
    last_b = None
    while time.time() < t_end:
        try:
            async with websockets.connect(URL, max_size=2 ** 26, ping_interval=20,
                                          additional_headers={"User-Agent": "Mozilla/5.0"}) as ws:
                while time.time() < t_end:
                    raw = await asyncio.wait_for(ws.recv(), 30)
                    t = int(time.time() * 1000)
                    d = json.loads(brotli.decompress(raw) if isinstance(raw, bytes) else raw)
                    stats["frames"] += 1
                    b = int(d["metadata"]["block_number"])
                    idx = int(d["index"])
                    txs = d.get("diff", {}).get("transactions", [])
                    if b != cur["b"]:
                        flush(fh)
                        if last_b is not None and b != last_b + 1:
                            stats["gaps"] += 1
                        last_b = b
                        cur.update(b=b, fb=[], cum=0)
                    cur["cum"] += len(txs)
                    h0 = keccak(bytes.fromhex(txs[0][2:])).hex()[:8] if txs else ""
                    cur["fb"].append([idx, cur["cum"], t, h0])
                    if stats["frames"] % 50000 == 0:
                        print(f"[fb] {stats}", file=sys.stderr, flush=True)
        except Exception as e:                          # noqa: BLE001
            stats["reconnects"] += 1
            print(f"[fb] переподключение: {str(e)[:100]}", file=sys.stderr, flush=True)
            await asyncio.sleep(2)
    flush(fh)
    fh.close()


asyncio.run(run())
print(f"регистратор флешблоков: {DUR / 3600:.0f} ч, кадров {stats['frames']}, блоков {stats['blocks']}, "
      f"разрывов последовательности {stats['gaps']}, переподключений {stats['reconnects']} → {OUT}")
