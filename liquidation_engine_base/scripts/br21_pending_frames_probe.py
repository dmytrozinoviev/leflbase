#!/usr/bin/env python3
"""BR21 (25.10): кто видит transmit Chainlink на Base раньше кадра флешблока и где встают бэкранеры.

Пролив 24.10: не-Atlas cbETH ($3.44k) взяли tx сразу за transmit. Два вопроса:
  A. Даёт ли кто-то из наших RPC ожидающие tx (мемпул) — и видит ли он transmit раньше кадра потока?
     Все WS прода (`.env`) + WS, выведенные из HTTP-ключей, + публичные — eth_subscribe newPendingTransactions;
     HTTP — eth_newPendingTransactionFilter + eth_getFilterChanges каждые 0.25 с. Только `--pending-min` минут.
  B. Номер флешблока каждой tx: transmit в хвосте кадра k, бэкраны в голове k+1? Поток
     wss://mainnet.flashblocks.base.org/ws пишется весь `--min` минут в frames.txt (8-байтные префиксы хэшей),
     разбор (br21_report.py) сверяет с ликвидациями из цепи.

Только чтение. Ключи и URL не печатаются — в выводе только метка провайдера.
"""
import argparse
import asyncio
import json
import os
import re
import sys
import time

import aiohttp
import brotli
import websockets
from eth_hash.auto import keccak

SEL_TRANSMIT = ("6fadcf72", "b1dc65a4")      # forward(), OCR2 transmit()
SEL_METACALL = "4317ca01"                    # Atlas metacall (разлок)
FB_URL = "wss://mainnet.flashblocks.base.org/ws"
PUBLIC = {                                   # без ключей — для полноты
    "pub_base_org": "https://mainnet.base.org",
    "pub_blastapi": "wss://base-mainnet.public.blastapi.io",
    "pub_blastapi_http": "https://base-mainnet.public.blastapi.io",
    "pub_nodies": "https://base-public.nodies.app",
    "pub_1rpc": "https://1rpc.io/base",
    "pub_llamarpc": "https://base.llamarpc.com",
    "pub_lava": "wss://base.lava.build",
    "pub_meowrpc": "https://base.meowrpc.com",
    "pub_publicnode_ws": "wss://base-rpc.publicnode.com",
    "pub_tenderly_ws": "wss://base.gateway.tenderly.co",
    "pub_drpc_ws": "wss://base.drpc.org",
}


_NAMES = (("thirdweb", "thirdweb"), ("dwellir", "dwellir"), ("blockreq", "blockreq"), ("publicnode", "publicnode"),
          ("chainstack", "chainstack"), ("allthatnode", "allthatnode"), ("tatum", "tatum"), ("tenderly", "tenderly"),
          ("infura", "infura"), ("blockpi", "blockpi"), ("drpc", "drpc"), ("nodereal", "nodereal"),
          ("ankr", "ankr"), ("getblock", "getblock"), ("zan.top", "zan"))


def _label(url: str) -> str:
    host = re.sub(r"^\w+://", "", url).split("/")[0]
    name = next((n for k, n in _NAMES if k in host), host.split(".")[0])
    return name + ("_ws" if url.startswith("ws") else "")


def derive_ws(url: str) -> list:
    """WS-варианты HTTP-ключа по известным схемам провайдеров (неудача — просто ошибка в отчёте)."""
    u = url.rstrip("/")
    out = []
    m = re.match(r"https://rpc\.ankr\.com/base/(\w+)$", u)
    if m:
        out.append(f"wss://rpc.ankr.com/base/ws/{m.group(1)}")
    m = re.match(r"https://base-mainnet\.infura\.io/v3/(\w+)$", u)
    if m:
        out.append(f"wss://base-mainnet.infura.io/ws/v3/{m.group(1)}")
    m = re.match(r"https://base\.blockpi\.network/v1/rpc/(\w+)$", u)
    if m:
        out.append(f"wss://base.blockpi.network/v1/ws/{m.group(1)}")
    m = re.match(r"https://open-platform\.nodereal\.io/(\w+)/base/?$", u)
    if m:
        out.append(f"wss://open-platform.nodereal.io/ws/{m.group(1)}/base/")
    for host in ("lb.drpc.live", "api-base-mainnet-archive.n.dwellir.com", "base-mainnet.g.allthatnode.com",
                 "shared.us-east-1.getblock.io", "base-mainnet.core.chainstack.com", "base-mainnet.gateway.tatum.io"):
        if f"://{host}" in u:
            out.append("wss://" + u.split("://", 1)[1])
    return out


def load_endpoints() -> dict:
    urls = set()
    for line in open(".env", encoding="utf-8"):
        for m in re.finditer(r"(?:https?|wss?)://[^\s\"',]+", line):
            urls.add(m.group(0).rstrip("/"))
    eps = {}
    for u in sorted(urls):
        if "flashblocks" in u or "telegram" in u or "base" not in u and "8453" not in u \
                and "zan.top" not in u and "nodereal" not in u and "getblock" not in u and "ankr" not in u:
            continue
        cands = [u] + (derive_ws(u) if u.startswith("http") else [])
        for c in cands:
            lab = _label(c)
            k = lab
            i = 2
            while k in eps and eps[k] != c:
                k = f"{lab}{i}"
                i += 1
            eps[k] = c
    for k, v in PUBLIC.items():
        if v not in eps.values():
            eps[k] = v
    return eps


class St:
    def __init__(self):
        self.seen: dict = {}          # провайдер → {hash: t}
        self.stat: dict = {}          # провайдер → счётчики
        self.t_end_pending = 0.0
        self.t_end = 0.0


def _bump(st, p, k, n=1):
    d = st.stat.setdefault(p, {})
    d[k] = d.get(k, 0) + n


def _note(st, p, h, now):
    if not isinstance(h, str):
        h = (h or {}).get("hash") if isinstance(h, dict) else None
    if not h:
        return
    h = h.lower()
    d = st.seen.setdefault(p, {})
    if h not in d:
        d[h] = now
    _bump(st, p, "msgs")


async def ws_pending(st, p, url, out):
    try:
        async with websockets.connect(url, open_timeout=10, max_size=2 ** 24, ping_interval=20) as ws:
            await ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_subscribe",
                                      "params": ["newPendingTransactions"]}))
            first = json.loads(await asyncio.wait_for(ws.recv(), 10))
            if "error" in first:
                _bump(st, p, "sub_error")
                out(dict(kind="ep", p=p, mode="ws", ok=False, err=str(first["error"])[:160]))
                return
            out(dict(kind="ep", p=p, mode="ws", ok=True))
            while time.time() < st.t_end_pending:
                try:
                    raw = await asyncio.wait_for(ws.recv(), 5)
                except asyncio.TimeoutError:
                    continue
                now = time.time()
                msg = json.loads(raw)
                r = (msg.get("params") or {}).get("result")
                if r is not None:
                    _note(st, p, r, now)
    except Exception as e:
        _bump(st, p, "conn_error")
        out(dict(kind="ep", p=p, mode="ws", ok=False, err=f"{type(e).__name__}: {str(e)[:140]}"))


async def http_pending(st, p, url, out, sess):
    async def call(m, params):
        async with sess.post(url, json={"jsonrpc": "2.0", "id": 1, "method": m, "params": params},
                             timeout=aiohttp.ClientTimeout(total=5)) as r:
            return await r.json(content_type=None)
    try:
        j = await call("eth_newPendingTransactionFilter", [])
        if "error" in j or not j.get("result"):
            out(dict(kind="ep", p=p, mode="http", ok=False, err=str(j.get("error"))[:160]))
            return
        fid = j["result"]
        out(dict(kind="ep", p=p, mode="http", ok=True))
        errs = 0
        while time.time() < st.t_end_pending:
            await asyncio.sleep(0.25)
            try:
                j = await call("eth_getFilterChanges", [fid])
            except Exception:
                errs += 1
                _bump(st, p, "poll_error")
                continue
            now = time.time()
            if "error" in j:
                errs += 1
                _bump(st, p, "poll_error")
                if errs % 20 == 0:                        # фильтр потерян (балансировщик) — новый
                    jj = await call("eth_newPendingTransactionFilter", [])
                    fid = jj.get("result") or fid
                continue
            for h in j.get("result") or []:
                _note(st, p, h, now)
    except Exception as e:
        out(dict(kind="ep", p=p, mode="http", ok=False, err=f"{type(e).__name__}: {str(e)[:140]}"))


async def frames(st, out, fpath):
    f = open(fpath, "w")
    nfr = 0
    while time.time() < st.t_end:
        try:
            async with websockets.connect(FB_URL, open_timeout=10, max_size=2 ** 25, ping_interval=20) as ws:
                while time.time() < st.t_end:
                    raw = await asyncio.wait_for(ws.recv(), 10)
                    now = time.time()
                    if isinstance(raw, (bytes, bytearray)):
                        raw = brotli.decompress(raw)
                    msg = json.loads(raw)
                    blk = int((msg.get("metadata") or {}).get("block_number") or 0)
                    idx = int(msg.get("index", -1))
                    txs = (msg.get("diff") or {}).get("transactions") or []
                    hs, full = [], []
                    for pos, tx in enumerate(txs):
                        h = "0x" + keccak(bytes.fromhex(tx[2:])).hex()
                        hs.append(h[2:18])
                        full.append(h)
                        is_tr = any(s in tx for s in SEL_TRANSMIT)
                        is_mc = SEL_METACALL in tx
                        if (is_tr or is_mc) and now < st.t_end_pending + 5:
                            leads = {p: round((now - d[h]) * 1000.0, 1) for p, d in st.seen.items() if h in d}
                            out(dict(kind="trig", t=round(now, 3), blk=blk, idx=idx, pos=pos, h=h,
                                     typ="metacall" if is_mc else "transmit", leads=leads))
                    if now < st.t_end_pending + 5:
                        for p, d in st.seen.items():
                            _bump(st, p, "frame_tx_total", len(full))
                            _bump(st, p, "frame_tx_seen_before", sum(1 for h in full if h in d))
                    f.write(f"{blk} {idx} {now:.3f} {' '.join(hs)}\n")
                    nfr += 1
                    if nfr % 300 == 0:
                        f.flush()
        except Exception as e:
            out(dict(kind="fb_err", t=round(time.time(), 1), err=f"{type(e).__name__}: {str(e)[:120]}"))
            await asyncio.sleep(1)
    f.close()


async def main_async(a):
    outf = open(a.out, "a")

    def out(d):
        outf.write(json.dumps(d) + "\n")
        outf.flush()

    st = St()
    t0 = time.time()
    st.t_end_pending = t0 + a.pending_min * 60
    st.t_end = t0 + a.min * 60
    eps = load_endpoints()
    out(dict(kind="start", t=t0, endpoints=sorted(eps), pending_min=a.pending_min, min=a.min))
    print(f"[BR21] endpoints={len(eps)}: {', '.join(sorted(eps))}", flush=True)
    fpath = os.path.join(os.path.dirname(os.path.abspath(a.out)), "frames.txt")
    tasks = [asyncio.create_task(frames(st, out, fpath))]
    async with aiohttp.ClientSession() as sess:
        for p, u in eps.items():
            tasks.append(asyncio.create_task(ws_pending(st, p, u, out) if u.startswith("ws")
                                             else http_pending(st, p, u, out, sess)))

        async def janitor():
            while time.time() < st.t_end_pending + 5:
                await asyncio.sleep(30)
                now = time.time()
                for p, d in st.seen.items():
                    for h in [h for h, t in d.items() if now - t > 120]:
                        d.pop(h, None)
                out(dict(kind="stat", t=round(now, 1), stat=st.stat))
        tasks.append(asyncio.create_task(janitor()))
        await asyncio.gather(*tasks, return_exceptions=True)
    out(dict(kind="end", t=time.time(), stat=st.stat))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--min", type=float, default=360.0)
    ap.add_argument("--pending-min", type=float, default=30.0)
    a = ap.parse_args()
    asyncio.run(main_async(a))


if __name__ == "__main__":
    sys.exit(main())
