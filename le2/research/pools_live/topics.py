"""3а п.2 (G1): какие события шлют маршрутные пулы (networks/base/pools.json) — topic0 по площадкам за N блоков.
Только чтение, бесключевой узел; запуск — pylnist через run_probe.sh."""
import json
import sys
import time
import urllib.request
from collections import Counter, defaultdict

from eth_utils import keccak

URL = "https://base.gateway.tenderly.co"
SIGS = ["Swap(address,address,int256,int256,uint160,uint128,int24)",
        "Swap(address,address,int256,int256,uint160,uint128,int24,uint128,uint128)",
        "Mint(address,address,int24,int24,uint128,uint256,uint256)",
        "Burn(address,int24,int24,uint128,uint256,uint256)",
        "Collect(address,address,int24,int24,uint128,uint128)",
        "Flash(address,address,uint256,uint256,uint256,uint256)",
        "CollectProtocol(address,address,uint128,uint128)",
        "SetFeeProtocol(uint8,uint8,uint8,uint8)", "SetFeeProtocol(uint32,uint32,uint32,uint32)",
        "IncreaseObservationCardinalityNext(uint16,uint16)", "Initialize(uint160,int24)",
        "CollectFees(address,uint128,uint128)", "SetLmPool(address)"]
NAME = {"0x" + keccak(text=s).hex(): s for s in SIGS}


def rpc(method, params):
    for i in range(6):
        try:
            req = urllib.request.Request(URL, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                                                          "params": params}).encode(),
                                         {"Content-Type": "application/json", "User-Agent": "le2/1"})
            r = json.loads(urllib.request.urlopen(req, timeout=30).read())
            if "result" in r:
                return r["result"]
            err = r.get("error")
        except Exception as e:  # noqa: BLE001
            err = e
        time.sleep(2 * (i + 1))
    raise SystemExit(f"{method}: {err}")


pools = json.load(open(sys.argv[1]))
venue = {p["pool"].lower(): p["venue"] for p in pools}
blocks = int(sys.argv[2]) if len(sys.argv) > 2 else 2000
head = int(rpc("eth_blockNumber", []), 16) - 5
cnt: dict[str, Counter] = defaultdict(Counter)
step = 500
for a in range(head - blocks, head, step):
    logs = rpc("eth_getLogs", [{"fromBlock": hex(a), "toBlock": hex(min(a + step - 1, head)), "address": list(venue)}])
    for lg in logs:
        cnt[venue[lg["address"].lower()]][NAME.get(lg["topics"][0], lg["topics"][0][:18])] += 1
print(f"блоки {head - blocks}..{head} ({blocks}), пулов {len(venue)}")
for v, c in sorted(cnt.items()):
    print(v, dict(c.most_common()))
