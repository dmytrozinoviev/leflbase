"""VT2G-GAS (16–17.11): сколько газа реально тратит одиночка V7 гонки transmit cbETH/AERO — без форка.

Зачем: лимит VT2G (plan_gas без масштаба: 500k + 60k + 1.3 × ноги ≈ 610–940k) режет потолок ставки при том же балансе
полосы (узел держит gasLimit × maxFee). Ужимать вслепую нельзя: нехватка газа = посадка с ревёртом за полную ставку и
стоп VT2G. Замер: для реальных позиций cbETH/AERO у порога HF=1 — calldata КОДОМ ДВИЖКА (v6._build_plans(left=True), как
vt2_transmit._g_plan), eth_estimateGas от KEY_5 на V7 с подменой кода оракула рынка (stateOverride: price() → цена
порога HF=1 × (1 − 20 bps), как VT2G). Пулы/тики — живое состояние (бесплатные узлы). Только чтение, ключей нет.

usage (cwd = копия liquidation_engine_base):
  python scripts/vt2g_gas_probe.py <out_dir> [--hours 9] [--every 1200] [--per-iter 20] [--once]
Строки — <out_dir>/rows.jsonl; итог — stdout (report.txt раннера).
"""
from __future__ import annotations

import argparse
import json
import os
import statistics as st
import sys
import time
import traceback

for _k, _v in {"MORPHO_V5_TICK_MODEL": "on", "MORPHO_V5_MAX_POOL_MOVE": "0.08", "MORPHO_V5_TICK_WINDOW": "0.12",
               "MORPHO_V5_LEG_GAS_RACE": "on", "MORPHO_V5_LEG_GAS_TIP_MAX_GWEI": "2", "MORPHO_V6_CONTRACT_CAPPED": "1",
               "MORPHO_V6_CONTRACT_ADDRESS": "0xB94a2a588F024eE28c4D49FA2aBc79f09C2b4E44",
               "V6_SEIZED_CAP_FRAC": "0.5", "SVR_TRANSMIT_ASSETS": "cbETH,AERO", "PERIMETER_EXTRA": "1"}.items():
    os.environ[_k] = _v                                   # как прод .env 16.11 (не секреты)

import requests
from web3 import Web3

import config
from cache.price_cache import update_price
from services import v5_pool_state as ps
from workers import v6_batch as v6

RPCS = ["https://mainnet.base.org", "https://base-rpc.publicnode.com", "https://base.drpc.org",
        "https://base-mainnet.public.blastapi.io"]
API = "https://blue-api.morpho.org/graphql"
MORPHO = Web3.to_checksum_address("0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb")
V7 = Web3.to_checksum_address("0xB94a2a588F024eE28c4D49FA2aBc79f09C2b4E44")
ETH_USD = Web3.to_checksum_address("0x71041dddad3595F9CEd3DcCFBe3D1F4b0a16Bb70")   # Chainlink ETH/USD Base
KEY5 = Web3.to_checksum_address("0x16a8bF8cE317974ab660082E82283319321b91B2")   # оператор V7 (полоса VT2G)
COLL = {"cbETH": "0x2Ae3F1Ec7F1F5012CFEab0185bfc7aa3cf0DEc22", "AERO": "0x940181a94A35A4569E4529A3CDfB74e38FD98631"}
SHIFT = 0.001                                             # оракул −0.1% (пулы ≈ цене оракула, как в момент transmit)
HF_TARGET = 0.998                                         # долг позиции подменяется под этот HF
MAB = [{"name": "idToMarketParams", "type": "function", "stateMutability": "view", "inputs": [{"type": "bytes32"}],
        "outputs": [{"type": "address"}] * 4 + [{"type": "uint256"}]},
       {"name": "market", "type": "function", "stateMutability": "view", "inputs": [{"type": "bytes32"}],
        "outputs": [{"type": "uint128"}] * 6},
       {"name": "position", "type": "function", "stateMutability": "view",
        "inputs": [{"type": "bytes32"}, {"type": "address"}],
        "outputs": [{"type": "uint256"}, {"type": "uint128"}, {"type": "uint128"}]}]
PAB = [{"name": "price", "type": "function", "stateMutability": "view", "inputs": [], "outputs": [{"type": "uint256"}]}]
DEC = [{"name": "decimals", "type": "function", "stateMutability": "view", "inputs": [], "outputs": [{"type": "uint8"}]},
       {"name": "symbol", "type": "function", "stateMutability": "view", "inputs": [], "outputs": [{"type": "string"}]}]

_ta = config.token_address
_PT = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "fork_2398", "prod_tokens.json")))
config.token_address = lambda sym: _PT.get(sym) or _ta(sym)   # как на проде (cbLTC и др. из .env прода)

_ri = 0
_VENUE: dict = {}


def _venues():
    from core.adapters.v5_pools import V5_POOLS
    _VENUE.update({str(q["pool"]).lower(): q["venue"] for q in V5_POOLS})


def w3x() -> Web3:
    return Web3(Web3.HTTPProvider(RPCS[_ri % len(RPCS)], request_kwargs={"timeout": 60}))


def rotate():
    global _ri
    _ri += 1


def raw(m, p):
    for a in range(len(RPCS) * 2):
        u = RPCS[(_ri + a) % len(RPCS)]
        try:
            r = requests.post(u, json={"jsonrpc": "2.0", "id": 1, "method": m, "params": p}, timeout=60,
                              headers={"User-Agent": "rpc-client"}).json()
            if "result" in r or ("error" in r and m in ("eth_estimateGas", "eth_call")
                                 and "revert" in str(r["error"]).lower()):
                return r
        except Exception:
            pass
        time.sleep(1 + a)
    raise RuntimeError(f"{m}: все узлы упали")


def gql(q: str) -> dict:
    for a in range(5):
        try:
            r = requests.post(API, json={"query": q}, timeout=60).json()
            if "data" in r:
                return r["data"]
        except Exception:
            pass
        time.sleep(3 + 3 * a)
    raise RuntimeError("Morpho API")


def markets() -> list:
    adds = ",".join(f'"{a}"' for a in COLL.values())
    d = gql('{ markets(first: 100, where:{chainId_in:[8453], collateralAssetAddress_in:[%s], borrowAssetsUsd_gte: 1000})'
            ' { items { marketId lltv collateralAsset{symbol address} loanAsset{symbol address decimals}'
            ' state{borrowAssetsUsd} } } }' % adds)
    return [m for m in d["markets"]["items"] if m["loanAsset"]["symbol"] == "USDC"]   # гонка transmit: cbETH/USDC, AERO/USDC


def positions(mids: list) -> list:
    keys = ",".join(f'"{m}"' for m in mids)
    out, skip = [], 0
    while True:
        d = gql('{ marketPositions(first: 500, skip: %d, where:{chainId_in:[8453], marketUniqueKey_in:[%s],'
                ' collateral_gte: "1"}) { items { healthFactor user{address}'
                ' market{marketId} state{borrowAssetsUsd collateralUsd} } } }' % (skip, keys))
        it = d["marketPositions"]["items"]
        out += it
        if len(it) < 500:
            return out
        skip += 500


def stub(price: int) -> str:
    return "0x7f" + int(price).to_bytes(32, "big").hex() + "60005260206000f3"   # price() → const на любой селектор


_last = {"st": 0.0, "tk": 0.0}


def refresh_pools(w3: Web3, force: bool = False):
    """Состояние пулов живёт у роутера MORPHO_V5_POOL_STATE_MAX_AGE_SEC (120 с), тики — 900 с: перед каждым замером
    состояние старше 45 с перечитывается, тики — старше 600 с (иначе «нет маршрута» от устаревания, не от рынка)."""
    ps._w3 = w3
    mc = w3.eth.contract(address=ps._MULTICALL3, abi=ps._AGG3_ABI)

    def agg(c):
        o = []
        for i in range(0, len(c), 60):
            o += mc.functions.aggregate3(c[i:i + 60]).call({"gas": 30_000_000})
        return o
    now = time.time()
    if force or now - _last["st"] > 45:
        # цена ETH для гонки ног (_race_split: без неё роутер дробит продажу на 4–8 свопов, как при газе 0) —
        # Chainlink ETH/USD Base, как price_cache прода
        ans = w3.eth.contract(ETH_USD, abi=[{"name": "latestAnswer", "type": "function", "stateMutability": "view",
                                             "inputs": [], "outputs": [{"type": "int256"}]}]).functions.latestAnswer().call()
        update_price("WETH", ans / 1e8)
        fresh = ps.parse_results(agg(ps._calls()), time.time())
        ps._state.clear()
        ps._state.update(fresh)
        _last["st"] = time.time()
    if ps.tick_mode() == "on" and (force or now - _last["tk"] > 600):
        tk = ps.read_ticks(agg, {k: dict(v) for k, v in ps._state.items()}, time.time(), None)
        ps._ticks.update(tk)
        _last["tk"] = time.time()
    return len(ps._state), len(ps._ticks)


T_MORPHO_LIQ = "0xa4946ede"
T_SKIP = "0x" + Web3.keccak(text=v6._T_SKIP).hex().removeprefix("0x")                              # Morpho Blue Liquidate


def measure(w3: Web3, mk: dict, borrower: str) -> dict:
    """Позиция доводится до HF 0.998 подменой borrowShares в слоте Morpho (stateDiff), оракул — −0.1% (stub price()).
    Цена пулов ≈ цене оракула (как в момент transmit), залог — реальный размер позиции. Метрики: eth_estimateGas
    (минимальный лимит, при котором tx не откатится) + eth_simulateV1 (gasUsed, есть ли Liquidate/BatchLiquidated)."""
    mid = mk["marketId"]
    sym = mk["collateralAsset"]["symbol"]
    m = w3.eth.contract(MORPHO, abi=MAB)
    loan, coll, orc, irm, lltv = m.functions.idToMarketParams(mid).call()
    _tsa, _tss, tba, tbs, _lu, _fee = m.functions.market(mid).call()
    _s, bsh0, cr = m.functions.position(mid, borrower).call()
    p_old = w3.eth.contract(orc, abi=PAB).functions.price().call()
    ldec = int(mk["loanAsset"]["decimals"])
    row = {"ts": int(time.time()), "asset": sym, "market": mid, "borrower": borrower, "loan": mk["loanAsset"]["symbol"],
           "coll_raw": cr}
    if cr <= 0 or tbs <= 0 or tba <= 0:
        return {**row, "status": "no_position"}
    x = 1.0 - SHIFT
    p_new = int(p_old * x)
    debt = int(cr * p_new // 10**36 * lltv // 10**18 / HF_TARGET)          # долг под HF_TARGET при цене p_new
    shares = -(-debt * tbs // tba)
    hf0 = (cr * p_old / 10**36 * lltv / 10**18) / max(1, bsh0 * tba // tbs) if bsh0 else None
    row.update(hf_now=round(hf0, 4) if hf0 else None, x=x, debt_usd=round(debt / 10**ldec, 2),
               shares_frac_of_market=round(shares / tbs, 4))
    if shares > tbs // 2 or debt > tba // 2:
        return {**row, "status": "too_big_for_market"}
    braw = shares * tba // tbs
    mp = {"loanToken": loan, "collateralToken": coll, "oracle": orc, "irm": irm, "lltv_wad": lltv}
    rec = {"market_id": mid, "market_params": mp, "oracle_price": p_old, "collateral_symbol": sym,
           "debt_symbol": mk["loanAsset"]["symbol"], "loan_decimals": ldec, "borrow_raw": braw,
           "collateral_raw": cr, "borrow_shares": shares}
    refresh_pools(w3)
    plans = v6._build_plans(sym, "probe", {mid: [(borrower, rec)]}, {sym}, x, 0, left=True)
    if not plans:
        return {**row, "status": "no_route"}
    p = plans[0]
    hops = [">".join(_VENUE.get(str(t[0]).lower(), str(t[0])[:8]) for t in (leg if isinstance(leg, (list, tuple)) else [leg])
                     if isinstance(t, (list, tuple)) and t) for leg in (p.get("route_hops") or [])]
    row.update(limit=int(p["gas"]), formula=int(p.get("gas_formula", 0) or 0), legs=int(p["legs"]), hops=hops,
               n_hops=sum(len(h.split(">")) for h in hops), cap_frac=round(float(p.get("cap_frac", 1.0)), 3),
               route_edge_usd=p.get("route_edge_usd"))
    slot = "0x" + v6.morpho_position_slot(mid, borrower).to_bytes(32, "big").hex()
    val = "0x" + ((cr << 128) | shares).to_bytes(32, "big").hex()
    ov = {orc: {"code": stub(p_new)}, KEY5: {"balance": hex(10**18)}, MORPHO: {"stateDiff": {slot: val}}}
    tx = {"from": KEY5, "to": V7, "data": "0x" + bytes(p["calldata"]).hex()}
    r = raw("eth_estimateGas", [tx, "latest", ov])
    if "result" not in r:
        return {**row, "status": "revert", "err": str(r.get("error"))[:240]}
    est = int(r["result"], 16)
    row.update(est=est, est_over_limit=round(est / p["gas"], 3))
    sim = raw("eth_simulateV1", [{"blockStateCalls": [{"stateOverrides": ov, "calls": [{**tx, "gas": hex(max(est, int(p["gas"])))}]}],
                                  "validation": False}, "latest"])
    try:
        c = sim["result"][0]["calls"][0]
        logs = c.get("logs") or []
        n_liq = sum(1 for lg in logs if lg["address"].lower() == MORPHO.lower() and lg["topics"][0].startswith(T_MORPHO_LIQ))
        skip = any(lg["address"].lower() == V7.lower() and lg["topics"][0] == T_SKIP for lg in logs)
        row.update(sim_status=c["status"], gas_used=int(c["gasUsed"], 16), n_liq=n_liq, skipped=skip)
    except Exception as e:
        row.update(sim_status=f"err {str(sim)[:120]}")
    row["status"] = "ok" if row.get("n_liq") else "no_liquidation"
    return row


def _bucket(usd: float) -> str:
    return "< $1k" if usd < 1e3 else "$1–10k" if usd < 1e4 else "$10–100k" if usd < 1e5 else "≥ $100k"


def report(rows: list):
    ok = [r for r in rows if r.get("status") == "ok"]
    print(f"VT2G-GAS: строк {len(rows)}, с подтверждённой ликвидацией {len(ok)}, позиций {len({r['borrower'] for r in ok})}; "
          "статусы: " + ", ".join(f"{s}={sum(1 for r in rows if r.get('status') == s)}"
                                  for s in sorted({str(r.get('status')) for r in rows})))
    print("Метод: долг позиции → HF 0.998 (stateDiff), оракул −0.1%, calldata кодом движка (left=True, как VT2G); "
          "est = eth_estimateGas (мин. лимит без отката), used = eth_simulateV1 gasUsed.")
    for a in sorted({r["asset"] for r in ok}):
        R = [r for r in ok if r["asset"] == a]
        print(f"\n{a}: n={len(R)}")
        print("  долг           |  n | est p50 / max        | used p50   | лимит VT2G p50 / min | est/лимит p50 / max | хопов")
        for b in ("< $1k", "$1–10k", "$10–100k", "≥ $100k"):
            S = [r for r in R if _bucket(r["debt_usd"]) == b]
            if not S:
                continue
            e = [r["est"] for r in S]
            l = [r["limit"] for r in S]
            q = [r["est_over_limit"] for r in S]
            print(f"  {b:14} | {len(S):2} | {st.median(e):>9,.0f} / {max(e):>9,} | {st.median([r['gas_used'] for r in S]):>9,.0f} | "
                  f"{st.median(l):>9,.0f} / {min(l):>9,} | {st.median(q):.2f} / {max(q):.2f} | "
                  f"{sorted({r['n_hops'] for r in S})}")
        over = [r for r in R if r["est"] > r["limit"]]
        print(f"  лимит VT2G МЕНЬШЕ нужного (tx откатилась бы за наш газ): {len(over)} из {len(R)}"
              + "".join(f"\n     ${r['debt_usd']:,.0f} est {r['est']:,} > лимит {r['limit']:,} хопы {r['hops']}" for r in over[:5]))
        ratio = [r["limit"] / (r["est"] * 1.2) for r in R]
        print(f"  лимит / (est×1.2): p50 {st.median(ratio):.2f}, min {min(ratio):.2f}, max {max(ratio):.2f} "
              f"(>1 — можно ужать во столько раз; <1 — поднять)")
    nl = [r for r in rows if r.get("status") in ("no_liquidation", "revert")]
    if nl:
        print(f"\nбез ликвидации/ревёрт ({len(nl)}): " + "; ".join(sorted({(r.get('err') or str(r.get('sim_status')))[:90] for r in nl})[:5]))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--hours", type=float, default=9.0)
    ap.add_argument("--every", type=float, default=1200.0)
    ap.add_argument("--per-iter", type=int, default=20)
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    _venues()
    fn = os.path.join(a.out, "rows.jsonl")
    t_end = time.time() + a.hours * 3600
    it = 0
    while True:
        it += 1
        t0 = time.time()
        try:
            w3 = w3x()
            mks = markets()
            byid = {m["marketId"]: m for m in mks}
            pos = positions(list(byid))
            # размеры залога по всей шкале: по каждому активу позиции ≥ $200 залога, разбитые на per_iter/2 квантилей;
            # в каждом прогоне — другой представитель квантиля (сдвиг по номеру прогона) → за ночь — много разных позиций
            pick = []
            for sym in sorted({m["collateralAsset"]["symbol"] for m in mks}):
                P_ = [p for p in pos if byid[p["market"]["marketId"]]["collateralAsset"]["symbol"] == sym
                      and float((p.get("state") or {}).get("collateralUsd") or 0) >= 200]
                P_.sort(key=lambda p: float(p["state"]["collateralUsd"] or 0))
                k = max(1, a.per_iter // 2)
                for j in range(k):
                    lo, hi = len(P_) * j // k, len(P_) * (j + 1) // k
                    if hi > lo:
                        pick.append(P_[lo + (it * 7 + j) % (hi - lo)])
            npools, nticks = refresh_pools(w3, force=True)
            print(f"[it {it}] рынков {len(mks)}, позиций {len(pos)}, мерю {len(pick)}; пулов {npools} тиков {nticks}",
                  file=sys.stderr, flush=True)
            with open(fn, "a") as f:
                for p in pick:
                    try:
                        row = measure(w3, byid[p["market"]["marketId"]], Web3.to_checksum_address(p["user"]["address"]))
                    except Exception as e:
                        row = {"ts": int(time.time()), "asset": byid[p["market"]["marketId"]]["collateralAsset"]["symbol"],
                               "borrower": p["user"]["address"], "status": "error", "err": f"{type(e).__name__}: {str(e)[:200]}"}
                        rotate()
                    row["it"] = it
                    f.write(json.dumps(row) + "\n")
                    f.flush()
                    print(f"   {row.get('asset')} {str(row.get('borrower'))[:10]} ${row.get('debt_usd')} {row.get('status')} "
                          f"est={row.get('est')} used={row.get('gas_used')} limit={row.get('limit')} liq={row.get('n_liq')} "
                          f"hops={row.get('hops')} {row.get('err', '')[:80]}", file=sys.stderr, flush=True)
        except Exception:
            traceback.print_exc()
            rotate()
        if a.once or time.time() + a.every > t_end:
            break
        time.sleep(max(5.0, a.every - (time.time() - t0)))
    report([json.loads(l) for l in open(fn)])


if __name__ == "__main__":
    main()
