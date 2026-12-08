import json, time, urllib.request
URLS = ("https://base-rpc.publicnode.com", "https://base.drpc.org", "https://mainnet.base.org", "https://base.gateway.tenderly.co")
_n = [0]
def rpc(m, p):
    for i in range(16):
        _n[0] += 1; u = URLS[_n[0] % len(URLS)]
        try:
            r = json.loads(urllib.request.urlopen(urllib.request.Request(u, json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode(), {"content-type": "application/json", "user-agent": "Mozilla/5.0"}), timeout=40).read())
            if r.get("result") is not None: return r["result"]
            if "error" in r and "revert" in json.dumps(r["error"]).lower(): return None
        except Exception: pass
        time.sleep(0.3 * (i + 1))
    raise RuntimeError(m)
