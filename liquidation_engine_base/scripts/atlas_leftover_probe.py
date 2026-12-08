"""ALS (07.11): все ликвидации Morpho Blue на Base за N дней — кто взял (metacall Atlas или отдельная tx), где в блоке,
по какой ставке, сколько газа, какая премия. Сырьё для разбора «одиночные VT6 по крупным остаткам Atlas: есть ли деньги».

Только чтение RPC, бесключевые узлы (ключи движка не трогаем), темп ≈ 4 запроса/с.
Выход: JSONL, строка на ликвидацию.

usage: atlas_leftover_probe.py --out probe.jsonl [--days 10] [--chunk 2000] [--start N --end M]
"""
from __future__ import annotations

import argparse
import json
import sys
import time

from web3 import Web3

MORPHO = Web3.to_checksum_address("0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb")
ATLAS = "0x583dcfef0d240dc80753f0f0b26513fee27d9b77"
ETH_USD = Web3.to_checksum_address("0x71041dddad3595F9CEd3DcCFBe3D1F4b0a16Bb70")
USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
WETH = "0x4200000000000000000000000000000000000006"
STABLE = {USDC, "0xd9aaec86b65d86f6a7b5b1b0c42ffa531710b6ca"}          # USDC, USDbC
LIQ_TOPIC = "0x" + Web3.keccak(
    text="Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)").hex().removeprefix("0x")
# состояние/квитанции — dRPC/blastapi (архив бесплатно); mainnet.base.org не трогаем — им движок рассылает tx.
URLS = ["https://base.drpc.org", "https://base-mainnet.public.blastapi.io"]
# eth_getLogs по истории бесплатно отдаёт только publicnode (dRPC/blastapi — 400, mainnet.base.org — 429, 07.11);
# publicnode — горячий поток Denim движка, поэтому логи медленно: запрос раз в LOGS_PACE с.
LOGS_URL = "https://base-rpc.publicnode.com"
LOGS_PACE = 2.0
PACE = 0.25

MP_ABI = [{"name": "idToMarketParams", "type": "function", "stateMutability": "view",
           "inputs": [{"type": "bytes32"}],
           "outputs": [{"type": "address"}, {"type": "address"}, {"type": "address"}, {"type": "address"},
                       {"type": "uint256"}]}]
PRICE_ABI = [{"name": "price", "type": "function", "stateMutability": "view", "inputs": [],
              "outputs": [{"type": "uint256"}]}]
ANS_ABI = [{"name": "latestAnswer", "type": "function", "stateMutability": "view", "inputs": [],
            "outputs": [{"type": "int256"}]}]
DEC_ABI = [{"name": "decimals", "type": "function", "stateMutability": "view", "inputs": [],
            "outputs": [{"type": "uint8"}]}]

ws = [Web3(Web3.HTTPProvider(u, request_kwargs={"timeout": 30})) for u in URLS]
w_logs = Web3(Web3.HTTPProvider(LOGS_URL, request_kwargs={"timeout": 30}))
_i = [0]


def get_logs(x: int, y: int, tries: int = 8):
    last = None
    for k in range(tries):
        try:
            time.sleep(LOGS_PACE)
            return w_logs.eth.get_logs({"address": MORPHO, "fromBlock": x, "toBlock": y, "topics": [LIQ_TOPIC]})
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(min(30, 3 * (k + 1)))
    raise RuntimeError(f"logs {x}..{y}: {type(last).__name__}: {str(last)[:160]}")


def call(fn, *a, tries=8):
    """Вызов с ротацией узлов и паузой; 429/таймаут — следующий узел с отступом."""
    last = None
    for k in range(tries):
        w = ws[_i[0] % len(ws)]
        try:
            time.sleep(PACE)
            return fn(w, *a)
        except Exception as e:  # noqa: BLE001
            last = e
            _i[0] += 1
            time.sleep(min(10, 0.5 * (k + 1)))
    raise RuntimeError(f"RPC: {type(last).__name__}: {str(last)[:160]}")


def block_at(ts: int, hi: int) -> int:
    """Первый блок с timestamp ≥ ts. Не «дни × 86400 / 2»: после Denim (05.11 18:00) блок Base ≈ 0.2 с, до — 2 с
    (первый запуск 07.11 взял 432k блоков = ≈25 ч вместо 10 сут)."""
    lo = 1
    while lo < hi:
        mid = (lo + hi) // 2
        if int(call(lambda w: w.eth.get_block(mid))["timestamp"]) < ts:
            lo = mid + 1
        else:
            hi = mid
    return lo


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--days", type=float, default=10.0)
    ap.add_argument("--chunk", type=int, default=2000)
    ap.add_argument("--start", type=int, default=0)
    ap.add_argument("--end", type=int, default=0)
    a = ap.parse_args()
    head = a.end or call(lambda w: w.eth.block_number)
    start = a.start or block_at(int(call(lambda w: w.eth.get_block(head))["timestamp"]) - int(a.days * 86400), head)
    print(f"блоки {start}..{head} ({a.days} сут)", flush=True)
    logs = []
    b = start
    while b <= head:
        e = min(head, b + a.chunk - 1)
        got = get_logs(b, e)
        logs += got
        b = e + 1
        if len(logs) and (b - start) // a.chunk % 20 == 0:
            print(f"  логи до {e}: {len(logs)}", flush=True)
    print(f"ликвидаций: {len(logs)}", flush=True)
    markets, oracle_px, eth_px, blocks, txs, dec = {}, {}, {}, {}, {}, {}
    out = open(a.out, "w")
    for n, lg in enumerate(logs):
        mid = lg["topics"][1].hex().removeprefix("0x")
        bn = int(lg["blockNumber"])
        th = lg["transactionHash"].hex().removeprefix("0x")
        d = bytes(lg["data"])
        repaid = int.from_bytes(d[0:32], "big")
        seized = int.from_bytes(d[64:96], "big")
        bad = int.from_bytes(d[96:128], "big")
        if mid not in markets:
            loan, coll, orc, irm, lltv = call(lambda w: w.eth.contract(MORPHO, abi=MP_ABI)
                                              .functions.idToMarketParams(bytes.fromhex(mid)).call())
            markets[mid] = (loan.lower(), coll.lower(), orc, lltv)
        loan, coll, orc, lltv = markets[mid]
        if loan not in dec:
            dec[loan] = call(lambda w: w.eth.contract(Web3.to_checksum_address(loan), abi=DEC_ABI)
                             .functions.decimals().call())
        k = (orc, bn)
        if k not in oracle_px:
            try:
                oracle_px[k] = call(lambda w: w.eth.contract(orc, abi=PRICE_ABI).functions.price()
                                    .call(block_identifier=bn))
            except RuntimeError:
                oracle_px[k] = None
        if bn not in eth_px:
            eth_px[bn] = call(lambda w: w.eth.contract(ETH_USD, abi=ANS_ABI).functions.latestAnswer()
                              .call(block_identifier=bn)) / 1e8
        if bn not in blocks:
            blk = call(lambda w: w.eth.get_block(bn))
            blocks[bn] = (int(blk["baseFeePerGas"]), int(blk["timestamp"]))
        if th not in txs:
            tx = call(lambda w: w.eth.get_transaction("0x" + th))
            rc = call(lambda w: w.eth.get_transaction_receipt("0x" + th))
            txs[th] = dict(frm=tx["from"].lower(), to=(tx["to"] or "").lower(), idx=int(rc["transactionIndex"]),
                           gas=int(rc["gasUsed"]), egp=int(rc["effectiveGasPrice"]), st=int(rc["status"]),
                           limit=int(tx["gas"]))
        t = txs[th]
        px = oracle_px[k]
        prem_loan = (seized * px / 1e36 - repaid) / 10 ** dec[loan] if px else None
        if prem_loan is None:
            prem_usd = None
        elif loan in STABLE:
            prem_usd = prem_loan
        elif loan == WETH:
            prem_usd = prem_loan * eth_px[bn]
        else:
            prem_usd = None
        repaid_usd = (repaid / 10 ** dec[loan]) * (1.0 if loan in STABLE else eth_px[bn] if loan == WETH else 0.0)
        base, ts = blocks[bn]
        row = dict(block=bn, ts=ts, idx=t["idx"], tx=th, market=mid[:10], loan=loan[:10], coll=coll[:10],
                   borrower="0x" + lg["topics"][3].hex().removeprefix("0x")[-40:],
                   caller="0x" + lg["topics"][2].hex().removeprefix("0x")[-40:],
                   frm=t["frm"], to=t["to"], atlas=t["to"] == ATLAS, tip_gwei=(t["egp"] - base) / 1e9,
                   base_gwei=base / 1e9, gas=t["gas"], limit=t["limit"], status=t["st"],
                   fee_usd=t["gas"] * t["egp"] / 1e18 * eth_px[bn], eth=eth_px[bn], prem_usd=prem_usd,
                   repaid_usd=repaid_usd, bad_debt=bad > 0)
        out.write(json.dumps(row) + "\n")
        if n % 200 == 0:
            out.flush()
            print(f"  {n}/{len(logs)} tx={len(txs)} блоков={len(blocks)}", flush=True)
    out.close()
    print("готово", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
