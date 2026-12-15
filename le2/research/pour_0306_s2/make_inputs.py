"""Сессия 2 (план сессий §4): входы для сбора на pylnist из разбора пролива 03–06.12. Без сети.

Запуск: python3 make_inputs.py <папка data/ разбора пролива> <выходной inputs.json>
Разбор: Radar `archive/liquidator_market_analysis/base_liq_pour_2026-12-03_06/data/` (rows_k, tx_sum, winners_real).

inputs.json:
  txs     — [[hash, приоритет]]: 0 — metacall Atlas, 1 — Morpho вне Atlas (cbBTC сначала, по марже), 2 — прочие;
  tx_coll — hash → [символы залога] (по ним пулы залога для снимков);
  blocks  — [[блок, [символы залога]]]: b0−1..b0+3 у metacall Morpho и bw−1, bw у победителей Morpho вне Atlas
            с премией ≥ MIN_PREM_USD (снимок √P/L пулов залога);
  lo, hi  — диапазон блоков пролива для логов оракулов (с запасом).
"""
import json
import sys
from collections import defaultdict

MIN_PREM_USD = 100.0      # победитель хвоста — в снимки пулов, только если премия по оракулу не меньше
LOG_PAD = 300             # запас блоков вокруг пролива для логов оракулов (60 с)


def main(src: str, out: str) -> None:
    R = json.load(open(f"{src}/rows_k.json"))
    S = json.load(open(f"{src}/tx_sum.json"))
    W = {x["tx"]: x for x in json.load(open(f"{src}/winners_real.json"))}

    coll = defaultdict(set)
    for r in R:
        coll[r["tx"]].add(r["coll"])

    def margin(h: str) -> float:
        w = W.get(h)
        return (w["usdc"] - w["rep"] - w["gas"]) if w else 0.0

    pri = {}
    for h, v in S.items():
        if v["atlas"]:
            pri[h] = (0, 0.0)
        elif "Morpho Blue" in v.get("protos", []):
            pri[h] = (1, -(margin(h) if "cbBTC" in coll[h] else 0.0) - (1e9 if "cbBTC" in coll[h] else 0.0))
        else:
            pri[h] = (2, -v["prem"])
    txs = [[h, p[0]] for h, p in sorted(pri.items(), key=lambda kv: kv[1])]

    blocks = defaultdict(set)
    for r in R:
        if r["proto"] != "Morpho Blue":
            continue
        if r["atlas"]:
            for d in (-1, 0, 1, 2, 3):
                blocks[r["blk"] + d].add(r["coll"])
        elif r["prem"] >= MIN_PREM_USD:
            for d in (-1, 0):
                blocks[r["blk"] + d].add(r["coll"])

    bl = [v["blk"] for v in S.values()]
    res = {"txs": txs, "tx_coll": {h: sorted(c) for h, c in coll.items() if h in S},
           "blocks": [[b, sorted(c)] for b, c in sorted(blocks.items())],
           "lo": min(bl) - LOG_PAD, "hi": max(bl) + LOG_PAD}
    json.dump(res, open(out, "w"))
    n = defaultdict(int)
    for _, p in txs:
        n[p] += 1
    print(f"tx: metacall {n[0]}, Morpho вне Atlas {n[1]}, прочие {n[2]}; блоков для снимков {len(res['blocks'])}; "
          f"логи {res['lo']}..{res['hi']} ({res['hi'] - res['lo'] + 1} блоков)")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
