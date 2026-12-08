"""SVR on other chains (15.11.2026): how much liquidation premium goes through Chainlink SVR auctions, how much winners
pay, and whether winners SELL the collateral in the same tx (our model) or keep it (inventory). Read-only.

  python svr_chains.py CHAIN DAYS OUT_DIR          CHAIN ∈ arbitrum bsc hyperevm monad ink unichain base
  python svr_chains.py summary OUT_DIR             → report of every <chain>_rows.jsonl in OUT_DIR

Atlas chains: EntryPoint SolverTxResult(success) + MetacallResult logs → each metacall tx receipt → liquidation events:
  Aave V3 LiquidationCall, Morpho Liquidate, Compound-v2 forks (Venus/Moonwell) LiquidateBorrow, Comet BuyCollateral.
premium $ = Σ seized collateral × price − Σ repaid debt × price (DefiLlama historical prices at the block time);
bid $ = winner bidAmount (native token) × native price; keep = premium − bid (before the winner's swap costs and gas).
seller = some seized collateral token is transferred, inside the metacall, to an address that emits a DEX swap event in
the same tx (UniV2/V3/V4, Algebra/Pancake, Aerodrome/Velodrome, Curve, Balancer, Fluid DEX, Maverick, generic Swap).
Unparsed metacalls (no known liquidation event, e.g. Fluid vaults) are counted separately.
"""
import collections, json, os, sys, time, urllib.request
from concurrent.futures import ThreadPoolExecutor

UA = {"Content-Type": "application/json", "User-Agent": "curl/8"}
CHAINS = {
    "arbitrum": {"id": 42161, "ep": "0x8ad1ae9d97c79aa68a0a151e83ff3942f68f86c1", "llama": "arbitrum",
                 "native": "coingecko:ethereum",
                 "rpcs": ["https://arbitrum-one-rpc.publicnode.com", "https://arbitrum.drpc.org", "https://arb1.arbitrum.io/rpc"]},
    "bsc": {"id": 56, "ep": "0x21b7d28b882772a1cfe633daee6f42ebb95dec4e", "llama": "bsc", "native": "coingecko:binancecoin",
            "rpcs": ["https://bsc-rpc.publicnode.com", "https://bsc.drpc.org", "https://bsc-dataseed.bnbchain.org"],
            "wnative": "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c"},
    "hyperevm": {"id": 999, "ep": "0x137b8fdf027598f1bf5f2d60cb081bd8539bd8c7", "llama": "hyperliquid",
                 "native": "coingecko:hyperliquid",
                 "rpcs": ["https://hyperliquid.drpc.org", "https://rpc.hyperliquid.xyz/evm", "https://rpc.hypurrscan.io"]},
    "monad": {"id": 143, "ep": "0x2da28fedc4643c787cb5c5e84fa6aadb596875e8", "llama": "monad", "native": "coingecko:monad",
              "logstep": 100,
              "rpcs": ["https://rpc.monad.xyz", "https://monad.drpc.org", "https://rpc1.monad.xyz"]},
    "ink": {"id": 57073, "ep": "0x3efbabe0ee916a4677d281c417e895a3e7411ac2", "llama": "ink", "native": "coingecko:ethereum",
            "rpcs": ["https://rpc-gel.inkonchain.com", "https://ink.drpc.org", "https://rpc-qnd.inkonchain.com"]},
    "unichain": {"id": 130, "ep": "0xbaf4fbb4fd65199d5795ee4990b9661387ce3b6e", "llama": "unichain",
                 "native": "coingecko:ethereum",
                 "rpcs": ["https://unichain-rpc.publicnode.com", "https://unichain.drpc.org", "https://mainnet.unichain.org"]},
    "base": {"id": 8453, "ep": "0x583dcfef0d240dc80753f0f0b26513fee27d9b77", "llama": "base", "native": "coingecko:ethereum",
             "rpcs": ["https://base-rpc.publicnode.com", "https://base.drpc.org", "https://base.gateway.tenderly.co"]},
}
STR = "0x94e79da376f3bc5202c947c2466a329832d3e9af2f4e094a18c160868453273c"   # SolverTxResult
MR = "0x1c8af9222013876e762969f616bf76d9bd3a356e39ce598256dd515b6cb7f82b"    # MetacallResult
TR = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
AAVE = "0xe413a321e8681d831f4dbccbca790d2952b56f977908e45be37335533e005286"  # LiquidationCall(address,address,address,uint256,uint256,address,bool)
MORPHO = "0xa4946ede45d0c6f06a0f5ce92c9ad3b4751452d2fe0e25010783bcab57a67e41"
CV2 = "0x298637f684da70674f26509b10f07ec2fbc77a335ab1e7d6215a4b2484d8bb52"   # LiquidateBorrow(address,address,uint256,address,uint256)
COMET_BUY = "0xf891b2a411b0e66a5f0a6ff1368670fefa287a13f541eb633a386a1a9cc7046b"  # BuyCollateral(address,address,uint256,uint256)
SWAPS = {
    "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67",  # UniV3
    "0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822",  # UniV2
    "0x19b47279256b2a23a1665c810c8d55a1758940ee09377d4f8d26497a3577dc83",  # PancakeV3
    "0xb3e2773606abfd36b5bd91394b3a54d1398336c65005baf7bf7a05efeffaf75b",  # Velodrome/Aerodrome v2
    "0x40e9cecb9f5f1f1c5b9c97dec2917b7ee92e57ba5563708daca94dd84ad7112f",  # UniV4 PoolManager
    "0x8b3e96f2b889fa771c53c981b40daf005f63f637f1869f707052d15a3dd97140",  # Curve TokenExchange
    "0x2170c741c41531aec20e7c107c24eecfdd15e69c9bb0a8dd37b1840b9e0b207b",  # Balancer v2
}


def keccak_sig(s):
    from eth_utils import keccak
    return "0x" + keccak(text=s).hex()


# Algebra (Camelot/Thena/QuickSwap v3), Maverick, Fluid DEX, Trader Joe LB, Kodiak etc. — computed to avoid typos
for sig in ("Swap(address,address,int256,int256,uint160,uint128,int24)",
            "Swap(address,address,int256,int256,uint160,uint128,int24,uint128,uint128)",
            "Swap(address,address,uint256,uint256,uint256,uint256)",
            "Swap(address,address,int256,int256,uint160,uint128,int24,uint24)",
            "Swap(address,address,bytes32,bytes32,uint24,bytes32,bytes32)",
            "Swap(address,address,uint256,uint256,uint256,uint256,uint256)",
            "TokenExchange(address,int128,uint256,int128,uint256)",
            "TokenExchange(address,uint256,uint256,uint256,uint256,uint256,uint256)",
            "Swap(bytes32,address,address,uint256,uint256)",
            "Swap(address,address,uint256,uint256,int256,int256,int256,int256)",
            "Swap(address,int128,int128,uint160,uint128,int24,uint24)",
            "Swap(bytes32,address,int128,int128,uint160,uint128,int24,uint24)",
            "LogSwap(address,bool,uint256,uint256,address)",
            "Swap(address,address,bool,bool,uint256,uint256,int32)"):
    try:
        SWAPS.add(keccak_sig(sig))
    except Exception:
        pass


class Chain:
    def __init__(self, name):
        self.name, self.c = name, CHAINS[name]
        self.rpcs = list(self.c["rpcs"])
        self.cache = {}

    def rpc(self, m, p, tries=8):
        err = None
        for k in range(tries):
            u = self.rpcs[k % len(self.rpcs)]
            try:
                r = urllib.request.Request(u, data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode(),
                                           headers=UA)
                j = json.load(urllib.request.urlopen(r, timeout=40))
                if "result" in j:
                    return j["result"]
                err = j.get("error")
                if err and "revert" in json.dumps(err).lower():
                    raise RuntimeError("revert " + json.dumps(err)[:200])
            except RuntimeError:
                raise
            except Exception as e:
                err = e
            time.sleep(0.4 * (k + 1))
        raise RuntimeError(f"{self.name} {m}: {str(err)[:200]}")

    def call(self, to, data, blk="latest"):
        return self.rpc("eth_call", [{"to": to, "data": data}, blk])

    def head(self):
        return int(self.rpc("eth_blockNumber", []), 16)

    def ts(self, b):
        return int(self.rpc("eth_getBlockByNumber", [hex(b), False])["timestamp"], 16)

    def block_at(self, t):
        lo, hi = 1, self.head()
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if self.ts(mid) < t:
                lo = mid
            else:
                hi = mid
        return hi

    def logs(self, a, b, out):
        top = self.c.get("logstep", 50000)
        step, n = top, 0
        x = a
        while x <= b:
            e = min(x + step - 1, b)
            try:
                L = self.rpc("eth_getLogs", [{"address": self.c["ep"], "fromBlock": hex(x), "toBlock": hex(e),
                                             "topics": [[STR, MR]]}], tries=len(self.rpcs) * 2)
            except Exception:
                if step > 50:
                    step //= 4
                    continue
                time.sleep(30)                       # rate limit — wait and retry the same small range
                continue
            for l in L:
                out.write(json.dumps(l) + "\n"); n += 1
            out.flush()
            x = e + 1
            if step < top:
                step = min(top, step * 2)
        return n

    # token metadata
    def dec(self, t):
        k = ("dec", t)
        if k not in self.cache:
            try:
                self.cache[k] = int(self.call(t, "0x313ce567"), 16)
            except Exception:
                self.cache[k] = 18
        return self.cache[k]

    def underlying(self, ctoken):
        k = ("und", ctoken)
        if k not in self.cache:
            try:
                self.cache[k] = "0x" + self.call(ctoken, "0x6f307dc3")[-40:]
            except Exception:
                self.cache[k] = self.c.get("wnative") or "native"
        return self.cache[k]

    def exrate(self, ctoken, blk):
        k = ("ex", ctoken, blk // 100000)
        if k not in self.cache:
            try:
                self.cache[k] = int(self.call(ctoken, "0x182df0f5", hex(blk)), 16)   # exchangeRateStored at the block
            except Exception:
                self.cache[k] = int(self.call(ctoken, "0x182df0f5"), 16)
        return self.cache[k]

    def morpho_market(self, morpho, mid):
        k = ("mm", morpho, mid)
        if k not in self.cache:
            r = self.call(morpho, "0x2c3c9157" + mid[2:])[2:]
            self.cache[k] = ("0x" + r[24:64], "0x" + r[88:128])      # loan, collateral
        return self.cache[k]

    def morpho_lif(self, morpho, mid):
        k = ("mlif", morpho, mid)
        if k not in self.cache:
            r = self.call(morpho, "0x2c3c9157" + mid[2:])[2:]
            lltv = int(r[256:320], 16) / 1e18
            self.cache[k] = min(1.15, 1 / (1 - 0.3 * (1 - lltv)))
        return self.cache[k]

    def aave_bonus(self, pool, asset):
        """(bonus, protocol fee share of the bonus) of a collateral reserve"""
        k = ("ab", pool, asset)
        if k not in self.cache:
            cfg = int(self.call(pool, "0xc44b11f7" + asset[2:].rjust(64, "0")), 16)        # getConfiguration(asset)
            bonus = ((cfg >> 32) & 0xFFFF) / 1e4
            fee = ((cfg >> 152) & 0xFFFF) / 1e4      # liquidation protocol fee (share of the bonus), Aave v3 bits 152..167
            self.cache[k] = (bonus, fee)
        return self.cache[k]

    def cv2_li(self, ctoken):
        """Compound-v2 fork: (liquidation incentive, protocol seize share) via the cToken's comptroller"""
        k = ("li", ctoken)
        if k not in self.cache:
            li, share = None, 0.0
            try:
                comp = "0x" + self.call(ctoken, "0x5fe3b567")[-40:]                           # comptroller()
                li = int(self.call(comp, "0x4ada90af"), 16) / 1e18                           # liquidationIncentiveMantissa()
            except Exception:
                pass
            try:
                share = int(self.call(ctoken, "0x6752e702"), 16) / 1e18                       # protocolSeizeShareMantissa()
            except Exception:
                pass
            self.cache[k] = (li, share)
        return self.cache[k]

    def comet_base(self, comet):
        k = ("cb", comet)
        if k not in self.cache:
            self.cache[k] = "0x" + self.call(comet, "0xc55dae63")[-40:]   # baseToken()
        return self.cache[k]


PRICE = {}


def llama(keys, t):
    """keys like 'arbitrum:0x…' / 'coingecko:ethereum' → {key: usd} at time t (hour bucket cache)."""
    tb = t // 3600 * 3600
    need = [k for k in keys if (k, tb) not in PRICE]
    for i in range(0, len(need), 40):
        chunk = need[i:i + 40]
        u = f"https://coins.llama.fi/prices/historical/{tb}/" + ",".join(chunk) + "?searchWidth=6h"
        for k in range(4):
            try:
                j = json.load(urllib.request.urlopen(urllib.request.Request(u, headers=UA), timeout=30))
                for kk in chunk:
                    PRICE[(kk, tb)] = (j.get("coins", {}).get(kk) or {}).get("price")
                break
            except Exception:
                time.sleep(2 * (k + 1))
    return {k: PRICE.get((k, tb)) for k in keys}


def w(h):
    h = h[2:]
    return [int(h[i:i + 64], 16) for i in range(0, len(h), 64)]


def a20(t):
    return "0x" + t[-40:]


def analyse_tx(ch, h, blk, rc=None, t=None, atlas=True):
    rc = rc or ch.rpc("eth_getTransactionReceipt", [h])
    L = rc["logs"]
    t = t or ch.ts(blk)
    solver_to = solver_from = None
    bid = 0
    if atlas:
        res = [l for l in L if l["address"].lower() == ch.c["ep"] and l["topics"][0] == STR]
        wins = [l for l in res if len(w(l["data"])) > 3 and w(l["data"])[3] == 1]
        if not wins:
            return None
        win = wins[0]
        solver_to, solver_from = a20(win["topics"][1]), a20(win["topics"][2])
        bid = w(win["data"])[1]
    items, unparsed = [], True     # (coll_token, coll_amt_raw, debt_token, debt_amt_raw, proto)
    for l in L:
        t0 = l["topics"][0]
        try:
            if t0 == AAVE:
                coll, debt = a20(l["topics"][1]), a20(l["topics"][2])
                d = w(l["data"]); bonus, fee = ch.aave_bonus(l["address"], coll)
                items.append((coll, d[1], debt, d[0], "aave", (bonus - 1) * (1 - fee) if bonus > 1 else None, bonus))
            elif t0 == MORPHO and len(l["topics"]) == 4:
                loan, coll = ch.morpho_market(l["address"], l["topics"][1])
                d = w(l["data"]); lif = ch.morpho_lif(l["address"], l["topics"][1])
                items.append((coll, d[2], loan, d[0], "morpho", lif - 1, lif))
            elif t0 == CV2:
                d = w(l["data"])
                ctok_coll = "0x%040x" % d[3]
                coll = ch.underlying(ctok_coll)
                coll_amt = d[4] * ch.exrate(ctok_coll, blk) // 10**18
                debt = ch.underlying(l["address"])
                li, share = ch.cv2_li(ctok_coll)
                items.append((coll, coll_amt, debt, d[2], "compound_v2",
                              (li * (1 - share) - 1) if li else None, li))
            elif t0 == COMET_BUY:
                d = w(l["data"]); coll = a20(l["topics"][2])
                items.append((coll, d[1], ch.comet_base(l["address"]), d[0], "comet", None, None))
        except Exception as e:
            print("parse", ch.name, h[:10], repr(e)[:100], file=sys.stderr)
    if items:
        unparsed = False
    toks = set()
    for c, _, d, _, _, _, _ in items:
        toks |= {c, d}
    keys = [f"{ch.c['llama']}:{x}" for x in toks if x != "native"] + [ch.c["native"]]
    px = llama(keys, t)
    nat = px.get(ch.c["native"])

    def usd(tok, amt):
        p = nat if tok == "native" else px.get(f"{ch.c['llama']}:{tok}")
        return None if p is None else amt / 10 ** (18 if tok == "native" else ch.dec(tok)) * p

    prem, missing, colls, protos = 0.0, 0, collections.Counter(), collections.Counter()
    coll_val = 0.0
    for c, ca, d, da, pr, f, lif in items:
        du = usd(d, da)
        protos[pr] += 1
        if du is None:
            missing += 1; continue
        if f is not None:                    # exact: debt value × bonus factor (oracle-consistent)
            prem += du * f; cu = du * (lif or 1)
        else:                                # Comet / unknown bonus: hourly prices (biased in fast moves)
            cu = usd(c, ca)
            if cu is None:
                missing += 1; continue
            prem += cu - du
        coll_val += cu
        colls[c] += cu
    # seller detection: a seized collateral token sent to an address that emits a swap event in this tx
    swappers = {l["address"].lower() for l in L if l["topics"] and l["topics"][0] in SWAPS}
    coll_set = {it[0] for it in items}
    sold_val = 0.0
    for l in L:
        if l["topics"] and l["topics"][0] == TR and len(l["topics"]) == 3 and l["address"].lower() in coll_set:
            if a20(l["topics"][2]).lower() in swappers:
                v = usd(l["address"].lower(), int(l["data"], 16) if l["data"] != "0x" else 0)
                sold_val += v or 0.0
    gas_usd = None
    try:
        g = int(rc["gasUsed"], 16) * int(rc.get("effectiveGasPrice", "0x0"), 16) + int(rc.get("l1Fee", "0x0"), 16)
        gas_usd = g / 1e18 * nat if nat else None
    except Exception:
        pass
    top = colls.most_common(1)[0][0] if colls else None
    return {"tx": h, "block": blk, "t": t, "solver_to": solver_to, "solver_from": solver_from, "n": len(items),
            "protos": dict(protos), "unparsed": unparsed, "missing_px": missing,
            "premium_usd": prem, "coll_usd": coll_val, "bid_usd": bid / 1e18 * nat if nat else None, "native_usd": nat,
            "sold_usd": sold_val, "seller": sold_val > 0.2 * coll_val if coll_val else None, "gas_usd": gas_usd,
            "top_coll": top, "top_coll_px_key": f"{ch.c['llama']}:{top}" if top else None}


def run(name, days, out_dir):
    ch = Chain(name)
    os.makedirs(out_dir, exist_ok=True)
    head = ch.head()
    start = ch.block_at(int(time.time() - days * 86400))
    lp = os.path.join(out_dir, f"{name}_logs.jsonl")
    with open(lp, "w") as f:
        n = ch.logs(start, head, f)
    print(f"{name}: blocks {start}–{head}, {n} EntryPoint logs", file=sys.stderr, flush=True)
    by = collections.defaultdict(list)
    for x in open(lp):
        l = json.loads(x); by[l["transactionHash"]].append(l)
    txs = [(h, int(ls[0]["blockNumber"], 16)) for h, ls in by.items()
           if any(l["topics"][0] == STR and len(w(l["data"])) > 3 and w(l["data"])[3] == 1 for l in ls)]
    rp = os.path.join(out_dir, f"{name}_rows.jsonl")
    with open(rp, "w") as f, ThreadPoolExecutor(6) as ex:
        def one(x):
            try:
                return analyse_tx(ch, *x)
            except Exception as e:
                print("tx", name, x[0][:10], repr(e)[:150], file=sys.stderr, flush=True)
                return None
        for r in ex.map(one, txs):
            if r:
                f.write(json.dumps(r) + "\n")
    print(f"{name}: {len(txs)} winning metacalls analysed", file=sys.stderr, flush=True)


def q(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p * len(xs)))] if xs else 0


def summary(out_dir):
    for fn in sorted(os.listdir(out_dir)):
        if not fn.endswith("_rows.jsonl"):
            continue
        name = fn[:-11]
        R = [json.loads(x) for x in open(os.path.join(out_dir, fn))]
        if not R:
            print(f"\n== {name}: no winning metacalls"); continue
        days = (max(r["t"] for r in R) - min(r["t"] for r in R)) / 86400 or 1
        ok = [r for r in R if not r["unparsed"] and r["bid_usd"] is not None and r["coll_usd"] > 0]
        P = sum(r["premium_usd"] for r in ok); B = sum(r["bid_usd"] for r in ok)
        print(f"\n== {name}: {len(R)} winning metacalls over {days:.1f} d; parsed {len(ok)}, unparsed {sum(r['unparsed'] for r in R)}"
              f" (protos {dict(sum((collections.Counter(r['protos']) for r in R), collections.Counter()))})")
        if not ok:
            continue
        print(f"   premium ${P:,.0f}  bids ${B:,.0f} ({100 * B / P if P else 0:.1f}%)  winners keep ${P - B:,.0f} "
              f"({100 * (P - B) / P if P else 0:.1f}%) before their swap/gas;  ≈ ${(P - B) / days * 30:,.0f}/30d")
        sel = [r for r in ok if r["seller"]]; inv = [r for r in ok if r["seller"] is False]
        for lab, S in (("SELLERS (swap in tx)", sel), ("INVENTORY (no swap)", inv)):
            p = sum(r["premium_usd"] for r in S); b = sum(r["bid_usd"] for r in S)
            print(f"   {lab:22} rounds {len(S):4}  premium ${p:,.0f} ({100 * p / P if P else 0:.0f}% of all)  "
                  f"bid/premium {100 * b / p if p else 0:.1f}%")
        W = collections.defaultdict(lambda: [0, 0.0, 0.0, 0])
        for r in ok:
            x = W[r["solver_to"]]; x[0] += 1; x[1] += r["premium_usd"]; x[2] += r["bid_usd"]; x[3] += bool(r["seller"])
        print("   top winners (solver contract): rounds / premium / bid% / rounds with swap")
        for s, (n, p, b, sc) in sorted(W.items(), key=lambda kv: -kv[1][1])[:8]:
            print(f"     {s}  {n:4}  ${p:>10,.0f}  {100 * b / p if p else 0:5.1f}%  {sc}/{n}")
        C = collections.defaultdict(lambda: [0, 0.0, 0.0, 0, 0.0, 0.0])
        for r in ok:
            x = C[r["top_coll"]]; x[0] += 1; x[1] += r["premium_usd"]; x[2] += r["bid_usd"]
            if r["seller"]:
                x[3] += 1; x[4] += r["premium_usd"]; x[5] += r["bid_usd"]
        print("   by main collateral: rounds / premium / bid% | seller-won rounds, their bid%")
        for c, (n, p, b, sn, sp, sb) in sorted(C.items(), key=lambda kv: -kv[1][1])[:12]:
            print(f"     {c}  {n:4}  ${p:>10,.0f}  {100 * b / p if p else 0:5.1f}%  | sellers {sn:3}  "
                  f"{100 * sb / sp if sp else 0:5.1f}%")
        sizes = [r["coll_usd"] for r in ok]
        gas = [r["gas_usd"] for r in ok if r["gas_usd"] is not None]
        print(f"   collateral per round: median ${q(sizes, .5):,.0f}  p90 ${q(sizes, .9):,.0f}  max ${max(sizes):,.0f};"
              f"  metacall gas median ${q(gas, .5):,.2f}")


if __name__ == "__main__":
    if sys.argv[1] == "summary":
        summary(sys.argv[2])
    else:
        run(sys.argv[1], float(sys.argv[2]), sys.argv[3])
