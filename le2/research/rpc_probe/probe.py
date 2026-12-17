"""Проба бесключевых узлов Base методами пути le2 (17.12.2026, раскладка RPC). Запуск — на le2-base (прод-машина):

    .venv/bin/python -m research.rpc_probe.probe > data/runs/rpc_probe_<время>.txt

На узел: chainId; отставание головы и задержка (blockNumber ×5); eth_call aggregate3 ×150 на блоке; getLogs
5 блоков × 129 адресов (пулы + Morpho) — полнота против объединения узлов; потолок адресов (10/50/129/400) и блоков
(100/1000/5000, один адрес); очередь из 10 параллельных getLogs — сколько 429. WS: newHeads и logs (129 адресов) 20 с —
кто первый по голове и полнота логов против HTTP того же диапазона. Нагрузка — единицы запросов на узел.
Ключевых узлов нет (правило 15.12), Ankr/Alchemy нет.
"""
from __future__ import annotations

import asyncio
import json
import statistics
import time
from pathlib import Path

import aiohttp

HTTP = ["https://base-rpc.publicnode.com", "https://base.gateway.tenderly.co", "https://base.drpc.org",
        "https://base-mainnet.public.blastapi.io", "https://mainnet.base.org", "https://developer-access-mainnet.base.org",
        "https://base.llamarpc.com", "https://base.meowrpc.com", "https://base-public.nodies.app",
        "https://endpoints.omniatech.io/v1/base/mainnet/public", "https://base.api.onfinality.io/public",
        "https://api.zan.top/base-mainnet", "https://base.rpc.subquery.network/public", "https://gateway.tenderly.co/public/base",
        "https://rpc.notadegen.com/base", "https://base.lava.build"]
WS = ["wss://base-rpc.publicnode.com", "wss://base.gateway.tenderly.co", "wss://base.drpc.org",
      "wss://base-mainnet.public.blastapi.io", "wss://mainnet-preconf.base.org", "wss://base.callstaticrpc.com",
      "wss://base.llamarpc.com", "wss://base-public.nodies.app"]
MC3 = "0xcA11bde05977b3631167028862bE2a173976CA11"
MORPHO = "0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb"
HDR = {"Content-Type": "application/json", "User-Agent": "le2/1"}
ROOT = Path(__file__).resolve().parents[2]


def addrs_extra() -> list[str]:
    """Адреса сверх пулов (до 160, как у движка): Chainlink-агрегаторы и токены — любые живые; здесь — фиктивные."""
    return ["0x" + f"{i:040x}" for i in range(1, 40)]


def addrs() -> list[str]:
    pools = json.loads((ROOT / "networks/base/pools.json").read_text())
    return [MORPHO] + [p["pool"].lower() for p in pools]


async def call(s: aiohttp.ClientSession, url: str, method: str, params: list, timeout: float = 8.0):
    t0 = time.perf_counter()
    try:
        async with s.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                          timeout=aiohttp.ClientTimeout(total=timeout)) as r:
            txt = await r.text()
            ms = (time.perf_counter() - t0) * 1000
            if r.status != 200:
                return None, f"HTTP {r.status} {txt[:80]}", ms
            d = json.loads(txt)
            if "error" in d:
                return None, str(d["error"])[:100], ms
            return d.get("result"), None, ms
    except Exception as e:  # noqa: BLE001
        return None, f"{type(e).__name__}: {str(e)[:80]}", (time.perf_counter() - t0) * 1000


def agg3(n: int) -> str:
    # aggregate3([(MC3, true, getEthBalance(MC3))] × n)
    sel, inner = "82ad56cb", "4d2301cc" + MC3[2:].lower().rjust(64, "0")
    head = (32).to_bytes(32, "big").hex() + n.to_bytes(32, "big").hex()
    elem = (MC3[2:].lower().rjust(64, "0") + "1".rjust(64, "0") + (96).to_bytes(32, "big").hex()
            + (36).to_bytes(32, "big").hex() + inner + "0" * 56)
    size = len(elem) // 2
    offs = "".join((32 * n + i * size).to_bytes(32, "big").hex() for i in range(n))
    return "0x" + sel + head + offs + elem * n


async def probe_http(s, url, head, A, ref):
    out = {"url": url}
    cid, err, _ = await call(s, url, "eth_chainId", [])
    if cid is None or int(cid, 16) != 8453:
        out["dead"] = err or f"chain {cid}"
        return out
    lat, lag = [], []
    for _ in range(5):
        v, err, ms = await call(s, url, "eth_blockNumber", [])
        if v:
            lat.append(ms)
            lag.append(head() - int(v, 16))
    out["bn_ms"] = round(statistics.median(lat)) if lat else None
    out["lag"] = max(lag) if lag else None
    b = head() - 3
    v, err, ms = await call(s, url, "eth_call", [{"to": MC3, "data": agg3(150)}, hex(b)])
    out["mc150"] = f"ok {ms:.0f} мс" if v and len(v) > 1000 else f"✗ {err}"
    lo, hi = ref["range"]
    v, err, ms = await call(s, url, "eth_getLogs", [{"fromBlock": hex(lo), "toBlock": hex(hi), "address": A}])
    if v is not None:
        keys = {(x["transactionHash"], x["logIndex"]) for x in v}
        ref["sets"][url] = keys
        out["logs129"] = f"ok {len(v)} {ms:.0f} мс"
    else:
        out["logs129"] = f"✗ {err}"
    caps = []
    for n in (10, 50, 160, 400):
        aa = (A * 4)[:n]
        v, err, _ = await call(s, url, "eth_getLogs", [{"fromBlock": hex(lo), "toBlock": hex(hi), "address": aa}])
        caps.append(f"{n}:{'ok' if v is not None else '✗'}")
    out["addr_cap"] = " ".join(caps)
    caps = []
    for n in (100, 1000, 5000):
        v, err, ms = await call(s, url, "eth_getLogs", [{"fromBlock": hex(b - n + 1), "toBlock": hex(b), "address": [MORPHO]}],
                                timeout=15)
        caps.append(f"{n}:{'ok %.0f' % ms if v is not None else '✗ ' + (err or '')[:40]}")
    out["blk_cap"] = " | ".join(caps)
    rs = await asyncio.gather(*(call(s, url, "eth_getLogs", [{"fromBlock": hex(lo), "toBlock": hex(hi), "address": A}])
                                for _ in range(10)))
    out["burst10"] = f"ok {sum(1 for v, _, _ in rs if v is not None)}/10, 429/лимит " \
                     f"{sum(1 for v, e, _ in rs if v is None and e and ('429' in e or 'limit' in e.lower()))}"
    return out


async def probe_ws(url, A, dur, res):
    heads, logs, err = {}, set(), None
    try:
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect(url, heartbeat=20, timeout=aiohttp.ClientWSTimeout(ws_close=5)) as ws:
                await ws.send_json({"jsonrpc": "2.0", "id": 1, "method": "eth_subscribe", "params": ["newHeads"]})
                await ws.send_json({"jsonrpc": "2.0", "id": 2, "method": "eth_subscribe", "params": ["logs", {"address": A}]})
                subs = {}
                t_end = time.monotonic() + dur
                while time.monotonic() < t_end:
                    try:
                        msg = await asyncio.wait_for(ws.receive(), timeout=max(0.1, t_end - time.monotonic()))
                    except asyncio.TimeoutError:
                        break
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        err = f"закрыт {msg.type}"
                        break
                    d = json.loads(msg.data)
                    if "id" in d:
                        if "error" in d:
                            err = f"sub{d['id']}: {str(d['error'])[:80]}"
                        else:
                            subs[d["result"]] = d["id"]
                        continue
                    p = d.get("params", {})
                    kind = subs.get(p.get("subscription"))
                    r = p.get("result", {})
                    if kind == 1:
                        heads[int(r["number"], 16)] = time.time()
                    elif kind == 2 and not r.get("removed"):
                        logs.add((r["transactionHash"], r["logIndex"], int(r["blockNumber"], 16)))
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {str(e)[:80]}"
    res[url] = (heads, logs, err)


# 17.12, второй круг: кандидаты из глубокого поиска (`research/rpc_market_2026-12-17/REPORT.md`).
HTTP2 = ["https://base.rpc.sentio.xyz", "https://rpc-base.blockmachine.io", "https://base-rpc.blockreq.com/v1/rpc/public",
         "https://rpc.nodeflare.app/base/public", "https://rpc.degenprotocol.io/base", "https://base.api.pocket.network",
         "https://api.blockvectra.com/v1/base_mainnet/public", "https://base.daybreak-rpc.network", "https://xrpc.cl/base",
         "https://rpc.driftguard.live/base", "https://rpc.baseazul.dev", "https://api.willow.tech/v1/rpc/8453/public",
         "https://base-pokt.nodies.app", "https://base.public.blockpi.network/v1/rpc/public", "https://8453.rpc.thirdweb.com",
         "https://base.blockscout.com/api/eth-rpc"]
WS2 = ["wss://base.rpc.sentio.xyz", "wss://rpc-base.blockmachine.io", "wss://base-rpc.blockreq.com/v1/rpc/public",
       "wss://base-rpc.blockreq.com/", "wss://rpc.nodeflare.app/base/ws/public", "wss://base.api.pocket.network",
       "wss://rpc.degenprotocol.io/base", "wss://api.willow.tech/v1/rpc/8453/public", "wss://base-pokt.nodies.app",
       "wss://base.public.blockpi.network/v1/ws/public", "wss://base.api.onfinality.io/public-ws",
       "wss://base-rpc.publicnode.com", "wss://base.gateway.tenderly.co", "wss://base.drpc.org"]


async def main():
    import sys
    global HTTP, WS
    if "--round2" in sys.argv:
        HTTP, WS = HTTP2, WS2
    A = addrs()
    async with aiohttp.ClientSession(headers=HDR) as s:
        h0, _, _ = await call(s, HTTP[0], "eth_blockNumber", [])
        top = {"n": int(h0, 16), "t": time.time()}
        head = lambda: top["n"] + int((time.time() - top["t"]) / 0.2)   # noqa: E731
        ref = {"range": (head() - 8, head() - 4), "sets": {}}
        print(f"# проба узлов {time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())} UTC, адресов {len(A)}, "
              f"диапазон логов {ref['range']}\n")
        rows = []
        for u in HTTP:
            rows.append(await probe_http(s, u, head, A, ref))
        union = set().union(*ref["sets"].values()) if ref["sets"] else set()
        for r in rows:
            if r["url"] in ref["sets"]:
                r["logs129"] += f" (полнота {len(ref['sets'][r['url']])}/{len(union)})"
            print(json.dumps(r, ensure_ascii=False))
        # WS: 20 с параллельно
        dur = 20.0
        res: dict = {}
        t0 = head()
        AW = (A + [a for a in addrs_extra()])[:160]                      # 160 адресов — как у движка
        await asyncio.gather(*(probe_ws(u, AW, dur, res) for u in WS))
        t1 = head()
        allheads = {}
        for heads, _, _ in res.values():
            for n, t in heads.items():
                allheads[n] = min(allheads.get(n, 1e18), t)
        v, err, _ = await call(s, "https://base.gateway.tenderly.co", "eth_getLogs", [{"fromBlock": hex(t0 + 2), "toBlock": hex(t1 - 10), "address": A}],
                               timeout=15)
        if v is None:
            v, err, _ = await call(s, "https://gateway.tenderly.co/public/base", "eth_getLogs", [{"fromBlock": hex(t0 + 2), "toBlock": hex(t1 - 10),
                                                                 "address": A}], timeout=15)
        http = {(x["transactionHash"], x["logIndex"]) for x in (v or [])}
        print(f"\n# WS {dur:.0f} с, блоки {t0 + 2}..{t1 - 10} для полноты логов (HTTP {len(http)} логов{'' if v is not None else ', ✗ ' + str(err)})")
        for u, (heads, logs, err) in res.items():
            first = sum(1 for n, t in heads.items() if t == allheads.get(n))
            lag = [1000 * (t - allheads[n]) for n, t in heads.items()]
            got = {(a, b) for a, b, n in logs if t0 + 2 <= n <= t1 - 10}
            print(json.dumps({"ws": u, "heads": len(heads), "first": first,
                              "lag_p50_ms": round(statistics.median(lag)) if lag else None,
                              "logs": len(logs), "полнота": f"{len(got & http)}/{len(http)}", "err": err},
                             ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
