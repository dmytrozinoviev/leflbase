"""Split optimiser for the Atlas solver bot — the cf2.py greedy (fork-calibrated to 0.01%) run on the LATEST state for a
few round sizes per market, in the background. The bot picks the split of the nearest size at auction time, so the 2 s
window needs only a handful of sims instead of a search.

  venv/bin/python scripts/atlas_solver_bot/opt.py         → splits.json once (also used as a thread by bot.py)

Greedy: the seized collateral in K chunks; each chunk goes to the pool with the best marginal gain — a WETH-out leg adds
its WETH, a loan-out leg saves buy-back WETH at the margin (the buy-back curve is convex). Buy-back of the missing loan:
best split of the BUY pools. Sizes are in loan units of debt; seized = debt × LIF / oracle price.
"""
import json, os, sys, time
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sim as _S
from eth_abi import decode
from eth_utils import keccak, to_checksum_address

D = os.path.dirname(os.path.abspath(__file__))
Q_CODE = open(os.path.join(D, "q_runtime.hex")).read().strip()
QA = "0x5151515151515151515151515151515151515151"
Q_SEL = "0x" + keccak(text="q(address,bool,int256)")[:4].hex()
USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
WETH = "0x4200000000000000000000000000000000000006"
K = 12
# (pool, max loan units it may buy back — tick-crossing gas: Uni 0.05% WETH/USDC burned >3.3M gas on $2.37M)
BUY = {USDC: [("0x6c561b446416e1a00e8e93e221854d6ea4171372", None),
              ("0xd0b53d9277642d899df5c87a3966a349a798f224", 500_000 * 10**6)]}
SIZES_USD = [20_000, 60_000, 200_000, 500_000, 1_000_000, 2_000_000, 4_000_000]   # debt repaid by the round;
# the bot sizes a plan to the nearest viable row (contract maxSeized) — rows stop at the first negative capacity
LIF_CURSOR = 0.3
_tok = {}
# OPR (16.11): pools of one greedy step are quoted in parallel (was sequential: K × pools × sizes eth_calls one by one —
# a rebuild took minutes, so splits were refreshed every 10 min and went stale inside a pour).
# OPR2 (16.11 06:36, прод): 6 потоков на узлы горячего пути → 429 со всех трёх, полная пересборка падала, а сим ставок
# делит с ней те же лимиты. Оптимизатор — на СВОИХ узлах (ATLAS_OPT_RPCS, не из S.RPCS), по кругу, повтор 429/сети с
# паузой; котировка, упавшая после повторов, — 0 (пул «пуст»), счёт в QERR → строка лога «qerr N».
# OPR3 (16.11 07:06): прод-IP у бесплатных узлов на пределе (фон движка ≈250 ответов 429 за 10 мин), пересборка cbBTC
# в 3 потока ≈40 запросов/с отнимала запас у движка (Denim на drpc); рестарт le-base 07:06 упал на проверке узла.
# 1 поток — темп старой версии (≈10–15 запросов/с, 0 сбоев до 16.11); nodies с прод-IP — 429 сразу, не годится.
OPT_PAR = int(os.environ.get("ATLAS_OPT_PAR", "1"))
OPT_RPCS = [x.strip() for x in os.environ.get(
    "ATLAS_OPT_RPCS", "https://mainnet.base.org,https://base.drpc.org,https://base-public.nodies.app").split(",")
    if x.strip()]
_POOL = ThreadPoolExecutor(OPT_PAR)
_rr = [0]
QERR = [0]


def rpc(method, params, timeout=20):
    """own nodes, round-robin start; transient errors (429 / HTTP / timeouts) — up to 4 tries with backoff"""
    err = None
    for attempt in range(4):
        _rr[0] += 1
        i = _rr[0] % len(OPT_RPCS)
        try:
            return _S.rpc(method, params, timeout, urls=OPT_RPCS[i:] + OPT_RPCS[:i])
        except RuntimeError as e:
            err = e
            if "revert" in str(e).lower():
                raise
            time.sleep(0.5 * 2 ** attempt)
    raise err


def s256(x):
    return x - (1 << 256) if x >= 1 << 255 else x


def tokens(pool):
    if pool not in _tok:
        t0 = "0x" + rpc("eth_call", [{"to": pool, "data": "0x0dfe1681"}, "latest"])[-40:]
        _tok[pool] = t0.lower()
    return _tok[pool]


def _q(pool, tin, amt, blk):
    """signed amount: >0 exact-in, <0 exact-out (of the other token). → (a0, a1) or None"""
    zf1 = tin.lower() == tokens(pool)
    data = Q_SEL + pool[2:].rjust(64, "0") + ("1" if zf1 else "0").rjust(64, "0") + hex(amt % (1 << 256))[2:].rjust(64, "0")
    try:
        r = rpc("eth_call", [{"to": QA, "data": data}, blk, {QA: {"code": Q_CODE}}])
    except Exception as e:
        if "revert" not in str(e).lower():
            QERR[0] += 1                  # not a pool answer (node error after retries) — visible in the build line
        return None, zf1
    h = r[2:]
    return (s256(int(h[:64], 16)), s256(int(h[64:128], 16))), zf1


def qin(pool, tin, amt, blk):
    if amt <= 0:
        return 0
    r, zf1 = _q(pool, tin, amt, blk)
    return 0 if r is None else -(r[1] if zf1 else r[0])


def qout(pool, tin, amt_out, blk):
    if amt_out <= 0:
        return 0
    r, zf1 = _q(pool, tin, -amt_out, blk)
    if r is None:
        return None
    got = -(r[1] if zf1 else r[0])
    return (r[0] if zf1 else r[1]) if got >= amt_out else None


def qin_path(path, tin, amt, blk):
    """multi-hop exact-in: [(pool, out), ...] (OPR: cbXRP → cbBTC → USDC through the cbXRP/cbBTC pool)"""
    for pool, out in path:
        if amt <= 0:
            return 0
        amt = qin(pool, tin, amt, blk)
        tin = out
    return amt


def as_path(x):
    """opt_pools entry → hops: [pool, out] (one hop) or [[pool, out], [pool, out]] (path)"""
    if isinstance(x[0], (list, tuple)):
        return tuple((p.lower(), o.lower()) for p, o in x)
    return ((x[0].lower(), x[1].lower()),)


def buyback(loan, need, blk):
    P = BUY.get(loan)
    if not P:
        return None, None
    (pa, _), (pb, capb) = P[0], P[1]
    best = (None, None)
    for f in (1.0, 0.85, 0.7, 0.5):
        b_amt = int(need * (1 - f))
        if capb is not None and b_amt > capb:
            continue
        a = qout(pa, WETH, need - b_amt, blk)
        b = qout(pb, WETH, b_amt, blk) if b_amt else 0
        if a is None or b is None:
            continue
        if best[0] is None or a + b < best[0]:
            best = (a + b, [(pa, need - b_amt), (pb, b_amt)])
    return best


def greedy(coll, loan, pools, seized, debt, blk):
    """pools = [(pool, out) | path] → (cap_weth, sell legs, buy legs) — sell legs in bps of seized, last = rest."""
    loan = loan.lower(); coll = coll.lower()
    P = [as_path(x) for x in pools]
    main = BUY[loan][0][0] if loan != WETH else None

    def bb(x):
        if loan == WETH or x <= 0:
            return 0
        c = qout(main, WETH, x, blk)
        return c if c is not None else 10**40
    alloc = [0] * len(P); cur = [0] * len(P); loan_out = 0
    cost = bb(debt)
    chunk = seized // K
    for k in range(K):
        c = chunk if k < K - 1 else seized - chunk * (K - 1)
        best, bj, bo, bc = -10**40, 0, 0, cost

        def step(j, c=c, cost=cost, loan_out=loan_out):
            o = qin_path(P[j], coll, alloc[j] + c, blk)
            if P[j][-1][1] == WETH or loan == WETH:
                return o - cur[j], o, cost
            nc = bb(debt - (loan_out + o - cur[j]))
            return cost - nc, o, nc
        for j, (gain, o, nc) in enumerate(_POOL.map(step, range(len(P)))):
            if gain > best:
                best, bj, bo, bc = gain, j, o, nc
        if P[bj][-1][1] == loan and loan != WETH:
            loan_out += bo - cur[bj]
        alloc[bj] += c; cur[bj] = bo; cost = bc
    weth_out = sum(cur[j] for j in range(len(P)) if P[j][-1][1] == WETH)
    if loan == WETH:
        cap, buy = weth_out - debt, []
    elif loan_out >= debt:
        cap, buy = weth_out + qin(main, loan, loan_out - debt, blk), [(to_checksum_address(main), 0)]
    else:
        c, split = buyback(loan, debt - loan_out, blk)
        if c is None:
            return None
        cap = weth_out - c
        tot = sum(a for _, a in split)
        split = [(p, a) for p, a in split if a]
        buy = [(to_checksum_address(p), int(10000 * a / tot) if i < len(split) - 1 else 0) for i, (p, a) in enumerate(split)]
    used = [(j, alloc[j]) for j in range(len(P)) if alloc[j]]
    sell = []
    for i, (j, a) in enumerate(used):
        bps = int(10000 * a / seized) if i < len(used) - 1 else 0
        sell.append((bps, [(to_checksum_address(p), to_checksum_address(o)) for p, o in P[j]]))
    return cap / 1e18, sell, buy


def oracle_price(oracle):
    return int(rpc("eth_call", [{"to": oracle, "data": "0xa035b1fe"}, "latest"]), 16)


def market_pools(m):
    """pools for the greedy: markets.json opt_pools (all of pools.json, ATLAS-SOLVER 14.11: +6 cbBTC pools) or the
    union of the grid routes → [(pool, out)]"""
    if m.get("opt_pools"):
        return [tuple(x) for x in m["opt_pools"]]
    seen = []
    for r in m["routes"]:
        for _, hops in r["sell"]:
            for p, o in hops:
                if (p, o) not in seen:
                    seen.append((p, o))
    return seen


def build(markets, eth_usd, only=None):
    """only — market ids to rebuild (OPR: after a round, just its markets); None — all"""
    out = {}
    blk = hex(int(rpc("eth_blockNumber", []), 16))
    for mid, m in markets.items():
        if only is not None and mid not in only:
            continue
        q0 = QERR[0]
        try:
            r = _build_one(m, blk, eth_usd)
        except Exception as e:             # OPR2: one market's node failure does not drop the others' splits
            print(f"opt {m['coll_sym']}/{m['loan_sym']} error {repr(e)[:160]}", flush=True)
            continue
        if QERR[0] > q0:                   # a quote failed after retries — its pool looked empty: keep the old splits
            print(f"opt {m['coll_sym']}/{m['loan_sym']} qerr {QERR[0] - q0} — сплиты не обновляю", flush=True)
            continue
        if r is not None:
            out[mid] = r
    return out


def _build_one(m, blk, eth_usd):
    loan, coll, oracle, irm, lltv = m["mp"]
    pools = market_pools(m)
    if not pools and coll.lower() != WETH:
        return None
    price = oracle_price(oracle)   # loan per coll, 1e36-scaled (raw units)
    lif = min(1.15, 1 / (1 - LIF_CURSOR * (1 - lltv / 1e18)))
    loan_usd = 1.0 if loan.lower() == USDC else eth_usd
    loan_dec = 6 if loan.lower() == USDC else 18
    rows = []
    for usd in SIZES_USD:
        debt = int(usd / loan_usd * 10**loan_dec)
        seized = int(debt * lif * 10**36 / price)
        if coll.lower() == WETH:
            c, split = buyback(loan.lower(), debt, blk)
            if c is None:
                continue
            tot = sum(a for _, a in split); split = [(p, a) for p, a in split if a]
            buy = [(to_checksum_address(p), int(10000 * a / tot) if i < len(split) - 1 else 0)
                   for i, (p, a) in enumerate(split)]
            rows.append({"debt": debt, "usd": usd, "cap_weth": (seized - c) / 1e18, "sell": [], "buy": buy})
            continue
        g = greedy(coll, loan, pools, seized, debt, blk)
        if g:
            rows.append({"debt": debt, "usd": usd, "cap_weth": g[0], "sell": g[1], "buy": g[2]})
        if not g or g[0] <= 0:
            break                      # bigger rounds only get worse on these pools
    print(f"opt {m['coll_sym']:>6}/{m['loan_sym']:<5} " + " | ".join(
        f"${r['usd'] / 1e3:,.0f}k cap {r['cap_weth']:.3f} legs {[(b, h[0][0][:6]) for b, h in r['sell']]}"
        for r in rows), flush=True)
    return {"block": int(blk, 16), "t": time.time(), "rows": rows}


def eth_usd():
    return int(rpc("eth_call", [{"to": "0x71041dddad3595f9ced3dccfbe3d1f4b0a16bb70", "data": "0x50d25bcd"}, "latest"]), 16) / 1e8


if __name__ == "__main__":
    M = json.load(open(os.path.join(D, "markets.json")))["markets"]
    t = time.time()
    res = build(M, eth_usd())
    json.dump(res, open(os.path.join(D, "splits.json"), "w"), indent=1)
    print(f"{time.time() - t:.0f}s")
