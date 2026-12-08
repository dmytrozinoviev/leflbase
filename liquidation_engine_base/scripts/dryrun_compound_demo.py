#!/usr/bin/env python3
"""
Compound DRY_RUN demo harness (Phase B, 2026-06-17).

Stand-alone, READ-ONLY w.r.t. the live engine: a SEPARATE process that does NOT touch
the running radar service. It bootstraps Chainlink prices, scans a sample of the seeded
Compound census through the real Comet read-model, and drives the real Compound gate in
SNIPER_DRY_RUN mode — so you see actual discovery/scan numbers and `[DRY_RUN] FIRE compound`
lines without spending a cent.

It shares the DB (read) and hits the same RPCs (uses some CU) but never broadcasts.

Usage (on the server):
    SNIPER_DRY_RUN=true python3 /opt/radar/scripts/dryrun_compound_demo.py --limit 400
"""

import argparse
import asyncio
import os
import sys
import time

os.environ.setdefault("SNIPER_DRY_RUN", "true")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


async def run(limit: int) -> None:
    import config
    config.SUPPORTED_PROTOCOLS = ["aave", "compound"]
    config.SNIPER_DRY_RUN = True

    import main  # for bootstrap_prices (no engine start on import)
    from web3 import Web3
    from core.adapters import registry
    from cache import operator_pool as _op_pool
    from cache import compound_watchlist as _cwl
    import db.database as db
    import workers.compound_scan_worker as feeder
    from services.compound_positions_fetcher import CompoundPositionsFetcher
    from services.rpc_cold_pool import get_cold_w3

    # 1. Prices (Comet HF needs collateral USD prices). Reuse a ready cold-pool Web3
    #    (RPC_WARM/RPC_COLD are single URL strings, not lists).
    w3 = get_cold_w3()
    main.bootstrap_prices(w3)

    # 2. Adapter + register Compound operators in the op_pool (hot_main does this in prod).
    registry.init_adapters()
    adapter = registry.get_adapter("compound")
    for acc in adapter.pool_operators:
        try:
            nonce = w3.eth.get_transaction_count(acc.address)
        except Exception:
            nonce = 0
        if not _op_pool.is_registered(acc):
            _op_pool.register(acc, nonce)
    print(f"[DEMO] compound contract={adapter.contract_address} "
          f"operators={[a.address[:10] for a in adapter.pool_operators]}")

    # 3. Census + sampled scan.
    census = db.get_protocol_borrowers("compound", active_only=True)
    print(f"[DEMO] census: {len(census)} active compound borrowers (scanning first {limit})")
    sample = census[:limit]
    if not sample:
        print("[DEMO] census empty — run compound discovery first")
        return

    fetcher = CompoundPositionsFetcher(get_cold_w3())
    t0 = time.time()
    res = fetcher.fetch_multi_user_positions(sample)
    dt = time.time() - t0

    at_risk = {b: r[0] for b, r in res.items() if r}
    liquidatable = {b: r[0] for b, r in at_risk.items() if r["health_factor"] < 1.0}
    print(f"[DEMO] scanned {len(sample)} in {dt:.1f}s → at-risk(HF<{config.COMPOUND_WATCHLIST_HF_THRESHOLD})="
          f"{len(at_risk)}, liquidatable(HF<1.0)={len(liquidatable)}")

    # Show the closest-to-liquidation at-risk positions.
    ranked = sorted(at_risk.items(), key=lambda kv: kv[1]["health_factor"])[:10]
    for b, r in ranked:
        print(f"   {b[:12]}  HF={r['health_factor']:.4f}  {r['collateral_symbol']}/{r['debt_symbol']}  "
              f"debt=${r['debt_usd']:,.0f}  liq_price=${r['liq_price']:,.2f}")

    # 4. Drive the real gate in DRY_RUN for liquidatable positions.
    fired = 0
    for borrower, rec in ((b, res[b][0]) for b in liquidatable):
        feeder._publish(rec, borrower)  # compound watchlist + record cache + onchain_hf
        pos = _cwl.get_positions(rec["collateral_symbol"]).get(borrower)
        if pos is None or not adapter.pool_operators:
            continue
        from cache.price_cache import get_price
        price = get_price(rec["collateral_symbol"]) or 0.0
        hf = (price / pos.liq_price) if pos.liq_price > 0 else 0.0
        ok = await adapter.try_execute(
            borrower, pos, rec["collateral_symbol"], rec["debt_symbol"], price, hf,
            time.time(), None, "", 0.0, 0.05, operator=adapter.pool_operators[0],
        )
        if ok:
            fired += 1
    print(f"[DEMO] DRY_RUN gate fired (simulated) on {fired}/{len(liquidatable)} liquidatable positions")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=400, help="how many census borrowers to scan")
    args = ap.parse_args()
    asyncio.run(run(args.limit))
