#!/usr/bin/env python3
"""
Fund the dedicated Compound operator wallets with ~$1 of ETH each (Phase B go-live).

Sends from the owner EOA (config.PRIVATE_KEY = Ohio) to each wallet in
config.PROTOCOL_OPERATOR_KEYS["compound"]. The amount is computed live from the
Chainlink WETH/USD feed so each wallet receives ≈ $USD_PER_WALLET.

⚠ RUN ONLY WITH THE ENGINE STOPPED (`systemctl stop radar`) — the owner key is the live
Aave primary; sending while the engine runs would collide on nonce. The script uses the
current on-chain nonce, so a stopped engine guarantees a safe sequence.

Usage (on the server, engine stopped):
    venv/bin/python3 scripts/fund_compound_wallets.py            # send
    venv/bin/python3 scripts/fund_compound_wallets.py --dry-run  # show plan only
"""

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
from eth_account import Account
from web3 import Web3

USD_PER_WALLET = 1.0
_CHAINLINK_ABI = [{"inputs": [], "name": "latestRoundData",
                   "outputs": [{"type": "uint80"}, {"type": "int256"}, {"type": "uint256"},
                               {"type": "uint256"}, {"type": "uint80"}],
                   "stateMutability": "view", "type": "function"}]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--usd", type=float, default=USD_PER_WALLET)
    args = ap.parse_args()

    rpc = config.RPC_WARM if isinstance(config.RPC_WARM, str) else config.RPC_WARM[0]
    w3 = Web3(Web3.HTTPProvider(rpc, request_kwargs={"timeout": 20}))
    owner = Account.from_key(config.PRIVATE_KEY)

    targets = [Account.from_key(k).address for k in config.PROTOCOL_OPERATOR_KEYS.get("compound", [])]
    if not targets:
        print("[FUND] no compound operator keys configured")
        sys.exit(1)

    # live ETH/USD
    feed = w3.eth.contract(address=Web3.to_checksum_address(config.CHAINLINK_FEEDS["WETH"]), abi=_CHAINLINK_ABI)
    eth_usd = feed.functions.latestRoundData().call()[1] / 1e8
    amount_wei = int((args.usd / eth_usd) * 1e18)
    amount_eth = amount_wei / 1e18

    # Headroom over base fee — base fee can drift between fetch and submit under
    # EIP-1559, and only the actual base fee is charged (overpay is refunded), so
    # 1.5× is safe.
    gas_price = int(w3.eth.gas_price * 1.5)
    # Estimate per-tx gas (Base charges L2 execution gas + a separate L1 data fee
    # baked into the provider's gas price/estimate) and add headroom; fall back to
    # a safe constant if estimation fails.
    try:
        gas_limit = int(w3.eth.estimate_gas(
            {"from": owner.address, "to": Web3.to_checksum_address(targets[0]), "value": amount_wei}
        ) * 1.5)
    except Exception:
        gas_limit = 300_000
    owner_bal = w3.eth.get_balance(owner.address)
    need = amount_wei * len(targets) + gas_price * gas_limit * len(targets)

    print(f"[FUND] owner={owner.address} balance={owner_bal/1e18:.6f} ETH")
    print(f"[FUND] ETH/USD={eth_usd:.2f} → ${args.usd}/wallet = {amount_eth:.6f} ETH ({amount_wei} wei)")
    print(f"[FUND] targets ({len(targets)}): {targets}")
    print(f"[FUND] need ≈ {need/1e18:.6f} ETH (incl gas)")
    if owner_bal < need:
        print("[FUND] INSUFFICIENT owner balance — aborting")
        sys.exit(1)
    if args.dry_run:
        print("[FUND] dry-run — nothing sent")
        return

    nonce = w3.eth.get_transaction_count(owner.address)
    chain_id = w3.eth.chain_id
    for i, to in enumerate(targets):
        bal_before = w3.eth.get_balance(to)
        tx = {"to": Web3.to_checksum_address(to), "value": amount_wei, "gas": gas_limit,
              "gasPrice": gas_price, "nonce": nonce + i, "chainId": chain_id}
        signed = owner.sign_transaction(tx)
        h = w3.eth.send_raw_transaction(signed.raw_transaction)
        print(f"[FUND] → {to} sent {amount_eth:.6f} ETH  tx={h.hex()}")
        rcpt = w3.eth.wait_for_transaction_receipt(h, timeout=120)
        bal_after = w3.eth.get_balance(to)
        print(f"[FUND]   status={rcpt.status} balance {bal_before/1e18:.6f} → {bal_after/1e18:.6f} ETH")
        time.sleep(0.3)
    print("[FUND] done")


if __name__ == "__main__":
    main()
