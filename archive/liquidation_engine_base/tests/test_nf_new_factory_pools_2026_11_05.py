"""NF (05.11.2026): пулы новых фабрик Aerodrome CL в таблице v5.

Повод: 05.11 15:12 cbHYPE/USDC $21k — V6 «нет маршрута»: у нас был только пул cbHYPE/USDC на ~$10k, а глубокий
($614k, фабрика 0x9cb22058) скрипт b5b не видел. Реплей pe_callsim --any 53551109: через него ok=True, $2 662.
"""
import importlib

import config
from core.adapters import v5_pools


def test_nf_pools_have_known_venue_and_no_duplicates():
    for p in v5_pools.V5_POOLS_NF:
        assert p["venue"] in v5_pools.V5_GAS_PER_HOP, p
    pools = [p["pool"].lower() for p in v5_pools.V5_POOLS]
    assert len(pools) == len(set(pools))


def test_nf_skips_moonwell_tokens():
    mw = {"AERO", "VIRTUAL", "VVV", "MORPHO", "MAMO"}
    assert not [p for p in v5_pools.V5_POOLS_NF if {p["t0"], p["t1"]} & mw]


def test_deep_cbhype_pool_is_in_extra_table():
    deep = [p for p in v5_pools.V5_POOLS_EXTRA if p["pool"].lower() == "0xd80f5c0c76818cc52f0056d51713facc12311bc2"]
    assert deep and deep[0]["venue"] == "slipstreamN" and {deep[0]["t0"], deep[0]["t1"]} == {"USDC", "cbHYPE"}


def test_flag_off_drops_nf(monkeypatch):
    monkeypatch.setattr(config, "V5_POOLS_NEW_FACTORY", False)
    try:
        mod = importlib.reload(v5_pools)
        nf = {p["pool"].lower() for p in mod.V5_POOLS_NF}
        assert not nf & {p["pool"].lower() for p in mod.V5_POOLS}
    finally:
        monkeypatch.setattr(config, "V5_POOLS_NEW_FACTORY", True)
        importlib.reload(v5_pools)
