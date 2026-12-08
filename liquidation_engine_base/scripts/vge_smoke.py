"""VGE smoke: vt2_transmit.g_gas_limit на РЕАЛЬНЫХ позициях cbETH/AERO (без подмены долга), живые бесплатные узлы."""
import sys, time
sys.argv = [sys.argv[0], "/tmp/x"]
import scripts.vt2g_gas_probe as P
from web3 import Web3
from workers import v6_batch as v6
from workers import vt2_transmit as v2
P._venues()
w3 = P.w3x()
mks = P.markets(); byid = {m["marketId"]: m for m in mks}
pos = P.positions(list(byid))
P.refresh_pools(w3, force=True)
m_ = w3.eth.contract(P.MORPHO, abi=P.MAB)
for sym in ("cbETH", "AERO"):
    ps = [p for p in pos if byid[p["market"]["marketId"]]["collateralAsset"]["symbol"] == sym
          and float((p.get("state") or {}).get("borrowAssetsUsd") or 0) >= 100 and p.get("healthFactor")]
    ps.sort(key=lambda p: float(p["healthFactor"]))
    for p in ps[:6]:
        mk = byid[p["market"]["marketId"]]; mid = mk["marketId"]; b = Web3.to_checksum_address(p["user"]["address"])
        loan, coll, orc, irm, lltv = m_.functions.idToMarketParams(mid).call()
        _a, _b, tba, tbs, _l, _f = m_.functions.market(mid).call()
        _s, bsh, cr = m_.functions.position(mid, b).call()
        po = w3.eth.contract(orc, abi=P.PAB).functions.price().call()
        braw = -(-bsh * tba // tbs)
        hf = cr * po / 1e36 * lltv / 1e18 / max(1, braw)
        x = (1 / hf) * (1 - 0.002)
        mp = {"loanToken": loan, "collateralToken": coll, "oracle": orc, "irm": irm, "lltv_wad": lltv}
        rec = {"market_id": mid, "market_params": mp, "oracle_price": po, "collateral_symbol": sym, "debt_symbol": "USDC",
               "loan_decimals": int(mk["loanAsset"]["decimals"]), "borrow_raw": braw, "collateral_raw": cr, "borrow_shares": bsh}
        plans = v6._build_plans(sym, "vt2g", {mid: [(b, rec)]}, {sym}, x, 0, left=True)
        if not plans:
            print(sym, b[:10], f"hf={hf:.3f} нет маршрута"); continue
        pl = plans[0]
        t0 = time.time()
        r = v2.g_gas_limit(pl, rec, sym, x, P.KEY5)
        hops = [">".join(P._VENUE.get(str(t[0]).lower(), "?") for t in leg) for leg in pl["route_hops"]]
        print(sym, b[:10], f"долг ${braw / 1e6:,.0f} hf={hf:.3f} x={x:.4f} формула {pl['gas']:,} → {r} "
              f"{time.time() - t0:.1f}s {hops}", flush=True)
print("skips", v2._stats["skips"])
