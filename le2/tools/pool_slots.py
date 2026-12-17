"""Золотые векторы слотов пулов для ворот (`dex/gates.py`): где в хранилище лежат sqrtPriceX96 и liquidity.

Для каждого пула `networks/<сеть>/pools.json` на одном блоке: `slot0()` и `liquidity()` против `eth_getStorageAt` слотов
0..MAX_SLOT; слот √P — младшие 160 бит равны sqrtPriceX96, слот L — младшие 128 бит равны liquidity. Итог — по
площадкам: найденные слоты и согласие (все пулы площадки — один слот). Только чтение; запуск — с сервера, бесключевые
узлы, ≈ 17 запросов на пул, малыми дозами:
    python -m tools.pool_slots [--block N] [--venue pancake] [--max 8]
Сверено в v1 10.11: √P — Uniswap/Pancake 0, SlipStream 6 (128 пулов). L (17.12, все пулы площадок, с le2-base): Uniswap 4,
Pancake 5, slipstreamN 13, slipstream / slipstream2 / slipstream3 — 16 (`dex/gates.py` LIQ_SLOT).
"""
from __future__ import annotations

import argparse
import asyncio
import json
from collections import defaultdict

from chain.rpc import Pool
from dex.pools import S_LIQ, S_SLOT0
from ops import config

MAX_SLOT = 24                 # 17.12: у старых SlipStream L в слоте 16 — прежний предел 16 (0..15) его не видел
PAUSE_S = 0.3


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--block", type=int, default=0)
    ap.add_argument("--venue", default="")
    ap.add_argument("--max", type=int, default=6, help="пулов на площадку")
    a = ap.parse_args()
    cfg = config.load()
    read = Pool(cfg.rpc.read, "slots", timeout=10)
    blk = a.block or int((await read.call("eth_blockNumber", [])).value, 16) - 5
    table = json.loads((cfg.root / "networks" / cfg.chain.name / "pools.json").read_text())
    per: dict[str, list[str]] = defaultdict(list)
    for p in table:
        if (not a.venue or p["venue"] == a.venue) and len(per[p["venue"]]) < a.max:
            per[p["venue"]].append(p["pool"].lower())
    found: dict[str, dict[str, list]] = defaultdict(lambda: {"sqrtp": [], "liq": []})
    for venue, pools in per.items():
        for addr in pools:
            s0 = await read.eth_call(addr, S_SLOT0, blk)
            lq = await read.eth_call(addr, S_LIQ, blk)
            if not (s0.ok and lq.ok):
                print(f"{venue} {addr}: нет slot0/liquidity ({s0.error or lq.error})")
                continue
            sp, L = int.from_bytes(s0.value[:32], "big"), int.from_bytes(lq.value[:32], "big")
            hit_p, hit_l = [], []
            for k in range(MAX_SLOT):
                r = await read.storage(addr, k, blk)
                await asyncio.sleep(PAUSE_S)
                if not r.ok:
                    continue
                if r.value & ((1 << 160) - 1) == sp:
                    hit_p.append(k)
                if L and r.value & ((1 << 128) - 1) == L:
                    hit_l.append(k)
            found[venue]["sqrtp"].append(hit_p)
            found[venue]["liq"].append(hit_l)
            print(f"{venue} {addr}: √P в слотах {hit_p}, L={L} в слотах {hit_l}", flush=True)
    print(f"\nблок {blk}; итог по площадкам (слот, общий для всех пулов площадки):")
    for venue, f in found.items():
        common = {k: set.intersection(*(set(x) for x in f[k])) if f[k] else set() for k in ("sqrtp", "liq")}
        print(f"  {venue}: пулов {len(f['sqrtp'])}; √P {sorted(common['sqrtp'])}; L {sorted(common['liq'])}")
    for n in read.nodes:
        await n.close()


if __name__ == "__main__":
    asyncio.run(main())
