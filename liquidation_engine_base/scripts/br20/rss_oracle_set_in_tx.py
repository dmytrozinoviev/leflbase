#!/usr/bin/env python3
"""RSS-1 (13.10.2026): пролив RSS/USDC $222.7k от 09.10 — был ли он доступен нам и каким путём.

Строки missed_liquidations (fr=collateral_not_whitelisted): 09.10 00:34 блок 52358356 и 09.10 16:27 блок 52386940.
Скрипт: Liquidate Morpho в этих блоках → рынок и оракул → вся история событий оракула (OwnershipTransferred,
PriceSet) за ~35 дн → видно, менялась ли цена ВНЕ транзакции ликвидации.
Только чтение; узлы — Tenderly gateway / drpc (mainnet.base.org отвечает 429, publicnode 403).
"""
import datetime
import json
import urllib.request

RPCS = ["https://base.gateway.tenderly.co", "https://base.drpc.org", "https://mainnet.base.org"]
MORPHO = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"
EV_LIQ = "0xa4946ede45d0c6f06a0f5ce92c9ad3b4751452d2fe0e25010783bcab57a67e41"   # Liquidate(bytes32,address,address,uint256×5)
EV_PRICE = "0x66cbca4f3c64fecf1dcb9ce094abcf7f68c3450a1d4e3a8e917dd621edb4ebe0"  # оракул: setPrice → событие
EV_OWNER = "0x8be0079c531659141344cd1fd0a4f28419497f9722a3daafe3b4186f6b6457e0"  # OwnershipTransferred
SEL_PARAMS = "0x2c3c9157"                                                        # idToMarketParams(bytes32)
BLOCKS = (52358356, 52386940)


def rpc(method, params):
    last = None
    for u in RPCS:
        try:
            req = urllib.request.Request(u, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                                                        "params": params}).encode(),
                                         {"Content-Type": "application/json", "User-Agent": "radar-research"})
            r = json.load(urllib.request.urlopen(req, timeout=25))
            if "result" in r:
                return r["result"]
            last = r
        except Exception as e:                             # noqa: BLE001
            last = e
    raise RuntimeError(last)


def ts(b):
    return datetime.datetime.fromtimestamp(int(rpc("eth_getBlockByNumber", [hex(b), False])["timestamp"], 16),
                                           datetime.UTC).strftime("%Y-%m-%d %H:%M:%S")


oracles = set()
for b in BLOCKS:
    for lg in rpc("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(b), "address": MORPHO, "topics": [EV_LIQ]}]):
        mid = lg["topics"][1]
        mp = rpc("eth_call", [{"to": MORPHO, "data": SEL_PARAMS + mid[2:]}, hex(b)])
        oracle = "0x" + mp[2 + 64 * 2 + 24: 2 + 64 * 3]
        oracles.add(oracle)
        v = [int(lg["data"][2 + 64 * i: 2 + 64 * (i + 1)], 16) for i in range(5)]
        print(f"{ts(b)} блок {b} рынок {mid[:12]} оракул {oracle} tx {lg['transactionHash']} "
              f"idx {int(lg['transactionIndex'], 16)}\n   caller 0x{lg['topics'][2][-40:]} borrower 0x{lg['topics'][3][-40:]}"
              f"  repaid ${v[0] / 1e6:,.0f}  seized {v[2] / 1e18:,.2f} RSS  badDebt ${v[3] / 1e6:,.0f}")

head = int(rpc("eth_blockNumber", []), 16)
for oracle in sorted(oracles):
    print(f"\nСобытия оракула {oracle} (блоки {head - 1_500_000}..{head}):")
    lo, step = head - 1_500_000, 100_000
    while lo < head:
        hi = min(lo + step - 1, head)
        try:
            logs = rpc("eth_getLogs", [{"fromBlock": hex(lo), "toBlock": hex(hi), "address": oracle}])
        except RuntimeError:
            step //= 2
            continue
        for lg in logs:
            b = int(lg["blockNumber"], 16)
            if lg["topics"][0] == EV_PRICE:
                p = int(lg["data"], 16)
                what = f"цена {p} (= ${p / 1e36 * 1e12:,.6f} за RSS)"
            elif lg["topics"][0] == EV_OWNER:
                what = f"владелец 0x{lg['topics'][1][-40:]} → 0x{lg['topics'][2][-40:]}"
            else:
                what = lg["topics"][0]
            print(f"   {ts(b)} блок {b} tx {lg['transactionHash'][:12]}… {what}")
        lo = hi + 1
