"""FP (30.10): быстрый путь кадра флешблока вне процесса движка — шаг 1, тень.

Разбор скорости SP1: tx, ушедшая после приёма кадра k, ложится в k+2 при любой задержке 0–175 мс — решает
момент, когда мы ВИДИМ кадр. Поток кадров движка живёт среди ~200 потоков: на событиях (раунд, подпись,
разлок) он ждёт GIL до того, как поставит себе время приёма (recv→seen разлока p90 41 мс — видимая часть;
выбросы приёма до 596 мс против ровного независимого приёмника). Сколько движок теряет на самом деле,
изнутри не измерить.

Здесь — отдельный процесс (systemd le-base-fast), один поток: своё соединение с потоком кадров, поиск
metacall Atlas / transmit в сырых tx, время приёма и обнаружения. Тень: ничего не отправляет, пишет
data/probes/fastpath_shadow.jsonl (по событию) и строку `[FASTPATH] 60s` в свой журнал. Сравнение с движком
по хэшу tx — scripts/fastpath_compare.py. Шаг 2 (если потеря существенна): движок отдаёт сюда подписанные
выстрелы, отправка — отсюда в момент обнаружения.

  venv/bin/python -m services.fastpath
"""
from __future__ import annotations

import json
import os
import sys
import time

URL = os.getenv("FLASHBLOCKS_DOORBELL_URL", "wss://mainnet.flashblocks.base.org/ws")
OUT = os.getenv("FASTPATH_SHADOW_OUT", "data/probes/fastpath_shadow.jsonl")
_SEL = {"4317ca01": "metacall", "6fadcf72": "forward", "b1dc65a4": "transmit"}


def _q(xs: list, p: float) -> float:
    if not xs:
        return -1.0
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * p))]


def run() -> None:
    import brotli
    from eth_utils import keccak
    from websockets.sync.client import connect

    os.makedirs(os.path.dirname(OUT) or ".", exist_ok=True)
    f = open(OUT, "a", buffering=1)
    win = {"n": 0, "hits": 0, "detect": [], "since": time.time()}
    while True:
        try:
            with connect(URL, open_timeout=8.0, max_size=2 ** 25) as ws:
                print(f"[FASTPATH] connected {URL} (shadow)", flush=True)
                while True:
                    raw = ws.recv(timeout=10.0)
                    t_recv = time.time()
                    if isinstance(raw, (bytes, bytearray)):
                        raw = brotli.decompress(raw)
                    text = raw if isinstance(raw, str) else raw.decode()
                    win["n"] += 1
                    # дёшево: кадр без селекторов — ни json, ни keccak
                    if not any(s in text for s in _SEL):
                        _report(win)
                        continue
                    msg = json.loads(text)
                    blk = int((msg.get("metadata") or {}).get("block_number") or 0)
                    idx = int(msg.get("index", -1))
                    for tx in (msg.get("diff") or {}).get("transactions") or []:
                        if not isinstance(tx, str):
                            continue
                        kind = next((k for s, k in _SEL.items() if s in tx), None)
                        if kind is None:
                            continue
                        t_det = time.time()
                        h = "0x" + keccak(hexstr=tx).hex()
                        win["hits"] += 1
                        win["detect"].append((t_det - t_recv) * 1000)
                        f.write(json.dumps({"h": h, "kind": kind, "blk": blk, "idx": idx,
                                            "t_recv": t_recv, "t_det": t_det}) + "\n")
                    _report(win)
        except Exception as e:
            print(f"[FASTPATH] stream error: {type(e).__name__}: {str(e)[:120]} — reconnect in 1s", flush=True)
            time.sleep(1.0)


def _report(win: dict) -> None:
    now = time.time()
    if now - win["since"] < 60:
        return
    d = win["detect"]
    print(f"[FASTPATH] 60s: frames={win['n']} hits={win['hits']} recv→detect p50={_q(d, .5):.2f} "
          f"p90={_q(d, .9):.2f} max={max(d) if d else -1:.2f}ms (shadow)", flush=True)
    win.update(n=0, hits=0, detect=[], since=now)


if __name__ == "__main__":
    sys.exit(run())
