"""W1 D1 paper detector — shared: RPC with JSON-RPC batches, tokens, factories, selectors, event topics."""
import http.client
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from eth_utils import keccak

# all support eth_call state override (15.11); publicnode: getLogs ≤ 10 addresses → not used for logs
RPCS = ["https://base-rpc.publicnode.com", "https://base.gateway.tenderly.co", "https://base-mainnet.public.blastapi.io",
        "https://base-public.nodies.app"]          # 1rpc dropped 20.11 (D1b): daily usage limit hit → retries/lag
# 21.11 D1b2: tenderly/nodies 429 for the Hetzner IP from ≈05 UTC → override per run (comma-separated)
RPCS = [u for u in os.environ.get("W1_RPCS", "").split(",") if u] or RPCS

# 14 tokens the steady small operators actually trade (A1, 15.11), liquidity ≥ ~$0.5M on DexPaprika
TOKENS = {
    "USDC": ("0x833589fcd6edb6e08f4c7c32d4f71b54bda02913", 6),
    "WETH": ("0x4200000000000000000000000000000000000006", 18),
    "USDT": ("0xfde4c96c8593536e31f229ea8f37b2ada2699bb2", 6),
    "cbBTC": ("0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf", 8),
    "AERO": ("0x940181a94a35a4569e4529a3cdfb74e38fd98631", 18),
    "VIRTUAL": ("0x0b3e328455c4059eeb9e3f84b5543f74e24e7e1b", 18),
    "cbETH": ("0x2ae3f1ec7f1f5012cfeab0185bfc7aa3cf0dec22", 18),
    "USDbC": ("0xd9aaec86b65d86f6a7b5b1b0c42ffa531710b6ca", 6),
    "EURC": ("0x60a3e35cc302bfa44cb288bc5a4f316fdb1adb42", 6),
    "SOL": ("0x311935cd80b76769bf2ecc9d8ab7635b2139cf82", 9),
    "cbXRP": ("0xcb585250f852c6c6bf90434ab21a00f02833a4af", 6),
    "wstETH": ("0xc1cba3fcea344f92d9239c08c0568f6f2f0ee452", 18),
    "VVV": ("0xacfe6019ed1a7dc6f7b508c02d1b04ec88cc21bf", 18),
    "WBTC": ("0x0555e30da8f98308edb960aa94c0db47230d2b9c", 8),
}
STABLE_USD = {"USDC", "USDT", "USDbC"}

# v3-like factories (same list as liquidation_engine_base/scripts/b5b_discover_pools.py) — kind 0 in QSim
V3_FACTORIES = {
    "uniswap3": ("0x33128a8fC17869897dcE68Ed026d694621f6FDfD", "uint24", (100, 500, 3000, 10000)),
    "pancake3": ("0x0BFbCF9fa4f9C56B0F40a671Ad40E0805A091865", "uint24", (100, 500, 2500, 10000)),
    "slipstream": ("0x5e7BB104d84c7CB9B682AaC2F3d509f5F406809A", "int24", (1, 10, 50, 100, 200, 2000)),
    "slipstream3": ("0xf8f2eB4940CFE7d13603DDDD87f123820Fc061Ef", "int24", (1, 10, 50, 100, 200, 2000)),
    "slipstreamN": ("0x9CB220581b91b0C83223012FE69688b92aD07a76", "int24", (1, 10, 50, 100, 200, 2000)),
    "slipstream2": ("0xaDe65c38CD4849aDBA595a4323a8C7DdfE89716a", "int24", (1, 10, 50, 100, 200, 2000)),
}
AERO_V2_FACTORY = "0x420DD381b31aEf6683db6B902084cB0FFECe40Da"     # Solidly — kind 1
UNI_V2_FACTORY = "0x8909Dc15e40173Ff4699343b6eB8132c65e18eC6"      # kind 2, fee 30 bps


def sel(sig):
    return "0x" + keccak(text=sig)[:4].hex()


def topic(sig):
    return "0x" + keccak(text=sig).hex()


T_SWAP_V3 = topic("Swap(address,address,int256,int256,uint160,uint128,int24)")
T_SWAP_PCS = topic("Swap(address,address,int256,int256,uint160,uint128,int24,uint128,uint128)")
T_SYNC_V2 = topic("Sync(uint112,uint112)")
T_SYNC_SOL = topic("Sync(uint256,uint256)")


def w(x):
    return x[2:].rjust(64, "0") if isinstance(x, str) else hex(x & (2 ** 256 - 1))[2:].rjust(64, "0")


def words(data):
    d = data[2:]
    return [int(d[i:i + 64], 16) for i in range(0, len(d), 64)]


def s256(x):
    return x - 2 ** 256 if x >= 2 ** 255 else x


class Rpc:
    """Round-robin over free nodes; batch() sends a JSON-RPC array and returns results in order (None on error)."""

    def __init__(self, urls=None, timeout=15):
        self.urls, self.i, self.timeout = list(urls or RPCS), 0, timeout
        self._tl = threading.local()
        self.err = {}

    def _post(self, url, payload):
        """Keep-alive HTTPS per (thread, host) — D1b: a new TLS handshake per call cost ≈⅓ of the main loop."""
        conns = getattr(self._tl, "c", None)
        if conns is None:
            conns = self._tl.c = {}
        u = urllib.parse.urlsplit(url)
        body = json.dumps(payload).encode()
        hdr = {"Content-Type": "application/json", "User-Agent": "radar-research", "Connection": "keep-alive"}
        for attempt in range(2):
            c = conns.get(u.netloc)
            if c is None:
                c = conns[u.netloc] = http.client.HTTPSConnection(u.netloc, timeout=self.timeout)
            try:
                c.request("POST", u.path or "/", body, hdr)
                r = c.getresponse()
                data = r.read()
            except (http.client.HTTPException, OSError):
                c.close()
                conns.pop(u.netloc, None)
                if attempt:
                    raise
                continue
            if r.status != 200:
                if r.getheader("connection", "").lower() == "close":
                    c.close()
                    conns.pop(u.netloc, None)
                raise RuntimeError(f"HTTP {r.status}")
            return json.loads(data)

    def call(self, method, params, url=None, tries=4):
        last = None
        for k in range(tries):
            u = url or self.urls[(self.i + k) % len(self.urls)]
            try:
                r = self._post(u, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
                if "result" in r:
                    self.i += 1
                    return r["result"]
                last = u.split("//")[1][:24] + " " + str(r.get("error"))[:180]
                if "revert" in last.lower():
                    raise RuntimeError(last)
            except RuntimeError as e:
                if "revert" in str(e).lower():
                    raise
                last = u.split("//")[1][:24] + " " + str(e)[:180]
            except Exception as e:                                    # noqa: BLE001
                last = u.split("//")[1][:24] + " " + repr(e)[:180]
            self.err[u] = self.err.get(u, 0) + 1
            time.sleep(0.2 * (k + 1))
        raise RuntimeError(f"{method}: {last}")

    def batch(self, reqs, chunk=80, url=None, rounds=4):
        """Batch with retry of missing items: free nodes rate-limit single items inside a batch (→ None)."""
        out = self._batch(reqs, chunk, url)
        for k in range(rounds):
            miss = [i for i, x in enumerate(out) if x is None]
            if not miss:
                break
            time.sleep(1.0 + k)
            again = self._batch([reqs[i] for i in miss], max(10, chunk // 4), url)
            for i, x in zip(miss, again):
                out[i] = x
        return out

    def _batch(self, reqs, chunk=80, url=None):
        out = []
        for s in range(0, len(reqs), chunk):
            part = [{"jsonrpc": "2.0", "id": j, "method": m, "params": p} for j, (m, p) in enumerate(reqs[s:s + chunk])]
            res = None
            for k in range(4):
                u = url or self.urls[(self.i + k) % len(self.urls)]
                try:
                    r = self._post(u, part)
                    if isinstance(r, list):
                        res = {x.get("id"): x.get("result") for x in r}
                        self.i += 1
                        break
                except Exception:                                     # noqa: BLE001
                    pass
                self.err[u] = self.err.get(u, 0) + 1
                time.sleep(0.5 * (k + 1))
            out += [(res or {}).get(j) for j in range(len(part))]
        return out


def eth_call(to, data):
    return "eth_call", [{"to": to, "data": data}, "latest"]
