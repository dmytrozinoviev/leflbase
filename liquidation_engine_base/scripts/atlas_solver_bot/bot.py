"""Atlas solver bidder for Chainlink SVR on Base (ATLAS-SOLVER, 14.11.2026). DRY-RUN by default.

  venv/bin/python scripts/atlas_solver_bot/bot.py [minutes]      (minutes = 0 → forever)

Per Base auction from wss://svr-bid-endpoint.chain.link/ws/solver:
  1. hints.aggregator → Morpho markets on that SVR feed (markets.json, markets.py);
  2. ONE wave of parallel eth_calls of AtlasSolverSim.sim with the aggregator stubbed to hints.medianPrice (sim.py):
     the background optimiser's splits for every round size (opt.py → splits.json, refreshed every OPT_EVERY s)
     + a fallback grid split; the best capacity wins. Candidates = Morpho API positions HF ≤ BOOK_HF;
  3. bid = capacity − Atlas gas − max(capacity·BID_MARGIN, MIN_PROFIT_USD) (MRG 20.11); skip only if bid ≤ 0;
  4. LIVE (ATLAS_SOLVER_LIVE=1 + contract + signer keys): solverOp → EIP-712 signature by a bonded signer →
     solver_submitSolverOperation on the same WS. Two signers: Atlas allows one auction per block per EOA and BTC/ETH
     feeds run two parallel auctions. DRY: the same op is signed by a throwaway key and only logged.
Guards: kill file ATLAS_SOLVER_STOP (no submits), bonded balance of the signers below start − MAX_BOND_LOSS → live off.
A watcher reads SolverTxResult of our contract on chain → Telegram (win / fail, bid). Logs → data/live_*.jsonl.

Env (/opt/le-base/.env): ATLAS_SOLVER_LIVE, ATLAS_SOLVER_CONTRACT, ATLAS_SIGNER_ENV (names of key vars), ATLAS_BID_MARGIN (0.03),
ATLAS_MIN_PROFIT_USD (10), ATLAS_MAX_BID_ETH (150), ATLAS_MAX_BOND_LOSS_ETH (0.05), TELEGRAM_BOT_TOKEN/CHAT_ID.
"""
import asyncio, json, math, os, re, socket, sys, time, threading, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import websockets
from eth_abi import encode
from eth_utils import keccak, to_checksum_address
from eth_keys import keys
import sim as S
import book as BK
import opt as O
import agg as AG
from journal import Journal

D = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(D, "../.."))
WS = "wss://svr-bid-endpoint.chain.link/ws/solver"
ATLAS = "0x583dcFef0D240DC80753F0F0B26513feE27D9B77"
DOMAIN_SEP = bytes.fromhex("e85d3f0e99084ddaedb98d534d0a5dee13a89e133a9ccef590937c8538a90a52")   # AtlasVerification 1.6.4, 8453
SOLVER_TYPEHASH = keccak(text="SolverOperation(address from,address to,uint256 value,uint256 gas,uint256 maxFeePerGas,"
                              "uint256 deadline,address solver,address control,bytes32 userOpHash,address bidToken,"
                              "uint256 bidAmount,bytes data)")
TOPIC_SOLVER_TX_RESULT = None   # filled from the first log: we match by prefix 0x94e79da3
BOOK_HF, BOOK_N, BOOK_EVERY = 1.10, 200, 120   # BOOK = old top-200 fallback; UNIV = full universe (book.py)
SNAP_EVERY, SNAP_MAX_AGE = 8, 60      # on-chain snapshot of the universe; older → fall back to BOOK
KMAX, KS = 90, (40, 20, 10)             # targets per plan: all predicted (≤ KMAX) + top-K variants under the gas cap
OPT_EVERY = 600
# OPR (16.11, ревью пролива 14–15.11 §6 п.1): после раунда — пересборка сплитов ЕГО рынков (через OPT_KICK_DELAY, чтобы
# metacall лёг), не чаще OPT_MIN_GAP на рынок; полная — раз в OPT_EVERY. Было: только раз в 10 мин — 1 926 откатов сим.
OPT_KICK_DELAY, OPT_MIN_GAP = 6, 120   # OPR3: не чаще 2 мин на рынок (нагрузка на общие узлы)
# LAD (16.11, §6 п.3): раунд больше ближайших размеров — ещё LADDER_DOWN размеров ниже (вариант maxSeized): 22:09:14
# ($6.3M) оба ближайших ($4M/$2M) — BadCallback, ставки не было вообще.
LADDER_DOWN = 2
BK_USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
ATLAS_OVERHEAD_GAS = 450_000          # metacall − solver call frame, calldata included. Was 700k (16195 fork: 4.12M vs
# 3.49M); GAS-OVH 20.11: callTracer on 5 winning metacalls 19–20.11 (1.05–4.56M, 5.6–8.7 KB calldata) — 395–439k.
# 700k cost every bid ≈0.004 ETH (cbLTC 57490317: lost by 0.0003 ETH). Override: ATLAS_OVERHEAD_GAS in .env
SOLVER_GAS = 6_000_000
MAX_SOLVE_GAS = 5_600_000             # solve (sim) gas cap: + bid payment/reconcile must stay under the 6M solver limit
ATLAS_SURCHARGE = 1.1                 # Atlas v1.6.4 on Base: atlasSurcharge 10% of gas, bundler 0 (§6.2) — not a reserve
FALLBACK_ROUTES = ("u6_top70", "u6_tvl", "u0_top70", "top_weth", "buyback")
CHEAP_ROUTE_USD = 300_000             # GNET: below this debt also try the single-pool route (fewest swap legs, least gas)


def load_env():
    env = {}
    p = os.path.join(ROOT, ".env")
    if os.path.exists(p):
        for line in open(p):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.split(" #")[0].strip().strip('"').strip("'")
    env.update({k: v for k, v in os.environ.items() if k.startswith(("ATLAS_", "TELEGRAM_"))})
    return env


E = load_env()
LIVE = E.get("ATLAS_SOLVER_LIVE") == "1"
CONTRACT = E.get("ATLAS_SOLVER_CONTRACT") or "0x5017e70000000000000000000000000000005017"
# signers = names of .env keys (default: the lane keys KEY_3 / KEY_4 — they keep their lane roles; a solverOp is a
# signature, not a tx, so no nonce clash with the engine; only the bonded part is locked in Atlas)
SIGNER_ENV = [x.strip() for x in E.get("ATLAS_SIGNER_ENV", "MORPHO_OPERATOR_KEY_3,MORPHO_OPERATOR_KEY_4").split(",") if x.strip()]
SIGNERS = [keys.PrivateKey(bytes.fromhex(E[k][2:] if E[k].startswith("0x") else E[k])) for k in SIGNER_ENV if E.get(k)]
# AGG-LEG (16.11): ATLAS_SOLVER_V3=1 — the contract is AtlasSolverV3 (plan + aggregator leg; Sim V3 at its address)
V3 = E.get("ATLAS_SOLVER_V3") == "1"
if V3:
    S.use_v3(to_checksum_address(CONTRACT))
if not (LIVE and SIGNERS and E.get("ATLAS_SOLVER_CONTRACT")):
    LIVE = False
    SIGNERS = [keys.PrivateKey(os.urandom(32)), keys.PrivateKey(os.urandom(32))]   # throwaway, never funded
BID_MARGIN = float(E.get("ATLAS_BID_MARGIN", "0.03"))
MIN_PROFIT_USD = float(E.get("ATLAS_MIN_PROFIT_USD", "10"))
MAX_BID_ETH = float(E.get("ATLAS_MAX_BID_ETH", "150"))
ATLAS_OVERHEAD_GAS = int(E.get("ATLAS_OVERHEAD_GAS", ATLAS_OVERHEAD_GAS))
MAX_BOND_LOSS = float(E.get("ATLAS_MAX_BOND_LOSS_ETH", "0.05"))
KILL = os.path.join(ROOT, "data", "ATLAS_SOLVER_STOP")
SEEN_PUSH_USD = float(E.get("ATLAS_TG_SEEN_MIN_USD", "50"))   # 👀 push for a round with capacity but no bid

HOT_TIMEOUT = float(E.get("ATLAS_SIM_TIMEOUT", "1.0"))   # per node in the 2 s window (was 20 s)
if E.get("ATLAS_SIM_RPCS"):
    S.RPCS = [x.strip() for x in E["ATLAS_SIM_RPCS"].split(",") if x.strip()]

M = json.load(open(os.path.join(D, "markets.json")))
# AGG-LEG: prebuilt Kyber calldata (agg.py). ATLAS_AGG_ENABLED=0 → off, plans carry an empty leg
AGG = AG.AggBook(E, M["markets"], CONTRACT, O.oracle_price, lambda: STATE["eth_usd"],
                 lambda t: (J.tg(t) if J else print(t, flush=True)))
if AGG.enabled and not V3:
    AGG.off = "контракт не V3 (ATLAS_SOLVER_V3≠1)"
# AGG-SAFE (16.11, владелец: «минусить нельзя никак»): safe — ставка НИКОГДА не опирается на ногу агрегатора: не выше ставки
# своих пулов (та же маржа, газ + неудачный вызов роутера), нога берётся только если её худший исход (min-return calldata)
# не хуже своих пулов. Нога не исполнилась → контракт продаёт всё пулами и платит ту же ставку — отката нет.
# full — ставка от ёмкости с ногой (больше побед, но протухшая котировка = откат, газ из бонда ≈0.06 ETH).
AGG_BID_MODE = E.get("ATLAS_AGG_BID_MODE", "safe")
AGG_FAIL_GAS = int(E.get("ATLAS_AGG_FAIL_GAS", "450000"))   # Kyber один путь ≈330k + approve/reset — сжигается при откате ноги
BOOK, SPLITS, UNIV, SNAP = {}, {}, {}, {}
SNAP_KICK = threading.Event()
OPT_KICK = threading.Event()
OPT_DIRTY, OPT_LAST = set(), {}
STATE = {"eth_usd": 3000.0, "live_ok": LIVE, "bond0": None, "ws": None, "loop": None, "rid": 100, "max_fee": 0,
         "err_push_t": 0}
J = None                    # Journal, created in main()
SIGNER_LAST = {}            # signer index → (userOpHash, t) of its last submit
POOL = ThreadPoolExecutor(32)
LOCK = threading.Lock()


# ── Telegram (IPv4 only: le-base IPv6 to Telegram drops ~8% connects) ──
_orig_gai = socket.getaddrinfo


def _gai4(host, *a, **k):
    if host == "api.telegram.org":
        return [x for x in _orig_gai(host, *a, **k) if x[0] == socket.AF_INET]
    return _orig_gai(host, *a, **k)


socket.getaddrinfo = _gai4


def tg(text):
    tok, chat = E.get("TELEGRAM_BOT_TOKEN"), E.get("TELEGRAM_CHAT_ID")
    if not tok or not chat:
        return
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage",
                               data=urllib.parse.urlencode({"chat_id": chat, "text": text}).encode(), timeout=10)
    except Exception as e:
        print("tg", e, flush=True)


# ── background: book, optimiser, guards, results ──

def book_fetch(mid):
    q = ('{ marketPositions(first: %d, orderBy: BorrowShares, orderDirection: Desc, where: { marketUniqueKey_in: '
         '["%s"], chainId_in: [8453], healthFactor_lte: %s }) { items { user { address } } } }') % (BOOK_N, mid, BOOK_HF)
    req = urllib.request.Request("https://blue-api.morpho.org/graphql", data=json.dumps({"query": q}).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "curl/8"})
    items = json.load(urllib.request.urlopen(req, timeout=30))["data"]["marketPositions"]["items"]
    return [to_checksum_address(x["user"]["address"]) for x in items]


def book_loop(stop):
    while not stop.is_set():
        for mid in M["markets"]:
            try:
                UNIV[mid] = BK.universe(mid)
            except Exception as e:
                print("universe", mid[:10], repr(e)[:200], flush=True)
            try:
                BOOK[mid] = book_fetch(mid)
            except Exception as e:
                print("book", mid[:10], e, flush=True)
        stop.wait(BOOK_EVERY)


def snap_loop(stop):
    """on-chain state of the full universe every SNAP_EVERY s, and right after each auction on our feeds
    (positions taken by the previous round drop out before the next one)."""
    el_t = {}
    while not stop.is_set():
        for mid, m in M["markets"].items():
            u = UNIV.get(mid)
            if not u:
                continue
            try:
                old = SNAP.get(mid)
                el = old["elastic"] if old and time.time() - el_t.get(mid, 0) < BOOK_EVERY else None
                sn = BK.snapshot(m, u, elastic=el, timeout=5)
                sn["elastic"] = {a: v["e"] for a, v in sn["aggs"].items()}
                if el is None:
                    el_t[mid] = time.time()
                SNAP[mid] = sn
            except Exception as e:
                print("snap", mid[:10], repr(e)[:200], flush=True)
        SNAP_KICK.wait(SNAP_EVERY); SNAP_KICK.clear()


def opt_kick(mids):
    """OPR: раунд по этим рынкам — пересобрать их сплиты по свежему состоянию пулов"""
    with LOCK:
        OPT_DIRTY.update(mids)
    OPT_KICK.set()


def opt_loop(stop):
    p = os.path.join(D, "splits.json")
    if os.path.exists(p):
        SPLITS.update(json.load(open(p)))
    t_full = 0.0
    while not stop.is_set():
        only = None
        if time.time() - t_full < OPT_EVERY:
            OPT_KICK.wait(max(1.0, OPT_EVERY - (time.time() - t_full)))
            if stop.is_set():
                break
            if OPT_KICK.is_set():
                OPT_KICK.clear()
                stop.wait(OPT_KICK_DELAY)
                with LOCK:
                    only = {m for m in OPT_DIRTY if time.time() - OPT_LAST.get(m, 0) >= OPT_MIN_GAP}
                    OPT_DIRTY.difference_update(only)
                if not only:
                    continue
        try:
            t0 = time.time()
            STATE["eth_usd"] = O.eth_usd()
            res = O.build(M["markets"], STATE["eth_usd"], only=only)
            for m in res:
                OPT_LAST[m] = time.time()
            SPLITS.update(res)
            json.dump(SPLITS, open(p, "w"))
            if only is None:
                t_full = time.time()
            print(f"opt {'kick ' + ','.join(M['markets'][m]['coll_sym'] for m in only) if only else 'full'} "
                  f"{time.time() - t0:.0f}s", flush=True)
            if J:
                J.s["health"]["opt_t"] = time.time()
        except Exception as e:
            print("opt", repr(e)[:200], flush=True)
            if only is None:
                t_full = time.time() - OPT_EVERY + 60   # full rebuild failed — retry in a minute


def bonded(addr):
    data = "0x" + keccak(text="balanceOfBonded(address)")[:4].hex() + addr[2:].lower().rjust(64, "0")
    return int(S.rpc("eth_call", [{"to": ATLAS, "data": data}, "latest"]), 16) / 1e18


def _atlas_uint(sig, addr):
    data = "0x" + keccak(text=sig)[:4].hex() + addr[2:].lower().rjust(64, "0")
    return int(S.rpc("eth_call", [{"to": ATLAS, "data": data}, "latest"]), 16) / 1e18


def guard_loop(stop):
    while not stop.is_set():
        try:
            rows = {}
            for k in SIGNERS:
                a = k.public_key.to_checksum_address()
                rows[a] = {"bonded": bonded(a), "unbonding": _atlas_uint("balanceOfUnbonding(address)", a),
                           "eth": int(S.rpc("eth_getBalance", [a, "latest"]), 16) / 1e18}
            b = sum(v["bonded"] for v in rows.values())
            if LIVE:
                J.bonds_update(rows, STATE["max_fee"] or 15_007_000_000)
                if STATE["bond0"] is None:
                    STATE["bond0"] = b; J.s["bond0"] = b
                    J.tg(f"🟢 Атлас-солвер LIVE: контракт {CONTRACT[:10]}…, бонд {b:.4f} ETH на {len(SIGNERS)} подписантах, "
                         f"маржа {BID_MARGIN:.1%}, мин. профит ${MIN_PROFIT_USD:.0f}, рынков {len(M['markets'])}, "
                         f"контракт V{'3' if V3 else '1'}, нога агрегатора ({AGG_BID_MODE}) "
                         f"{'ВКЛ ' + ','.join(M['markets'][m]['coll_sym'] for m in AGG.mids) if AGG.active() else 'выкл (' + str(AGG.off) + ')'}")
                elif b < STATE["bond0"] - MAX_BOND_LOSS and STATE["live_ok"]:
                    STATE["live_ok"] = False; J.s["live_ok"] = False
                    J.tg(f"🛑 Атлас-солвер: бонд {b:.4f} < старт {STATE['bond0']:.4f} − {MAX_BOND_LOSS} → ставки ВЫКЛ "
                         f"(перезапуск сервиса снимет стоп)")
            J.check_ws()
            J.s["health"]["book"] = {M["markets"][k]["coll_sym"] + k[:6]: len(v) for k, v in BOOK.items()}
            J.s["health"]["univ"] = {M["markets"][k]["coll_sym"] + k[:6]: [len(UNIV.get(k) or []), len(v["pos"]),
                                                                           round(time.time() - v["t"])]
                                     for k, v in SNAP.items()}
            J.s["health"]["kill_file"] = os.path.exists(KILL)
            J.s["health"]["agg"] = AGG.health()
            J.s["eth_usd"] = STATE["eth_usd"]
            J.bump("auctions", 0)          # day roll + save
            J.save()
        except Exception as e:
            print("guard", repr(e)[:200], flush=True)
        stop.wait(60)


def results_loop(stop):
    """our contract's SolverTxResult on chain → TG (topic1 = solverTo)."""
    last = int(S.rpc("eth_blockNumber", []), 16)
    topic = "0x" + CONTRACT[2:].lower().rjust(64, "0")
    while not stop.is_set():
        stop.wait(20)
        try:
            head = int(S.rpc("eth_blockNumber", []), 16)
            logs = S.rpc("eth_getLogs", [{"address": ATLAS, "fromBlock": hex(last + 1), "toBlock": hex(head),
                                          "topics": [None, topic]}])
            for l in logs:
                if not l["topics"][0].startswith("0x94e79da3"):
                    continue
                w = [int(l["data"][2 + i:66 + i], 16) for i in range(0, len(l["data"]) - 2, 64)]
                ok = bool(w[3]) if len(w) > 3 else None
                if any(r.get("tx") == l["transactionHash"] for r in J.s["rounds"]):
                    continue                                   # already reported by the journal
                msg = (f"{'✅ Победа' if ok else '❌ Откат нашей заявки'} Atlas (вне журнала, напр. после рестарта): "
                       f"ставка {w[1] / 1e18:.4f} ETH, tx {l['transactionHash']}")
                print(msg, flush=True); J.tg(msg)
            last = head
        except Exception as e:
            print("results", e, flush=True)


# ── per auction ──

def solver_op_hash(op):
    s = keccak(encode(["bytes32", "address", "address", "uint256", "uint256", "uint256", "uint256", "address", "address",
                       "bytes32", "address", "uint256", "bytes32"],
                      [SOLVER_TYPEHASH, op["from"], op["to"], 0, op["gas"], op["maxFeePerGas"], op["deadline"],
                       op["solver"], op["control"], op["userOpHash"], op["bidToken"], op["bidAmount"],
                       keccak(op["data"])]))
    return keccak(b"\x19\x01" + DOMAIN_SEP + s)


def sign(key, digest):
    sig = key.sign_msg_hash(digest)
    return sig.r.to_bytes(32, "big") + sig.s.to_bytes(32, "big") + bytes([sig.v + 27])


def routes_for(mid, est_usd):
    """opt splits of the 2 nearest round sizes + 2 fallback grid routes (keeps one wave ≤ ~8 eth_calls)."""
    R = candidate_routes(mid)
    ok_sizes = {f"opt${r['usd'] // 1000}k" for r in (SPLITS.get(mid) or {}).get("rows", []) if r.get("cap_weth", 0) > 0}
    opt = [r for r in R if r[0].startswith("opt$") and r[0] in ok_sizes]   # rows the pools can't carry are < 0
    rest = [r for r in R if not r[0].startswith("opt$")]
    if opt and est_usd > 0:
        opt.sort(key=lambda r: abs(math.log(max(int(r[0][4:-1]) * 1000, 1) / est_usd)))
    fb = [r for r in rest if r[0] in ("u6_top70", "buyback")] or rest[:2]
    cheap = [r for r in rest if r[0] == "top_weth"] if 0 < est_usd < CHEAP_ROUTE_USD else []
    return opt[:2] + fb[:2] + cheap[:1] + ladder_down(opt, est_usd)


def ladder_down(opt, est_usd):
    """LAD: the round is bigger than both nearest sizes → also the next LADDER_DOWN smaller sizes (sim_market runs
    them as max<size>k — the contract liquidates up to that size). Nearest two may both revert on a big round."""
    if not opt or est_usd <= 0 or LADDER_DOWN <= 0:
        return []
    size = lambda r: int(r[0][4:-1]) * 1000
    near = opt[:2]
    lo = min(size(r) for r in near)
    if est_usd <= 1.25 * lo:
        return []
    below = sorted((r for r in opt[2:] if size(r) < lo), key=size, reverse=True)
    return below[:LADDER_DOWN]


def candidate_routes(mid):
    m = M["markets"][mid]
    R = [(f"opt${r['usd'] // 1000}k", r["sell"], r["buy"]) for r in (SPLITS.get(mid) or {}).get("rows", [])]
    for r in m["routes"]:
        if r["name"] in FALLBACK_ROUTES or not R:
            R.append((r["name"], r["sell"], r["buy"]))
    return R


def sim_market(mid, agg, answer, dec, block="latest", ts=None, snap=None, timeout=None):
    m = M["markets"][mid]
    timeout = timeout or HOT_TIMEOUT
    snap = snap or SNAP.get(mid)
    info = {}
    if snap and (block != "latest" or time.time() - snap["t"] < SNAP_MAX_AGE):
        sel = BK.select(snap, agg, answer)
        info = {"univ": snap["n_universe"], "sel": len(sel), "snap_age": round(time.time() - snap["t"], 1)}
        if not sel:
            return {"mid": mid, "coll": m["coll_sym"], "none": True, **info}
        full = [b for b, _, _ in sel][:KMAX]
        usd = sum(r for _, _, r in sel[:KMAX]) / 10 ** (6 if m["mp"][0].lower() == BK_USDC else 18)
        if m["mp"][0].lower() != BK_USDC:
            usd *= STATE["eth_usd"]
        info["est_repaid_usd"] = round(usd)
        routes = routes_for(mid, usd)
        price = BK.pred_price(snap, agg, answer)
        loan_dec = 6 if m["mp"][0].lower() == BK_USDC else 18
        loan_usd = 1.0 if loan_dec == 6 else STATE["eth_usd"]
        topk = [(f"top{k}", full[:k], 0) for k in KS if len(full) > k]
        jobs = []
        for i, (rn, sell, buy) in enumerate(routes):
            size = int(rn[4:-1]) * 1000 if rn.startswith("opt$") else 0
            if size and usd > 1.25 * size:
                # more debt than this route's pools absorb: liquidate up to its size (contract maxSeized, partial last)
                ms = BK.seized_for(snap, price, int(size / loan_usd * 10 ** loan_dec))
                vs = [(f"max{size // 1000}k", full, ms)] + topk
            else:
                vs = [("all", full, 0)] + topk
            jobs += [(rn, vn, bl, ms, sell, buy, None) for vn, bl, ms in (vs if i < 2 else vs[:1])]
        jobs += agg_jobs(mid, snap, price, usd, loan_usd, loan_dec, routes, full)
    else:
        bs = BOOK.get(mid) or []
        if not bs:
            return {"mid": mid, "error": "empty book"}
        info = {"fallback": "top200"}
        jobs = [(rn, "all", bs, 0, sell, buy, None) for rn, sell, buy in candidate_routes(mid)]
    futs = []
    for rn, vn, bl, ms, sell, buy, ae in jobs:
        name = rn if vn == "all" else f"{rn}/{vn}"
        leg = (ae["router"], ae["amt"], ae["tokenOut"], ae["data"]) if ae else None
        plan = S.encode_plan(m["mp"], bl, sell, buy, max_seized=ms, agg=leg)
        futs.append((name, plan, ae, POOL.submit(S.simulate, plan, agg, answer, dec, block, ts, timeout)))
    res = []
    for name, plan, ae, f in futs:
        x = f.result(); x["route"] = name
        if ae:
            x["agg_min_out"] = ae["out"] * (10_000 - AGG.slip_bps) // 10_000   # router min-return in the calldata
        res.append((x, plan))
    for x, _ in res:
        if "cap_weth" in x and x["gas"] > MAX_SOLVE_GAS:
            x["over_gas"] = x.pop("cap_weth")
        if "+kyb" in x["route"] and "cap_weth" in x and not x.get("agg_out"):
            x["agg_dead"] = x.pop("cap_weth")      # the leg fell back inside the sim — same as the plain route
    ok = [(x, p) for x, p in res if "cap_weth" in x]
    out = {"mid": mid, "coll": m["coll_sym"], "routes": [x for x, _ in res], **info}
    if ok:
        # GNET (15.11): the winner pays the whole metacall gas ×1.1 from the bond — rank routes by capacity NET of
        # that gas, not by capacity (a 9-leg split +0.3% capacity for +1.5M gas loses the small rounds)
        net = lambda t: t[0]["cap_weth"] - atlas_gas_eth(t[0]["gas"])
        fb = None
        if AGG_BID_MODE == "full":
            best, plan = max(ok, key=net)
        else:
            plain = [t for t in ok if "+kyb" not in t[0]["route"]]
            best, plan = max(plain, key=net) if plain else (None, None)   # no plain route → no bid (leg unsafe)
            twin = safe_twin(best, ok, m) if best else None
            if twin:
                fb = (best["cap_weth"], best["gas"], best["route"])
                best, plan = twin
        if best:
            out.update(best=best["route"], cap_weth=best["cap_weth"], n=best["n"], repaid=best["repaid"],
                       solve_gas=best["gas"], plan=plan, fb=fb)
    return out


def margin_eth(cap):
    """MRG (20.11): what we keep = max(BID_MARGIN × capacity, MIN_PROFIT_USD). Was capacity × (1 − margin) and a skip when
    the profit fell under the minimum — at a 0.1% margin every round under ≈$1k of capacity was skipped instead of bid
    with the minimum profit (ночь 19→20.11: DEX-солвер 0xeD989EE2 брал раунды с маржой ≈0.1%, мы ставили 0.75%)."""
    return max(cap * BID_MARGIN, MIN_PROFIT_USD / (STATE["eth_usd"] or 1e9))


def bid_for(cap, gas_eth):
    return min(cap - margin_eth(cap) - gas_eth, MAX_BID_ETH)


def fallback_bid_cap(best, bid, max_fee):
    """AGG-SAFE: the plain pools alone must pay the bid (same margin, gas of the plain solve + a failed leg, or of the
    leg plan if larger) — when the leg does not execute the contract sells everything to the pools and still pays."""
    fb_cap, fb_gas, _ = best["fb"]
    return min(bid, bid_for(fb_cap, atlas_gas_eth(max(best["solve_gas"], fb_gas + AGG_FAIL_GAS), max_fee)))


def safe_twin(base, ok, m):
    """AGG-SAFE: the +kyb variant of the chosen plain plan whose WORST case is not worse than the plain plan:
    capacity − (sim leg output − calldata min-return) ≥ plain capacity, and plain gas + a failed leg fits the cap."""
    if base["gas"] + AGG_FAIL_GAS > MAX_SOLVE_GAS:
        return None
    usdc = m["mp"][0].lower() == BK_USDC
    best = None
    for x, p in ok:
        if "+kyb" not in x["route"] or re.sub(r"\+kyb\d+k", "", x["route"]) != base["route"]:
            continue
        loss = max(0, x.get("agg_out", 0) - x.get("agg_min_out", 0))
        loss_eth = loss / 1e6 / STATE["eth_usd"] if usdc else loss / 1e18
        if x["cap_weth"] - loss_eth >= base["cap_weth"] and (best is None or x["cap_weth"] > best[0]["cap_weth"]):
            best = (x, p)
    return best


def agg_jobs(mid, snap, price, usd, loan_usd, loan_dec, routes, full):
    """AGG-LEG: every opt route of the wave (nearest sizes + ladder) + the freshest Kyber legs that fit its predicted
    seized collateral (≤ ATLAS_AGG_FILL): 2 legs on the nearest route, 1 on the others. The sim decides — a leg that
    does not pay net of its gas just loses the ranking. (16.11 prod: on a $23M round the nearest $4M route was over
    gas, its +kyb twins too, while $2M/$1M/$500k carried — so the leg must ride on every viable size.)"""
    if not (S.V3 and AGG.active() and price and routes and usd > 0):
        return []
    out = []
    for i, (rn, sell, buy) in enumerate(r for r in routes if r[0].startswith("opt$")):
        size = int(rn[4:-1]) * 1000
        capped = usd > 1.25 * size
        ms = BK.seized_for(snap, price, int(size / loan_usd * 10 ** loan_dec)) if capped else 0
        seized = ms or BK.seized_for(snap, price, int(usd / loan_usd * 10 ** loan_dec))
        vn = f"max{size // 1000}k" if capped else "all"
        out += [(f"{rn}+kyb{e['usd'] / 1000:.0f}k", vn, full, ms, sell, buy, e)
                for e in AGG.pick(mid, seized, k=2 if i == 0 else 1)]
    return out


def atlas_gas_eth(solve_gas, max_fee=None):
    """what the winner pays Atlas from the bond: whole metacall gas (solve + overhead) × gas price × (1 + 10%
    Atlas surcharge). Metacalls pay effectiveGasPrice = maxFeePerGas of the auction (15.007 gwei on 15.11)."""
    fee = max_fee or STATE["max_fee"] or 15_007_000_000
    return (solve_gas + ATLAS_OVERHEAD_GAS) * fee * ATLAS_SURCHARGE / 1e18


def pick_signer(user_op_hash):
    """one auction per block per EOA: a signer is free if its last submit was for another round > 1.5 s ago
    or never; the parallel twin auction (same userOpHash) must take the other signer."""
    now = time.time()
    with LOCK:
        for i in range(len(SIGNERS)):
            last = SIGNER_LAST.get(i)
            if last is None or (last[0] != user_op_hash and now - last[1] > 1.5):
                SIGNER_LAST[i] = (user_op_hash, now)
                return i
    return None


def submit(payload):
    loop, ws = STATE["loop"], STATE["ws"]
    if not (loop and ws):
        return "no ws"
    fut = asyncio.run_coroutine_threadsafe(ws.send(json.dumps(payload)), loop)
    fut.result(timeout=2)
    return "sent"


def handle(msg, t_recv, log):
    r = msg["params"]["result"]; u = r["partial_user_operation"]; h = u["hints"]
    agg = h["aggregator"].lower()
    mids = M["by_aggregator"].get(agg)
    rec = {"t_recv": t_recv, "auction_id": r["auction_id"], "userOpHash": u["userOpHash"], "aggregator": agg,
           "medianPrice": int(h["medianPrice"], 16), "deadline": int(u["deadline"], 16),
           "maxFeePerGas": int(u["maxFeePerGas"], 16), "live": LIVE and STATE["live_ok"]}
    J.auction(bool(mids))
    if not mids:
        rec["skip"] = "aggregator not mapped"; log(rec); return
    STATE["max_fee"] = rec["maxFeePerGas"]        # BSB: только наши фиды (чужой 20 gwei не двигает /bonds)
    dec = next(f["decimals"] for mid in mids for f in M["markets"][mid]["feeds"]
               if f["aggregator"] and f["aggregator"].lower() == agg)
    outs = list(POOL.map(lambda mid: sim_market(mid, agg, rec["medianPrice"], dec), mids))
    rec["t_sim"] = time.time() - t_recv
    SNAP_KICK.set()
    hot = [o["mid"] for o in outs if o.get("routes")]
    if hot:
        opt_kick(hot)                      # OPR: раунд с целями — пересобрать сплиты его рынков
    rec["markets"] = [{k: v for k, v in o.items() if k != "plan"} for o in outs]
    best = max([o for o in outs if "cap_weth" in o],
               key=lambda o: o["cap_weth"] - atlas_gas_eth(o["solve_gas"], rec["maxFeePerGas"]), default=None)
    if best:
        gas_eth = atlas_gas_eth(best["solve_gas"], rec["maxFeePerGas"])
        bid = bid_for(best["cap_weth"], gas_eth)
        if best.get("fb"):
            bid = fallback_bid_cap(best, bid, rec["maxFeePerGas"])
            rec["bid_fallback"] = best["fb"][2]
        profit_usd = (best["cap_weth"] - bid - gas_eth) * STATE["eth_usd"]
        rec.update(best_mid=best["mid"], best_route=best["best"], cap_weth=best["cap_weth"], gas_eth=gas_eth,
                   bid_eth=bid, exp_profit_usd=profit_usd, coll=best["coll"], n=best["n"], margin=BID_MARGIN,
                   eth_usd=STATE["eth_usd"], seen_push_usd=SEEN_PUSH_USD,
                   repaid_usd=best["repaid"] / (1e6 if M["markets"][best["mid"]]["mp"][0].lower() ==
                                                "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913" else 1e18 / STATE["eth_usd"]))
        if bid <= 0 or profit_usd < MIN_PROFIT_USD - 1e-6:
            rec["skip"] = "profit below min"
        else:
            si = pick_signer(u["userOpHash"])
            if si is None:
                rec["skip"] = "no free signer"
            else:
                key = SIGNERS[si]
                frm = key.public_key.to_checksum_address()
                op = {"from": frm, "to": ATLAS, "gas": SOLVER_GAS, "maxFeePerGas": rec["maxFeePerGas"],
                      "deadline": rec["deadline"], "solver": to_checksum_address(CONTRACT),
                      "control": to_checksum_address(u["control"]),
                      "userOpHash": bytes.fromhex(u["userOpHash"][2:]), "bidToken": "0x" + "0" * 40,
                      "bidAmount": int(bid * 1e18), "data": best["plan"]}
                sig = sign(key, solver_op_hash(op))
                sol = {"from": frm, "to": ATLAS, "value": "0x0", "gas": hex(SOLVER_GAS),
                       "maxFeePerGas": hex(op["maxFeePerGas"]), "deadline": hex(op["deadline"]),
                       "solver": op["solver"], "control": op["control"], "userOpHash": u["userOpHash"],
                       "bidToken": op["bidToken"], "bidAmount": hex(op["bidAmount"]),
                       "data": "0x" + op["data"].hex(), "signature": "0x" + sig.hex()}
                rec.update(signer=frm, t_signed=time.time() - t_recv)
                if LIVE and J.bond_check(frm, rec["maxFeePerGas"], profit_usd):
                    rec["bond_short"] = True      # BSB: шлём всё равно (подпись бесплатна), TG — в bond_check
                live_now = LIVE and STATE["live_ok"] and not os.path.exists(KILL)
                if live_now and rec["t_signed"] < 1.9:
                    STATE["rid"] += 1
                    rec["rid"] = STATE["rid"]
                    rec["submit"] = submit({"jsonrpc": "2.0", "id": STATE["rid"],
                                            "method": "solver_submitSolverOperation",
                                            "params": [{"auction_id": r["auction_id"], "auction_solution": sol}]})
                elif live_now:
                    rec["skip"] = "too late"
                elif not LIVE:
                    rec["skip"] = "DRY"
                elif os.path.exists(KILL):
                    rec["skip"] = "стоп-файл /solver_stop"
                elif not STATE["live_ok"]:
                    rec["skip"] = "стоп по бонду"
                rec["t_ready"] = time.time() - t_recv
        if rec.get("submit") == "sent":
            J.bid_sent(rec)
        else:
            J.skipped(rec, rec.get("skip") or rec.get("submit") or "?")
    log(rec)
    if best:
        print(f"{time.strftime('%H:%M:%S')} {best['coll']:>6} n={best['n']}/sel {best.get('sel', '-')} "
              f"{best['best']} cap {best['cap_weth']:.4f} "
              f"bid {rec.get('bid_eth', 0):.4f} profit ${rec.get('exp_profit_usd', 0):,.0f} {rec.get('submit') or rec.get('skip', '')} "
              f"{time.time() - t_recv:.2f}s", flush=True)


async def ws_loop(minutes, log):
    t_end = time.time() + minutes * 60 if minutes else float("inf")
    STATE["loop"] = asyncio.get_running_loop()
    while time.time() < t_end:
        try:
            async with websockets.connect(WS, max_size=2**24, open_timeout=15, ping_interval=20,
                                          read_limit=2**24, write_limit=2**24) as ws:
                await ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "solver_subscribe",
                                          "params": ["userOperations"]}))
                STATE["ws"] = ws
                J.s["health"]["ws_connected"] = True
                while time.time() < t_end:
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=min(60, max(1, t_end - time.time())))
                    except asyncio.TimeoutError:
                        continue
                    t = time.time()
                    m = json.loads(raw)
                    J.ws_msg()
                    if "id" in m and m.get("id", 0) > 100:          # response to our submit
                        log({"t": t, "submit_response": m})
                        if m.get("error"):
                            J.tg(f"⚠️ Атлас-солвер: отправка ставки отклонена: {json.dumps(m['error'])[:300]}")
                        continue
                    u = m.get("params", {}).get("result", {}).get("partial_user_operation", {})
                    if u.get("chainId") != "0x2105":
                        continue
                    POOL.submit(lambda m=m, t=t: _safe(handle, m, t, log))
        except Exception as e:
            STATE["ws"] = None
            J.s["health"]["ws_connected"] = False
            print("ws", repr(e)[:200], flush=True); await asyncio.sleep(2)


def _safe(f, *a):
    try:
        f(*a)
    except Exception as e:
        print("handle error", repr(e)[:300], flush=True)
        if time.time() - STATE["err_push_t"] > 600 and J:
            STATE["err_push_t"] = time.time()
            J.tg(f"⚠️ Атлас-солвер: ошибка обработки аукциона: {repr(e)[:250]}")


def selftest():
    """local EIP-712 hash == AtlasVerification.getSolverPayload; signature recovers to the signer"""
    k = SIGNERS[0]
    op = {"from": k.public_key.to_checksum_address(), "to": ATLAS, "gas": SOLVER_GAS, "maxFeePerGas": 15_000_000_000,
          "deadline": 1, "solver": to_checksum_address(CONTRACT), "control": "0xa5E1a36938769cbd5a26f5e19D8FCB379f597c83",
          "userOpHash": b"\x11" * 32, "bidToken": "0x" + "0" * 40, "bidAmount": 123, "data": b"\x01\x02"}
    T = "(address,address,uint256,uint256,uint256,uint256,address,address,bytes32,address,uint256,bytes,bytes)"
    data = "0x" + keccak(text="getSolverPayload((address,address,uint256,uint256,uint256,uint256,address,address,"
                              "bytes32,address,uint256,bytes,bytes))")[:4].hex() + encode([T], [(
        op["from"], op["to"], 0, op["gas"], op["maxFeePerGas"], op["deadline"], op["solver"], op["control"],
        op["userOpHash"], op["bidToken"], op["bidAmount"], op["data"], b"")]).hex()
    onchain = S.rpc("eth_call", [{"to": "0x6e1886aEca75160BAa5610B7c1D3a895198C61cf", "data": data}, "latest"])
    dg = solver_op_hash(op)
    assert onchain[2:] == dg.hex(), (onchain, dg.hex())
    sig = sign(k, dg)
    rec = keys.Signature(sig[:64] + bytes([sig[64] - 27])).recover_public_key_from_msg_hash(dg)
    assert rec.to_checksum_address() == op["from"]
    print(f"selftest ok (EIP-712 = getSolverPayload, signature recovers). LIVE={LIVE} contract={CONTRACT} "
          f"signers={[s.public_key.to_checksum_address() for s in SIGNERS] if LIVE else 'throwaway'} "
          f"margin={BID_MARGIN} min_profit=${MIN_PROFIT_USD} v3={V3} agg={'on' if AGG.active() else AGG.off}", flush=True)


def agg_check():
    """AGG-LEG start guard: LIVE needs every allowed router whitelisted on the contract (routers(address) = true);
    otherwise the real leg would always fall back while the sim (whitelist not checked) priced it in."""
    if not (AGG.active() and LIVE):
        return
    sel = keccak(text="routers(address)")[:4].hex()
    for r in AGG.routers:
        try:
            ok = int(S.rpc("eth_call", [{"to": CONTRACT, "data": "0x" + sel + r[2:].rjust(64, "0")}, "latest"]), 16) == 1
        except Exception as e:
            AGG.disable(f"проверка routers() не прошла: {repr(e)[:120]}"); return
        if not ok:
            AGG.disable(f"роутер {r[:10]}… не в белом списке контракта (setRouter)"); return


def main():
    global J
    minutes = float(sys.argv[1]) if len(sys.argv) > 1 else 0
    selftest()
    J = Journal(ROOT, {"live": LIVE, "contract": CONTRACT if LIVE else "", "margin": BID_MARGIN,
                       "min_profit_usd": MIN_PROFIT_USD, "max_bid_eth": MAX_BID_ETH, "max_bond_loss": MAX_BOND_LOSS,
                       "signers": [k.public_key.to_checksum_address() for k in SIGNERS] if LIVE else [],
                       "signer_env": SIGNER_ENV if LIVE else [], "markets": {k: v["coll_sym"] + "/" + v["loan_sym"]
                                                                            for k, v in M["markets"].items()}},
                tg if LIVE else (lambda t: print("[tg dry]", t, flush=True)))
    J.eth_usd = lambda: STATE["eth_usd"]
    J.on_agg_fail = lambda msg: AGG.disable(msg)
    if LIVE:
        J.s["cfg"]["owner"] = "0x" + S.rpc("eth_call", [{"to": CONTRACT, "data": "0x8da5cb5b"}, "latest"])[-40:]
        J.save()
    agg_check()
    os.makedirs(os.path.join(D, "data"), exist_ok=True)
    path = os.path.join(D, "data", time.strftime("live_%Y%m%d_%H%M.jsonl"))
    f = open(path, "a")

    def log(rec):
        with LOCK:
            f.write(json.dumps(rec) + "\n"); f.flush()
    stop = threading.Event()
    for fn in (book_loop, snap_loop, opt_loop, guard_loop, results_loop):
        threading.Thread(target=fn, args=(stop,), daemon=True).start()
    if AGG.active():
        threading.Thread(target=AGG.loop, args=(stop,), daemon=True).start()
    while len(BOOK) < len(M["markets"]):
        time.sleep(0.5)
    print("book:", {M["markets"][k]["coll_sym"] + k[:6]: len(v) for k, v in BOOK.items()}, "→", path, flush=True)
    t0 = time.time()
    while len(SNAP) < len([k for k in M["markets"] if UNIV.get(k)]) and time.time() - t0 < 120:
        time.sleep(0.5)
    print("univ/snap:", {M["markets"][k]["coll_sym"] + k[:6]: (len(UNIV.get(k) or []), len(v["pos"]))
                         for k, v in SNAP.items()}, flush=True)
    asyncio.run(ws_loop(minutes, log))
    stop.set()


if __name__ == "__main__":
    main()
