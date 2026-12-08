"""Owner → setOperator(op, allowed) на контракте пачки Morpho (V7). Запуск на проде (ключ owner — PRIVATE_KEY в .env).

  python3 scripts/set_operator_v7.py <op> [--contract 0x…] [--revoke]        # план (до/оценка газа)
  python3 scripts/set_operator_v7.py <op> --go                               # отправка
"""
from __future__ import annotations

import argparse
import sys
import time

import requests
from eth_abi import encode
from eth_account import Account
from web3 import Web3

R = "https://mainnet.base.org"
SEQ = "https://mainnet-sequencer.base.org"
V7 = "0xB94a2a588F024eE28c4D49FA2aBc79f09C2b4E44"


def rpc(m, p, u=R):
    r = requests.post(u, json={"jsonrpc": "2.0", "id": 1, "method": m, "params": p}, timeout=15).json()
    if "error" in r:
        raise SystemExit(f"{m}: {r['error']}")
    return r["result"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("op")
    ap.add_argument("--contract", default=V7)
    ap.add_argument("--revoke", action="store_true")
    ap.add_argument("--env", default="/opt/le-base/.env")
    ap.add_argument("--go", action="store_true")
    a = ap.parse_args()
    op = Web3.to_checksum_address(a.op)
    key = next(l.split("=", 1)[1].split()[0].strip() for l in open(a.env) if l.startswith("PRIVATE_KEY="))
    owner = Account.from_key(key)
    sel = "0x" + Web3.keccak(text="operators(address)").hex().removeprefix("0x")[:8]
    q = {"to": a.contract, "data": sel + "00" * 12 + op[2:].lower()}
    on_chain_owner = "0x" + rpc("eth_call", [{"to": a.contract, "data": "0x8da5cb5b"}, "latest"])[-40:]
    before = int(rpc("eth_call", [q, "latest"]), 16)
    want = not a.revoke
    data = "0x" + (Web3.keccak(text="setOperator(address,bool)")[:4] + encode(["address", "bool"], [op, want])).hex()
    gas = int(rpc("eth_estimateGas", [{"from": owner.address, "to": a.contract, "data": data}]), 16)
    base = int(rpc("eth_getBlockByNumber", ["latest", False])["baseFeePerGas"], 16)
    tip = int(0.02e9)
    print(f"contract={a.contract} owner(chain)={on_chain_owner} signer={owner.address} op={op} "
          f"before={before} want={int(want)} gas≈{gas} base={base / 1e9:.4f}gwei "
          f"cost≈{gas * (base + tip) / 1e18:.8f} ETH")
    if on_chain_owner.lower() != owner.address.lower():
        raise SystemExit("подписант не owner контракта")
    if bool(before) == want:
        print("уже так — ничего не шлю")
        return 0
    if not a.go:
        print("план выше; отправка — с --go")
        return 0
    n = int(rpc("eth_getTransactionCount", [owner.address, "pending"]), 16)
    tx = {"chainId": 8453, "type": 2, "nonce": n, "to": a.contract, "value": 0, "data": data,
          "gas": int(gas * 1.3), "maxPriorityFeePerGas": tip, "maxFeePerGas": base * 3 + tip}
    raw = owner.sign_transaction(tx)
    raw = getattr(raw, "raw_transaction", None) or raw.rawTransaction
    h = rpc("eth_sendRawTransaction", ["0x" + bytes(raw).hex()], SEQ)
    print(f"sent {h} nonce={n}")
    for _ in range(60):
        rc = requests.post(R, json={"jsonrpc": "2.0", "id": 1, "method": "eth_getTransactionReceipt", "params": [h]},
                           timeout=10).json().get("result")
        if rc:
            print(f"status={rc['status']} block={int(rc['blockNumber'], 16)} gasUsed={int(rc['gasUsed'], 16)}")
            break
        time.sleep(0.5)
    time.sleep(1.5)
    print(f"after={int(rpc('eth_call', [q, 'latest']), 16)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
