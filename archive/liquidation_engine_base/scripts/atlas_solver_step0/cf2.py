"""cf2 — counterfactual «мы солвер с флешем» с ОТКУПОМ loan-токена под возврат флеша (исправляет cf.py, 14.11 шаг 1).

cf.py оценивал выручку в WETH по оракулу (−0.05%) и не считал, что флеш надо вернуть в USDC: перевод ~2.5k WETH в
$4.7M USDC стоит ≈1% → по 16195 cf.py дал $55k, форк AtlasSolverV1 — $15k (ATLAS_SOLVER_STRATEGY §7).

Модель (как контракт AtlasSolverV1): по каждой группе (коллатерал, loan) раунда
  1) залог режется на K кусков, жадно по пулам, где выход = WETH или loan (котировка exact-in на блоке N−1);
     loan-выход оценивается по средней цене откупа всего долга (WETH за 1 loan);
  2) недостающий loan = долг − loan-выход откупается exact-out из WETH (лучший сплит двух пулов WETH/loan),
     избыток loan продаётся в WETH;
  3) ёмкость ставки = WETH-выход − WETH на откуп (+ WETH за избыток).
Мы выигрываем, если ёмкость·ETH − газ×GAS_K > ставка победителя ×1.002; «нам» = эта разница.
Пулы разные у каждой ноги → котировки независимы (как в одной tx). Не учтено: чужие сделки в блоке до metacall,
реакция соперников на нашу ставку.

  python3 cf2.py SHARDS SHARD      → data/cf2_SHARD.json
  python3 cf2.py one BLOCK         → один раунд, подробно
"""
import sys, json, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rpc as R
R.RPCS = ["https://base-mainnet.public.blastapi.io", "https://base.gateway.tenderly.co", "https://base-rpc.publicnode.com"]
from vq import quote as _qin, w, tokens, s256, CODE, QA, SEL

D = os.path.dirname(os.path.abspath(__file__))
LIQ = "0xa4946ede45d0c6f06a0f5ce92c9ad3b4751452d2fe0e25010783bcab57a67e41"
MORPHO = "0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb"
USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
WETH = "0x4200000000000000000000000000000000000006"
ETHUSD = "0x71041dddad3595f9ced3dccfbe3d1f4b0a16bb70"
K = 16
GAS_K = 1.1
MAXPOOLS = 5
# WETH/loan pools for the buy-back; (pool, max loan units it may take — tick-crossing gas: Uni 0.05% WETH/USDC
# burned >3.3M gas on $2.37M in the 16195 fork, Aero CL 0x4a7af46b ran out of 6M)
BUY = {USDC: [("0x6c561b446416e1a00e8e93e221854d6ea4171372", None),
              ("0xd0b53d9277642d899df5c87a3966a349a798f224", 500_000 * 10**6)]}

pools = json.load(open(os.path.join(D, "pools.json")))
_mp = {}


def qin(pool, tin, amt, blk):
    try:
        return _qin(pool, tin, amt, blk)
    except Exception:
        return 0


def qout(pool, tin, amt_out, blk):
    """exact-out: amount of tin needed to get amt_out of the other token; None if pool can't."""
    if amt_out <= 0:
        return 0
    t0, t1 = tokens(pool)
    zf1 = tin.lower() == t0.lower()
    neg = (1 << 256) - amt_out
    data = SEL + pool[2:].rjust(64, "0") + ("1" if zf1 else "0").rjust(64, "0") + hex(neg)[2:].rjust(64, "0")
    try:
        r = R.rpc("eth_call", [{"to": QA, "data": data}, hex(blk), {QA: {"code": CODE}}])
    except Exception:
        return None
    a0, a1 = [s256(x) for x in w(r)]
    got = -(a1 if zf1 else a0)
    if got < amt_out:
        return None
    return a0 if zf1 else a1


def buyback(loan, need, blk):
    """WETH needed to buy `need` loan units; best split over BUY pools (grid of 5)."""
    P = BUY.get(loan)
    if not P:
        return None, None
    if len(P) == 1:
        return qout(P[0][0], WETH, need, blk), [(P[0][0], need)]
    (pa, _), (pb, capb) = P[0], P[1]
    best = (None, None)
    for f in (1.0, 0.85, 0.7, 0.5, 0.3):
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


def market(mid):
    if mid not in _mp:
        d = R.rpc("eth_call", [{"to": MORPHO, "data": "0x2c3c9157" + mid[2:]}, "latest"])[2:]
        _mp[mid] = ("0x" + d[24:64], "0x" + d[88:128])
    return _mp[mid]


def group_capacity(coll, loan, seized, debt, blk, verbose=False):
    """WETH capacity (wei) of one (coll, loan) group; None if no route."""
    if loan not in (USDC, WETH):
        return None, "loan " + loan[:8]
    if coll == WETH:
        if loan == WETH:
            return seized - debt, "weth/weth"
        cost, split = buyback(loan, debt, blk)
        return (None, "no buyback") if cost is None else (seized - cost, f"buy {split}")
    P = [p for p in pools.get(coll, []) if p[1] in (WETH, loan)][:MAXPOOLS]
    if not P:
        return None, "no pools"
    # greedy on the exact objective: a WETH leg adds its WETH, a loan leg saves buy-back WETH (marginal, not average
    # — the buy-back curve is convex, the last USDC is the dearest); buy-back quoted on the main pool here
    main = BUY[loan][0][0] if loan != WETH else None

    def bb(x):
        if loan == WETH or x <= 0:
            return 0
        c = qout(main, WETH, x, blk)
        return c if c is not None else 10**40
    alloc = [0] * len(P); cur = [0] * len(P)
    loan_out = 0
    cost = bb(debt)
    chunk = seized // K
    for k in range(K):
        c = chunk if k < K - 1 else seized - chunk * (K - 1)
        best, bj, bo, bc = -10**40, 0, 0, cost
        for j, (pa, otok, dex, tvl) in enumerate(P):
            o = qin(pa, coll, alloc[j] + c, blk)
            if otok == WETH or loan == WETH:
                gain, nc = o - cur[j], cost
            else:
                nc = bb(debt - (loan_out + o - cur[j]))
                gain = cost - nc
            if gain > best:
                best, bj, bo, bc = gain, j, o, nc
        if P[bj][1] == loan and loan != WETH:
            loan_out += bo - cur[bj]
        alloc[bj] += c; cur[bj] = bo; cost = bc
    weth_out = sum(cur[j] for j in range(len(P)) if P[j][1] == WETH)
    loan_out = sum(cur[j] for j in range(len(P)) if P[j][1] == loan and loan != WETH)
    if loan == WETH:
        cap = weth_out - debt
        info = "weth loan"
    elif loan_out >= debt:
        extra = qin(BUY[loan][0][0], loan, loan_out - debt, blk)
        cap = weth_out + extra
        info = "excess loan sold"
    else:
        cost, split = buyback(loan, debt - loan_out, blk)
        if cost is None:
            return None, "no buyback"
        cap = weth_out - cost
        info = f"buy {[(p[:8], round(a / 1e6)) for p, a in split if a]}"
    if verbose:
        for j, p in enumerate(P):
            print(f"   {p[0][:10]} {p[2]:22s} ->{'WETH' if p[1] == WETH else 'loan'} share {alloc[j] / seized:6.1%} out {cur[j]}")
        print(f"   weth_out {weth_out / 1e18:.3f} loan_out {loan_out} debt {debt} {info}")
    return cap, info


def round_cf(r, verbose=False):
    rc = R.rpc("eth_getTransactionReceipt", [r["tx"]])
    groups = {}
    for l in rc["logs"]:
        if l["topics"][0] == LIQ and l["address"].lower() == MORPHO:
            loan, coll = market(l["topics"][1])
            x = w(l["data"])
            g = groups.setdefault((coll, loan), [0, 0])
            g[0] += x[2]; g[1] += x[0]
    blk = r["blk"] - 1
    eth = w(R.rpc("eth_call", [{"to": ETHUSD, "data": "0x50d25bcd"}, hex(blk)]))[0] / 1e8
    cap = 0; infos = []
    for (coll, loan), (seized, debt) in groups.items():
        c, info = group_capacity(coll, loan, seized, debt, blk, verbose)
        infos.append(f"{coll[:8]}/{loan[:8]}: {info}")
        if c is None:
            return dict(blk=r["blk"], skip=info, mk=r["mk"], left=r["prem"] - r["bid"] - r["gas"])
        cap += c
    cap_usd = cap / 1e18 * eth
    ours = cap_usd - r["gas"] * GAS_K - r["bid"] * 1.002
    return dict(blk=r["blk"], tx=r["tx"], solver=r["solver"], mk=r["mk"], notional=r["notional"], prem=r["prem"],
                bid=r["bid"], gas=r["gas"], left=r["prem"] - r["bid"] - r["gas"], eth=eth, cap_eth=cap / 1e18,
                cap_usd=cap_usd, ours=ours, info=infos)


if __name__ == "__main__":
    rows = [a for a in json.load(open(os.path.join(D, "data/econ_all.json")))
            if a["n"] and a["prem"] - a["bid"] - a["gas"] > 100]
    if sys.argv[1] == "one":
        r = [a for a in rows if a["blk"] == int(sys.argv[2])][0]
        print(json.dumps(round_cf(r, True), indent=1))
        sys.exit()
    n, k = int(sys.argv[1]), int(sys.argv[2])
    out = []
    for i, r in enumerate(rows):
        if i % n != k:
            continue
        try:
            res = round_cf(r)
        except Exception as e:
            res = dict(blk=r["blk"], skip=f"err {e}"[:200], mk=r["mk"], left=r["prem"] - r["bid"] - r["gas"])
        out.append(res)
        print(res["blk"], list(r["mk"]), "skip " + res["skip"] if "skip" in res else
              f"cap {res['cap_eth']:.3f} ETH ${res['cap_usd']:,.0f} bid ${res['bid']:,.0f} => ours ${res['ours']:,.0f}",
              flush=True)
    json.dump(out, open(os.path.join(D, f"data/cf2_{k}.json"), "w"))
