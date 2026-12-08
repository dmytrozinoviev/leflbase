#!/usr/bin/env python3
"""W1 B1b — is the Base mempool visible anywhere (post-Denim)? Read-only.

For SECONDS: subscribe `newPendingTransactions` (hashes; full-tx variant too) on free WS nodes + `newHeads` on a
reference node; poll HTTP `txpool_status` / `eth_newPendingTransactionFilter` where offered. Then for a sample of seen
hashes: receipt → block → lead = (time our ref node delivered that block) − (first time the hash was seen pending).
A backrunner needs lead > 0 (tx seen before its block). Output: report to stdout.

usage: b1_pending.py [seconds=120]
"""
import asyncio
import collections
import json
import random
import sys
import time
import urllib.request

import websockets

WS = ["wss://base-rpc.publicnode.com", "wss://base.gateway.tenderly.co", "wss://base.drpc.org",
      "wss://base-mainnet.public.blastapi.io", "wss://base.callstaticrpc.com", "wss://base.llamarpc.com",
      "wss://mainnet.base.org", "wss://base-public.nodies.app", "wss://1rpc.io/base"]
HTTP = ["https://mainnet.base.org", "https://base-rpc.publicnode.com", "https://base.gateway.tenderly.co",
        "https://base.drpc.org", "https://base-mainnet.public.blastapi.io", "https://1rpc.io/base",
        "https://base-public.nodies.app", "https://base.llamarpc.com"]
REF_HEADS = "wss://base-rpc.publicnode.com"

seen = collections.defaultdict(dict)       # url → {hash: t_first}
status = {}                                 # url → note
heads = {}                                  # block number → t_recv


def post(url, method, params):
    req = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
                                 {"Content-Type": "application/json", "User-Agent": "radar-research"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


async def sub_pending(url, until, full=False):
    key = url + (" [full]" if full else "")
    try:
        async with websockets.connect(url, open_timeout=10, max_size=2 ** 24) as ws:
            prm = ["newPendingTransactions", True] if full else ["newPendingTransactions"]
            await ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_subscribe", "params": prm}))
            ack = json.loads(await asyncio.wait_for(ws.recv(), 10))
            if "error" in ack:
                status[key] = "sub error: " + str(ack["error"])[:100]
                return
            status[key] = "subscribed"
            while time.time() < until:
                try:
                    m = json.loads(await asyncio.wait_for(ws.recv(), max(0.1, until - time.time())))
                except asyncio.TimeoutError:
                    break
                r = m.get("params", {}).get("result")
                h = r.get("hash") if isinstance(r, dict) else r
                if h:
                    seen[key].setdefault(h.lower(), time.time())
    except Exception as e:                                             # noqa: BLE001
        status[key] = "connect error: " + repr(e)[:100]


async def sub_heads(until):
    async with websockets.connect(REF_HEADS, open_timeout=10) as ws:
        await ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_subscribe", "params": ["newHeads"]}))
        await ws.recv()
        while time.time() < until + 30:
            try:
                m = json.loads(await asyncio.wait_for(ws.recv(), 5))
            except asyncio.TimeoutError:
                continue
            r = m.get("params", {}).get("result")
            if r:
                heads.setdefault(int(r["number"], 16), time.time())


async def poll_http(until):
    filt = {}
    for u in HTTP:
        for meth in ("txpool_status", "txpool_content"):
            try:
                r = post(u, meth, [])
                status[f"{u} {meth}"] = ("ok: " + json.dumps(r["result"])[:120]) if "result" in r else \
                    ("err: " + str(r.get("error"))[:100])
            except Exception as e:                                     # noqa: BLE001
                status[f"{u} {meth}"] = "err: " + repr(e)[:80]
        try:
            r = post(u, "eth_newPendingTransactionFilter", [])
            if "result" in r:
                filt[u] = r["result"]
                status[f"{u} pendingFilter"] = "ok"
            else:
                status[f"{u} pendingFilter"] = "err: " + str(r.get("error"))[:100]
        except Exception as e:                                         # noqa: BLE001
            status[f"{u} pendingFilter"] = "err: " + repr(e)[:80]
    while time.time() < until:
        for u, f in list(filt.items()):
            try:
                r = post(u, "eth_getFilterChanges", [f])
                for h in r.get("result") or []:
                    seen[u + " [filter]"].setdefault(h.lower(), time.time())
            except Exception:                                          # noqa: BLE001
                pass
        await asyncio.sleep(0.25)


async def main(sec):
    until = time.time() + sec
    tasks = [sub_heads(until), poll_http(until)]
    for u in WS:
        tasks += [sub_pending(u, until), sub_pending(u, until, True)]
    await asyncio.gather(*tasks, return_exceptions=True)


def report(sec):
    print(f"W1 B1b: видимость мемпула Base, {sec} с, {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}")
    print(f"блоков newHeads (ref publicnode): {len(heads)}")
    for k in sorted(status):
        print(f"  {k}: {status[k]}")
    for key, hs in sorted(seen.items(), key=lambda kv: -len(kv[1])):
        if not hs:
            continue
        sample = random.sample(list(hs), min(60, len(hs)))
        leads, notin = [], 0
        for h in sample:
            try:
                rc = post("https://base-rpc.publicnode.com", "eth_getTransactionReceipt", [h]).get("result")
            except Exception:                                          # noqa: BLE001
                rc = None
            if not rc:
                notin += 1
                continue
            b = int(rc["blockNumber"], 16)
            if b in heads:
                leads.append((heads[b] - hs[h]) * 1000)
        leads.sort()
        q = (lambda p: f"{leads[int(p * (len(leads) - 1))]:.0f}") if leads else (lambda p: "—")
        print(f"{key}: hashes {len(hs)} ({len(hs) / sec:.1f}/с); выборка {len(sample)}: не в цепи {notin}, "
              f"lead мс (блок у нас − pending) p10 {q(.1)} p50 {q(.5)} p90 {q(.9)}, lead>0: "
              f"{sum(1 for x in leads if x > 0)}/{len(leads)}")
    if not any(seen.values()):
        print("pending не отдал ни один узел")


if __name__ == "__main__":
    s = float(sys.argv[1]) if len(sys.argv) > 1 else 120
    asyncio.run(main(s))
    report(s)
