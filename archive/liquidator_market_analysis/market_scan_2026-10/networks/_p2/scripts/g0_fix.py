#!/usr/bin/env python3
"""G0 — дообогащение событий скана, которые остались `segment=unknown` (Mantle/Gnosis сканировались 08.10 до фикса
nonnull-ретрая 09.10 05:34: узел ещё не видел tx → 'NoneType' has no attribute 'get'). Повторяет enrich ms_scan
(txr → segment → комиссия) только для них и пишет полный файл событий рядом.

    python g0_fix.py --chains ../chains.json --chain 5000 --events ../out/5000.json.gz --out ../out/5000.fixed.json.gz
"""
import argparse
import gzip
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from p2lib import chain, log
from ms_scan import PROTOCOLS, Prices, price_events, segment, txr


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chains", required=True)
    ap.add_argument("--chain", type=int, required=True)
    ap.add_argument("--events", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    c = chain(a.chains, a.chain)
    d = json.load(gzip.open(a.events))
    todo = [e for e in d["events"] if e.get("segment") == "unknown"]
    log(f"{c.name}: событий {len(d['events'])}, unknown {len(todo)}")

    def enrich(e):
        try:
            x = txr(c, e["tx"])
            seg, okind = segment(x, e["log_index"])
            e.update(tx_from=x["from"], tx_to=x["to"], sel=x["sel"], tx_index=x["index"], eff_gwei=round(x["eff_gwei"], 5),
                     tip_gwei=x["tip_gwei"], gas_used=x["gas_used"], fee_native=x["fee_native"], segment=seg,
                     oracle_kind=okind, liq_in_tx=sum(1 for _, t, _ in x["logs"] if t in PROTOCOLS))
            e.pop("tx_error", None)
        except Exception as ex:                         # noqa: BLE001
            e.update(segment="unknown", tx_error=str(ex)[:100])
        return e
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(enrich, todo))
    price_events(c, todo, Prices(log))
    json.dump(d, gzip.open(a.out, "wt"), default=str)
    print(f"G0 {c.name}: unknown {len(todo)} → " + ", ".join(f"{k} {v}" for k, v in Counter(e['segment'] for e in todo).items())
          + f"; премия этих событий ${sum(max(0, e.get('premium_usd') or 0) for e in todo):,.0f} "
          + f"(open ${sum(max(0, e.get('premium_usd') or 0) for e in todo if e['segment'] == 'open'):,.0f})")
    print("сегменты всего: " + ", ".join(f"{k} {v}" for k, v in Counter(e.get('segment') for e in d['events']).items()))
    ok = Counter(e.get("oracle_kind") for e in todo if e["segment"] == "oracle_in_tx")
    if ok:
        print("oracle_in_tx среди дообогащённых: " + ", ".join(f"{k} {v}" for k, v in ok.items()))


if __name__ == "__main__":
    main()
