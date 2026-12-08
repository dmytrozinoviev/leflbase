"""Приёмка S7 (17.10): реплей сверки с рынком на 204 событиях R1y — тот же код ядра, что в бою.

Для каждого события (фикстура S3 `s3_g11_events.json.gz` = R1y / G6 + сырые transmit блока b0):
  1. обнаружение ядра: transmit наших фидов из b0 → `Detector.predict` на b0 − 1 (как S3) → Detection в `dets[b0]`;
     HF_прог < 1 → «выстрел» в режиме SIM (`shooter.fired[(b0, user)] = "sim"`) — так ядро ведёт себя в бою;
  2. сверка: блок N ликвидации → `Engine._block_liqs` (getLogs по blockHash + блум) → `Engine._reconcile` каждого
     LiquidationCall → запись `market_liq` (заёмщик, пара, премия по AaveOracle на N, ликвидатор, отправитель, индекс,
     ставка, «в блоке transmit», «почему не мы»);
  3. сравнение с R1y (`r1y_aave.json.gz`, независимый скрипт исследования): заёмщик, ликвидатор (контракт),
     отправитель (EOA), индекс, пара, премия, ставка.

    python -m triggers.chainlink_ocr.recon_replay --r1y …/gnosis/data/r1y_aave.json.gz
Нужен архивный узел (как S3): rpc.gnosischain.com.
"""
from __future__ import annotations

import argparse
import gzip
import json
import sys
import time
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import main as M
from adapters.aave_v3.book import Book
from core import config
from core.rpc import Pool
from triggers.chainlink_ocr.detect import Detection, Detector, Hit
from triggers.chainlink_ocr.feeds import feed_set
from triggers.chainlink_ocr.replay import ARCHIVE, FIXTURE, _retry, transmits_of

R1Y = (config.ROOT.parent / "liquidator_market_analysis" / "market_scan_2026-10" / "networks" / "gnosis" / "data"
       / "r1y_aave.json.gz")


def _sym(s: str) -> str:
    return (s or "").replace(".", "").lower()


def _again(fn, tries: int = 8):
    """_block_liqs ядра пишет сбой как «getLogs LiquidationCall: узел: HTTP 429» — повтор на любом RuntimeError."""
    for i in range(tries):
        try:
            return fn()
        except RuntimeError:
            if i == tries - 1:
                raise
            time.sleep(2 + 3 * i)


def engine_stub(net: config.Net, pool: Pool, book: Book) -> SimpleNamespace:
    """Ровно то состояние Engine, которое читают _block_liqs / _reconcile / _why; методы — из main.Engine."""
    e = SimpleNamespace(net=net, read=pool, logs=pool, book=book, answers=[], liqs=deque(maxlen=100000), dets={},
                        shots=deque(maxlen=50), shooter=SimpleNamespace(fired={}), alerts=[],
                        journal=SimpleNamespace(write=lambda *a, **k: None))
    e.alert = e.alerts.append
    e.paused = lambda: ""
    e.err = lambda where, ex: (_ for _ in ()).throw(ex)
    for name in ("_block_liqs", "_reconcile", "_why"):
        setattr(e, name, getattr(M.Engine, name).__get__(e))
    return e


def run(net: config.Net, fixture: Path, r1y: Path, workers: int = 3) -> dict:
    pool = Pool(ARCHIVE, "archive", timeout=30)
    book = Book(net, read=pool, logs=pool, log=lambda m: None)
    head = int(_retry(lambda: pool.get_block("latest").unwrap())["number"], 16)
    book.load_reserves(head)
    det = Detector(net, pool=pool, timeout=30, log=lambda m: None)
    ev = json.load(gzip.open(fixture, "rt"))
    truth = {(r["tx"].lower(), r["borrower"].lower()): r for r in json.load(gzip.open(r1y, "rt"))["rows"]}

    def one(rec):
        e = engine_stub(net, pool, book)
        out = {"tx": rec["tx"].lower(), "user": rec["user"].lower(), "b0": rec["b0"], "N": rec["N"], "d": rec["d"], "pp": rec["pp"]}
        try:
            fs = _retry(lambda: feed_set(pool, net.multicall3, net.aave_oracle, net.aave_pool, rec["b0"] - 1))
            trs = transmits_of(rec, set(fs))
            if trs:
                d = Detection(rec["b0"], rec["ts"], trs)
                pred = _retry(lambda: det.predict([rec["user"]], trs, rec["b0"] - 1, rec["ts"], rec["b0"]))
                c, b, h = pred[rec["user"]]
                d.hf_pred[rec["user"]] = h
                if b and h < 10 ** 18:
                    d.hits.append(Hit(rec["user"], h, 0, c, b))
                    e.shooter.fired[(rec["b0"], rec["user"])] = "sim"
                e.dets[rec["b0"]] = d
            # как аудит в бою: AnswerUpdated блока b0, «наш» — агрегатор из набора фидов
            e.answers += [{"blk": rec["b0"], "ours": agg in fs} for agg, _ in rec.get("answers", {}).values()]
            out["detected"] = bool(trs) and bool(e.dets[rec["b0"]].hits)
            hdr = _retry(lambda: pool.get_block(rec["N"]).unwrap())
            for lg in _again(lambda: e._block_liqs(hdr)):
                for _ in range(6):                       # сбой чтения tx (429) — запись без отправителя → повтор
                    _retry(lambda lg=lg: e._reconcile(rec["N"], lg))
                    if e.liqs[-1]["sender"] is not None:
                        break
                    e.liqs.pop()
                    time.sleep(3)
            out["liqs_in_block"] = len(e.liqs)
            out["answers"] = [a for a in e.answers if a["blk"] == rec["N"]]
            mine = [x for x in e.liqs if x["tx"].lower() == out["tx"] and x["user"].lower() == out["user"]]
            out["rec"] = mine[0] if mine else None
        except Exception as ex:                          # noqa: BLE001
            out["err"] = f"{type(ex).__name__}: {str(ex)[:160]}"
        return out

    with ThreadPoolExecutor(workers) as ex:
        R = list(ex.map(one, ev))

    fields = Counter()
    bad: list[str] = []
    prem = []
    why = Counter()
    debt_off: list[str] = []
    rate = Counter()
    for r in R:
        t, x = truth.get((r["tx"], r["user"])), r.get("rec")
        if t is None or x is None:
            bad.append(f"{r['tx'][:12]} N {r['N']}: {'нет в R1y' if t is None else 'сверка не нашла tx'} {r.get('err', '')}")
            continue
        chk = {"заёмщик": x["user"].lower() == t["borrower"].lower(),
               "ликвидатор": x["liquidator"].lower() == t["liquidator"].lower(),
               "отправитель": (x["sender"] or "").lower() == t["from"].lower(),
               "индекс": x["idx"] == t["idx"],
               "пара": (_sym(x["coll"]), _sym(x["debt"])) == (_sym(t["coll_sym"]), _sym(t["debt_sym"])),
               "ставка": abs(x["gwei"] - t["tip"] / 1e9) <= max(0.002, 1e-6 * t["tip"] / 1e9),
               "в блоке transmit": x["b0"] == (r["d"] == 0 and any(a["ours"] for a in r.get("answers", [])))}
        info = abs(x["debt_usd"] - t["debt_usd"]) <= 0.01 * t["debt_usd"]   # справочно: R1y — внешняя цена
        fields["долг $ ±1% (справочно)"] += info
        prem.append((x["premium"] / max(t["pp"], 1e-9), x["premium"], t["pp"], r["tx"][:12], r["N"],
                     x["premium"] / max(x["debt_usd"], 1e-9)))
        for k, v in chk.items():
            fields[k] += v
        if not info:
            debt_off.append(f"{t['debt_sym']}")
        if not all(chk.values()):
            bad.append(f"{r['tx'][:12]} N {r['N']}: " + ", ".join(
                f"{k}: ядро {_show(k, x)} R1y {_show(k, t, truth=True)}" for k, v in chk.items() if not v))
        why[x["why"].split(" (")[0].split(":")[0].split(" в блок")[0]] += 1
        rate[f"{x['premium'] / max(x['debt_usd'], 1e-9):.1%}"] += 1
    n = sum(1 for r in R if r.get("rec") and (r["tx"], r["user"]) in truth)
    prem.sort()
    print(f"S7 реплей сверки на R1y через код ядра (Engine._block_liqs → _reconcile → _why), событий {len(R)}, "
          f"премия R1y ${sum(r['pp'] for r in R):,.0f}")
    print(f"  сверка нашла tx победителя: {n}/{len(R)}; ошибок {sum('err' in r for r in R)}; "
          f"LiquidationCall в блоках N всего {sum(r.get('liqs_in_block', 0) for r in R)}")
    for k, v in fields.items():
        print(f"  {k:<24} совпало {v}/{n}")
    if debt_off:
        print(f"  долг $ ≠ R1y (>1%): {len(debt_off)} — по долгу " + ", ".join(f"{k} {v}" for k, v in Counter(debt_off).most_common())
              + "; R1y — внешняя цена (GNO волатилен, крах 45 970 0xx), ядро — AaveOracle блока N (цена пула)")
    if prem:
        prem.sort()
        q = lambda p: prem[min(len(prem) - 1, int(len(prem) * p))][0]   # noqa: E731
        print(f"  премия: ядро (факт: залог − долг по AaveOracle) ${sum(p[1] for p in prem):,.0f}, R1y (оценка: долг × "
              f"номинальный бонус) ${sum(p[2] for p in prem):,.0f}; ядро / R1y p1 {q(.01):.3f} p50 {q(.5):.3f} "
              f"p99 {q(.99):.3f}; в ±2%: {sum(abs(p[0] - 1) <= .02 for p in prem)}/{len(prem)}")
        for p in [p for p in prem if abs(p[0] - 1) > .1][:12]:
            print(f"    премия ≠: {p[3]} N {p[4]} ядро ${p[1]:,.2f} R1y ${p[2]:,.2f} (ядро / долг {p[5]:.2%})")
    print("  «почему не мы» (ядро обнаружило по transmit в b0, SIM): "
          + "; ".join(f"{k} — {v}" for k, v in why.most_common()))
    print("  премия ядра / долг (бонус × (1 − доля казны)): " + ", ".join(f"{k} — {v}" for k, v in rate.most_common(8)))
    print(f"  обнаружено ядром (HF_прог < 1): {sum(r.get('detected', False) for r in R)}/{len(R)}")
    for b in bad[:300]:
        print("  ✗ " + b)
    return {"n": len(R), "found": n, "bad": len(bad), "fields": dict(fields)}


def _show(k: str, x: dict, truth: bool = False):
    if truth:
        return {"заёмщик": x["borrower"][:10], "ликвидатор": x["liquidator"][:10], "отправитель": x["from"][:10],
                "индекс": x["idx"], "пара": f"{x['coll_sym']}/{x['debt_sym']}", "ставка": round(x["tip"] / 1e9, 3),
                "в блоке transmit": "Δ=0" if x.get("dblk") == 0 else "Δ>0", "долг $ ±1%": round(x["debt_usd"], 2)}.get(k)
    return {"заёмщик": x["user"][:10], "ликвидатор": x["liquidator"][:10], "отправитель": (x["sender"] or "")[:10],
            "индекс": x["idx"], "пара": f"{x['coll']}/{x['debt']}", "ставка": x["gwei"], "в блоке transmit": x["b0"],
            "долг $ ±1%": x["debt_usd"]}.get(k)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--network", default="gnosis")
    ap.add_argument("--fixture", default=str(FIXTURE))
    ap.add_argument("--r1y", default=str(R1Y))
    a = ap.parse_args()
    r = run(config.load(a.network), Path(a.fixture), Path(a.r1y))
    sys.exit(0 if r["found"] == r["n"] and not r["bad"] else 1)


if __name__ == "__main__":
    main()
