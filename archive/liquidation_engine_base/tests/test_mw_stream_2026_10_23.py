"""MW-STREAM + MW-ANKR (23.10.2026): разбор первого взятия Moonwell 22.10 22:20 (0x1ac09a63, N*+2).

MW-STREAM — с FT (15.10) stream-копия transmit шла в Moonwell-хук без `data` (updatedAt) → decode = None,
            опросную копию резал дедуп tx до хука → MW-D не видел ~90% Dual-раундов (WETH 22.10: 15 из 169).
            Теперь stream-лог несёт data = ts блока кадра; дедуп Moonwell — по (agg, updatedAt), не по
            угаданному roundId (22.10 поток угадал 9533 при 9532 в цепи).
MW-ANKR   — предпроверка reactive сначала через выделенный узел confirm (Ankr): «да» → выстрел,
            «нет»/сбой/revert → бесплатный пул как раньше.
"""

from __future__ import annotations

import json
import os
import queue
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import config
import services.flashblocks_feed as fb
from services.moonwell_feeds import ANSWER_UPDATED_TOPIC, decode_answer_updated
from web3.exceptions import ContractLogicError
from workers import moonwell_worker as mw

_TX = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "ft_transmits_2026_10_15.json")))
_AGG0 = "0x44e7aef957ab60d32c346cca6e83d891a1abf770"


def _clear():
    while True:
        try:
            mw._rounds.get_nowait()
        except queue.Empty:
            break
    mw._round_keys.clear()
    mw._ocr2_aggs.clear()
    mw._round_ready.clear()


@pytest.fixture(autouse=True)
def _clean():
    fb._last_round.clear()
    fb._stream_last.clear()
    fb._counted_tx.clear()
    with fb._seen_lock:
        fb._seen.clear()
    _clear()
    yield
    fb._last_round.clear()
    fb._stream_last.clear()
    fb._counted_tx.clear()
    _clear()


def _feed_patches():
    """Morpho-сторона потока (цены/выстрелы) — заглушки: проверяем только доставку в Moonwell."""
    return [patch.object(fb, "_block_is_stale", lambda b: False),
            patch.object(config, "moonwell_mode", lambda: "live"),
            patch.object(fb, "set_oracle_pending", lambda a: None),
            patch.object(fb, "set_oracle_pending_price", lambda *a, **k: None),
            patch.object(fb, "set_oracle_pending_keeper_hash", lambda *a: None),
            patch.object(fb, "notify_oracle_event", lambda a: None),
            patch("workers.svr_shot.transmit_enabled", lambda: False),
            patch("workers.svr_shot.enabled", lambda: False)]


def _real_log(round_id: int) -> dict:
    h = fb.Web3.keccak(hexstr=_TX[0]["raw"]).hex()
    h = h if h.startswith("0x") else "0x" + h
    upd = config.BASE_GENESIS_TS + 2 * _TX[0]["blk"]
    return {"address": _AGG0, "transactionHash": h, "blockNumber": hex(_TX[0]["blk"]),
            "topics": [ANSWER_UPDATED_TOPIC, "0x" + (21671000).to_bytes(32, "big").hex(),
                       "0x" + round_id.to_bytes(32, "big").hex()],
            "data": "0x" + upd.to_bytes(32, "big").hex()}


def _run(ps, fn):
    for p in ps:
        p.start()
    try:
        return fn()
    finally:
        for p in reversed(ps):
            p.stop()


# ── MW-STREAM ────────────────────────────────────────────────────────────────

def test_stream_log_carries_updated_at_of_frame_block():
    fb._note_round(_AGG0, 10123, 1)
    with patch.object(fb, "_handle_answer_updated") as h, patch.object(fb, "_block_is_stale", lambda b: False):
        assert fb._doorbell_transmit(_TX[0]["raw"], _TX[0]["blk"], {}) is True
    ev = decode_answer_updated(h.call_args.args[0])
    assert ev is not None                                   # до фикса: None (нет data)
    assert ev[3] == config.BASE_GENESIS_TS + 2 * _TX[0]["blk"]


def test_genesis_formula_matches_chain_22_10():
    # eth_getLogs блока 52959138: AnswerUpdated 0x05c84a58 round 9532, data = 1792707623
    assert config.BASE_GENESIS_TS + config.BASE_BLOCK_TIME_SEC * 52959138 == 1792707623


def test_stream_then_poll_copy_reaches_moonwell_exactly_once():
    fb._note_round(_AGG0, 10123, 1)
    mw._ocr2_aggs.add(_AGG0)

    def go():
        fb._doorbell_transmit(_TX[0]["raw"], _TX[0]["blk"], {_AGG0: "WETH"})
        fb._handle_answer_updated(_real_log(10124), {_AGG0: "WETH"})   # опрос: тот же tx
    _run(_feed_patches(), go)
    assert mw._rounds.qsize() == 1
    assert mw._rounds.get_nowait()["_src"] == "stream"


def test_guessed_round_does_not_shadow_next_real_round():
    """Поток угадал 10124 для transmit, у которого в цепи 10123 (22.10: 9533 при 9532). Следующий настоящий
    10124 (другой блок, только опросом) обязан дойти до Moonwell."""
    mw._ocr2_aggs.add(_AGG0)
    stream = dict(_real_log(10124), _src="stream")
    nxt = _real_log(10124)
    nxt["transactionHash"] = "0x" + "ee" * 32
    nxt["data"] = "0x" + (config.BASE_GENESIS_TS + 2 * (_TX[0]["blk"] + 600)).to_bytes(32, "big").hex()
    with patch.object(config, "moonwell_mode", lambda: "live"):
        mw.on_preconf_answer(stream)
        mw.on_preconf_answer(nxt)
    assert mw._rounds.qsize() == 2


def test_undecodable_answer_is_counted_not_silent():
    mw._ocr2_aggs.add(_AGG0)
    bad = _real_log(1)
    bad.pop("data")
    before = mw._stats["round_undecoded"]
    with patch.object(config, "moonwell_mode", lambda: "live"):
        mw.on_preconf_answer(bad)
    assert mw._stats["round_undecoded"] == before + 1 and mw._rounds.qsize() == 0


# ── MW-ANKR ──────────────────────────────────────────────────────────────────

class _W3:
    def __init__(self, answer=None, exc=None):
        self.calls = []
        self.answer, self.exc = answer, exc
        self.provider = SimpleNamespace(make_request=self._req)
        self.eth = SimpleNamespace(call=lambda tx, tag: self._req("eth_call", [tx, tag])["result"])

    def _req(self, method, params):
        self.calls.append(params)
        if self.exc:
            raise self.exc
        return {"result": self.answer}


def _cand():
    return {"borrower": "0x" + "1a" * 20,
            "pair": {"m_loan": "0x" + "aa" * 20, "m_coll": "0x" + "bb" * 20, "quote": {"repay": 5}}}


def _gate(w3, pool_answer="no"):
    calls = []

    def pool_call(to, data, block, overrides=None):
        calls.append(overrides)
        return pool_answer
    book = SimpleNamespace(_call=pool_call)
    ps = [patch.object(config, "MOONWELL_CONTRACT_ADDRESS", "0x" + "cc" * 20),
          patch.object(config, "MOONWELL_PREFLIGHT_RESERVED", True),
          patch("workers.morpho_gate.take_reserved_w3", lambda: w3),
          patch("workers.moonwell_shot.encode_check", lambda *a: b"\x01"),
          patch("workers.moonwell_shot.decode_check", lambda raw: (0,) if raw in ("ok", b"\x00") else (1,))]
    return book, calls, ps


def test_reserved_yes_fires_without_free_pool():
    w3 = _W3(answer="0x00")
    book, pool_calls, ps = _gate(w3)
    r = _run(ps, lambda: mw._check_liquidatable(book, _cand(), ts=1_002, number=102))
    assert r == "yes" and pool_calls == []
    assert w3.calls[0][3] == {"time": hex(1_002), "number": hex(102)}      # blockOverrides дошли до Ankr


@pytest.mark.parametrize("w3", [None, _W3(answer="0x01"), _W3(exc=ContractLogicError("execution reverted: x")),
                                _W3(exc=TimeoutError("read timeout=0.25"))])
def test_reserved_not_yes_falls_back_to_free_pool(w3):
    book, pool_calls, ps = _gate(w3, pool_answer="ok")
    r = _run(ps, lambda: mw._check_liquidatable(book, _cand(), ts=1_002, number=102))
    assert r == "yes" and pool_calls == [{"time": hex(1_002), "number": hex(102)}]


def test_flag_off_never_touches_reserved():
    book, pool_calls, ps = _gate(_W3(answer="0x00"), pool_answer="ok")
    ps.append(patch.object(config, "MOONWELL_PREFLIGHT_RESERVED", False))
    with patch("workers.morpho_gate.take_reserved_w3", side_effect=AssertionError("touched")):
        r = _run(ps[:2] + ps[3:], lambda: mw._check_liquidatable(book, _cand()))
    assert r == "yes" and pool_calls == [None]


def test_take_reserved_w3_counts_daily_cap():
    from workers import morpho_gate as mg
    f = SimpleNamespace(w3=object())
    with patch.object(mg, "_get_confirm_fetchers", lambda: [("preconf", None, "pending"), ("Ankr", f, None)]), \
         patch.object(mg, "_reserved_names", {"Ankr"}), \
         patch.object(config, "MORPHO_CONFIRM_RESERVED_DAILY_CAP", 1), \
         patch.dict(mg._resv_day, {"day": "", "req": 0, "capped": False}), \
         patch("tg.notifier.send_direct", lambda *a, **k: None):
        assert mg.take_reserved_w3() is f.w3
        assert mg.take_reserved_w3() is None                 # потолок суток — бесплатный пул
