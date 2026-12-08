"""Пролив 15.10 13:03–13:58 (le-base): разбор → пять правок.

FT  — transmit из кадра потока флешблоков: цена из calldata, выстрел без ожидания опроса.
      Фикстура — три настоящих transmit из живого кадра (блок 52642038), сверены с цепью до wei;
      №2 и №3 — один отчёт двух трансмиттеров в одном флешблоке, второй в цепи status=0.
SF  — Moonwell: позиция уже под водой без перехода 0→shortfall (0x2d7a6b61, $1 326 конкуренту).
BD  — расход своей tx списывается с кэша баланса оператора ($509 умер в insufficient funds).
RL  — l1Fee в квитанции web3 — hex-строка: RACE_LOSS cost=n/a.
RC  — MorphoSkipped(1) при чужой ликвидации во флешблоке = competitor; гонки не в глобальном тормозе.
"""

from __future__ import annotations

import json
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import config
import services.flashblocks_feed as fb

_TX = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "ft_transmits_2026_10_15.json")))
_AGG0 = "0x44e7aef957ab60d32c346cca6e83d891a1abf770"       # tx 0x6ae2a840e1, answer 21671000, round 10124
_AGG3 = "0xe5ec87a39445b8d5b751b116802a53c5ae7e9df1"       # tx 0xaeab3287ca / дубль 0x5f0740d2db (status 0)


@pytest.fixture(autouse=True)
def _clean():
    fb._last_round.clear()
    fb._stream_last.clear()
    fb._counted_tx.clear()
    with fb._seen_lock:
        fb._seen.clear()
    yield
    fb._last_round.clear()
    fb._stream_last.clear()
    fb._counted_tx.clear()


# ── FT ────────────────────────────────────────────────────────────────────────

def test_decoder_matches_chain_to_wei():
    to, data = fb._raw_tx_to_input(_TX[0]["raw"])
    assert fb.decode_transmit(to, data) == (_AGG0, 21671000)
    to, data = fb._raw_tx_to_input(_TX[1]["raw"])
    assert fb.decode_transmit(to, data) == (_AGG3, 8101176713952)


def test_non_transmit_and_deposit_are_ignored():
    assert fb._raw_tx_to_input("0x7ef8") is None                      # deposit tx OP-stack
    assert fb.decode_transmit("0x" + "11" * 20, bytes.fromhex("a9059cbb") + b"\0" * 64) is None


def test_unknown_round_falls_back_to_poll():
    with patch.object(fb, "_handle_answer_updated") as h, patch.object(fb, "_block_is_stale", lambda b: False):
        assert fb._doorbell_transmit(_TX[0]["raw"], _TX[0]["blk"], {}) is False
    h.assert_not_called()


def test_stream_log_is_the_poll_log_with_next_round():
    fb._note_round(_AGG0, 10123, _TX[0]["blk"] - 5)
    with patch.object(fb, "_handle_answer_updated") as h, patch.object(fb, "_block_is_stale", lambda b: False):
        assert fb._doorbell_transmit(_TX[0]["raw"], _TX[0]["blk"], {}) is True
    log = h.call_args.args[0]
    assert log["address"] == _AGG0 and log["_src"] == "stream"
    assert fb._to_int(log["topics"][1], signed=True) == 21671000
    assert fb._to_int(log["topics"][2]) == 10124                         # сверено: round в цепи 10124
    assert log["transactionHash"].startswith("0x6ae2a840e1")
    assert int(log["blockNumber"], 16) == _TX[0]["blk"]


def test_duplicate_transmit_of_two_transmitters_fires_once():
    fb._note_round(_AGG3, 9780, 1)
    with patch.object(fb, "_handle_answer_updated") as h, patch.object(fb, "_block_is_stale", lambda b: False):
        assert fb._doorbell_transmit(_TX[1]["raw"], _TX[1]["blk"], {}) is True
        assert fb._doorbell_transmit(_TX[2]["raw"], _TX[2]["blk"], {}) is False   # в цепи status=0
    assert h.call_count == 1
    assert fb._to_int(h.call_args.args[0]["topics"][2]) == 9781


def test_poll_log_of_same_tx_is_deduped_but_round_is_learned():
    """Выстрел один: поток отдал transmit, опрос приносит тот же tx — дальше не идёт; раунд — из цепи."""
    fb._note_round(_AGG0, 10123, 1)
    calls = []
    with patch.object(fb, "_block_is_stale", lambda b: False), \
         patch.object(config, "moonwell_mode", lambda: "off"), \
         patch.object(fb, "set_oracle_pending", lambda a: calls.append(("pending", a))), \
         patch.object(fb, "set_oracle_pending_price", lambda *a, **k: calls.append(("price",) + a)), \
         patch.object(fb, "set_oracle_pending_keeper_hash", lambda *a: None), \
         patch.object(fb, "notify_oracle_event", lambda a: None), \
         patch("workers.svr_shot.transmit_enabled", lambda: False), \
         patch("workers.svr_shot.enabled", lambda: False):
        fb._doorbell_transmit(_TX[0]["raw"], _TX[0]["blk"], {_AGG0: "WETH"})
        real = {"address": _AGG0, "transactionHash": fb._handle_answer_updated.__globals__["Web3"]
                .keccak(hexstr=_TX[0]["raw"]).hex(),
                "topics": [fb._T_ANSWER_UPDATED, "0x" + (21671000).to_bytes(32, "big").hex(),
                           "0x" + (10124).to_bytes(32, "big").hex()], "blockNumber": hex(_TX[0]["blk"])}
        if not real["transactionHash"].startswith("0x"):
            real["transactionHash"] = "0x" + real["transactionHash"]
        fb._handle_answer_updated(real, {_AGG0: "WETH"})
    assert [c for c in calls if c[0] == "price"] == [("price", "WETH", 21671000 / config.chainlink_scale("WETH"))]
    assert fb._last_round[_AGG0][0] == 10124


def test_flag_off_keeps_doorbell_only():
    fb._note_round(_AGG0, 10123, 1)
    frame = json.dumps({"diff": {"transactions": [_TX[0]["raw"]]}, "metadata": {"block_number": _TX[0]["blk"]}})
    with patch.object(fb, "_doorbell_watched", lambda: (_AGG0[2:],)), \
         patch.object(config, "FLASHBLOCKS_STREAM_TRANSMIT", False), \
         patch.object(fb, "_doorbell_transmit") as dt:
        assert fb._doorbell_frame(frame) == 1
    dt.assert_not_called()
    fb._doorbell_want.clear()
    fb._DOORBELL.clear()


def test_frame_drives_direct_transmit():
    fb._note_round(_AGG0, 10123, 1)
    frame = json.dumps({"diff": {"transactions": [_TX[0]["raw"]]}, "metadata": {"block_number": _TX[0]["blk"]}})
    with patch.object(fb, "_doorbell_watched", lambda: (_AGG0[2:],)), \
         patch.object(fb, "get_aggregator_map", lambda: {_AGG0: "WETH"}), \
         patch.object(fb, "_doorbell_transmit", return_value=True) as dt:
        fb._doorbell_frame(frame)
    assert dt.call_args.args[1] == _TX[0]["blk"] and dt.call_args.args[2] == {_AGG0: "WETH"}
    fb._doorbell_want.clear()
    fb._DOORBELL.clear()


# ── SF: Moonwell, стоящая позиция ──────────────────────────────────────────────

def _sf_run(side, cands, *, retry=30.0, min_usd=5.0, times=(100.0,)):
    from workers import moonwell_worker as mw
    state = mw.WorkerState()
    borrower = cands[0]["borrower"] if cands else "0x" + "22" * 20
    with patch.object(config, "MOONWELL_REACTIVE", True), \
         patch.object(config, "MOONWELL_STANDING_RETRY_SEC", retry), \
         patch.object(config, "MOONWELL_STANDING_MIN_USD", min_usd), \
         patch.object(config, "MOONWELL_PAIR_BY_PLAN", False), \
         patch.object(config, "moonwell_mode", lambda: "shadow"), \
         patch("workers.moonwell_worker._snapshot",
               return_value=({borrower: SimpleNamespace(borrow={"x": 1})}, {}, 0, 0)), \
         patch("workers.moonwell_shot.shortfall_at", side_effect=side), \
         patch("workers.moonwell_worker._candidates", return_value=cands), \
         patch("workers.moonwell_shot.submit") as submit:
        for t in times:
            mw._reactive(SimpleNamespace(markets_block=99), state, ts=int(t), now=t)
    return submit


def test_standing_shortfall_from_first_observation_is_armed():
    """0x2d7a6b61: HF 0.77 с первого наблюдения после рестарта — раньше «не кандидат» 17 мин."""
    cand = {"borrower": "0x2d7a6b61" + "00" * 16, "pair": {"gross_usd": 836.0}, "hf": 0.77}
    assert _sf_run([7], [cand]).call_count == 1


def test_standing_retry_interval_and_rollback():
    cand = {"borrower": "0x" + "33" * 20, "pair": {"gross_usd": 50.0}, "hf": 0.9}
    assert _sf_run([7, 7, 7], [cand], times=(100.0, 110.0, 131.0)).call_count == 2
    assert _sf_run([7, 7], [cand], retry=0.0, times=(100.0, 200.0)).call_count == 0


def test_standing_dust_is_not_preflighted():
    cand = {"borrower": "0x" + "44" * 20, "pair": {"gross_usd": 1.0}, "hf": 0.5}
    assert _sf_run([7], [cand]).call_count == 0


# ── BD / RL: баланс и квитанция ────────────────────────────────────────────────

def test_receipt_hex_fields_parse():
    from services.receipt_collector import _wei
    assert _wei("0x38f01bedb") == 0x38f01bedb
    assert _wei(5142391925) == 5142391925
    assert _wei(None) == 0 and _wei("") == 0


def test_debit_balance_keeps_known_and_ts():
    import cache.operator_pool as op
    a = "0x1C1370931B3e893e13e03f3A50907db7c5024a64"
    op.set_balance_wei(a, 3_600_000_000_000_000, ts=1000.0)
    op.debit_balance_wei(a, 40811 * 5_142_391_925 + 0x38f01bedb)
    wei, ts = op._balances[a.lower()]
    assert wei == 3_600_000_000_000_000 - 40811 * 5_142_391_925 - 0x38f01bedb and ts == 1000.0
    op.debit_balance_wei(a, 10 ** 18)
    assert op._balances[a.lower()][0] == 1                 # пустой, но известный (не fail-open)
    op.debit_balance_wei("0x" + "99" * 20, 10)             # неизвестный — не создаётся
    assert ("0x" + "99" * 20) not in op._balances


def test_clamp_after_debit_signs_within_real_balance():
    """$509: gas 1.209M, tip 2.81 gwei; кэш 0.0036, реально 0.003365 — после списания подпись влезает."""
    from cache.gas_cache import clamp_fee_to_balance
    real = 3_365_387_450_577_090
    fee = {"maxFeePerGas": int(2.8092e9) + int(3 * 0.0056e9), "maxPriorityFeePerGas": int(2.8092e9)}
    out = clamp_fee_to_balance(dict(fee), 1_209_000, real)
    assert 1_209_000 * out["maxFeePerGas"] <= real


# ── RC: классификация и тормоз ────────────────────────────────────────────────

def test_healthy_skip_after_competitor_preconf_is_competitor():
    from services.receipt_collector import reclassify_skip
    b = "0x42d5287141fF14F8a996b4734579E82CCAB87563"
    skip = ("not_liquidatable", "MorphoSkipped(1): healthy — price not applied yet / recovered")
    with patch("services.flashblocks_feed.is_preconf_liquidated", lambda x: x == b):
        assert reclassify_skip(skip, b)[0] == "competitor"
        assert reclassify_skip(skip, "0x" + "11" * 20) == skip
    assert reclassify_skip(None, b) is None
    assert reclassify_skip(("competitor", "x"), b) == ("competitor", "x")


def test_competitor_does_not_trip_protocol_brake():
    from core.gates import circuit_breaker as cb
    with cb._lock:
        cb._blocks.clear(); cb._gev.clear(); cb._ev.clear()
    for i in range(12):
        cb.record_revert("morpho", f"0x{i:040x}", "competitor", now=1000.0 + i * 0.1)
    assert cb.is_blocked("morpho", "0x" + "ff" * 20, now=1002.0) == (False, "")
    with patch.object(config, "CB_GLOBAL_COUNT_COMPETITOR", True):
        for i in range(12):
            cb.record_revert("morpho", f"0x{i:040x}", "competitor", now=1000.0 + i * 0.1)
    assert cb.is_blocked("morpho", "0x" + "ff" * 20, now=1002.0)[0] is True
    with cb._lock:
        cb._blocks.clear(); cb._gev.clear(); cb._ev.clear()


# ── FU: разлок Atlas из кадра потока ─────────────────────────────────────────
# Фикстура — метаколы Atlas, пересобранные из цепи (RLP + подпись; keccak = хэш в цепи):
# 52620863 cbXRP (Atlas взял 1, 13 добиты бэкранерами — $7.1k), 52641556 WETH (Atlas взял все 4 наши цели).
_MC = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "fu_metacalls_2026_10_15.json")))
_XRP = next(m for m in _MC if m["blk"] == 52620863)
_XRP_AGG = next(iter(_XRP["aggs"]))
_CBETH_AGG = "0x" + "cb" * 20


def test_stream_unlock_fires_scheduler_once_and_poll_is_deduped():
    agg_map = {_XRP_AGG: "cbXRP", _CBETH_AGG: "cbETH"}
    with patch.object(fb, "_block_is_stale", lambda b: False), \
         patch("workers.svr_apply_scheduler.on_preconf_unlock") as unl:
        assert fb._doorbell_unlock(_XRP["raw"], _XRP["blk"], agg_map) == 1
        assert fb._doorbell_unlock(_XRP["raw"], _XRP["blk"], agg_map) == 0          # повтор кадра
        fb._handle_secondary_round({"address": _XRP_AGG, "transactionHash": _XRP["hash"],
                                    "blockNumber": hex(_XRP["blk"])}, agg_map)        # опрос позже
    unl.assert_called_once_with("cbXRP", _XRP["blk"], _XRP["hash"])


def test_stream_unlock_needs_dual_feed_metacall_and_flag():
    with patch.object(fb, "_block_is_stale", lambda b: False), \
         patch("workers.svr_apply_scheduler.on_preconf_unlock") as unl:
        assert fb._doorbell_unlock(_XRP["raw"], _XRP["blk"], {_XRP_AGG: "cbETH"}) == 0   # не Dual
        assert fb._doorbell_unlock(_TX[0]["raw"], _TX[0]["blk"], {_AGG0: "WETH"}) == 0  # transmit, не metacall
        with patch.object(config, "FLASHBLOCKS_STREAM_UNLOCK", False):
            assert fb._doorbell_unlock(_XRP["raw"], _XRP["blk"], {_XRP_AGG: "cbXRP"}) == 0
    unl.assert_not_called()


def test_frame_routes_metacall_to_unlock():
    frame = json.dumps({"diff": {"transactions": [_XRP["raw"]]}, "metadata": {"block_number": _XRP["blk"]}})
    with patch.object(fb, "_doorbell_watched", lambda: (_XRP_AGG[2:],)), \
         patch.object(fb, "get_aggregator_map", lambda: {_XRP_AGG: "cbXRP"}), \
         patch.object(fb, "_doorbell_unlock", return_value=1) as du, \
         patch.object(fb, "_doorbell_transmit") as dt:
        assert fb._doorbell_frame(frame) == 1
    assert du.call_args.args[1] == _XRP["blk"]
    dt.assert_not_called()
    fb._doorbell_want.clear()
    fb._DOORBELL.clear()


def test_stream_unlock_sends_signed_shots_without_waiting_for_logs():
    """on_unlock из кадра: цели, о которых ещё нет Liquidate во флешблоке, уходят (Atlas мог взять — скип)."""
    from workers import svr_shot as ss
    e1 = {"borrower": "0x" + "a1" * 20, "status": "signed", "nonce": 1}
    e2 = {"borrower": "0x" + "a2" * 20, "status": "signed", "nonce": 2}
    shot = {"asset": "cbXRP", "round": 7, "n_star": 100, "t_star": 1e12, "unlocked": False, "kind": "round",
            "borrowers": [e1["borrower"], e2["borrower"]], "live": [e1, e2]}
    with patch.dict(ss._shots, {("cbXRP", 7): shot}, clear=False), \
         patch.object(ss, "_siblings", lambda a: ["cbXRP"]), \
         patch.object(ss, "_unlock_enabled", lambda: True), \
         patch.object(ss, "_wake") as wake, \
         patch("services.flashblocks_feed.is_preconf_liquidated", lambda b: False):
        go = ss.on_unlock("cbXRP", 7, "preconf")
    assert [e["borrower"] for e in go] == [e1["borrower"], e2["borrower"]] and wake.call_count == 2
