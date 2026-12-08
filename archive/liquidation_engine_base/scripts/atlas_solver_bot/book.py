"""Full Morpho book for the Atlas solver bot (ATLAS-SOLVER BOOK, 14.11.2026 — first LIVE pour: 27 bids / 0 wins).

Why: the bot took `first: 200` positions by size from the Morpho API. cbBTC/USDC has ~2 100 positions at HF ≤ 1.10;
365 of the 394 closest to liquidation were outside the book → we planned 1–4 targets where winners took 8–45.
The contract can't take the whole book either: every candidate costs a cold SLOAD + calldata (~2.6k gas).

So:
  universe(mid)         — every position at API HF ≤ UNIVERSE_HF (paginated), refreshed every BOOK_EVERY s;
  snapshot(...)         — on-chain state of the universe at one block: (borrowShares, collateral) via Morpho.extSloads,
                          market totals, oracle price and its elasticity to each SVR aggregator of the market
                          (oracle.price() with the aggregator stubbed at answer·1.01);
  select(snap, agg, a)  — at auction time, no RPC: positions predicted liquidatable at the new answer
                          (HF < 1 + HF_BUFFER), ranked by premium. The contract re-checks each one on chain.
"""
import json, math, time, urllib.request
from concurrent.futures import ThreadPoolExecutor
from eth_abi import encode, decode
from eth_utils import keccak, to_checksum_address
import sim as S

MORPHO = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"
SEL_EXTSLOADS = keccak(text="extSloads(bytes32[])")[:4]
SEL_MARKET = "0x" + keccak(text="market(bytes32)")[:4].hex()
SEL_PRICE = "0x" + keccak(text="price()")[:4].hex()
SEL_LATEST = "0x50d25bcd"
WAD, VIRTUAL_SHARES, VIRTUAL_ASSETS, POSITION_SLOT = 10**18, 10**6, 1, 2
UNIVERSE_HF = 1.15        # API HF lags the chain; 15% covers any single pour step
HF_BUFFER = 0.003         # include positions predicted just above HF 1 — the chain decides
CHUNK = 1000              # slots per extSloads eth_call
_POOL = ThreadPoolExecutor(8)


def market_id(mp):
    return keccak(encode(["(address,address,address,address,uint256)"], [tuple(mp)]))


def universe(mid, hf=UNIVERSE_HF, cap=6000):
    out, skip = [], 0
    while True:
        q = ('{ marketPositions(first: 500, skip: %d, orderBy: BorrowShares, orderDirection: Desc, where: '
             '{ marketUniqueKey_in: ["%s"], chainId_in: [8453], healthFactor_lte: %s }) '
             '{ pageInfo { countTotal } items { user { address } } } }') % (skip, mid, hf)
        req = urllib.request.Request("https://blue-api.morpho.org/graphql", data=json.dumps({"query": q}).encode(),
                                     headers={"Content-Type": "application/json", "User-Agent": "curl/8"})
        d = json.load(urllib.request.urlopen(req, timeout=30))["data"]["marketPositions"]
        out += [to_checksum_address(x["user"]["address"]) for x in d["items"]]
        skip += 500
        if skip >= d["pageInfo"]["countTotal"] or skip >= cap or not d["items"]:
            return list(dict.fromkeys(out))


def _slots(mid_bytes, borrowers):
    inner = keccak(encode(["bytes32", "uint256"], [mid_bytes, POSITION_SLOT]))
    return [(int.from_bytes(keccak(encode(["address", "bytes32"], [b, inner])), "big") + 1).to_bytes(32, "big")
            for b in borrowers]


def _ext(slots, blk, timeout):
    data = "0x" + (SEL_EXTSLOADS + encode(["bytes32[]"], [slots])).hex()
    r = S.rpc("eth_call", [{"to": MORPHO, "data": data}, blk], timeout=timeout)
    return decode(["bytes32[]"], bytes.fromhex(r[2:]))[0]


def _stub_price(oracle, agg, answer, dec, blk, timeout):
    ov = {agg: {"code": S.STUB_CODE, "stateDiff": {S.slot(0): S.word(answer), S.slot(1): S.word(1 << 64),
                                                   S.slot(2): S.word(int(time.time())), S.slot(3): S.word(dec)}}}
    return int(S.rpc("eth_call", [{"to": oracle, "data": SEL_PRICE}, blk, ov], timeout=timeout), 16)


def snapshot(market, borrowers, block="latest", elastic=None, timeout=10):
    """market = markets.json entry; → dict or raises. `elastic` = previous {agg: e} to skip re-measuring."""
    mp = market["mp"]
    mid_b = market_id(mp)
    blk = block if not isinstance(block, int) else hex(block)
    if blk == "latest":
        blk = S.rpc("eth_blockNumber", [], timeout=timeout)
    sl = _slots(mid_b, borrowers)
    futs = [_POOL.submit(_ext, sl[i:i + CHUNK], blk, timeout) for i in range(0, len(sl), CHUNK)]
    m = S.rpc("eth_call", [{"to": MORPHO, "data": SEL_MARKET + mid_b.hex()}, blk], timeout=timeout)
    tsa, tss, tba, tbs, last, fee = decode(["uint128"] * 6, bytes.fromhex(m[2:]))
    oracle = to_checksum_address(mp[2])
    price = int(S.rpc("eth_call", [{"to": oracle, "data": SEL_PRICE}, blk], timeout=timeout), 16)
    aggs = {}
    for f in market["feeds"]:
        a = f.get("aggregator")
        if not a:
            continue
        a = a.lower()
        ans = int(S.rpc("eth_call", [{"to": a, "data": SEL_LATEST}, blk], timeout=timeout), 16)
        if ans >= 1 << 255:
            ans -= 1 << 256
        if ans <= 0:
            continue
        # NB: a Dual SVR aggregator's latestAnswer may already hold the NEXT price while the oracle still reads the
        # old one — so the reference is the oracle price with the aggregator stubbed at `ans`, not oracle.price().
        p0 = _stub_price(oracle, a, ans, f["decimals"], blk, timeout)
        e = (elastic or {}).get(a)
        if e is None:
            p1 = _stub_price(oracle, a, ans * 101 // 100, f["decimals"], blk, timeout)
            e = math.log(p1 / p0) / math.log(1.01) if p0 > 0 and p1 > 0 else 1.0
        aggs[a] = {"answer": ans, "p_ref": p0, "e": e}
    pos = {}
    vals = [v for f in futs for v in f.result()]
    for b, v in zip(borrowers, vals):
        v = int.from_bytes(v, "big")
        bs, col = v & ((1 << 128) - 1), v >> 128
        if bs:
            pos[b] = (bs, col)
    lltv = int(mp[4])
    lif = min(115 * WAD // 100, WAD * WAD // (WAD - 3 * (WAD - lltv) // 10))
    return {"block": int(blk, 16), "t": time.time(), "tba": tba, "tbs": tbs, "price": price, "aggs": aggs,
            "lltv": lltv, "lif": lif, "pos": pos, "n_universe": len(borrowers)}


def pred_price(snap, agg, answer):
    """oracle price (1e36-scaled loan per coll) at the auction's new answer, or None"""
    a = snap["aggs"].get(agg.lower())
    if not a or a["answer"] <= 0 or answer <= 0:
        return None
    return a["p_ref"] * (answer / a["answer"]) ** a["e"]


def seized_for(snap, price, debt_loan_raw):
    """collateral (raw) seized for repaying `debt_loan_raw` — the maxSeized of a plan sized to a route"""
    return int(debt_loan_raw * snap["lif"] / WAD * 1e36 / price)


def select(snap, agg, answer):
    """→ [(borrower, premium_loan_units, repaid_loan_units)] predicted liquidatable at the new answer, best first."""
    price = pred_price(snap, agg, answer)
    if price is None:
        return []
    tba, tbs, lltv, lif = snap["tba"] + VIRTUAL_ASSETS, snap["tbs"] + VIRTUAL_SHARES, snap["lltv"], snap["lif"]
    out = []
    for b, (bs, col) in snap["pos"].items():
        borrowed = bs * tba / tbs
        colv = col * price / 1e36
        if colv * lltv / WAD >= borrowed * (1 + HF_BUFFER):
            continue
        if borrowed * lif / WAD <= colv:
            prem, rep = borrowed * (lif - WAD) / WAD, borrowed
        else:
            prem, rep = colv - colv * WAD / lif, colv * WAD / lif
        out.append((b, prem, rep))
    out.sort(key=lambda x: -x[1])
    return out
