"""MW-GOV §0 (17.10.2026): история исполнений governance Moonwell Base и ликвидаций, которые они разлочили.

Пропуск 17.10 18:20 (блок 52735935): бот исполнил TemporalGovernor.executeProposal(VAA) (5× _setCollateralFactor) и в той же
tx ликвидировал — цена не менялась. Этот пробник меряет класс на истории:
  • ExecutedTransaction / QueuedTransaction TemporalGovernor — окнами Tenderly по 1000 блоков (бесплатно, архив);
  • по каждой tx исполнения: вызовы (target, selector), NewCollateralFactor (старый → новый), кто исполнил, txIndex;
  • LiquidateBorrow всех mToken в [N, N+30]: в самой tx исполнения / в том же блоке / позже; премия по цене оракула на N.
Только чтение, без ключей. Запуск — на проде через scripts/prod_probe_run.sh (итог в TG), разбор — mw_gov_report.py.

    mw_gov_probe.py --out probe.jsonl [--days 180] [--follow 30]
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from eth_abi import decode, encode
from eth_utils import keccak

TG = "0x8b621804a7637b781e2bbd58e256a591f2df7d51"           # TemporalGovernor (admin Comptroller)
CMP = "0xfbb21d0380bee3312b33c4353c8936a0f13ef26c"
ORA = "0xec942be8a8114bfd0396a5052c36027f2ca6a9d0"
LOG_NODES = ["https://gateway.tenderly.co/public/base", "https://base.gateway.tenderly.co"]
CALL_NODES = ["https://mainnet.base.org", "https://base.drpc.org", "https://base.gateway.tenderly.co"]
LOG_WIN = 1000
LOG_GAP = 0.3
BLOCKS_PER_DAY = 43200


def T(sig: str) -> str:
    return "0x" + keccak(text=sig).hex()


def S(sig: str) -> str:
    return keccak(text=sig)[:4].hex()


EV_EXEC = T("ExecutedTransaction(address,uint256,bytes)")
EV_QUEUE = T("QueuedTransaction(address,address[],uint256[],bytes[])")
EV_NEW_CF = T("NewCollateralFactor(address,uint256,uint256)")
EV_LIQ = T("LiquidateBorrow(address,address,uint256,address,uint256)")
SEL_NAMES = {S(s): s.split("(")[0] for s in (
    "_setCollateralFactor(address,uint256)", "_setReserveFactor(uint256)", "_setInterestRateModel(address)",
    "_setMarketBorrowCaps(address[],uint256[])", "_setMarketSupplyCaps(address[],uint256[])",
    "_setLiquidationIncentive(uint256)", "_setCloseFactor(uint256)", "_supportMarket(address)",
    "_setPriceOracle(address)", "setFeed(string,address)", "_setBorrowPaused(address,bool)",
    "_setMintPaused(address,bool)", "_setSeizePaused(bool)", "_setProtocolSeizeShare(uint256)",
    "setUnderlyingPrice(address,uint256)", "_setRewardDistributor(address)")}

_last: dict = {}
_lock = threading.Lock()


def _post(url: str, method: str, params: list, timeout: float = 40):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(url, body, {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
    d = json.loads(urllib.request.urlopen(req, timeout=timeout).read())
    if d.get("error"):
        raise RuntimeError(str(d["error"])[:160])
    return d.get("result")


def rpc(nodes: list, method: str, params: list, tries: int = 12):
    last = None
    for k in range(tries):
        url = nodes[k % len(nodes)]
        with _lock:
            t = max(time.time(), _last.get(url, 0) + LOG_GAP)
            _last[url] = t
        time.sleep(max(0.0, t - time.time()))
        try:
            res = _post(url, method, params)
            if res is not None:
                return res
            last = "null result"
        except Exception as e:                          # noqa: BLE001
            last = str(e)[:160]
        time.sleep(random.uniform(1, 3) if k < 4 else min(30, 2 ** (k - 2)))
    raise RuntimeError(f"{method}: {last}")


def get_logs(q: dict, node: str) -> list:
    return rpc([node] + [n for n in LOG_NODES if n != node], "eth_getLogs", [q])


def call(to: str, data: bytes, block: int) -> bytes:
    res = rpc(CALL_NODES, "eth_call", [{"to": to, "data": "0x" + data.hex()}, hex(block)])
    return bytes.fromhex(res[2:])


def u(b: bytes, i: int = 0) -> int:
    return int.from_bytes(b[32 * i:32 * i + 32], "big")


def scan_governor(frm: int, to: int) -> list:
    wins = list(range(frm, to + 1, LOG_WIN))
    out: list = []
    done = [0]

    def one(i_a):
        i, a = i_a
        q = {"address": TG, "topics": [[EV_EXEC, EV_QUEUE]], "fromBlock": hex(a), "toBlock": hex(min(to, a + LOG_WIN - 1))}
        rows = get_logs(q, LOG_NODES[i % len(LOG_NODES)])
        with _lock:
            out.extend(rows)
            done[0] += 1
            if done[0] % 500 == 0:
                print(f"[gov] окон {done[0]}/{len(wins)} логов {len(out)}", flush=True)

    with ThreadPoolExecutor(max_workers=len(LOG_NODES)) as ex:
        list(ex.map(one, enumerate(wins)))
    return sorted(out, key=lambda l: (int(l["blockNumber"], 16), int(l["logIndex"], 16)))


def markets(block: int) -> list:
    return [a.lower() for a in decode(["address[]"], call(CMP, keccak(text="getAllMarkets()")[:4], block))[0]]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--days", type=float, default=180)
    ap.add_argument("--follow", type=int, default=30, help="блоков после исполнения для ликвидаций")
    a = ap.parse_args()
    head = int(rpc(CALL_NODES, "eth_blockNumber", []), 16)
    frm = head - int(a.days * BLOCKS_PER_DAY)
    t0 = time.time()
    print(f"[gov] окно {frm}..{head} ({a.days} сут), окон {(head - frm) // LOG_WIN + 1}", flush=True)
    logs = scan_governor(frm, head)
    print(f"[gov] логов TemporalGovernor {len(logs)} за {time.time() - t0:.0f} с", flush=True)
    queued = []
    by_tx: dict = {}
    for l in logs:
        if l["topics"][0] == EV_QUEUE:
            _r, targets, values, datas = decode(["address", "address[]", "uint256[]", "bytes[]"],
                                                bytes.fromhex(l["data"][2:]))
            queued.append({"block": int(l["blockNumber"], 16), "tx": l["transactionHash"],
                           "calls": [(t.lower(), d[:4].hex()) for t, d in zip(targets, datas)]})
        else:
            by_tx.setdefault(l["transactionHash"], []).append(l)
    out = open(a.out, "w")
    for q in queued:
        out.write(json.dumps({"kind": "queued", **q}) + "\n")
    mks = markets(head)
    li_sel = keccak(text="liquidationIncentiveMantissa()")[:4]
    for txh, rows in by_tx.items():
        n = int(rows[0]["blockNumber"], 16)
        calls = []
        for l in rows:
            target, _v, data = decode(["address", "uint256", "bytes"], bytes.fromhex(l["data"][2:]))
            calls.append({"target": target.lower(), "fn": SEL_NAMES.get(data[:4].hex(), "0x" + data[:4].hex())})
        rc = rpc(CALL_NODES, "eth_getTransactionReceipt", [txh])
        tx = rpc(CALL_NODES, "eth_getTransactionByHash", [txh])
        blk = rpc(CALL_NODES, "eth_getBlockByNumber", [hex(n), False])
        cf = []
        for l in rc["logs"]:
            if l["topics"][0] == EV_NEW_CF and l["address"].lower() == CMP:
                m, old, new = decode(["address", "uint256", "uint256"], bytes.fromhex(l["data"][2:]))
                cf.append({"m": m.lower(), "old": old / 1e18, "new": new / 1e18})
        liqs = get_logs({"address": mks, "topics": [EV_LIQ], "fromBlock": hex(n), "toBlock": hex(n + a.follow)},
                        LOG_NODES[0])
        li = u(call(CMP, li_sel, n)) / 1e18
        prices: dict = {}
        rows_l = []
        for l in liqs:
            liq, bor, rep, mc, seize = decode(["address", "address", "uint256", "address", "uint256"],
                                              bytes.fromhex(l["data"][2:]))
            ml = l["address"].lower()
            if ml not in prices:
                prices[ml] = u(call(ORA, keccak(text="getUnderlyingPrice(address)")[:4] + encode(["address"], [ml]), n))
            rep_usd = rep * prices[ml] / 1e36
            where = ("exec_tx" if l["transactionHash"] == txh else
                     "same_block" if int(l["blockNumber"], 16) == n else "later")
            rows_l.append({"where": where, "liquidator": liq.lower(), "borrower": bor.lower(), "m_loan": ml,
                           "m_coll": mc.lower(), "repay_usd": rep_usd,
                           "premium_usd": rep_usd * (li * (1 - 0.03) - 1),
                           "block": int(l["blockNumber"], 16), "idx": int(l["transactionIndex"], 16)})
        rec = {"kind": "executed", "block": n, "ts": int(blk["timestamp"], 16), "tx": txh,
               "from": tx["from"].lower(), "to": (tx.get("to") or "").lower(), "tx_index": int(tx["transactionIndex"], 16),
               "prio_gwei": int(tx.get("maxPriorityFeePerGas") or "0x0", 16) / 1e9, "gas_used": int(rc["gasUsed"], 16),
               "direct": (tx.get("to") or "").lower() == TG, "calls": calls, "cf": cf, "li": li, "liqs": rows_l}
        out.write(json.dumps(rec) + "\n")
        out.flush()
        print(f"[gov] exec {n} {txh[:12]} calls={len(calls)} cf={len(cf)} liqs={len(rows_l)} "
              f"prem=${sum(x['premium_usd'] for x in rows_l):,.0f}", flush=True)
    out.close()
    print(f"[gov] готово: исполнений {len(by_tx)}, очередей {len(queued)}, {time.time() - t0:.0f} с", flush=True)


if __name__ == "__main__":
    sys.exit(main())
