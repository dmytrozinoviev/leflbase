#!/usr/bin/env python3
"""W1 B2: generate probe keys (once) and fund them from the le-base owner (PRIVATE_KEY in liquidation_engine_base/.env).
Runs locally on the Mac (owner key lives there). Plain ETH transfers to fresh EOAs (21k gas).

usage: b2_fund.py <keys.json> <eth_per_key> [--deployer-extra ETH] [--go]
"""
import argparse
import json
import os
import time

from eth_account import Account

import b2_standing as B

ENV = os.path.join(os.path.dirname(__file__), "../../../../liquidation_engine_base/.env")


def owner_key():
    for line in open(ENV):
        if line.startswith("PRIVATE_KEY="):
            return line.split("=", 1)[1].split("#")[0].strip().strip('"')
    raise SystemExit("PRIVATE_KEY not found")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("keys")
    ap.add_argument("eth", type=float)
    ap.add_argument("--deployer-extra", type=float, default=0.0)
    ap.add_argument("--n", type=int, default=4)
    ap.add_argument("--go", action="store_true")
    a = ap.parse_args()
    if not os.path.exists(a.keys):
        ks = [Account.create().key.hex() for _ in range(a.n)]
        os.makedirs(os.path.dirname(a.keys), exist_ok=True)
        with open(a.keys, "w") as f:
            json.dump({"keys": ["0x" + k.removeprefix("0x") for k in ks]}, f)
        os.chmod(a.keys, 0o600)
        print("generated", a.keys)
    keys = B.load_keys(a.keys)
    own = Account.from_key(owner_key())
    bf = B.base_fee()
    tip = int(0.005e9)
    vals = [int((a.eth + (a.deployer_extra if i == 0 else 0)) * 1e18) for i in range(len(keys))]
    total = sum(vals) + len(keys) * 21000 * (bf + tip)
    ob = B.balance(own.address)
    print(f"owner {own.address}: balance {ob / 1e18:.6f} ETH; send {sum(vals) / 1e18:.6f} ETH + gas "
          f"{len(keys) * 21000 * (bf + tip) / 1e18:.8f} → after {(ob - total) / 1e18:.6f}")
    for k, v in zip(keys, vals):
        print(f"  → {k.address} {v / 1e18:.6f} (now {B.balance(k.address) / 1e18:.6f})")
    if not a.go:
        return
    n = B.nonce(own.address)
    hs = []
    for k, v in zip(keys, vals):
        raw, h = B.sign(own, k.address, b"", 21000, tip, n, bf, value=v, mult=3)
        B.send_plain(raw)
        hs.append(h)
        n += 1
        time.sleep(0.3)
    for h in hs:
        r = B.wait_receipt(h)
        print(h, (r or {}).get("status"))


if __name__ == "__main__":
    main()
