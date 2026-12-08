#!/usr/bin/env python3
"""G7 Gnosis: цена из calldata transmit Chainlink (OCR2 / OCR1) — декодер и сверка с историей.

Ядру бэкрана нужно, поймав transmit в `pending`, сразу знать новую цену фида — без ожидания блока.
decode_transmit(to, input) разбирает:
  - forward(address,bytes) 0x6fadcf72 — обёртка forwarder-контракта узла (OCR2 на Gnosis), arg0 = агрегатор;
  - OCR2 transmit(bytes32[3],bytes,bytes32[],bytes32[],bytes32) 0xb1dc65a4,
    report = (uint32 observationsTimestamp, bytes32 rawObservers, int192[] observations, int192 juelsPerFeeCoin);
  - OCR1 transmit(bytes,bytes32[],bytes32[],bytes32) 0xc9807539 (фиды Gnosis до перехода на OCR2),
    report = (bytes32 rawReportContext, bytes32 rawObservers, int192[] observations).
Медиана = observations[len // 2] (агрегатор требует отсортированные наблюдения и пишет именно её).

Сверка: логи AnswerUpdated(int256 indexed current, uint256 indexed roundId, uint256 updatedAt) агрегаторов за N
суток → tx каждого лога → декодер → цена из calldata против `current` из лога (до wei) и агрегатор из calldata
против адреса лога. Только чтение, бесплатные узлы.

    python ms_g7_gnosis_ocr_decode.py --days 14 --out g7.json.gz
"""
import argparse, gzip, json, sys, time, urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

from eth_abi import decode

AGG = {  # Aave V3 Gnosis → AccessControlledOCR2Aggregator (G0 14.10)
    "0x89baf01d6e78b1f76922096f711430db2defbba2": "ETH/USD",
    "0xe2cd6230a5168932a7908a97e0a84a5e76ac6854": "GNO/USD",
    "0xd24b7ab13ae7cd8871806f0a1b1ae66c0a225ac2": "USDC/USD",
    "0xe034125d3c8cccaff97f498f166ff98cd839ee4c": "DAI/USD",
    "0x0593d34ecb0b490551b8104f93735084b3e1fa49": "EUR/USD",
}
FORWARD = "6fadcf72"
OCR2 = "b1dc65a4"
OCR1 = "c9807539"
ANSWER_UPDATED = "0x0559884fd3a460db3073b7fc896cc77986f16e378210ded43186175bf646fc5f"
RPC = "https://rpc.gnosischain.com"
BLOCK_S = 5


def decode_transmit(to, data):
    """→ (агрегатор, медиана, n наблюдений, версия) или None, если это не transmit.
    `to` — адресат tx, `data` — calldata (hex с 0x или bytes)."""
    if isinstance(data, str):
        data = bytes.fromhex(data[2:] if data.startswith("0x") else data)
    agg = (to or "").lower()
    if data[:4].hex() == FORWARD:
        target, inner = decode(["address", "bytes"], data[4:])
        agg, data = target.lower(), inner
    sel = data[:4].hex()
    if sel == OCR2:
        _, report, _, _, _ = decode(["bytes32[3]", "bytes", "bytes32[]", "bytes32[]", "bytes32"], data[4:])
        _, _, obs, _ = decode(["uint32", "bytes32", "int192[]", "int192"], report)
        ver = "ocr2"
    elif sel == OCR1:
        report, _, _, _ = decode(["bytes", "bytes32[]", "bytes32[]", "bytes32"], data[4:])
        _, _, obs = decode(["bytes32", "bytes32", "int192[]"], report)
        ver = "ocr1"
    else:
        return None
    if not obs:
        return None
    return agg, obs[len(obs) // 2], len(obs), ver


def rpc(m, p, timeout=20):
    for i in range(6):
        try:
            req = urllib.request.Request(RPC, json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode(),
                                         {"Content-Type": "application/json", "User-Agent": "g7/1"})
            r = json.loads(urllib.request.urlopen(req, timeout=timeout).read())
            if "error" in r:
                raise RuntimeError(r["error"])
            return r["result"]
        except Exception as e:                          # noqa: BLE001
            if i == 5:
                raise
            time.sleep(1 + 2 * i)


def logs(aggs, lo, hi, step):
    out = []
    a = lo
    while a <= hi:
        b = min(hi, a + step - 1)
        out += rpc("eth_getLogs", [{"address": aggs, "topics": [ANSWER_UPDATED], "fromBlock": hex(a), "toBlock": hex(b)}])
        a = b + 1
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=float, default=14)
    ap.add_argument("--step", type=int, default=20000)
    ap.add_argument("--agg", nargs="*", default=list(AGG), help="агрегаторы (по умолчанию — 5 фидов Aave V3 Gnosis)")
    ap.add_argument("--to-block", type=int, default=0)
    ap.add_argument("--out", default="")
    a = ap.parse_args()

    hi = a.to_block or int(rpc("eth_blockNumber", []), 16)
    lo = hi - int(a.days * 86400 / BLOCK_S)
    t0 = time.time()
    lg = logs([x.lower() for x in a.agg], lo, hi, a.step)
    print(f"[g7] AnswerUpdated {len(lg)} в блоках {lo}…{hi} ({a.days:g} сут), {time.time() - t0:.0f} с", file=sys.stderr)

    def one(l):
        tx = rpc("eth_getTransactionByHash", [l["transactionHash"]])
        rec = {"blk": int(l["blockNumber"], 16), "tx": l["transactionHash"], "log_agg": l["address"].lower(),
               "feed": AGG.get(l["address"].lower(), l["address"].lower()), "log_px": decode(["int256"], bytes.fromhex(l["topics"][1][2:]))[0],
               "round": int(l["topics"][2], 16), "to": (tx.get("to") or "").lower(), "sel": tx["input"][2:10]}
        try:
            d = decode_transmit(tx["to"], tx["input"])
        except Exception as e:                          # noqa: BLE001
            rec["err"] = str(e)[:120]
            return rec
        if d is None:
            rec["err"] = "не transmit"
        else:
            rec["agg"], rec["px"], rec["n_obs"], rec["ver"] = d
        return rec

    with ThreadPoolExecutor(6) as ex:
        recs = list(ex.map(one, lg))

    ok = [r for r in recs if "px" in r and r["px"] == r["log_px"] and r["agg"] == r["log_agg"]]
    bad = [r for r in recs if r not in ok]
    print(f"G7 Gnosis — цена из calldata transmit против AnswerUpdated, {a.days:g} сут (блоки {lo}…{hi})")
    print(f"событий {len(recs)}: совпало до wei и по агрегатору {len(ok)} ({len(ok) / max(1, len(recs)):.1%}), расхождений {len(bad)}")
    by = defaultdict(lambda: [0, 0])
    for r in recs:
        by[r["feed"]][0] += 1
        by[r["feed"]][1] += r in ok
    for f, (n, k) in sorted(by.items(), key=lambda x: -x[1][0]):
        print(f"  {f:<10} {k}/{n}")
    print("обёртка: " + ", ".join(f"{('forward' if s == FORWARD else s)} {v}" for s, v in Counter(r["sel"] for r in recs).most_common()) +
          "; версия: " + ", ".join(f"{k} {v}" for k, v in Counter(r.get("ver") for r in recs).most_common()) +
          "; наблюдений: " + ", ".join(f"{k} {v}" for k, v in sorted(Counter(r.get("n_obs") for r in recs).items(), key=lambda x: str(x[0]))))
    print(f"forwarder-контрактов (tx.to): {len({r['to'] for r in recs if r['sel'] == FORWARD})}")
    for r in bad[:20]:
        print(f"  ✗ {r['blk']} {r['feed']} {r['tx']} лог {r['log_px']} calldata {r.get('px')} агр {r.get('agg')} {r.get('err', '')}")
    if a.out:
        json.dump(recs, gzip.open(a.out, "wt"))


if __name__ == "__main__":
    main()
