#!/usr/bin/env python3
"""H8 — инфраструктура HyperEVM с конкретного хоста: задержка узлов, свежесть головы, поток блоков (README §3, R6).

Только stdlib (запускается и на Hetzner, и на Ohio системным python3). Каждые --every с на каждом узле:
TCP connect (IPv4), eth_blockNumber (RTT), отставание головы от лучшего узла; раз в цикл — возраст последнего
блока (сейчас − timestamp) на лучшем узле. Параллельно поток блоков с sentio: газ-лимит (малые 2–3M / большие 30M),
интервалы. Плюс connect к api.hyperliquid.xyz / rpc.hyperliquid.xyz — где стоит инфраструктура Hyperliquid
(AWS ap-northeast-1, Токио?).

    python3 h8_latency.py --secs 600 --out h8_<host>.json
"""
import argparse
import json
import socket
import statistics as st
import threading
import time
import urllib.parse
import urllib.request

NODES = ["https://hyperevm.rpc.sentio.xyz", "https://hyperliquid-json-rpc.stakely.io",
         "https://hyperliquid-rpc.publicnode.com", "https://hyperliquid.drpc.org", "https://rpc.hyperliquid.xyz/evm",
         "https://rpc.hypurrscan.io"]
HOSTS = ["api.hyperliquid.xyz", "rpc.hyperliquid.xyz"]

_orig = socket.getaddrinfo
socket.getaddrinfo = lambda *a, **k: [x for x in _orig(*a, **k) if x[0] == socket.AF_INET] or _orig(*a, **k)


def rpc(url, m, p, timeout=10):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode()
    t = time.time()
    r = json.loads(urllib.request.urlopen(urllib.request.Request(
        url, body, {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0 radar-research"}), timeout=timeout).read())
    return r.get("result"), (time.time() - t) * 1000


def connect_ms(host, port=443):
    try:
        ip = socket.getaddrinfo(host, port, socket.AF_INET)[0][4][0]
        t = time.time()
        s = socket.create_connection((ip, port), timeout=5)
        s.close()
        return ip, (time.time() - t) * 1000
    except Exception as e:                              # noqa: BLE001
        return None, str(e)[:40]


def pct(v, q):
    v = sorted(v)
    return v[min(len(v) - 1, int(q * len(v)))] if v else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--secs", type=int, default=600)
    ap.add_argument("--every", type=float, default=3.0)
    ap.add_argument("--out", required=True)
    ap.add_argument("--host", default=socket.gethostname())
    ap.add_argument("--extra", default="", help="доп. узлы через запятую (ключевые URL — не логировать целиком)")
    a = ap.parse_args()
    NODES.extend(x for x in a.extra.split(",") if x)
    stats = {u: {"rtt": [], "lag": [], "err": 0, "connect": []} for u in NODES}
    ages, blocks = [], []
    stop = time.time() + a.secs

    def stream():
        last = None
        while time.time() < stop:
            try:
                b, _ = rpc(NODES[0], "eth_getBlockByNumber", ["latest", False])
                n = int(b["number"], 16)
                if last is None or n > last:
                    blocks.append({"n": n, "ts": int(b["timestamp"], 16), "gasLimit": int(b["gasLimit"], 16),
                                   "gasUsed": int(b["gasUsed"], 16), "ntx": len(b["transactions"]), "seen": time.time()})
                    last = n
            except Exception:                           # noqa: BLE001
                pass
            time.sleep(0.25)
    th = threading.Thread(target=stream, daemon=True)
    th.start()
    while time.time() < stop:
        heads = {}
        for u in NODES:
            h = urllib.parse.urlparse(u).hostname
            ip, cm = connect_ms(h)
            if ip:
                stats[u]["connect"].append(cm)
                stats[u]["ip"] = ip
            try:
                r, ms = rpc(u, "eth_blockNumber", [], timeout=5)
                heads[u] = int(r, 16)
                stats[u]["rtt"].append(ms)
            except Exception:                           # noqa: BLE001
                stats[u]["err"] += 1
        if heads:
            best = max(heads.values())
            for u, hv in heads.items():
                stats[u]["lag"].append(best - hv)
            try:
                bu = max(heads, key=heads.get)
                b, _ = rpc(bu, "eth_getBlockByNumber", [hex(best), False], timeout=5)
                ages.append(time.time() - int(b["timestamp"], 16))
            except Exception:                           # noqa: BLE001
                pass
        time.sleep(a.every)
    th.join(timeout=5)
    hosts = {h: [connect_ms(h) for _ in range(5)] for h in HOSTS}
    res = {"host": a.host, "generated": time.strftime("%F %T UTC", time.gmtime()), "secs": a.secs, "nodes": stats,
           "block_age_s": ages, "blocks": blocks, "hl_hosts": hosts}
    res["nodes"] = {(k if "ankr" not in k else "ankr"): v for k, v in stats.items()}
    json.dump(res, open(a.out, "w"))

    print(f"H8 HyperEVM с хоста {a.host}, {a.secs} с, {res['generated']}")
    print(f"{'узел':<44}{'IP':<17}{'connect p50':>12}{'RTT p50':>9}{'p90':>7}{'отст. p50/max':>15}{'ошибок':>8}")
    for u, s in stats.items():
        print(f"{(u[8:52] if 'ankr' not in u else 'rpc.ankr.com/hyperevm/<ключ>'):<44}{s.get('ip', '-'):<17}{(pct(s['connect'], .5) or 0):>10.0f}мс{(pct(s['rtt'], .5) or 0):>7.0f}мс"
              f"{(pct(s['rtt'], .9) or 0):>5.0f}мс{str(pct(s['lag'], .5)) + '/' + str(max(s['lag']) if s['lag'] else '-'):>15}{s['err']:>8}")
    print(f"возраст головы (сейчас − ts блока) p50 {pct(ages, .5) or 0:.2f} с, p90 {pct(ages, .9) or 0:.2f} с (с учётом часов хоста)")
    for h, v in hosts.items():
        ok = [x[1] for x in v if x[0]]
        print(f"connect {h}: {v[0][0]} p50 {pct(ok, .5) or 0:.0f} мс" if ok else f"connect {h}: {v[0][1]}")
    if len(blocks) > 2:
        gl = {}
        for b in blocks:
            gl[b["gasLimit"]] = gl.get(b["gasLimit"], 0) + 1
        dt = [b2["ts"] - b1["ts"] for b1, b2 in zip(blocks, blocks[1:]) if b2["n"] == b1["n"] + 1]
        big = [b for b in blocks if b["gasLimit"] >= 10_000_000]
        print(f"блоков увидено {len(blocks)} (номера {blocks[0]['n']}…{blocks[-1]['n']}), газ-лимиты {gl}; "
              f"интервал ts p50 {pct(dt, .5)} с; больших блоков {len(big)}; tx в малом блоке p50 "
              f"{st.median([b['ntx'] for b in blocks if b['gasLimit'] < 10_000_000] or [0])}, загрузка газа малых p50 "
              f"{st.median([b['gasUsed'] / b['gasLimit'] for b in blocks if b['gasLimit'] < 10_000_000] or [0]):.0%}")


if __name__ == "__main__":
    main()
