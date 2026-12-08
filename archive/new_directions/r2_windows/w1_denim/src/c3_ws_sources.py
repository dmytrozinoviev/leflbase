"""R2 W1 — кандидаты WS-источника для denim_feed (Base mainnet): все параллельно, newHeads + logs (USDC Transfer).

Метрики по источнику: подписка ок?, заголовки (пропуски к объединению), отставание заголовка от первого источника
(p50/p90), полнота логов к объединению (по (tx, logIndex)), отставание логов блока от первого, обрывы/ошибки.
Ключевые URL берутся из /opt/le-base/.env и в вывод не попадают (только имя источника).
  python c3_ws_sources.py --minutes 5 [--env /opt/le-base/.env] [--only name1,name2]
"""
import argparse
import asyncio
import collections
import json
import re
import sys
import time

import websockets

USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


def env_map(path):
    m = {}
    for line in open(path):
        mm = re.match(r"^([A-Z0-9_]+)=([^\s#]+)", line.strip())
        if mm:
            m[mm.group(1)] = mm.group(2)
    return m


def sources(env):
    s = {"publicnode": "wss://base-rpc.publicnode.com",
         "tenderly": "wss://base.gateway.tenderly.co",
         "blastapi": "wss://base-mainnet.public.blastapi.io",
         "drpc_pub": "wss://base.drpc.org"}
    if env.get("WSS_CHAINSTACK"):
        s["chainstack1"] = env["WSS_CHAINSTACK"]
    if env.get("RPC_CHAINSTACK_2"):
        s["chainstack2"] = env["RPC_CHAINSTACK_2"].replace("https://", "wss://")
    if env.get("WSS_ZAN"):
        s["zan"] = env["WSS_ZAN"]
    for k, name in (("RPC_INFURA", "infura1"), ("RPC_INFURA_2", "infura2")):
        if env.get(k):
            s[name] = env[k].replace("https://", "wss://").replace("/v3/", "/ws/v3/")
    for k, name in (("RPC_DRPC_KEY", "drpckey1"), ("RPC_DRPC_KEY_2", "drpckey2")):
        if env.get(k):
            key = env[k].rstrip("/").split("/")[-1]
            s[name] = f"wss://lb.drpc.org/ogws?network=base&dkey={key}"
    # платный Ankr (PAYG) — только по --only ankr (решение владельца 01.11)
    for part in (env.get("MORPHO_CONFIRM_RESERVED_URLS") or "").split(","):
        if "rpc.ankr.com" in part:
            key = part.split("=", 1)[-1].rstrip("/").split("/")[-1]
            s["ankr"] = f"wss://rpc.ankr.com/base/ws/{key}"
    return s


class St:
    def __init__(self):
        self.sub = None            # "ok" / ошибка
        self.heads = {}            # n → t_recv
        self.logs = {}             # (tx, idx) → (n, t_recv)
        self.reconn = 0
        self.err = collections.Counter()


def mask(e):
    return re.sub(r"[A-Za-z0-9_-]{20,}", "<K>", str(e))[:120]


async def run_src(name, url, st, t_end):
    while time.time() < t_end:
        try:
            async with websockets.connect(url, open_timeout=10, max_size=2 ** 25, ping_interval=20) as w:
                await w.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_subscribe", "params": ["newHeads"]}))
                await w.send(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "eth_subscribe",
                                         "params": ["logs", {"address": USDC, "topics": [TRANSFER]}]}))
                ids = {}
                while time.time() < t_end:
                    raw = await asyncio.wait_for(w.recv(), timeout=max(1, min(15, t_end - time.time())))
                    t = time.time()
                    m = json.loads(raw)
                    if "id" in m and m.get("id") in (1, 2):
                        if "error" in m:
                            st.sub = f"id{m['id']}: {mask(m['error'])}"
                            st.err["sub"] += 1
                        else:
                            ids[m["result"]] = "h" if m["id"] == 1 else "l"
                            if len(ids) == 2 and st.sub is None:
                                st.sub = "ok"
                        continue
                    p = m.get("params") or {}
                    kind = ids.get(p.get("subscription"))
                    r = p.get("result")
                    if kind == "h" and r:
                        n = int(r["number"], 16)
                        st.heads.setdefault(n, t)
                    elif kind == "l" and r:
                        if r.get("removed"):
                            continue
                        st.logs.setdefault((r["transactionHash"], int(r["logIndex"], 16)), (int(r["blockNumber"], 16), t))
        except asyncio.TimeoutError:
            if time.time() < t_end:
                st.reconn += 1
                st.err["silent15s"] += 1
        except Exception as e:
            st.reconn += 1
            st.err[f"{type(e).__name__}: {mask(e)}"] += 1
            await asyncio.sleep(2)


def q(v, p):
    if not v:
        return float("nan")
    v = sorted(v)
    return v[min(len(v) - 1, int(len(v) * p))]


async def main(a):
    env = env_map(a.env)
    src = sources(env)
    if a.only:
        src = {k: v for k, v in src.items() if k in a.only.split(",")}
    else:
        src.pop("ankr", None)
    st = {k: St() for k in src}
    t_end = time.time() + a.minutes * 60
    await asyncio.gather(*(run_src(k, u, st[k], t_end) for k, u in src.items()))
    # объединение; края окна (первые/последние 10 с) отбрасываем
    allh = set().union(*(s.heads for s in st.values()))
    if not allh:
        print("нет ни одного заголовка")
        return
    lo, hi = min(allh) + 5, max(allh) - 5
    H = [n for n in range(lo, hi + 1)]
    first_h = {n: min(s.heads[n] for s in st.values() if n in s.heads) for n in H if any(n in s.heads for s in st.values())}
    L = {}
    for s in st.values():
        for k, (n, t) in s.logs.items():
            if lo <= n <= hi:
                L[k] = (min(L[k][0], t) if k in L else t, n)
    first_lb = collections.defaultdict(lambda: 1e18)          # блок → первый приход любого лога блока
    for k, (t, n) in L.items():
        first_lb[n] = min(first_lb[n], t)
    print(f"## WS-источники Base mainnet: {a.minutes} мин, блоки {lo}…{hi} ({len(H)}), логов USDC в объединении {len(L)}")
    print("| источник | подписка | заголовки | отст. загол. p50/p90, мс | первым | логи | отст. логов p50/p90, мс | обрывы |")
    print("|---|---|---|---|---|---|---|---|")
    rows = []
    for k, s in st.items():
        hn = [n for n in H if n in s.heads]
        dl = [1000 * (s.heads[n] - first_h[n]) for n in hn if n in first_h]
        firsts = sum(1 for n in hn if n in first_h and s.heads[n] == first_h[n])
        lk = [kk for kk in L if kk in s.logs]
        blocks_l = {}
        for kk in lk:
            n, t = s.logs[kk]
            blocks_l[n] = min(blocks_l.get(n, 1e18), t)
        ll = [1000 * (t - first_lb[n]) for n, t in blocks_l.items()]
        rows.append((len(lk) / len(L) if L else 0, -len(hn), k))
        print(f"| {k} | {s.sub or '—'} | {len(hn)}/{len(H)} | {q(dl, .5):.0f}/{q(dl, .9):.0f} | {firsts} | "
              f"{100 * len(lk) / len(L) if L else 0:.1f}% | {q(ll, .5):.0f}/{q(ll, .9):.0f} | {s.reconn} |")
    errs = {k: dict(s.err) for k, s in st.items() if s.err}
    if errs:
        print("\nОшибки:", json.dumps(errs, ensure_ascii=False))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=5)
    ap.add_argument("--env", default="/opt/le-base/.env")
    ap.add_argument("--only", default="")
    asyncio.run(main(ap.parse_args()))
