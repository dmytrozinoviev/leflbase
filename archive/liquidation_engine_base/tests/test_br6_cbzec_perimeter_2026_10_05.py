"""BR6 (2026-10-05): cbZEC/USDC в периметр — флаг PERIMETER_CBZEC, масштаб фида 18 знаков, cutoff по активу.

Покрытие:
  1. chainlink_scale: прежние фиды → 1e8 (байт-в-байт как было), ZEC/USD → 1e18 по символу и адресам.
  2. Флаг off — состав периметра и пулов v5 прежний; on — cbZEC во всех таблицах (подпроцесс: config
     читается при импорте).
  3. Декодеры цены с ответом 18 знаков: oracle_tx (topic), preconf-фид, ценовой воркер (WS-лог).
  4. Cutoff: бутстрап SVR-планировщика берёт SVR_CUTOFF_SEC_BY_ASSET, когда CutoffTimeSet нет;
     N* события 28.09 = 51917436 (блок победителя), а не 51917441.
"""
import json
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import config
import services.flashblocks_feed as fb
from cache.price_cache import clear_oracle_pending, clear_oracle_pending_price, get_oracle_pending_price
from workers import svr_shot
from workers.oracle_tx_worker import _decode_price_from_topic

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ZEC_PROXY = "0xC4a161651546983083AeDDDEc5878A2eAf604890"
_ZEC_AGG = "0xb00e68fb3754ee8cc7b5f61348a2f09d53fb2e0e"
_RAW_ZEC = 1463842329327500200000          # ответ раунда 2487 (28.09), 18 знаков → $1 463.84


def _topic(v: int) -> str:
    return "0x" + format(v & (2 ** 256 - 1), "064x")


def _state(flag: str) -> dict:
    code = (
        "import json, config\n"
        "from core.adapters import v5_pools\n"
        "from core.adapters.morpho_v5_router import has_route\n"
        "print(json.dumps({"
        "'feed': 'cbZEC' in config.CHAINLINK_FEEDS,"
        "'wl': config.CBZEC_ADDRESS in config.COLLATERAL_WHITELIST,"
        "'by_sym': config.COLLATERAL_BY_SYMBOL.get('cbZEC'),"
        "'dual': 'cbZEC' in config.DUAL_AGGREGATOR_ASSETS,"
        "'svr': 'cbZEC' in config.SVR_AFFECTED_ASSETS,"
        "'sanity': 'cbZEC' in config.PRICE_SANITY_BOUNDS,"
        "'pools': sum(1 for p in v5_pools.V5_POOLS if 'cbZEC' in (p['t0'], p['t1'])),"
        "'n_pools': len(v5_pools.V5_POOLS),"
        "'route': has_route('cbZEC', 'USDC'),"
        "'n_feeds': len(config.CHAINLINK_FEEDS)}))\n"
    )
    env = {**os.environ, "PERIMETER_CBZEC": flag, "PYTHONPATH": _ROOT}
    out = subprocess.run([sys.executable, "-c", code], cwd=_ROOT, env=env, capture_output=True,
                         text=True, check=True).stdout
    return json.loads(out.strip().splitlines()[-1])


class TestChainlinkScale:
    def test_old_feeds_stay_1e8(self):
        for sym in ("WETH", "cbBTC", "cbXRP", "cbADA", "SOL", "AAVE", "nope", "", None):
            assert config.chainlink_scale(sym) == 1e8
        for addr in config.CHAINLINK_FEEDS.values():
            if addr.lower() != _ZEC_PROXY.lower():
                assert config.chainlink_scale(addr) == 1e8

    def test_zec_by_symbol_and_addresses(self):
        assert config.chainlink_scale("cbZEC") == 1e18
        assert config.chainlink_scale(_ZEC_PROXY) == 1e18
        assert config.chainlink_scale(_ZEC_PROXY.lower()) == 1e18
        assert config.chainlink_scale(_ZEC_AGG.upper().replace("0X", "0x")) == 1e18


class TestPerimeterFlag:
    def test_off_is_as_before(self):
        s = _state("0")
        assert not (s["feed"] or s["wl"] or s["dual"] or s["svr"] or s["sanity"])
        assert s["by_sym"] is None and s["pools"] == 0 and s["route"] is False

    def test_on_puts_cbzec_everywhere(self):
        off, on = _state("0"), _state("1")
        assert on["feed"] and on["wl"] and on["dual"] and on["svr"] and on["sanity"]
        assert on["by_sym"] == config.CBZEC_ADDRESS
        assert on["pools"] == 3 and on["n_pools"] == off["n_pools"] + 3
        assert on["route"] is True
        assert on["n_feeds"] == off["n_feeds"] + 1


class TestDecoders18:
    def test_oracle_tx_topic(self):
        assert _decode_price_from_topic(_topic(_RAW_ZEC), config.chainlink_scale("cbZEC")) == pytest.approx(1463.8423293275, rel=1e-9)
        # дефолт — прежнее поведение (8 знаков)
        assert _decode_price_from_topic(_topic(186_217_000_000)) == pytest.approx(1862.17)

    def test_preconf_feed(self):
        with fb._seen_lock:
            fb._seen.clear()
        log = {"address": _ZEC_AGG, "blockNumber": "0x3183a3b", "transactionHash": "0x" + "ee" * 32,
               "topics": [fb._T_ANSWER_UPDATED, _topic(_RAW_ZEC), _topic(2487)], "data": "0x"}
        try:
            with patch.object(svr_shot, "enabled", return_value=False):
                fb._handle_answer_updated(log, {_ZEC_AGG: "cbZEC"})
            assert get_oracle_pending_price("cbZEC") == pytest.approx(1463.8423293275, rel=1e-9)
        finally:
            clear_oracle_pending("cbZEC")
            clear_oracle_pending_price("cbZEC")

    def test_price_worker_ws_log(self):
        from workers import price_worker as pw
        seen = {}
        log = {"address": _ZEC_AGG, "topics": ["0x" + "00" * 32, bytes.fromhex(_topic(_RAW_ZEC)[2:]),
                                               bytes.fromhex(_topic(2487)[2:])], "data": "0x"}

        def _upd(sym, price, **kw):
            seen[sym] = price
            return True
        with patch.object(pw, "update_oracle_price", side_effect=_upd), \
             patch.object(pw, "update_price", side_effect=lambda s, p, *a, **k: seen.setdefault("spot", p)):
            pw._handle_log(log, {_ZEC_AGG: "cbZEC"})
        assert seen, "WS-лог cbZEC не опубликован"
        assert all(v == pytest.approx(1463.8423293275, rel=1e-9) for v in seen.values())


class TestCutoffByAsset:
    def test_event_2809_nstar(self):
        # cutoff 1 с (историческая запись cbZEC) → следующий блок; общий 30 с (CUT30 05.11) → T+16
        assert svr_shot.apply_block(51917435, 1.0) == 51917436
        assert svr_shot.apply_block(51917435, config.SVR_DEFAULT_CUTOFF_SEC) == 51917451

    def test_cut30_cbzec_has_no_override(self):
        """CUT30 05.11: cbZEC без разлока применяется T+16, как все Dual — своей записи нет."""
        assert "cbZEC" not in config.SVR_CUTOFF_SEC_BY_ASSET

    def test_bootstrap_uses_override_without_cutoff_logs(self):
        from workers import svr_apply_scheduler as sched
        aggs = {"0x" + "11" * 20: "0x" + "a1" * 20, "0x" + "22" * 20: "0x" + "a2" * 20}

        class _Fn:
            def __init__(self, v): self.v = v
            def call(self): return self.v

        class _Eth:
            block_number = 52_000_000
            def contract(self, address=None, abi=None):
                a = address.lower()
                return SimpleNamespace(functions=SimpleNamespace(
                    aggregator=lambda: _Fn(aggs.get(a, a)),
                    typeAndVersion=lambda: _Fn("DualAggregator 1.0.0")))
            def get_logs(self, *a, **k): return []

        cfg = SimpleNamespace(
            DUAL_AGGREGATOR_ASSETS=frozenset({"cbZEC", "cbXRP"}),
            CHAINLINK_FEEDS={"cbZEC": "0x" + "11" * 20, "cbXRP": "0x" + "22" * 20},
            COLLATERAL_WHITELIST={"0x" + "b2" * 20: {"symbol": "cbZEC"}, "0x" + "cb" * 20: {"symbol": "cbXRP"}},
            DEBT_TOKENS={}, SVR_CUTOFF_SEC_BY_ASSET={"cbZEC": 1.0}, SVR_CUTOFF_LOOKBACK_BLOCKS=1000)
        with patch.object(sched, "config", cfg):
            _a2a, _tok, cut, _aggs, hard = sched._bootstrap(SimpleNamespace(eth=_Eth()))
        assert cut == {"cbZEC": 1.0, "cbXRP": sched._DEFAULT_CUTOFF_SEC}
        assert svr_shot.cutoff_for("cbZEC") == 1.0


class TestGasExtra:
    def test_only_native_tokens_get_surcharge(self):
        # 22.10 PERIMETER_EXTRA: cbHYPE — второй нативный токен Base с той же ногой SlipStream-3.
        from core.adapters.v5_pools import V5_GAS_EXTRA_BY_COLLATERAL
        assert V5_GAS_EXTRA_BY_COLLATERAL == {"cbZEC": 330_000, "cbHYPE": 330_000}

    def test_plan_gas_includes_surcharge(self):
        import inspect
        from core.adapters.morpho_adapter import MorphoAdapter
        src = inspect.getsource(MorphoAdapter._plan_v5)
        assert 'V5_GAS_EXTRA_BY_COLLATERAL.get(base["coll_sym"], 0)' in src
