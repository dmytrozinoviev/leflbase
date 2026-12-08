"""SVR on Ethereum mainnet (Flashbots MEV-Share, not Atlas) — the same questions as svr_chains.py (15.11.2026). Read-only.

  python svr_eth.py DAYS OUT_DIR        → OUT_DIR/ethereum_rows.jsonl (+ summary via svr_chains.py summary OUT_DIR)

Liquidations of Aave V3 (Core/Prime/EtherFi), Morpho Blue and Comet (BuyCollateral) over DAYS. A liquidation is SVR when
an oracle `forward` tx (selector 0x6fadcf72) sits earlier in the same block within 3 positions (MEV-Share backrun bundle).
bid = ETH sent to block.coinbase inside the liquidation tx (callTracer via dRPC) + priority fee × gas used.
Premium / seller detection — as svr_chains.analyse_tx (bonus factors, swap after seizure).
"""
import collections, json, os, sys, time
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import svr_chains as SC

SC.CHAINS["ethereum"] = {"id": 1, "ep": "", "llama": "ethereum", "native": "coingecko:ethereum",
                         "rpcs": ["https://ethereum-rpc.publicnode.com", "https://eth.drpc.org",
                                  "https://eth-mainnet.public.blastapi.io", "https://1rpc.io/eth",
                                  "https://eth.merkle.io", "https://ethereum.publicnode.com"]}
TRACE_RPCS = ["https://eth.drpc.org"]
SOURCES = {
    "0x87870bca3f3fd6335c3f4ce8392d69350b4fa4e2": SC.AAVE,   # Aave V3 Core
    "0x4e033931ad43597d96d6bcc25c280717730b58b1": SC.AAVE,   # Aave V3 Prime
    "0x0aa97c284e98396202b6a04024f5e2c65026f3c0": SC.AAVE,   # Aave V3 EtherFi
    "0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb": SC.MORPHO,
    "0xc3d688b66703497daa19211eedff47f25384cdc3": SC.COMET_BUY,   # cUSDCv3
    "0xa17581a9e3356d9a858b789d68b4d866e593ae94": SC.COMET_BUY,   # cWETHv3
    "0x3afdc9bca9213a35503b077a6072f3d0d5ab0840": SC.COMET_BUY,   # cUSDTv3
}
FORWARD = "0x6fadcf72"


def scan(ch, a, b):
    txs = {}
    for addr, topic in SOURCES.items():
        step, x = 20000, a
        while x <= b:
            e = min(x + step - 1, b)
            try:
                L = ch.rpc("eth_getLogs", [{"address": addr, "fromBlock": hex(x), "toBlock": hex(e), "topics": [topic]}],
                           tries=len(ch.rpcs) * 2)
            except Exception:
                if step > 100:
                    step //= 4; continue
                time.sleep(30); continue
            for l in L:
                txs[l["transactionHash"]] = (int(l["blockNumber"], 16), int(l["transactionIndex"], 16))
            x = e + 1
    return txs


def trace_coinbase(ch, h, coinbase):
    """wei sent to coinbase inside the tx (any depth)"""
    for k in range(4):
        try:
            import urllib.request
            r = urllib.request.Request(TRACE_RPCS[0], data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "debug_traceTransaction",
                                                                       "params": [h, {"tracer": "callTracer"}]}).encode(),
                                       headers=SC.UA)
            j = json.load(urllib.request.urlopen(r, timeout=60))
            if "result" not in j:
                raise RuntimeError(str(j)[:120])
            tot = 0
            stack = [j["result"]]
            while stack:
                c = stack.pop()
                if (c.get("to") or "").lower() == coinbase and c.get("value"):
                    tot += int(c["value"], 16)
                stack += c.get("calls") or []
            return tot
        except Exception:
            time.sleep(2 * (k + 1))
    return None


BLOCKS = {}


def block(ch, n):
    if n not in BLOCKS:
        BLOCKS[n] = ch.rpc("eth_getBlockByNumber", [hex(n), True])
    return BLOCKS[n]


def analyse(ch, h, blk, idx):
    B = block(ch, blk)
    coinbase = B["miner"].lower()
    base_fee = int(B.get("baseFeePerGas", "0x0"), 16)
    txs = B["transactions"]
    svr = any(t["input"].startswith(FORWARD) and idx - 3 <= int(t["transactionIndex"], 16) < idx for t in txs)
    rc = ch.rpc("eth_getTransactionReceipt", [h])
    me = txs[idx] if idx < len(txs) and txs[idx]["hash"] == h else next(t for t in txs if t["hash"] == h)
    t = int(B["timestamp"], 16)
    items_row = SC.analyse_tx(ch, h, blk, rc=rc, t=t, atlas=False)
    if items_row is None:
        return None
    pay = trace_coinbase(ch, h, coinbase) if svr else None
    prio = (int(rc.get("effectiveGasPrice", "0x0"), 16) - base_fee) * int(rc["gasUsed"], 16)
    nat = items_row["native_usd"]
    bid_wei = (pay or 0) + max(0, prio)
    items_row.update({"tx": h, "block": blk, "t": t, "svr": svr, "solver_to": me["to"].lower(),
                      "solver_from": me["from"].lower(), "bid_usd": bid_wei / 1e18 * nat if nat else None,
                      "coinbase_pay_eth": (pay or 0) / 1e18, "prio_eth": prio / 1e18,
                      "gas_usd": int(rc["gasUsed"], 16) * int(rc.get("effectiveGasPrice", "0x0"), 16) / 1e18 * nat if nat else None})
    return items_row


def main():
    days, out = float(sys.argv[1]), sys.argv[2]
    os.makedirs(out, exist_ok=True)
    SC.CHAINS["ethereum"]["ep"] = "0x0"
    ch = SC.Chain("ethereum")
    head = ch.head()
    a = ch.block_at(int(time.time() - days * 86400))
    txs = scan(ch, a, head)
    print(f"ethereum: blocks {a}–{head}, {len(txs)} liquidation txs", file=sys.stderr, flush=True)
    with open(os.path.join(out, "ethereum_rows.jsonl"), "w") as f, ThreadPoolExecutor(4) as ex:
        def one(kv):
            h, (b, i) = kv
            try:
                return analyse(ch, h, b, i)
            except Exception as e:
                print("tx", h[:10], repr(e)[:150], file=sys.stderr, flush=True)
                return None
        for r in ex.map(one, txs.items()):
            if r:
                f.write(json.dumps(r) + "\n"); f.flush()
    R = [json.loads(x) for x in open(os.path.join(out, "ethereum_rows.jsonl"))]
    svr = [r for r in R if r["svr"]]
    P = lambda S: sum(r["premium_usd"] for r in S if not r["unparsed"])
    print(f"ethereum: liquidations {len(R)}, SVR-backrun {len(svr)} (premium ${P(svr):,.0f}), "
          f"public {len(R) - len(svr)} (premium ${P([r for r in R if not r['svr']]):,.0f})")
    # the summary of svr_chains reads *_rows.jsonl: write the SVR subset as its own file
    with open(os.path.join(out, "ethereum_svr_rows.jsonl"), "w") as f:
        for r in svr:
            f.write(json.dumps(r) + "\n")
    with open(os.path.join(out, "ethereum_public.jsonl"), "w") as f:
        for r in R:
            if not r["svr"]:
                f.write(json.dumps(r) + "\n")


if __name__ == "__main__":
    main()
