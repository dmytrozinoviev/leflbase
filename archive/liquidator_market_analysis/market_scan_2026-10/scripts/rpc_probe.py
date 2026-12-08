#!/usr/bin/env python3
"""Фаза 1, шаг 0: проверка бесплатных RPC по сетям-кандидатам (market_scan_2026-10/README.md §6).

На каждый узел: head, время блока, getLogs без адреса по сигнатурам ликвидаций на окнах 1k…200k блоков
(максимальное окно, которое отдаёт без ошибки), eth_getBlockByNumber на блоке −365 сут (есть ли история).
Выход: chains.json — сети с рабочими узлами, отсортированными по ширине окна getLogs.

    python rpc_probe.py --chainlist chainlist_rpcs.json --out chains.json
"""
import argparse, json, sys, time, urllib.request
from concurrent.futures import ThreadPoolExecutor
from eth_utils import keccak

CHAINS = {  # id: (имя, ключ DefiLlama coins, coingecko нативного токена)
    4663: ("Robinhood Chain", "robinhood", "ethereum"), 9745: ("Plasma", "plasma", "plasma"),
    143: ("Monad", "monad", "monad"), 999: ("HyperEVM", "hyperliquid", "hyperliquid"),
    5042: ("Arc", "arc", "usd-coin"), 43114: ("Avalanche", "avax", "avalanche-2"),
    5000: ("Mantle", "mantle", "mantle"), 10: ("Optimism", "optimism", "ethereum"),
    196: ("X Layer", "xlayer", "okb"), 57073: ("Ink", "ink", "ethereum"), 100: ("Gnosis", "xdai", "xdai"),
    59144: ("Linea", "linea", "ethereum"), 1329: ("Sei", "sei", "sei-network"), 146: ("Sonic", "sonic", "sonic-3"),
    8453: ("Base", "base", "ethereum"), 14: ("Flare", "flare", "flare-networks"),
    747474: ("Katana", "katana", "ethereum"), 2818: ("Morph", "morph", "ethereum"),
    480: ("World Chain", "wc", "ethereum"), 80094: ("Berachain", "berachain", "berachain-bera"),
    988: ("Stable", "stable", "tether"), 1672: ("Pharos", "pharos", "?"), 4326: ("MegaETH", "megaeth", "ethereum"),
    81457: ("Blast", "blast", "ethereum"),
}
# U (11.10): сети, которых не было в фазе 1 — исключены заранее (Ethereum/BNB/Polygon, K2 «по знанию») или ниже
# порога $5M долга; см. ИТОГ §7. Скан: --set u → chains_u.json.
CHAINS_U = {
    1: ("Ethereum", "ethereum", "ethereum"), 56: ("BNB Chain", "bsc", "binancecoin"),
    137: ("Polygon", "polygon", "polygon-ecosystem-token"), 4114: ("Citrea", "citrea", "bitcoin"),
    42793: ("Etherlink", "etherlink", "tezos"), 98866: ("Plume", "plume_mainnet", "plume"),
    130: ("Unichain", "unichain", "ethereum"), 42220: ("Celo", "celo", "celo"), 324: ("zkSync Era", "era", "ethereum"),
    252: ("Fraxtal", "fraxtal", "frax-share"), 30: ("Rootstock", "rsk", "rootstock"), 369: ("PulseChain", "pulse", "pulsechain"),
    50: ("XDC", "xdc", "xdce-crowd-sale"), 1030: ("Conflux eSpace", "conflux", "conflux-token"),
}
EXTRA = {9745: ["https://plasma-rpc.publicnode.com"], 143: ["https://rpc.monad.xyz", "https://monad-rpc.publicnode.com"],
         43114: ["https://avalanche-c-chain-rpc.publicnode.com"], 10: ["https://optimism-rpc.publicnode.com"],
         8453: ["https://base-rpc.publicnode.com"], 100: ["https://gnosis-rpc.publicnode.com"],
         59144: ["https://linea-rpc.publicnode.com"], 146: ["https://sonic-rpc.publicnode.com"],
         1329: ["https://sei-evm-rpc.publicnode.com"], 999: ["https://hyperliquid-rpc.publicnode.com"],
         1: ["https://ethereum-rpc.publicnode.com", "https://eth.drpc.org"], 56: ["https://bsc-rpc.publicnode.com", "https://bsc.drpc.org"],
         137: ["https://polygon-bor-rpc.publicnode.com", "https://polygon.drpc.org"], 130: ["https://unichain-rpc.publicnode.com"],
         42220: ["https://celo-rpc.publicnode.com"], 252: ["https://fraxtal-rpc.publicnode.com"],
         369: ["https://pulsechain-rpc.publicnode.com"], 4114: ["https://rpc.mainnet.citrea.xyz"]}
T = lambda s: "0x" + keccak(text=s).hex()
_BU = "((bool,uint256),(bool,uint128))"
TOPICS = [T("LiquidationCall(address,address,address,uint256,uint256,address,bool)"),
          T("Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)"),
          T("LiquidateBorrow(address,address,uint256,address,uint256)"),
          T("Liquidate(address,address,address,uint256,uint256)"), T("LogLiquidate(address,uint256,uint256,address)"),
          T("BuyCollateral(address,address,uint256,uint256)")]
UA = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0 radar-research"}
BAD = ("lb.routeme.sh", "thirdweb.com", "owlracle", "workers.dev", "quiknode.pro", "omniatech", "hostdefi", "xrpc.cl")


def rpc(url, m, p, timeout=25):
    req = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode(), UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.loads(r.read())
    if "error" in d:
        raise RuntimeError(str(d["error"])[:120])
    return d["result"]


def probe(cid, url):
    out = {"url": url}
    try:
        t0 = time.time()
        head = int(rpc(url, "eth_blockNumber", []), 16)
        out["lat_ms"] = int((time.time() - t0) * 1000)
        b1 = rpc(url, "eth_getBlockByNumber", [hex(head), False]); b0 = rpc(url, "eth_getBlockByNumber", [hex(head - 10000), False])
        bt = (int(b1["timestamp"], 16) - int(b0["timestamp"], 16)) / 10000
        out.update(head=head, block_time=bt)
        back = head - int(365 * 86400 / max(bt, 0.01))
        try:
            rpc(url, "eth_getBlockByNumber", [hex(max(1, back)), False]); out["hist"] = True
        except Exception:
            out["hist"] = False
        best = 0
        for w in (1000, 5000, 10000, 50000, 100000, 200000):
            try:
                rpc(url, "eth_getLogs", [{"fromBlock": hex(head - w), "toBlock": hex(head), "topics": [TOPICS]}], timeout=40)
                best = w
            except Exception as e:
                out["logs_err"] = str(e)[:90]; break
        out["logs_window"] = best
        try:  # история логов: окно 1000 блоков год назад
            rpc(url, "eth_getLogs", [{"fromBlock": hex(back), "toBlock": hex(back + 1000), "topics": [TOPICS]}], timeout=40)
            out["logs_hist"] = True
        except Exception as e:
            out["logs_hist"] = False; out["logs_hist_err"] = str(e)[:90]
    except Exception as e:
        out["err"] = str(e)[:120]
    return out


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--chainlist", required=True); ap.add_argument("--out", required=True)
    ap.add_argument("--set", default="phase1", choices=["phase1", "u"])
    a = ap.parse_args()
    chains = CHAINS_U if a.set == "u" else CHAINS
    cl = {c["chainId"]: c for c in json.load(open(a.chainlist))}
    jobs = []
    for cid in chains:
        urls = [r["url"] if isinstance(r, dict) else r for r in cl.get(cid, {}).get("rpc", [])]
        urls = [u for u in urls if u.startswith("https") and "${" not in u and "API_KEY" not in u.upper() and not any(b in u for b in BAD)]
        urls = list(dict.fromkeys(urls + EXTRA.get(cid, [])))[:12]
        jobs += [(cid, u) for u in urls]
    with ThreadPoolExecutor(24) as ex:
        res = list(ex.map(lambda j: (j[0], probe(*j)), jobs))
    out = {}
    for cid, (name, llama, cg) in chains.items():
        ok = [r for c, r in res if c == cid and "head" in r]
        ok.sort(key=lambda r: (not r.get("logs_hist"), -r.get("logs_window", 0), r.get("lat_ms", 9e9)))
        out[cid] = {"name": name, "llama": llama, "native_cg": cg, "nodes": ok,
                    "block_time": ok[0]["block_time"] if ok else None, "head": max((r["head"] for r in ok), default=None)}
        print(f"{cid:7} {name:16} узлов {len(ok):2}  bt {out[cid]['block_time']}  " + " | ".join(
            f"{r['url'].split('//')[1][:32]} w{r.get('logs_window')} h{'+' if r.get('logs_hist') else '-'}{'+' if r.get('hist') else '-'}" for r in ok[:5]))
    json.dump(out, open(a.out, "w"), indent=1)


if __name__ == "__main__":
    sys.exit(main())
