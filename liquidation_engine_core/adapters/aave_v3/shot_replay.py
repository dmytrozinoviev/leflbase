"""Приёмка S4 (а): реплей выстрела по событиям года — что ядро само построило бы и сколько бы взяло.

По фикстуре S3 (204 события G11: b0, заёмщик, сырые transmit блока b0) на архивном узле, для каждого события:
книга на b0 − 1 (резервы + позиция заёмщика, как в живой книге) → Detector.predict под override всех transmit b0
(+ цены оракула тем же вызовом) → Shooter.choose: план пар, маршруты по графу [pools], симуляция `liquidate`
виртуальным контрактом (код из артефакта через state override, профит — из ProfitTooLow) → лучший вариант.
Сравнение — с премией события (pp, $): наш профит после флеша и выхода против бонуса, который взял победитель.

    python -m adapters.aave_v3.shot_replay [--only b0,b0…] [--top N] [--out data/s4_replay.json.gz]
"""
from __future__ import annotations

import argparse
import gzip
import json
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from adapters.aave_v3 import hf as H
from adapters.aave_v3.book import Book
from adapters.aave_v3.shot import Shooter
from core import config
from core.rpc import Pool
from triggers.chainlink_ocr.detect import Detection, Detector, Hit
from triggers.chainlink_ocr.feeds import feed_set
from triggers.chainlink_ocr.replay import ARCHIVE, FIXTURE, _retry, transmits_of


def event_book(net: config.Net, pool: Pool, user: str, block: int) -> Book:
    """Книга одного заёмщика на блоке: резервы + e-mode + позиция — тем же кодом, что живая книга."""
    b = Book(net, read=pool, logs=pool, log=lambda m: None, snap_path=Path("/dev/null"))
    _retry(lambda: b.load_reserves(block))
    prices = _retry(lambda: b._prices(block))
    _retry(lambda: b.refresh([user], block, prices))
    return b


def one(net: config.Net, pool: Pool, rec: dict) -> dict:
    r = {"b0": rec["b0"], "pp": rec["pp"], "d": rec["d"], "user": rec["user"]}
    try:
        b = event_book(net, pool, rec["user"], rec["b0"] - 1)
        if rec["user"] not in b.positions:
            r["verdict"] = "no_position"
            return r
        fs = _retry(lambda: feed_set(pool, net.multicall3, net.aave_oracle, net.aave_pool, rec["b0"] - 1))
        trs = transmits_of(rec, set(fs))
        if not trs:
            r["verdict"] = "no_transmit"
            return r
        det = Detector(net, book=b, pool=pool, timeout=30, log=lambda m: None)
        prices: dict[str, int] = {}
        pred = _retry(lambda: det.predict([rec["user"]], trs, rec["b0"] - 1, rec["ts"], rec["b0"], prices=prices))
        c, dbt, hf = pred[rec["user"]]
        r["hf"] = hf / H.WAD
        if hf >= H.WAD:
            r["verdict"] = "hf_ge_1"
            return r
        d = Detection(rec["b0"], rec["ts"], trs, prices=prices)
        hit = Hit(rec["user"], hf, b.positions[rec["user"]].hf, c, dbt)
        sh = Shooter(net, b, pool=pool, log=lambda m: None, liquidator="", timeout=30)
        t0 = time.perf_counter()
        for i in range(4):                                # сбой узлов архива ≠ вердикт: повтор, пока не будет ответа
            o = sh.choose(d, [hit])[0]
            if not o.blind:
                break
            time.sleep(3 + 3 * i)
        r["ms"] = (time.perf_counter() - t0) * 1000
        r["verdict"] = "blind" if o.blind else o.verdict
        r["n_sims"] = len(o.sims)
        r["st"] = dict(Counter(s.status for s in o.sims))
        r["errs"] = sorted({s.err for s in o.sims if s.err})[:5]
        if o.best and not o.blind:
            s = o.best
            r.update(usd=s.usd, plan_usd=s.plan.exp_base / b.base_unit, pair=f"{s.plan.coll_sym}/{s.plan.debt_sym}",
                     route=s.route.label, flash="balancer" if s.flash == 1 else "pool", why=s.plan.why,
                     size=round(s.plan.debt_amt / max(1, b.positions[rec["user"]].debt.get(s.plan.debt, 1)), 3),
                     n_hops=len(s.route.hops))
        else:
            pos = b.positions[rec["user"]]
            r["pairs"] = [f"{b.reserves[c].symbol}/{b.reserves[d_].symbol}" for c in pos.coll for d_ in pos.debt]
    except Exception as e:                                  # noqa: BLE001
        r["verdict"] = "err"
        r["err"] = f"{type(e).__name__}: {str(e)[:200]}"
    return r


def report(R: list[dict]) -> None:
    W = sum(r["pp"] for r in R)
    got = [r for r in R if r.get("usd")]
    print(f"S4 реплей выстрела по событиям года (архив, виртуальный контракт): событий {len(R)}, премия ${W:,.0f}")
    print("  вердикты: " + ", ".join(f"{k} {v}" for k, v in Counter(r['verdict'] for r in R).most_common()))
    pp_got = sum(r["pp"] for r in got)
    print(f"  🎯 выстрел с профитом: {len(got)} событий, премия этих событий ${pp_got:,.0f} ({pp_got / W:.0%}), "
          f"наш профит симуляции ${sum(r['usd'] for r in got):,.0f}")
    rat = sorted(r["usd"] / r["pp"] for r in got if r["pp"] > 0)
    if rat:
        q = lambda x: rat[min(len(rat) - 1, int(len(rat) * x))]   # noqa: E731
        print(f"  профит / премия победителя: p10 {q(.1):.2f}, p50 {q(.5):.2f}, p90 {q(.9):.2f}; "
              f"≥ 0.9 — {sum(x >= .9 for x in rat)}/{len(rat)}")
    print("  пары: " + ", ".join(f"{k} {v}" for k, v in Counter(r['pair'] for r in got).most_common()))
    print("  флеш: " + ", ".join(f"{k} {v}" for k, v in Counter(r['flash'] for r in got).most_common())
          + "; размер: " + ", ".join(f"{k} {v}" for k, v in Counter(r['why'] for r in got).most_common()))
    print("  пути: " + "; ".join(f"{k} — {v}" for k, v in Counter(r['route'] for r in got).most_common(8)))
    ms = sorted(r["ms"] for r in got)
    if ms:
        print(f"  план + симуляция (архив), мс: p50 {ms[len(ms) // 2]:.0f}, p90 {ms[int(len(ms) * .9)]:.0f}")
    miss = sorted((r for r in R if not r.get("usd") and r["verdict"] not in ("no_transmit",)), key=lambda r: -r["pp"])
    print(f"  без выстрела (кроме «нет transmit»): {len(miss)}, премия ${sum(r['pp'] for r in miss):,.0f}")
    for r in miss[:15]:
        print(f"    ✗ b0 {r['b0']} ${r['pp']:,.0f} {r['user'][:10]} {r['verdict']} {r.get('pairs', '')} "
              f"{r.get('st', '')} {('; '.join(r.get('errs', [])) or r.get('err', ''))[:160]}")
    low = sorted((r for r in got if r["usd"] < 0.8 * r["pp"]), key=lambda r: -r["pp"])
    print(f"  профит < 80% премии: {len(low)}")
    for r in low[:12]:
        print(f"    · b0 {r['b0']} ${r['pp']:,.0f} → ${r['usd']:,.0f} {r['pair']} {r['route']} ({r['why']}, "
              f"размер {r['size']})")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--network", default="gnosis")
    ap.add_argument("--fixture", default=str(FIXTURE))
    ap.add_argument("--only", default="")
    ap.add_argument("--top", type=int, default=0)
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--out", default=str(config.ROOT / "data" / "s4_replay.json.gz"))
    a = ap.parse_args()
    net = config.load(a.network)
    pool = Pool(ARCHIVE, "archive", timeout=30)
    ev = json.load(gzip.open(a.fixture, "rt"))
    if a.only:
        keep = {int(x) for x in a.only.split(",")}
        ev = [e for e in ev if e["b0"] in keep]
    if a.top:
        ev = sorted(ev, key=lambda e: -e["pp"])[:a.top]
    t0 = time.time()
    with ThreadPoolExecutor(a.workers) as ex:
        R = list(ex.map(lambda e: one(net, pool, e), ev))
    report(R)
    print(f"  ({time.time() - t0:.0f} с)")
    with gzip.open(a.out, "wt") as f:
        json.dump(R, f)


if __name__ == "__main__":
    main()
