"""G1 (3а п.2): стенд живых пулов на цепи. Все пулы networks/base/pools.json читаются на блоке B, затем события за
(B, B+N] из eth_getLogs проигрываются через Pools.apply_log (как в движке), и состояние сверяется с чтением на B+N:
√P, tick, L (drift), окно тиков (ticks_drift), резервы (bal — справка: Flash/CollectProtocol/переводы не ведём).
Повтор R раз подряд. Только чтение, бесключевой Tenderly; запуск — pylnist через run_probe.sh.

    python -m research.pools_live.check [N блоков] [R повторов]
"""
from __future__ import annotations

import asyncio
import sys
from collections import Counter
from pathlib import Path

from chain.rpc import Pool as RpcPool
from chain.multicall import MulticallError
from dex.pools import Pools, decode_event


async def retry(f, *a):
    """429 бесключевых узлов — не вердикт: повтор с паузой."""
    for i in range(6):
        try:
            return await f(*a)
        except MulticallError as e:
            print(f"   повтор {i + 1}: {str(e)[:120]}", flush=True)
            await asyncio.sleep(10 * (i + 1))
    raise SystemExit("узлы не отвечают")

ROOT = Path(__file__).resolve().parents[2]
URLS = ["https://base.gateway.tenderly.co", "https://base.drpc.org", "https://base-rpc.publicnode.com",
        "https://mainnet.base.org", "https://base-mainnet.public.blastapi.io"]     # бесключевые; Ankr/Alchemy — нет
LOGS = ["https://base.gateway.tenderly.co"]                                        # 1000 адресов на getLogs
MC = "0xcA11bde05977b3631167028862bE2a173976CA11"


async def logs(read: RpcPool, addrs: list[str], frm: int, upto: int) -> list[dict]:
    out = []
    for a in range(frm, upto + 1, 500):
        for i in range(6):
            r = await read.call("eth_getLogs", [{"fromBlock": hex(a), "toBlock": hex(min(a + 499, upto)),
                                                 "address": addrs}], timeout=30)
            if r.ok:
                break
            await asyncio.sleep(10 * (i + 1))
        else:
            raise SystemExit(f"getLogs {a}: {r.error[:200]}")
        out += r.value
    return sorted(out, key=lambda x: (int(x["blockNumber"], 16), int(x["logIndex"], 16)))


async def one(read: RpcPool, lp: RpcPool, n: int) -> dict:
    ps = Pools.from_file(read, MC, ROOT / "networks" / "base" / "pools.json", window_ticks=4000)
    ps.live, ps.stream_ok = True, (lambda: True)
    head = (await read.block_number()).unwrap() - 10
    b0 = head - n
    await retry(ps.load_static, b0)
    ps.track(set(ps.by_pair))
    await retry(ps.refresh, b0, sorted(ps.tracked))
    await retry(ps.refresh_ticks, b0, sorted(ps.tracked))
    ok0 = [a for a in ps.tracked if ps.pools[a].blk and ps.pools[a].tblk]
    lg = await logs(lp, sorted(ps.tracked), b0 + 1, head)
    lg2 = await logs(lp, sorted(ps.tracked), b0 + 1, head)                # второй раз: узел мог отдать неполно
    if len(lg2) != len(lg):
        print(f"   логи: {len(lg)} ≠ {len(lg2)} — беру больший", flush=True)
        lg = max(lg, lg2, key=len)
    kinds = Counter((ev[1] if (ev := decode_event(x)) else "чужое") for x in lg)
    for x in lg:
        ps.apply_log(x)
    bal = {a: (ps.pools[a].bal0, ps.pools[a].bal1) for a in ok0}
    dirty = [a for a in ok0 if ps.pools[a].dirty]
    await retry(ps.refresh, head, ok0)
    await retry(ps.refresh_ticks, head, ok0)
    bal_off = sum(1 for a in ok0 if bal[a] != (ps.pools[a].bal0, ps.pools[a].bal1))
    return {"blocks": f"{b0}..{head}", "pools": len(ps.tracked), "read_ok": len(ok0), "events": dict(kinds),
            "checked": ps.stats["checked"], "ticks_checked": ps.stats["ticks_checked"],
            "drift": ps.stats["drift"], "ticks_drift": ps.stats["ticks_drift"], "out_of_order": ps.stats["out_of_order"],
            "dirty": len(dirty), "bal_off": bal_off, "detail": ps.take_drift()}


async def main() -> None:
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 300
    reps = int(sys.argv[2]) if len(sys.argv) > 2 else 3
    read, lp = RpcPool(URLS, "read", 20.0, spread=True), RpcPool(LOGS, "logs", 30.0)
    tot = Counter()
    for i in range(reps):
        r = await one(read, lp, n)
        tot.update({k: r[k] for k in ("checked", "ticks_checked", "drift", "ticks_drift", "out_of_order", "dirty",
                                      "bal_off", "read_ok")})
        tot.update(r["events"])
        print(f"#{i + 1}", {k: v for k, v in r.items() if k != "detail"}, flush=True)
        for d in r["detail"]:
            print("   расхождение", d, flush=True)
        await asyncio.sleep(5)
    print(f"ИТОГ G1 стенд: {reps} × {n} блоков: {dict(tot)}", flush=True)
    await read.close()
    await lp.close()


if __name__ == "__main__":
    asyncio.run(main())
