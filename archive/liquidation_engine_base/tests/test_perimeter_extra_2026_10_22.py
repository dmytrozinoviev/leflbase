"""PERIMETER_EXTRA / PROFIT_GATE_EXCL_GAS / MOONWELL_MIN_DEBT_USD (22.10.2026): боевая проверка — берём всё.

Покрытие:
  1. Флаг off — периметр Morpho и пулы v5 прежние; on — 10 залогов в COLLATERAL_WHITELIST/COLLATERAL_BY_SYMBOL,
     пулы V5_POOLS_EXTRA в V5_POOLS, маршрут ≤2 хопа до USDC у каждого нового залога (подпроцесс: config
     читается при импорте).
  2. Оценка прибыли Morpho (v5) и Moonwell: флаг off — газ вычитается, on — нет; сбой оценки по-прежнему 0.0.
  3. Порог долга Moonwell — из env.
"""
import json
import os
import subprocess
import sys
from unittest.mock import patch

import config

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_NEW = ("JitoSOL", "cbLTC", "cbHYPE", "uXRP", "AERO", "VVV")


def _run(code: str, env_extra: dict) -> dict:
    env = {k: v for k, v in os.environ.items()
           if k not in ("PERIMETER_EXTRA", "MOONWELL_MIN_DEBT_USD", "MOONWELL_MIN_COLL_USD")}
    env.update({"PYTHONPATH": _ROOT, **env_extra})
    out = subprocess.run([sys.executable, "-c", code], cwd=_ROOT, env=env, capture_output=True,
                         text=True, check=True).stdout
    return json.loads(out.strip().splitlines()[-1])


def _state(flag: str) -> dict:
    code = (
        "import json, config\n"
        "from core.adapters import v5_pools\n"
        "from core.adapters.morpho_v5_router import has_route\n"
        "syms = {i['symbol'] for i in config.COLLATERAL_WHITELIST.values()}\n"
        f"new = {list(_NEW)!r}\n"
        "print(json.dumps({"
        "'wl': sorted(s for s in new if s in syms),"
        "'by_sym': sorted(s for s in new if s in config.COLLATERAL_BY_SYMBOL),"
        "'extra_in_pools': all(p in v5_pools.V5_POOLS for p in v5_pools.V5_POOLS_EXTRA),"
        "'n_pools': len(v5_pools.V5_POOLS),"
        "'routes': {s: has_route(s, 'USDC') for s in new},"
        "'dec': {i['symbol']: i['decimals'] for i in config.COLLATERAL_WHITELIST.values() if i['symbol'] in new}}))\n"
    )
    return _run(code, {"PERIMETER_EXTRA": flag})


class TestPerimeterExtra:
    def test_off_keeps_perimeter(self):
        st = _state("0")
        assert st["wl"] == [] and st["by_sym"] == []
        assert not st["extra_in_pools"]

    def test_on_adds_collaterals_pools_routes(self):
        off, on = _state("0"), _state("1")
        from core.adapters import v5_pools
        assert sorted(on["wl"]) == sorted(_NEW) == sorted(on["by_sym"])
        assert on["extra_in_pools"]
        assert on["n_pools"] == off["n_pools"] + len(v5_pools.V5_POOLS_EXTRA)
        assert all(on["routes"].values()), on["routes"]
        assert on["dec"] == {"JitoSOL": 9, "cbLTC": 8, "cbHYPE": 18, "uXRP": 18, "AERO": 18, "VVV": 18}

    def test_addresses_are_checksummed_and_match_extra_tokens(self):
        from web3 import Web3
        for sym, (addr, _dec) in config.PERIMETER_EXTRA_TOKENS.items():
            assert Web3.to_checksum_address(addr) == addr, sym
            if sym in config.V5_EXTRA_TOKENS:
                assert config.V5_EXTRA_TOKENS[sym].lower() == addr.lower(), sym

    def test_extra_pools_reference_known_tokens(self):
        from core.adapters import v5_pools
        known = set(config.PERIMETER_EXTRA_TOKENS) | {"USDC", "WETH", "cbBTC", "EURC"}
        for p in v5_pools.V5_POOLS_EXTRA:
            assert p["t0"] in known and p["t1"] in known, p


class TestProfitGateExclGas:
    def _v5_estimate(self, flag: bool) -> float:
        from core.adapters.morpho_adapter import MorphoAdapter
        ad = MorphoAdapter(contract_address="0x0000000000000000000000000000000000000001")
        plan = {"v5": True, "seized_usd": 1.06, "repaid_usd": 1.00, "expected_out_usd": 1.05,
                "gas_estimate": 1_000_000}
        with patch.object(config, "PROFIT_GATE_EXCL_GAS", flag), \
             patch("cache.gas_cache.get_gas_price", return_value=1.0), \
             patch("cache.price_cache.get_price", return_value=2500.0):
            return ad.estimate_net_profit_usd({}, plan)

    def test_morpho_off_subtracts_gas(self):
        # 1 gwei × 1M газа × $2500 = $2.50 → 0.05 − 2.50
        assert abs(self._v5_estimate(False) - (0.05 - 2.5)) < 1e-9

    def test_morpho_on_ignores_gas(self):
        assert abs(self._v5_estimate(True) - 0.05) < 1e-9

    def test_failed_plan_still_zero(self):
        from core.adapters.morpho_adapter import MorphoAdapter
        ad = MorphoAdapter(contract_address="0x0000000000000000000000000000000000000001")
        with patch.object(config, "PROFIT_GATE_EXCL_GAS", True), \
             patch.object(MorphoAdapter, "plan_liquidation", side_effect=ValueError("no route")):
            assert ad.estimate_net_profit_usd({}) == 0.0

    def test_moonwell_estimate_follows_flag(self):
        import inspect
        from workers import moonwell_shot
        src = inspect.getsource(moonwell_shot)
        assert "(0.0 if config.PROFIT_GATE_EXCL_GAS else gas_usd)" in src
        assert '"gas_usd": gas_usd, "est_usd": est}' in src     # честный газ в плане остаётся


class TestMoonwellMinDebtEnv:
    def test_default_and_env(self):
        code = ("import json\nfrom services import moonwell_book as b\n"
                "print(json.dumps([b.LIVE_MIN_DEBT_USD, b.LIVE_MIN_COLL_USD]))\n")
        assert _run(code, {}) == [10.0, 1.0]
        assert _run(code, {"MOONWELL_MIN_DEBT_USD": "0", "MOONWELL_MIN_COLL_USD": "0"}) == [0.0, 0.0]


# ── PE-FEEDS (22.10): фиды AERO (OCR2 → выстрел по transmit) и cbLTC/cbHYPE (Dual) ──────────────────

def _feeds(flag: str, transmit: str = "") -> dict:
    code = (
        "import json, config\n"
        "from workers import svr_shot\n"
        "print(json.dumps({"
        "'feeds': {s: config.CHAINLINK_FEEDS.get(s) for s in ('AERO', 'cbLTC', 'cbHYPE', 'JitoSOL', 'uXRP')},"
        "'dual': sorted(s for s in ('AERO', 'cbLTC', 'cbHYPE', 'JitoSOL') if s in config.DUAL_AGGREGATOR_ASSETS),"
        "'svr': sorted(s for s in ('AERO', 'cbLTC', 'cbHYPE', 'JitoSOL') if s in config.SVR_AFFECTED_ASSETS),"
        "'sanity': sorted(s for s in ('AERO', 'cbLTC', 'cbHYPE', 'JitoSOL') if s in config.PRICE_SANITY_BOUNDS),"
        "'scale': [config.chainlink_scale(s) for s in ('AERO', 'cbLTC', 'cbHYPE', 'JitoSOL')],"
        "'n_feeds': len(config.CHAINLINK_FEEDS),"
        "'transmit': svr_shot._transmit_assets()}))\n"
    )
    env = {"PERIMETER_EXTRA": flag}
    if transmit:
        env["SVR_TRANSMIT_ASSETS"] = transmit
    return _run(code, env)


class TestPerimeterExtraFeeds:
    def test_off_no_feeds(self):
        st = _feeds("0")
        assert all(v is None for v in st["feeds"].values())
        assert st["dual"] == [] and st["svr"] == [] and st["sanity"] == []

    def test_on_feeds_dual_sanity(self):
        off, on = _feeds("0"), _feeds("1")
        assert on["feeds"]["AERO"] == "0x4EC5970fC728C5f65ba413992CD5fF6FD70fcfF0"
        assert on["feeds"]["cbLTC"] == "0x206a34e47093125fbf4C75b7c7E88b84c6A77a69"
        assert on["feeds"]["cbHYPE"] == "0xAdB55eF366459c94a318Af2b05A44EEe463f8e63"
        # PE-JITO (29.10): JitoSOL — SOL/USD оракула-обёртки (tests/test_pe_jito_sol_feed_2026_10_29.py)
        assert on["feeds"]["JitoSOL"] == "0xB221fFf161c23C6473a6316294E2d510cfb667b0"
        assert on["feeds"]["uXRP"] is None                                         # оракул без Chainlink-фида
        assert on["dual"] == ["JitoSOL", "cbHYPE", "cbLTC"] == on["svr"]           # AERO — OCR2, не SVR
        assert on["sanity"] == ["AERO", "JitoSOL", "cbHYPE", "cbLTC"]
        assert on["scale"] == [1e8, 1e8, 1e8, 1e8]                                 # SOL/USD — 8 знаков
        assert on["n_feeds"] == off["n_feeds"] + 4

    def test_aero_goes_to_transmit_shot_dual_does_not(self):
        # _transmit_assets отбрасывает Dual по cutoff_for (бутстрап планировщика) — здесь его нет, проверяем
        # только, что AERO из env доходит до списка, а символ без фида — нет.
        st = _feeds("1", "cbETH,AERO,uXRP")
        assert "AERO" in st["transmit"] and "cbETH" in st["transmit"]
        assert "uXRP" not in st["transmit"]
