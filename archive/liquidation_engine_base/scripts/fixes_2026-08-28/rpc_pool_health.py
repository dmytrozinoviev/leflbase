"""P3 (fixplan 2026-08-28): живой статус каждого провайдера RPC-пулов.

Повод: за 3 часа 28.08 ≈950 ошибок пула, из них **402 Payment Required** у GetBlock (58)
и BlockPI (24) — то есть квоты выбраны, а пул продолжал в них ходить и ждать слот.
Скрипт отвечает на «кого чинить/выкидывать»: по одному eth_blockNumber на провайдера,
печатается ИМЯ и статус — URL с ключом не печатается никогда.
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import requests

import config
from services.rpc_protocol_pool import _PROVIDER_DEFS as PROTO_DEFS

EXTRA = [
    ("RPC_WARM",     config.RPC_WARM),
    ("RPC_NATIVE",   config.RPC_NATIVE),
    ("RPC_RECEIPT (Alchemy — НЕ дёргаем)", ""),
]

PAYLOAD = {"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}


def probe(name: str, url: str) -> None:
    if not url:
        print(f"  {name:16} —  не задан")
        return
    host = url.split("//")[-1].split("/")[0]
    t0 = time.time()
    try:
        r = requests.post(url, json=PAYLOAD, timeout=10,
                          headers={"Content-Type": "application/json"})
        dt = (time.time() - t0) * 1000
        body = ""
        try:
            j = r.json()
            body = ("blk=" + str(int(j["result"], 16))) if "result" in j else str(j.get("error"))[:70]
        except Exception:
            body = r.text[:70]
        flag = "  ✅" if r.status_code == 200 and "blk=" in body else "  🔴"
        print(f"{flag} {name:16} {r.status_code}  {dt:6.0f}ms  {host:38} {body}")
    except Exception as e:
        print(f"  🔴 {name:16} ERR   {'':8} {host:38} {type(e).__name__}: {str(e)[:60]}")


def main():
    print("== rpc_protocol_pool (порядок = приоритет) ==")
    for name, url in PROTO_DEFS:
        probe(name, url)
    print("\n== прочие роли ==")
    for name, url in EXTRA:
        probe(name, url)


if __name__ == "__main__":
    main()
