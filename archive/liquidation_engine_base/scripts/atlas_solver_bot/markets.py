"""Build markets.json for the dry-run bidder: SVR aggregator → Morpho Blue markets on Base + route templates.

  venv/bin/python scripts/atlas_solver_bot/markets.py               — all markets (Morpho API)
  venv/bin/python scripts/atlas_solver_bot/markets.py --add <id>    — one market into the existing file (chain only)

For each Morpho market (Morpho API, borrow ≥ $0.3M) whose collateral we can sell (pools.json of atlas_solver_step0)
and whose loan is USDC or WETH: exact MarketParams from Morpho (idToMarketParams), the oracle's feeds
(BASE_FEED_1/2, QUOTE_FEED_1/2 of MorphoChainlinkOracleV2) → proxy.aggregator() → decimals. An SVR auction names its
aggregator in hints.aggregator; markets on that aggregator are the ones whose liquidations the auction unlocks.
Route templates (sell legs in bps of the seized collateral, buy-back of the loan from WETH) — tried in parallel by the
bot, the best capacity wins; they are coarse on purpose (the greedy optimiser is cf2.py, offline).
"""
import json, os, sys, urllib.request
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sim import rpc
from eth_abi import decode
from eth_utils import keccak, to_checksum_address

D = os.path.dirname(os.path.abspath(__file__))
POOLS = json.load(open(os.path.join(D, "../atlas_solver_step0/pools.json")))
MORPHO = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
WETH = "0x4200000000000000000000000000000000000006"
ZERO = "0x" + "0" * 40
CBBTC = "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf"
# loan buy-back pools (WETH → loan exact-out); Uni WETH/USDC 0.3% is the deep one (16195 fork), 0.05% is thin
BUYBACK = {USDC.lower(): [("0x6c561B446416E1A00E8E93E221854d6eA4171372", 0)]}
COLLS = {"cbBTC", "WETH", "cbETH", "wstETH", "weETH", "cbXRP", "SOL", "JitoSOL", "cbDOGE", "cbADA", "cbLTC", "cbZEC"}


def sel(sig):
    return "0x" + keccak(text=sig)[:4].hex()


def call(to, sig, args_hex="", block="latest"):
    return rpc("eth_call", [{"to": to, "data": sel(sig) + args_hex}, block])


def addr(h):
    return to_checksum_address("0x" + h[-40:])


def api_markets():
    q = ('{ markets(first: 200, orderBy: BorrowAssetsUsd, orderDirection: Desc, where: { chainId_in: [8453], '
         'borrowAssetsUsd_gte: 300000 }) { items { marketId loanAsset { address symbol } '
         'collateralAsset { address symbol } state { borrowAssetsUsd } } } }')
    req = urllib.request.Request("https://blue-api.morpho.org/graphql", data=json.dumps({"query": q}).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "curl/8"})
    return json.load(urllib.request.urlopen(req, timeout=30))["data"]["markets"]["items"]


def templates(coll, loan):
    """sell = [(bps, [(pool, out)])], buy = [(pool, bps)] — a few coarse splits."""
    c, l = coll.lower(), loan.lower()
    buy = BUYBACK.get(l, [])
    if c == WETH.lower():
        return [{"name": "buyback", "sell": [], "buy": buy}]
    P = [(p, o, tvl) for p, o, dex, tvl in POOLS.get(c, []) if o in (WETH.lower(), l)][:5]
    if not P:
        return []
    w = [p for p in P if p[1] == WETH.lower()]
    u = [p for p in P if p[1] == l and l != WETH.lower()]

    def legs(parts):   # parts = [(pool, out, bps)], last gets the rest
        parts = [x for x in parts if x[2] > 0]
        out = [(b, [(to_checksum_address(p), to_checksum_address(o))]) for p, o, b in parts[:-1]]
        p, o, _ = parts[-1]
        return out + [(0, [(to_checksum_address(p), to_checksum_address(o))])]

    T = []
    if not w and not u:
        return []
    # grid: direct-to-loan share per loan pool × WETH weighting; the bot sims all of them in parallel and keeps the best
    # (16195: 6.1% + 4.9% direct USDC saved 5 ETH of buy-back; 57196211: 6.25% ×2 with 75% in Aero CL)
    weightings = {"tvl": [t for _, _, t in w], "top70": [0.7 if i == 0 else 0.3 / max(1, len(w) - 1) for i in range(len(w))],
                  "eq": [1.0] * len(w)}
    shares = (0, 600, 1200, 1800) if u else (0,)
    seen = set()
    for share in shares:
        for wn, wts in weightings.items():
            rest = 10000 - share * len(u)
            if rest <= 0 or (not w and share == 0):
                continue
            tot = sum(wts) or 1
            parts = [(p, o, share) for p, o, _ in u] + [(p, o, int(rest * x / tot)) for (p, o, _), x in zip(w, wts)]
            if not w:
                parts = [(p, o, int(10000 / len(u))) for p, o, _ in u]
            key = tuple((p, b) for p, o, b in parts)
            if key in seen:
                continue
            seen.add(key)
            T.append({"name": f"u{share // 100}_{wn}", "sell": legs(parts), "buy": buy})
    if w:
        T.append({"name": "top_weth", "sell": legs([(w[0][0], w[0][1], 10000)]), "buy": buy})
    return T


def opt_pools_for(coll, loan):
    """optimiser pools: one hop to WETH / loan, plus (OPR 16.11) two hops through cbBTC — coll/cbBTC pool → the deepest
    cbBTC/loan pool (cbXRP: the cbXRP/cbBTC Aerodrome pool 0x63e2f44e, $289k, 3rd by size, was never used). One path
    per first-hop pool: two paths through the same pool would be quoted as independent by the greedy."""
    c, l = coll.lower(), loan.lower()
    out = [[to_checksum_address(p), to_checksum_address(o)] for p, o, dex, tvl in POOLS.get(c, [])
           if o in (WETH.lower(), l)]
    for p, mid_tok, dex, tvl in POOLS.get(c, []):
        if mid_tok in (WETH.lower(), l) or mid_tok != CBBTC or c in (CBBTC, WETH.lower()):
            continue
        nxt = [(p2, t2) for p2, o2, _, t2 in POOLS.get(mid_tok, []) if o2 == l]
        if not nxt:
            continue
        p2 = max(nxt, key=lambda x: x[1])[0]
        out.append([[to_checksum_address(p), to_checksum_address(mid_tok)], [to_checksum_address(p2), to_checksum_address(l)]])
    return out


def build_rec(mid, coll_sym, loan_sym, borrow_usd):
    """one markets.json record from the chain (MarketParams, oracle feeds → SVR aggregators, routes); None — no pools"""
    r = call(MORPHO, "idToMarketParams(bytes32)", mid[2:])
    loan, coll, oracle, irm, lltv = decode(["address", "address", "address", "address", "uint256"],
                                           bytes.fromhex(r[2:]))
    T = templates(coll, loan)
    if not T:
        return None
    feeds = []
    for f in ("BASE_FEED_1", "BASE_FEED_2", "QUOTE_FEED_1", "QUOTE_FEED_2"):
        try:
            px = addr(call(oracle, f + "()"))
        except Exception:
            continue
        if px == to_checksum_address(ZERO):
            continue
        try:
            ag = addr(call(px, "aggregator()"))
            dec = int(call(ag, "decimals()"), 16)
        except Exception:
            ag, dec = None, None
        feeds.append({"role": f, "proxy": px, "aggregator": ag, "decimals": dec})
    # the optimiser (opt.py) may use every pool of pools.json; the coarse grid above keeps the top 5 (gas)
    opt_pools = opt_pools_for(coll, loan)
    rec = {"id": mid, "coll_sym": coll_sym, "loan_sym": loan_sym, "opt_pools": opt_pools, "borrow_usd": borrow_usd,
           "mp": [loan, coll, oracle, irm, lltv], "feeds": feeds, "routes": T}
    print(f"{mid[:10]} {coll_sym:>8}/{loan_sym:<5} ${borrow_usd / 1e6:7.1f}M "
          f"feeds {[(f['role'][:6], (f['aggregator'] or '-')[:10]) for f in feeds]} routes {[t['name'] for t in T]} "
          f"opt_pools {len(opt_pools)}", flush=True)
    return rec


def by_aggregator(out):
    by_agg = {}
    for mid, r in out.items():
        for f in r["feeds"]:
            if f["aggregator"]:
                by_agg.setdefault(f["aggregator"].lower(), []).append(mid)
    return by_agg


def symbol(token):
    h = call(token, "symbol()")
    return decode(["string"], bytes.fromhex(h[2:]))[0]


def add(mid):
    """LTC (20.11): one market into the existing markets.json, from the chain only — the other records stay as they are
    (a full rebuild depends on the Morpho API and rewrites every market). borrow_usd: totalBorrowAssets of a USDC loan."""
    path = os.path.join(D, "markets.json")
    cur = json.load(open(path))
    r = call(MORPHO, "idToMarketParams(bytes32)", mid[2:])
    loan, coll = decode(["address", "address", "address", "address", "uint256"], bytes.fromhex(r[2:]))[:2]
    st = decode(["uint128"] * 6, bytes.fromhex(call(MORPHO, "market(bytes32)", mid[2:])[2:]))
    if loan.lower() != USDC.lower():
        sys.exit("add: only USDC loans (borrow_usd from totalBorrowAssets)")
    rec = build_rec(mid, symbol(coll), symbol(loan), st[2] / 1e6)
    if rec is None:
        sys.exit("add: no sell routes — pools.json has no pools for this collateral")
    cur["markets"][mid] = rec
    cur["by_aggregator"] = by_aggregator(cur["markets"])
    json.dump(cur, open(path, "w"), indent=1)
    print(len(cur["markets"]), "markets,", len(cur["by_aggregator"]), "aggregators")


def main():
    out = {}
    for m in api_markets():
        ca, la = m["collateralAsset"], m["loanAsset"]
        if not ca or ca["symbol"] not in COLLS or la["address"].lower() not in (USDC.lower(), WETH.lower()):
            continue
        rec = build_rec(m["marketId"], ca["symbol"], la["symbol"], m["state"]["borrowAssetsUsd"])
        if rec is not None:
            out[m["marketId"]] = rec
    by_agg = by_aggregator(out)
    json.dump({"markets": out, "by_aggregator": by_agg}, open(os.path.join(D, "markets.json"), "w"), indent=1)
    print(len(out), "markets,", len(by_agg), "aggregators")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--add":
        add(sys.argv[2])
    else:
        main()
