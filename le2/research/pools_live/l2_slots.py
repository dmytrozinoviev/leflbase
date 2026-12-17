"""Слой 2 (17.12): сверка слотов `ticks` / `tickBitmap` с цепью на всех пулах роутера. Пулы читаются на блоке B (как в
движке: load_static → refresh → refresh_ticks); по окну тиков строятся условия зоны (`gates._zone_preds`, вся зона =
окно) и каждое сравнивается с eth_getStorageAt на том же блоке. Расхождения — по площадке и виду (тик / слово карты).
Только чтение, бесключевые узлы; запуск — pylnist через run_probe.sh.

    python -m research.pools_live.l2_slots
"""
from __future__ import annotations

import asyncio
from collections import Counter
from pathlib import Path

from chain.rpc import Pool as RpcPool
from dex import gates
from dex.pools import Pools
from research.pools_live.check import MC, URLS, retry

ROOT = Path(__file__).resolve().parents[2]


async def main() -> None:
    read = RpcPool(URLS, "read", 8.0)
    ps = Pools.from_file(read, MC, ROOT / "networks" / "base" / "pools.json", window_ticks=4000)
    b = (await read.block_number()).value - 5
    await retry(ps.load_static, b)
    await retry(ps.refresh, b)
    await retry(ps.refresh_ticks, b)
    bad, n, kinds, venues = Counter(), Counter(), Counter(), Counter()
    ex = []
    for st in ps.pools.values():
        if st.ticks is None or not st.spacing or gates.ticks_slot(st.venue) is None:
            kinds["нет окна/слота"] += 1
            continue
        ts = gates.ticks_slot(st.venue)
        tick_slots = {gates._mkey(k, ts) for k in st.ticks}
        # зона — середина окна (±256 слов края не трогаем: окно может не совпадать с границей слова)
        lo, hi = st.lo + 256 * st.spacing, st.hi - 256 * st.spacing
        preds = gates._zone_preds(st, lo, hi) if lo < hi else []
        for pr in preds or []:
            q = pr["params"]
            slot, mask, v = int(q["slot"], 16), int(q["mask"], 16), int(q["value"], 16)
            r = await read.storage(st.addr, slot, b)
            if not r.ok:
                kinds["узел"] += 1
                continue
            kind = "тик" if slot in tick_slots else "слово"
            n[(st.venue, kind)] += 1
            if (r.value & mask) != v:
                bad[(st.venue, kind)] += 1
                if len(ex) < 12:
                    ex.append((st.addr, st.venue, kind, hex(slot)[:14], hex(r.value & mask)[:40], hex(v)[:40]))
        venues[st.venue] += 1
    print(f"блок {b}, пулов по площадкам {dict(venues)}; {dict(kinds)}")
    for k in sorted(n):
        print(f"  {k[0]:12s} {k[1]:6s}: условий {n[k]}, расхождений {bad[k]}")
    for e in ex:
        print("  пример:", *e)
    await read.close()


if __name__ == "__main__":
    asyncio.run(main())
