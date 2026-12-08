#!/usr/bin/env python3
"""MW-D (14.10.2026) — дым + реплей правила Dual-обёртки на недавних раундах (docs/2026-10_MOONWELL/2026-10-14_MW_D.md).

1. Дым: MoonwellFeeds.resolve на живом узле → Dual-обёртки (класс, прокси, самопроверка) и список агрегаторов с флагом.
2. Реплей: AnswerUpdated Dual-агрегаторов за --blocks блоков; по раунду T/U: решение воркера — прокси на блоке
   решения D (T+3; и T+2 — запас на запечатывание) updatedAt ≥ U → N* = T+5, иначе cutoff → T+6;
   факт P — первый блок T+1…T+12, где обёртка (latestRoundData на том блоке) отдаёт updatedAt ≥ U.

    python scripts/mw_d_replay.py --out probe.jsonl [--blocks 20000]
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.moonwell_book import MoonwellBook, _sel, _u, rpc_caller  # noqa: E402
from services.moonwell_feeds import ANSWER_UPDATED_TOPIC, S_LATEST, MoonwellFeeds, decode_answer_updated  # noqa: E402

NODES = ["https://base.drpc.org", "https://mainnet.base.org", "https://base-mainnet.public.blastapi.io"]


LOG_NODES = ["https://base.drpc.org", "https://base.gateway.tenderly.co", "https://1rpc.io/base"]


def rpc(method, params):
    import urllib.request
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    last = None
    for k in range(9):
        url = LOG_NODES[k % len(LOG_NODES)]
        try:
            d = json.loads(urllib.request.urlopen(urllib.request.Request(
                url, body, {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}), timeout=30).read())
            if "result" in d:
                return d["result"]
            last = d.get("error")
        except Exception as e:  # noqa: BLE001
            last = f"{url}: {e}"
        time.sleep(0.5 * (k + 1))
    raise RuntimeError(f"{method}: {last}")


def updated_at(call, addr, block):
    try:
        raw = call(addr, S_LATEST, block)
        return int.from_bytes(raw[96:128], "big") if raw and len(raw) >= 128 else None
    except Exception:
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--blocks", type=int, default=20000)
    ap.add_argument("--chunk", type=int, default=500)
    a = ap.parse_args()
    out = open(a.out, "w")

    def emit(r):
        out.write(json.dumps(r) + "\n")
        out.flush()

    call = rpc_caller(NODES, gap=0.05)
    head = _u(call("0xca11bde05977b3631167028862be2a173976ca11", _sel("getBlockNumber()"), "latest")) - 5
    book = MoonwellBook(call)
    book.load_markets(head)
    feeds = MoonwellFeeds(call)
    cnt = feeds.resolve(book.markets, book.feeds, block=head)
    duals = [fi for fi in feeds.by_market.values() if fi.klass == "dual_wrapper"]
    emit({"kind": "smoke", "block": head, "classes": cnt,
          # прод-модуль фидов (без MW-D) — список «флаг on» считается здесь тем же правилом _shootable
          "aggs_off": feeds.ocr2_aggregators(),
          "aggs_on": sorted({fi.aggregator for fi in feeds.by_market.values()
                             if fi.klass in ("ocr2_wrapper", "dual_wrapper") and fi.self_check}),
          "dual": [{"sym": fi.symbol, "feed": fi.feed, "proxy": fi.proxy, "agg": fi.aggregator, "delay": fi.delay,
                    "self_check": fi.self_check} for fi in duals]})
    print(f"smoke: {cnt}; dual {[(fi.symbol, fi.self_check) for fi in duals]}", file=sys.stderr, flush=True)
    by_agg = {}
    for fi in duals:
        by_agg.setdefault(fi.aggregator, []).append(fi)
    if not by_agg:
        emit({"kind": "done", "rounds": 0})
        return
    logs = []
    b = head - a.blocks
    while b <= head - 15:
        e = min(b + a.chunk - 1, head - 15)
        logs += rpc("eth_getLogs", [{"address": list(by_agg), "topics": [ANSWER_UPDATED_TOPIC],
                                     "fromBlock": hex(b), "toBlock": hex(e)}])
        b = e + 1
    print(f"rounds {len(logs)}", file=sys.stderr, flush=True)
    for lg in logs:
        ev = decode_answer_updated(lg)
        if ev is None:
            continue
        agg, answer, round_id, U, _ = ev
        T = int(lg["blockNumber"], 16)
        fi = by_agg[agg][0]
        dec = {d: (updated_at(call, fi.proxy, T + d) or 0) >= U for d in (2, 3)}
        pred = {d: (T + 5 if dec[d] else T + 6) for d in (2, 3)}
        P = None
        for k in range(1, 13):
            v = updated_at(call, fi.feed, T + k)
            if v is not None and v >= U:
                P = T + k
                break
        R = None
        for k in range(0, 13):
            v = updated_at(call, fi.proxy, T + k)
            if v is not None and v >= U:
                R = T + k
                break
        emit({"kind": "round", "sym": fi.symbol, "agg": agg, "round": round_id, "T": T, "U": U, "R": R, "P": P,
              "dec2": dec[2], "dec3": dec[3], "pred2": pred[2], "pred3": pred[3]})
    emit({"kind": "done", "rounds": len(logs)})


if __name__ == "__main__":
    main()
