"""Локальный JSON-RPC прокси для форка: round-robin по бесплатным архивным узлам Base + повторы."""
import itertools
import json
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UP = ["https://base.gateway.tenderly.co", "https://base-mainnet.public.blastapi.io", "https://base.drpc.org",
      "https://mainnet.base.org", "https://base-rpc.publicnode.com", "https://1rpc.io/base"]
_rr = itertools.cycle(range(len(UP)))
_lk = threading.Lock()
_bad = {}          # idx -> until ts
stats = {u: [0, 0] for u in UP}


def pick():
    with _lk:
        for _ in range(len(UP)):
            i = next(_rr)
            if _bad.get(i, 0) < time.time():
                return i
        return next(_rr)


def ok(body):
    try:
        j = json.loads(body)
    except Exception:
        return False
    items = j if isinstance(j, list) else [j]
    for it in items:
        e = it.get("error")
        if e and ("rate" in str(e).lower() or "limit" in str(e).lower() or e.get("code") in (-32005, -32011, 429, -32603, -32000)):
            # -32000 бывает и честным revert eth_call — но anvil шлёт в апстрим только getStorage/getCode/getBalance/getBlock
            return False
    return True


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        data = self.rfile.read(int(self.headers["Content-Length"]))
        last = b""
        for attempt in range(30):
            i = pick()
            try:
                rq = urllib.request.Request(UP[i], data=data, headers={"content-type": "application/json",
                                                                       "user-agent": "fork-proxy"})
                with urllib.request.urlopen(rq, timeout=20) as r:
                    body = r.read()
                if ok(body):
                    stats[UP[i]][0] += 1
                    self.send_response(200)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                last = body
            except Exception as e:
                last = str(e).encode()
            stats[UP[i]][1] += 1
            _bad[i] = time.time() + 3
        sys.stderr.write(f"FAIL {data[:200]!r} -> {last[:200]!r}\n")
        self.send_response(502)
        self.end_headers()


def report():
    while True:
        time.sleep(30)
        sys.stderr.write(" | ".join(f"{u.split('//')[1][:14]} ok={a} err={b}" for u, (a, b) in stats.items()) + "\n")


threading.Thread(target=report, daemon=True).start()
ThreadingHTTPServer(("127.0.0.1", 8599), H).serve_forever()
