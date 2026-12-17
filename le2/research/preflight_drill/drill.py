"""Учения слоя 1 (17.12 вечер, аудит §9.1): симуляция планов M1 в худшей точке на живой цепи — без событий пролива.

Тень движка на копии снимка книги (le2-base `data/morpho/book.json.gz`), пулы и окна тиков — на текущем блоке. Полоса
«заранее» (`[m1] adv_band`) на время учений — 50%: стратегия строит настоящие планы на answer(R+1) по реальным позициям
рынков с Dual (как если бы следующий раунд пересёк их порог). Каждый план — через `_m1_place` движка: чтение слотов,
подмена (разлок/последний раунд/answer на пороге, доли и залог на границах стража, пулы на пороге ворот с тиком и L),
`eth_simulateV1` (тень: развёртывание Lite V3 → approveMorpho → выстрел), окупаемость. Tx нет, ключей нет.

Только на сервере (pylnist), раннером:
  bash ~/research/bin/run_probe.sh le2_preflight_drill ~/research/le2_fork/.venv/bin/python \
      ~/research/le2_fork/research/preflight_drill/drill.py <каталог с book.json.gz> @DIR@
Итог: report.txt — счёт m1_sim / m1_sim_fail по причинам, газ симуляции против модели; journal.jsonl — все записи.
"""
from __future__ import annotations

import asyncio
import collections
import json
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from chain.feed import Head  # noqa: E402
from engines.morpho import L1_FEE_TX_BYTES, MorphoEngine  # noqa: E402
from ops import config as cfgmod  # noqa: E402


async def main(snap_dir: Path, out: Path) -> None:
    root = out / "root"
    (root / "data" / "morpho").mkdir(parents=True, exist_ok=True)
    (root / "networks").symlink_to(ROOT / "networks")
    shutil.copy(snap_dir / "book.json.gz", root / "data" / "morpho" / "book.json.gz")
    cfg = cfgmod.load("base", "/nonexistent").model_copy(update={"root": root})
    eng = MorphoEngine(cfg)
    rec: list[dict] = []
    jf = open(out / "journal.jsonl", "w")

    def j(k, **kw):
        r = {"t": round(time.time(), 3), "k": k, **kw}
        rec.append(r)
        jf.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")
        return r
    eng.j = j
    dump = open(out / "sim_fail_requests.jsonl", "w")         # запросы симуляции с откатом — для разбора
    call0 = eng.sim.call

    async def call(method, params, timeout=None, nodes=None):
        r = await call0(method, params, timeout, nodes)
        try:
            calls = r.value[0]["calls"] if r.ok else []
            if any(int(c.get("status", "0x1"), 16) != 1 for c in calls):
                dump.write(json.dumps({"params": params, "calls": calls}, default=str) + "\n")
        except (TypeError, KeyError, IndexError):
            pass
        return r
    eng.sim.call = call
    try:
        assert eng.m1_virtual and eng.pre is not None, "нужна тень и [rpc] sim"
        info = await eng.books_start(light=True)
        block = info["block"]
        await eng.pools.load_static(block)
        await eng.pools.refresh(block)
        await eng.pools.refresh_ticks(block)
        blk = (await eng.read.get_block(block)).unwrap()
        eng.gas.base_wei = int(blk["baseFeePerGas"], 16)
        eng.l1_wei = await eng.gas.l1_fee(L1_FEE_TX_BYTES) or 0
        eng.feed.head = Head(n=block, hash=blk["hash"], ts=int(blk["timestamp"], 16), ms=0,
                             base_fee=eng.gas.base_wei, exact=False, src="drill", t_recv=time.time())
        eng.m1.p = eng.m1.p.model_copy(update={"adv_band": 0.5})
        print(f"блок {block}, рынков {len(eng.morpho.markets)}, позиций {len(eng.morpho.pos)}, пулов "
              f"{len(eng.pools.tracked)}, base {eng.gas.base_wei / 1e9:.4f} gwei, L1 {eng.l1_wei / 1e12:.2f} µETH")
        aggs = sorted({f.agg for f in eng.feeds.by_proxy.values() if f.kind == "dual" and f.agg})
        for agg in aggs:
            eng.m1_vbusy.clear()
            eng.m1_seen.clear()
            eng._m1_run(lambda env, a=agg: eng.m1.advance(a, env), agg=agg, kind="drill")
            while eng._m1_tasks:
                await asyncio.sleep(0.05)
        await asyncio.sleep(0.1)
    finally:
        jf.close()
        dump.close()
        await eng.close()

    ok = [r for r in rec if r["k"] == "m1_sim"]
    bad = [r for r in rec if r["k"] == "m1_sim_fail"]
    print(f"агрегаторов Dual {len(aggs)}, планов на симуляции {len(ok) + len(bad)}: прошли {len(ok)}, "
          f"не прошли {len(bad)}")
    why = collections.Counter(r["why"][:90] for r in bad)
    for w, n in why.most_common():
        print(f"  {n:3d}  {w}")
    if ok:
        rat = sorted(r["gas"] / r["gas_exp"] for r in ok if r.get("gas_exp"))
        ms = sorted(r["ms"] for r in ok + bad)
        print(f"газ симуляции / модель: min {rat[0]:.2f} p50 {rat[len(rat) // 2]:.2f} max {rat[-1]:.2f}; "
              f"время p50 {ms[len(ms) // 2]:.0f} мс, max {ms[-1]:.0f} мс")
    for r in (ok + bad)[:40]:
        print(json.dumps({k: r.get(k) for k in ("k", "key", "klass", "gas", "gas_worst", "gas_cur", "gas_exp",
                                                 "profit_eth", "cost_eth", "ms", "node", "why")},
                         ensure_ascii=False))
    m1 = eng.m1.summary()
    print("причины стратегии:", json.dumps(m1.get("why", {}), ensure_ascii=False))
    print("счёт симуляции:", eng.pre.stats)


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]), Path(sys.argv[2])))
