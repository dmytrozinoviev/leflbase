"""W1 B2 rivals: who won our 259 triggers — tip, gas, L1 fee, profit per tx, trigger size.

python b2_rivals.py <events.jsonl> <out.jsonl>     (read-only RPC, free archive nodes)
"""
import json
import sys
import time
import urllib.request

RPCS = ["https://base.drpc.org", "https://mainnet.base.org", "https://base-mainnet.public.blastapi.io"]
T_TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
T_SWAP_V3 = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"
T_SWAP_PCS = "0x19b47279256b2a23a1665c810c8d55a1758940ee09377d4f8d26497a3577dc83"
T_DEPOSIT = "0xe1fffcc4923d04b559f4d29a8bfc6cda04eb5b0d3c460751c2402c5c5cc9109c"   # WETH Deposit(dst,wad)
T_WITHDRAW = "0x7fcf532c15f0a6db0bd6d0e038bea71d30d808c7d98cb3bf7268a95bf5081b65"  # WETH Withdrawal(src,wad)
WETH = "0x4200000000000000000000000000000000000006"
USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
POOL_UNI = "0xb4cb800910b228ed3d0834cf79d697127bbb00e5"   # WETH/USDC uni3 0.01%: token0 WETH, token1 USDC
DEC = {WETH: 18, USDC: 6}


def rpc(method, params):
    last = None
    for attempt in range(6):
        u = RPCS[attempt % len(RPCS)]
        try:
            r = urllib.request.Request(u, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
                                       {"content-type": "application/json", "user-agent": "curl/8"})
            d = json.load(urllib.request.urlopen(r, timeout=20))
            if "result" in d and d["result"] is not None:
                return d["result"]
            last = d.get("error")
        except Exception as e:      # noqa: BLE001
            last = e
        time.sleep(0.5 * (attempt + 1))
    raise RuntimeError(f"{method}: {last}")


def s256(h):
    v = int(h, 16)
    return v - (1 << 256) if v >= 1 << 255 else v


def eth_usd_from(receipts):
    for rc in receipts:
        for lg in rc["logs"]:
            if lg["address"].lower() == POOL_UNI and lg["topics"] and lg["topics"][0] == T_SWAP_V3:
                sp = int(lg["data"][2 + 64 * 2: 2 + 64 * 3], 16) / 2 ** 96
                return sp * sp * 1e12
    return None


def token_flow(rc, holders):
    """net token delta (raw) per token for the set of holder addresses (contract + EOA)."""
    d = {}
    for lg in rc["logs"]:
        if not lg["topics"]:
            continue
        t0 = lg["topics"][0]
        tok = lg["address"].lower()
        if t0 == T_TRANSFER and len(lg["topics"]) == 3:
            fr, to = "0x" + lg["topics"][1][-40:], "0x" + lg["topics"][2][-40:]
            v = int(lg["data"], 16)
            if to in holders:
                d[tok] = d.get(tok, 0) + v
            if fr in holders:
                d[tok] = d.get(tok, 0) - v
    return d


def swap_usd(rc, eth_usd):
    """largest |USDC| or |WETH|·price moved by a swap on the two pools in this tx (trigger size)."""
    best = 0.0
    for lg in rc["logs"]:
        if lg["topics"] and lg["topics"][0] in (T_SWAP_V3, T_SWAP_PCS) and lg["address"].lower() in (POOL_UNI, "0x72ab388e2e2f6facef59e3c3fa2c4e29011c2d38"):
            a0, a1 = s256(lg["data"][2:66]), s256(lg["data"][66:130])
            best = max(best, abs(a1) / 1e6, abs(a0) / 1e18 * (eth_usd or 0))
    return best


def main():
    evs = [json.loads(l) for l in open(sys.argv[1]) if '"trigger"' in l]
    out = open(sys.argv[2], "w")
    for i, e in enumerate(evs):
        o = e.get("other")
        if not o:
            continue
        tx = rpc("eth_getTransactionByHash", [o["h"]])
        rc = rpc("eth_getTransactionReceipt", [o["h"]])
        trc = rpc("eth_getTransactionReceipt", [e["trig_tx"]])
        blk = rpc("eth_getBlockByNumber", [rc["blockNumber"], False])
        bf = int(blk["baseFeePerGas"], 16)
        egp = int(rc["effectiveGasPrice"], 16)
        gas = int(rc["gasUsed"], 16)
        l1 = int(rc.get("l1Fee", "0x0"), 16)
        px = eth_usd_from([rc, trc])
        holders = {o["to"].lower(), o["from"].lower()}
        flow = token_flow(rc, holders)
        prof_usd = 0.0
        other_tokens = {}
        for tok, v in flow.items():
            if tok == WETH:
                prof_usd += v / 1e18 * (px or 0)
            elif tok == USDC:
                prof_usd += v / 1e6
            elif v:
                other_tokens[tok] = v
        cost_eth = (gas * egp + l1) / 1e18
        row = {"b": int(rc["blockNumber"], 16), "slot": e["slot"], "to": o["to"], "from": o["from"], "h": o["h"],
               "idx": o["idx"], "trig_idx": e["trig_idx"], "status": int(rc["status"], 16), "type": int(tx["type"], 16),
               "nonce": int(tx["nonce"], 16), "sel": tx["input"][:10], "gas_limit": int(tx["gas"], 16), "gas": gas,
               "tip_gwei": (egp - bf) / 1e9, "base_gwei": bf / 1e9, "l1_eth": l1 / 1e18, "cost_eth": cost_eth,
               "eth_usd": px, "cost_usd": cost_eth * (px or 0), "tip_usd": gas * (egp - bf) / 1e18 * (px or 0),
               "gross_usd": prof_usd, "net_usd": prof_usd - cost_eth * (px or 0), "other_tokens": other_tokens,
               "n_logs": len(rc["logs"]), "trig_usd": swap_usd(trc, px), "trig_to": trc["to"],
               "e_ppm": e["live"]["e_ppm"], "dist_ppm": e["live"]["dist_ppm"]}
        out.write(json.dumps(row) + "\n")
        out.flush()
        if i % 25 == 0:
            print(i, len(evs), row["to"][:10], round(row["tip_gwei"], 3), round(row["gross_usd"], 3), round(row["cost_usd"], 3),
                  file=sys.stderr, flush=True)


if __name__ == "__main__":
    main()
