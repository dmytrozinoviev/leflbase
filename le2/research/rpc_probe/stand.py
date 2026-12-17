"""Стенд потока 17.12: Feed с раскладкой network.toml (без ключей) на 129 адресах (пулы + Morpho) N секунд —
запросы по узлам и методам, исходы, статистика потока, полнота: все логи окна, пришедшие по WS или HTTP, против
одного контрольного getLogs по окну. Не трогает сервис le2-base (отдельный процесс, своя копия кода).

    .venv/bin/python -m research.rpc_probe.stand [секунд]
"""
from __future__ import annotations

import asyncio
import sys
from collections import Counter

from chain import rpc
from chain.base_time import BaseClock
from chain.feed import Feed
from ops import config as cfgmod
from research.rpc_probe.probe import addrs


async def main(dur: float) -> None:
    c = cfgmod.load("base", keyed=False)
    read = rpc.Pool(c.read_urls, "read", c.rpc.timeout_s, spread=True)
    logs = rpc.Pool(c.rpc.logs, "logs", c.rpc.timeout_s, spread=True)
    clock = BaseClock(c.chain.denim_block, c.chain.denim_block, c.chain.denim_ms, c.chain.block_ms)
    ev = Counter()
    f = Feed(chain_id=c.chain.id, ws_heads=c.rpc.ws_heads, ws_logs=c.rpc.ws_logs, read=read, logs=logs, clock=clock,
             logs_limits=c.rpc.logs_limits, reconcile_blocks=c.rpc.logs_reconcile_blocks, max_head_jump=c.rpc.max_head_jump,
             ws_pause_s=c.rpc.ws_pause_s, http_heads_s=c.rpc.http_heads_s,
             log=lambda k, **kw: ev.update([f"{k}:{kw.get('src', '')}"]))
    seen: dict = {}
    f.on_log(lambda lg: seen.setdefault((lg["transactionHash"], lg["logIndex"]), int(lg["blockNumber"], 16)))
    f.set_addresses(addrs())
    tasks = f.tasks()
    h0 = (await f.wait_head(15)).n
    f.start_from(h0)
    rpc.counts(reset=True)
    await asyncio.sleep(dur)
    h1 = f.head.n
    cnt = rpc.counts(reset=True)
    for t in tasks:
        t.cancel()
    lo, hi = h0 + 1, f.cursor
    r = await logs.call("eth_getLogs", [{"fromBlock": hex(lo), "toBlock": hex(min(hi, lo + 49)), "address": f.addresses}],
                        nodes=[n for n in logs.nodes if n.host == "base-public.nodies.app"])
    ctrl = {(x["transactionHash"], x["logIndex"]) for x in (r.value or [])} if r.ok else None
    mine = {k for k, b in seen.items() if lo <= b <= min(hi, lo + 49)}
    print(f"окно {dur:.0f} с, головы {h0}→{h1} ({h1 - h0}), курсор {f.cursor} (отстаёт {h1 - (f.cursor or 0)})")
    print("поток:", {k: v for k, v in f.stats.items() if k != "first"}, "первые:", f.stats["first"])
    print("события журнала:", dict(ev))
    print(f"полнота логов {lo}..{min(hi, lo + 49)}: наши {len(mine)}, контроль {len(ctrl) if ctrl is not None else r.error}"
          f"{'' if ctrl is None else f', нет у нас {len(ctrl - mine)}, лишних {len(mine - ctrl)}'}")
    tot = Counter()
    for (h, p, m, st), v in sorted(cnt.items()):
        print(f"  {h:34} {p:5} {m:22} {st:5} {v:5}  {v / dur:.2f}/с")
        tot[(p, m)] += v
    for (p, m), v in tot.items():
        print(f"итого {p} {m}: {v / dur:.2f}/с")
    await read.close()
    await logs.close()


if __name__ == "__main__":
    asyncio.run(main(float(sys.argv[1]) if len(sys.argv) > 1 else 120))
