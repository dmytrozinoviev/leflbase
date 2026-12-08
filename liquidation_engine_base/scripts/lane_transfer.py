"""Перевод ETH между полосами Morpho (ключи MORPHO_OPERATOR_KEY_N в .env). Запуск на проде при ОСТАНОВЛЕННОМ le-base:
у полос стоят условные tx (nonce занят до истечения ≤15 с) — скрипт ждёт, пока pending-nonce = latest.

  python3 scripts/lane_transfer.py <from> <to> <eth> [--keep 0.02]          # план
  python3 scripts/lane_transfer.py <from> <to> <eth> --go                   # отправка
"""
from __future__ import annotations

import argparse
import sys
import time

import requests
from eth_account import Account
from web3 import Web3

R = "https://mainnet.base.org"
SEQ = "https://mainnet-sequencer.base.org"


def rpc(m, p, u=R):
    r = requests.post(u, json={"jsonrpc": "2.0", "id": 1, "method": m, "params": p}, timeout=15).json()
    if "error" in r:
        raise SystemExit(f"{m}: {r['error']}")
    return r["result"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("dst")
    ap.add_argument("eth", type=float)
    ap.add_argument("--keep", type=float, default=0.02, help="минимум ETH, остающийся на полосе-источнике")
    ap.add_argument("--env", default="/opt/le-base/.env")
    ap.add_argument("--wait", type=float, default=40.0, help="ждать освобождения nonce, с")
    ap.add_argument("--go", action="store_true")
    a = ap.parse_args()
    src, dst = Web3.to_checksum_address(a.src), Web3.to_checksum_address(a.dst)
    acct = None
    for line in open(a.env):
        if line.startswith("MORPHO_OPERATOR_KEY_"):
            k = line.split("=", 1)[1].split()[0].strip()
            try:
                x = Account.from_key(k)
            except Exception:
                continue
            if x.address == src:
                acct = x
    if acct is None:
        raise SystemExit("ключ источника не найден среди MORPHO_OPERATOR_KEY_N")
    bal = int(rpc("eth_getBalance", [src, "latest"]), 16)
    val = int(a.eth * 1e18)
    base = int(rpc("eth_getBlockByNumber", ["latest", False])["baseFeePerGas"], 16)
    tip = int(0.02e9)
    fee = 21000 * (base * 3 + tip)
    print(f"{src} bal={bal / 1e18:.6f} → {dst} {a.eth} ETH; останется ≈{(bal - val - 21000 * (base + tip)) / 1e18:.6f}; "
          f"dst bal={int(rpc('eth_getBalance', [dst, 'latest']), 16) / 1e18:.6f}")
    if bal - val - fee < int(a.keep * 1e18):
        raise SystemExit(f"на источнике останется меньше --keep {a.keep}")
    if not a.go:
        print("план выше; отправка — с --go")
        return 0
    t_end = time.time() + a.wait
    while True:
        lat = int(rpc("eth_getTransactionCount", [src, "latest"]), 16)
        pen = int(rpc("eth_getTransactionCount", [src, "pending"]), 16)
        if pen == lat:
            break
        if time.time() > t_end:
            raise SystemExit(f"nonce занят: latest={lat} pending={pen} — условная tx не истекла")
        time.sleep(1.0)
    tx = {"chainId": 8453, "type": 2, "nonce": lat, "to": dst, "value": val, "data": b"", "gas": 21000,
          "maxPriorityFeePerGas": tip, "maxFeePerGas": base * 3 + tip}
    s = acct.sign_transaction(tx)
    raw = getattr(s, "raw_transaction", None) or s.rawTransaction
    h = rpc("eth_sendRawTransaction", ["0x" + bytes(raw).hex()], SEQ)
    print(f"sent {h} nonce={lat}")
    for _ in range(60):
        rc = requests.post(R, json={"jsonrpc": "2.0", "id": 1, "method": "eth_getTransactionReceipt", "params": [h]},
                           timeout=10).json().get("result")
        if rc:
            print(f"status={rc['status']} block={int(rc['blockNumber'], 16)}")
            break
        time.sleep(0.5)
    time.sleep(1.5)
    print(f"after: src={int(rpc('eth_getBalance', [src, 'latest']), 16) / 1e18:.6f} "
          f"dst={int(rpc('eth_getBalance', [dst, 'latest']), 16) / 1e18:.6f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
