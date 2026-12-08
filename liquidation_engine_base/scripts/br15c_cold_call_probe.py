"""BR15c-cold (ревизия RPC 08.10 §5.3 п.3): первый вызов выделенного узла после простоя.

Выделенный узел confirm спрашивают только в каскад; между каскадами — часы тишины. Вопрос: чего стоит первый
confirm после простоя — переиспользование keepalive-соединения (если узел его не закрыл), разрыв + повтор
(GetBlock в BR15c-state: RemoteDisconnected за 5–40 мс) или новое TLS-рукопожатие.

На каждом узле — свой поток и своя постоянная сессия (как у движка). Для каждой паузы из `--idles` (мин):
    пауза → `after_idle` (тот же сокет) → сразу `warm` (база) → `fresh` (новая сессия: DNS+TCP+TLS).
Если `after_idle` упал на разрыве — `retry` на новой сессии (цена повтора = after_idle.ms + retry.ms).
Вызов — eth_blockNumber (цена соединения, не исполнения). Только чтение, $0.

    prod_probe_run.sh br15c_cold probes/bin/br15c_cold_call_probe.py probes/bin/br15c_cold_report.py \\
        --raw-env Ankr=RPC_ANKR,GetBlock=RPC_GETBLOCK        (PROBE_NICE=0 — замер задержки)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time

sys.path.insert(0, ".")
import requests  # noqa: E402

import config  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--out", required=True)
ap.add_argument("--idles", default="0.5,1,2,5,10,15,20", help="паузы, мин (по порядку)")
ap.add_argument("--timeout", type=float, default=3.0)
ap.add_argument("--raw-env", default="", help="Имя=ПЕРЕМЕННАЯ,... — URL прямо из .env, мимо карантина config")
A = ap.parse_args()
IDLES = [float(x) for x in A.idles.split(",")]

NODES: list = []
for _n, _attr in [("publicnode", "RPC_PUBLICNODE"), ("blastapi", "RPC_BLASTAPI"), ("dRPC-key", "RPC_DRPC_KEY")]:
    _u = getattr(config, _attr, "")
    if _u:
        NODES.append((_n, _u))
for _chunk in [c for c in A.raw_env.split(",") if "=" in c]:
    _n, _v = (x.strip() for x in _chunk.split("=", 1))
    _u = (os.getenv(_v, "") or "").strip().split()[0] if (os.getenv(_v, "") or "").strip() else ""
    if _u.startswith("http") and all(_u != x[1] for x in NODES):
        NODES.append((_n, _u))

_lock = threading.Lock()
_fh = open(A.out, "a", buffering=1)


def emit(row: dict) -> None:
    with _lock:
        _fh.write(json.dumps(row, separators=(",", ":")) + "\n")


def call(sess: requests.Session, url: str) -> tuple:
    t0 = time.perf_counter()
    try:
        r = sess.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []},
                      timeout=A.timeout)
        ms = (time.perf_counter() - t0) * 1000
        if r.status_code != 200:
            return ms, f"http {r.status_code}"
        j = r.json()
        return ms, (None if "result" in j else f"rpc {str(j.get('error'))[:60]}")
    except Exception as e:
        return (time.perf_counter() - t0) * 1000, f"{type(e).__name__}:{str(e)[:60]}"


def run_node(name: str, url: str) -> None:
    sess = requests.Session()
    call(sess, url)                                   # открыть соединение
    for idle in IDLES:
        time.sleep(idle * 60)
        for kind in ("after_idle", "warm"):
            ms, err = call(sess, url)
            emit({"k": "ans", "node": name, "idle": idle, "kind": kind, "ms": round(ms, 1), "err": err})
            if kind == "after_idle" and err:
                sess = requests.Session()
                ms2, err2 = call(sess, url)
                emit({"k": "ans", "node": name, "idle": idle, "kind": "retry", "ms": round(ms2, 1), "err": err2})
        fs = requests.Session()
        ms, err = call(fs, url)
        fs.close()
        emit({"k": "ans", "node": name, "idle": idle, "kind": "fresh", "ms": round(ms, 1), "err": err})


def main() -> None:
    emit({"k": "start", "t": time.time(), "nodes": [n for n, _ in NODES], "idles": IDLES})
    print(f"[BR15c-cold] nodes={[n for n, _ in NODES]} idles={IDLES} ≈{sum(IDLES):.0f} мин")
    th = [threading.Thread(target=run_node, args=nu, daemon=True) for nu in NODES]
    for t in th:
        t.start()
    for t in th:
        t.join()
    print("[BR15c-cold] done")


if __name__ == "__main__":
    main()
