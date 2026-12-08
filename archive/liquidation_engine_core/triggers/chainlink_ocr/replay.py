"""Приёмка S3 (а): реплей G11 через код ядра — поймали бы мы ликвидации года ДО блока transmit.

    build  g6_leaders.json.gz (204 события R1y / G6) + цепь → фикстура tests/fixtures/s3_g11_events.json.gz:
           заёмщик (LiquidationCall в tx победителя), ts(b0), сырые tx transmit блока b0 (to, input, idx),
           истина AnswerUpdated блока b0 (агрегатор, current) — для офлайн-теста декодера.
    run    по фикстуре: каждая tx b0 → decode.from_tx (только фиды network.toml) → Detector.predict на b0 − 1
           (набор фидов — с цепи на b0 − 1: feeds.feed_set, агрегаторы за год менялись)
           с override всех transmit и blockOverrides {number: b0, time: ts(b0)} → HF_прог < 1?
           Плюс HF_до (b0 − 1 без подмены, должно быть ≥ 1) и HF_факт (b0, < 1).

    python -m triggers.chainlink_ocr.replay build --g6 …/gnosis/data/g6_leaders.json.gz
    python -m triggers.chainlink_ocr.replay run
Нужен архивный узел (eth_call на блоках годичной давности): rpc.gnosischain.com (так шёл G11).
"""
from __future__ import annotations

import argparse
import gzip
import json
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from eth_abi import decode
from eth_utils import keccak

from adapters.aave_v3 import hf as H
from core import config
from core.multicall import aggregate
from core.rpc import Pool
from triggers.chainlink_ocr.decode import ANSWER_UPDATED, from_tx
from triggers.chainlink_ocr.detect import Detector
from triggers.chainlink_ocr.feeds import feed_set

FIXTURE = config.ROOT / "tests" / "fixtures" / "s3_g11_events.json.gz"
ARCHIVE = ["https://rpc.gnosischain.com", "https://rpc.gnosis.gateway.fm"]
LIQ = "0x" + keccak(text="LiquidationCall(address,address,address,uint256,uint256,address,bool)").hex()


def _retry(fn, tries: int = 8):
    """Инструмент приёмки, не горячий путь: сбой пула (429 бесплатных узлов) — пауза и повтор; NEG — сразу наверх."""
    for i in range(tries):
        try:
            return fn()
        except RuntimeError as e:
            m = str(e)
            if not (m.startswith("fail") or ": fail " in m) or i == tries - 1:   # Res.unwrap / MulticallError
                raise
            time.sleep(2 + 3 * i)


def build(net: config.Net, g6: str, out: Path, workers: int = 3) -> None:
    pool = Pool(ARCHIVE, "archive", timeout=30)
    ev = json.load(gzip.open(g6, "rt"))

    def one(e):
        b0 = e["b0"]
        rec = {"b0": b0, "N": e["N"], "d": e["d"], "pp": e["pp"], "tx": e["tx"]}
        rc = _retry(lambda: pool.call("eth_getTransactionReceipt", [e["tx"]]).unwrap())
        lg = [x for x in rc["logs"] if x["topics"][0] == LIQ and x["address"].lower() == net.aave_pool.lower()]
        rec["user"] = "0x" + lg[0]["topics"][3][-40:]
        blk = _retry(lambda: pool.get_block(b0, True).unwrap())
        rec["ts"] = int(blk["timestamp"], 16)
        rec["base"] = int(blk.get("baseFeePerGas") or "0x0", 16)
        rec["txs"] = [{"i": i, "hash": blk["transactions"][i]["hash"], "to": blk["transactions"][i]["to"],
                       "input": blk["transactions"][i]["input"], "from": blk["transactions"][i]["from"],
                       "gasPrice": blk["transactions"][i].get("gasPrice"), "type": blk["transactions"][i].get("type")}
                      for i, _ in e["tb0"]]
        logs = _retry(lambda: pool.call("eth_getLogs", [{"blockHash": blk["hash"], "topics": [ANSWER_UPDATED]}]).unwrap())
        rec["answers"] = {x["transactionHash"].lower(): [x["address"].lower(), decode(["int256"], bytes.fromhex(x["topics"][1][2:]))[0]]
                          for x in logs}
        return rec

    with ThreadPoolExecutor(workers) as ex:
        recs = list(ex.map(one, ev))
    out.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(out, "wt") as f:
        json.dump(recs, f)
    print(f"фикстура {out}: событий {len(recs)}, tx transmit {sum(len(r['txs']) for r in recs)}, "
          f"AnswerUpdated {sum(len(r['answers']) for r in recs)}, {out.stat().st_size / 1e6:.2f} МБ")


def transmits_of(rec: dict, feeds):
    out = []
    for t in rec["txs"]:
        tr = from_tx(t, t["i"], rec.get("base", 0), feeds)
        if tr:
            out.append(tr)
    return out


def run(net: config.Net, path: Path, workers: int = 3) -> dict:
    pool = Pool(ARCHIVE, "archive", timeout=30)
    det = Detector(net, pool=pool, timeout=30, log=lambda m: None)
    ev = json.load(gzip.open(path, "rt"))

    def hf_plain(user, block):
        o = _retry(lambda: aggregate(pool, net.multicall3, [(net.aave_pool, H.enc_account(user))], block, timeout=30))
        return H.decode_account(o[0])[5]

    def one(rec):
        r = {"b0": rec["b0"], "pp": rec["pp"], "d": rec["d"], "user": rec["user"]}
        try:
            fs = _retry(lambda: feed_set(pool, net.multicall3, net.aave_oracle, net.aave_pool, rec["b0"] - 1))
            r["feeds"] = sorted(fs)
            trs = transmits_of(rec, set(fs))
            r["n_tr"] = len(trs)
            r["aggs"] = sorted({t.aggregator for t in trs})
            if not trs:
                return r
            t0 = time.perf_counter()
            pred = _retry(lambda: det.predict([rec["user"]], trs, rec["b0"] - 1, rec["ts"], rec["b0"]))
            r["ms"] = (time.perf_counter() - t0) * 1000
            r["hf_pred"] = pred[rec["user"]][2]
            r["hf_before"] = hf_plain(rec["user"], rec["b0"] - 1)
            r["hf_fact"] = hf_plain(rec["user"], rec["b0"])
        except Exception as e:                          # noqa: BLE001
            r["err"] = f"{type(e).__name__}: {str(e)[:150]}"
        return r

    with ThreadPoolExecutor(workers) as ex:
        R = list(ex.map(one, ev))
    ok = [r for r in R if "hf_pred" in r]
    caught = [r for r in ok if r["hf_pred"] < H.WAD]
    W = H.WAD
    print(f"S3 реплей G11 через код ядра (decode.from_tx → override.build_state → Detector.predict), {len(R)} событий, "
          f"премия ${sum(r['pp'] for r in R):,.0f}")
    print(f"  посчитано {len(ok)}; ошибок {sum('err' in r for r in R)}; без transmit наших фидов "
          f"{sum(r.get('n_tr') == 0 for r in R)}")
    print(f"  HF_до ≥ 1: {sum(r['hf_before'] >= W for r in ok)}/{len(ok)}")
    print(f"  🎯 поймали (HF_прог < 1): {len(caught)}/{len(ok)}, премия ${sum(r['pp'] for r in caught):,.0f} из "
          f"${sum(r['pp'] for r in ok):,.0f}")
    print(f"  HF_факт < 1: {sum(r['hf_fact'] < W for r in ok)}/{len(ok)}")
    dd = sorted(abs(r["hf_pred"] - r["hf_fact"]) / r["hf_fact"] for r in ok)
    if dd:
        print(f"  |HF_прог − HF_факт| / HF_факт: p50 {dd[len(dd) // 2]:.1e}, p99 {dd[int(len(dd) * .99)]:.1e}, "
              f"max {dd[-1]:.1e}; точно до wei {sum(r['hf_pred'] == r['hf_fact'] for r in ok)}/{len(ok)}")
    ms = sorted(r["ms"] for r in ok)
    if ms:
        print(f"  eth_call архива, мс: p50 {ms[len(ms) // 2]:.0f}")
    toml = set(net.feeds)
    hist = Counter(a for r in ok for a in r["aggs"])
    print(f"  агрегаторов фидов Aave за год (с цепи на b0 − 1): {len({a for r in R for a in r.get('feeds', [])})}; "
          f"сработавших в b0: {len(hist)}, из них в network.toml: {len(set(hist) & toml)}")
    print("  по числу transmit в b0: " + ", ".join(f"{k}: {v}" for k, v in sorted(Counter(r['n_tr'] for r in ok).items())))
    for r in [r for r in ok if r["hf_pred"] >= W][:20]:
        print(f"  ✗ промах b0 {r['b0']} ${r['pp']:,.0f} {r['user']} HF до {r['hf_before'] / W:.6f} прог "
              f"{r['hf_pred'] / W:.6f} факт {r['hf_fact'] / W:.6f}")
    for r in [r for r in R if "err" in r][:10]:
        print(f"  ✗ b0 {r['b0']} {r['err']}")
    return {"n": len(R), "ok": len(ok), "caught": len(caught), "err": sum("err" in r for r in R)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["build", "run"])
    ap.add_argument("--network", default="gnosis")
    ap.add_argument("--g6")
    ap.add_argument("--fixture", default=str(FIXTURE))
    a = ap.parse_args()
    net = config.load(a.network)
    if a.cmd == "build":
        if not a.g6:
            sys.exit("--g6 обязателен")
        build(net, a.g6, Path(a.fixture))
    else:
        r = run(net, Path(a.fixture))
        sys.exit(0 if r["caught"] == r["ok"] and not r["err"] else 1)


if __name__ == "__main__":
    main()
