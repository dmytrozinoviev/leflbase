"""Тесты SVR predictive apply-fire scheduler (2026-06-12).

Покрывает: формулу apply_ts = event_block_ts + cutoff, монотонность раундов,
досрочный unlock (SecondaryRoundIdUpdated), CutoffTimeSet, baseline-детект apply.
См. docs/2026-06-12_SVR_DUAL_AGGREGATOR_MECHANICS.md.
"""
import time
from unittest.mock import patch

import workers.svr_apply_scheduler as sched
from workers.svr_apply_scheduler import (
    _handle_log, _ANSWER_UPDATED, _SECONDARY_ROUND, _CUTOFF_SET,
)

AGG = "0xaaaa000000000000000000000000000000000001"
ASSET = "WETH"
AGG_TO_ASSET = {AGG: ASSET}
ASSET_TOKEN = {ASSET: "0x82aF49447D8a07e3bd95BD0d56f35241523fBab1"}


def _topic_round(n: int) -> bytes:
    return n.to_bytes(32, "big")


def _answer_log(round_id: int, block: int, price_e8: int = 0):
    return {
        "address": AGG,
        "blockNumber": block,
        "topics": [bytes.fromhex(_ANSWER_UPDATED[2:]),
                   _topic_round(price_e8), _topic_round(round_id)],
        "data": b"",
    }


def _secondary_log(round_id: int, block: int):
    return {
        "address": AGG, "blockNumber": block,
        "topics": [bytes.fromhex(_SECONDARY_ROUND[2:]), _topic_round(round_id)],
        "data": b"",
    }


def _cutoff_log(seconds: int, block: int):
    return {
        "address": AGG, "blockNumber": block,
        "topics": [bytes.fromhex(_CUTOFF_SET[2:])],
        "data": seconds.to_bytes(32, "big"),
    }


def _block_ts(known_ts):
    return lambda bn: known_ts


class TestApplyScheduling:
    def test_apply_ts_is_event_ts_plus_cutoff(self):
        pending, last_round, cutoff = {}, {}, {ASSET: 30.0}
        ev_ts = 1_781_210_457
        with patch("workers.svr_apply_scheduler._get_applied_price", return_value=1667.29):
            _handle_log(_answer_log(161542, 100), AGG_TO_ASSET, cutoff, last_round,
                        pending, _block_ts(ev_ts), "0xoracle", ASSET_TOKEN, w3=None)
        assert last_round[ASSET] == 161542
        assert pending[ASSET]["apply_ts"] == ev_ts + 30.0
        assert pending[ASSET]["baseline"] == 1667.29

    def test_cutoff_change_applies_to_next_round(self):
        pending, last_round, cutoff = {}, {}, {ASSET: 30.0}
        _handle_log(_cutoff_log(45, 90), AGG_TO_ASSET, cutoff, last_round,
                    pending, _block_ts(0), "0xoracle", ASSET_TOKEN, w3=None)
        assert cutoff[ASSET] == 45.0
        with patch("workers.svr_apply_scheduler._get_applied_price", return_value=0.0):
            _handle_log(_answer_log(99, 100), AGG_TO_ASSET, cutoff, last_round,
                        pending, _block_ts(1000), "0xoracle", ASSET_TOKEN, w3=None)
        assert pending[ASSET]["apply_ts"] == 1000 + 45.0

    def test_stale_round_ignored(self):
        pending, last_round, cutoff = {}, {ASSET: 200}, {ASSET: 30.0}
        with patch("workers.svr_apply_scheduler._get_applied_price", return_value=0.0):
            _handle_log(_answer_log(150, 100), AGG_TO_ASSET, cutoff, last_round,
                        pending, _block_ts(0), "0xoracle", ASSET_TOKEN, w3=None)
        assert ASSET not in pending          # round 150 < last 200 → drop
        assert last_round[ASSET] == 200

    def test_unlock_sets_immediate_apply(self):
        pending, last_round, cutoff = {}, {}, {ASSET: 30.0}
        # сначала запланировали раунд на +30s
        with patch("workers.svr_apply_scheduler._get_applied_price", return_value=1667.0):
            _handle_log(_answer_log(161544, 100), AGG_TO_ASSET, cutoff, last_round,
                        pending, _block_ts(int(time.time())), "0xoracle", ASSET_TOKEN, w3=None)
        far_apply = pending[ASSET]["apply_ts"]
        # пришёл unlock — apply_ts сдвигается на сейчас
        _handle_log(_secondary_log(161544, 108), AGG_TO_ASSET, cutoff, last_round,
                    pending, _block_ts(0), "0xoracle", ASSET_TOKEN, w3=None)
        assert pending[ASSET]["is_unlock"] is True
        assert pending[ASSET]["apply_ts"] < far_apply
        assert pending[ASSET]["apply_ts"] <= time.time() + 0.01

    def test_unlock_without_prior_schedule(self):
        pending, last_round, cutoff = {}, {ASSET: 5}, {ASSET: 30.0}
        _handle_log(_secondary_log(5, 100), AGG_TO_ASSET, cutoff, last_round,
                    pending, _block_ts(0), "0xoracle", ASSET_TOKEN, w3=None)
        assert pending[ASSET]["is_unlock"] is True
        assert pending[ASSET]["baseline"] is None

    def test_unknown_aggregator_ignored(self):
        pending, last_round, cutoff = {}, {}, {}
        log = _answer_log(1, 100)
        log["address"] = "0xdead000000000000000000000000000000000000"
        _handle_log(log, AGG_TO_ASSET, cutoff, last_round, pending,
                    _block_ts(0), "0xoracle", ASSET_TOKEN, w3=None)
        assert not pending


class TestBootstrapFilter:
    def test_non_dual_aggregator_dropped(self):
        """typeAndVersion != DualAggregator → актив дропается из набора."""
        class _FakeFn:
            def __init__(self, val): self._val = val
            def call(self): return self._val

        class _FakeContract:
            def __init__(self, tv, agg="0xagg"):
                self.functions = type("F", (), {
                    "aggregator": lambda s=None, a=agg: _FakeFn(a),
                    "typeAndVersion": lambda s=None, t=tv: _FakeFn(t),
                })()

        class _FakeEth:
            def __init__(self): self.block_number = 1000
            def contract(self, address=None, abi=None):
                # proxy → агрегатор с типом по адресу
                if address and address.lower().endswith("aaa"):
                    return _FakeContract("DualAggregator 1.0.0", agg="0x" + "ab"*20)
                return _FakeContract("AccessControlledOCR2Aggregator 1.0.0", agg="0x" + "cd"*20)
            def get_logs(self, *a, **k): return []

        class _FakeW3:
            eth = _FakeEth()
            @staticmethod
            def to_checksum_address(a): return a

        with patch.object(sched, "config") as cfg:
            cfg.DUAL_AGGREGATOR_ASSETS = frozenset({"WETH"})
            cfg.CHAINLINK_FEEDS = {"WETH": "0x" + "00"*19 + "aaa"[:0] + "aa"}  # endswith aa→not aaa
            cfg.COLLATERAL_WHITELIST = {"0xtoken": {"symbol": "WETH"}}
            cfg.DEBT_TOKENS = {}
            # подставим прокси чей resolved agg = OCR2 → должен дропнуться
            cfg.CHAINLINK_FEEDS = {"WETH": "0x" + "11"*20}
            # 2026-09-01: _bootstrap отдаёт ещё и hard_skip — символы с окончательным
            # отказом (нет фида/токена, не Dual), чтобы ретрай не путал их с RPC-сбоем.
            a2a, tok, cut, aggs, hard = sched._bootstrap(_FakeW3())
        assert a2a == {}     # OCR2 (не Dual) → дропнут
        assert aggs == []
