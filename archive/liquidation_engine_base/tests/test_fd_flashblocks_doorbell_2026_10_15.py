"""FD (15.10): «звонок» официального потока флешблоков Base будит опрос pending на transmit / разлоке Atlas.
Кадр — настоящий (блок 52629750, флешблок 6, brotli), хэш transmit сверен с цепью."""

from __future__ import annotations

import base64
import json
import os
import time
from unittest.mock import patch

import brotli
import pytest

import config
import services.flashblocks_feed as fb

_FIX = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures",
                                   "flashblock_frame_transmit_52629750.json")))


_AGG = "0x" + "ab" * 20                    # подставной «наш» агрегатор для синтетических кадров


def _watched_from_frame():
    """Агрегатор настоящего кадра = `to` его transmit (после селектора по RLP не ищем — берём из фикстуры)."""
    return (_FIX["to"].lower().removeprefix("0x"), _AGG[2:])


@pytest.fixture(autouse=True)
def _clean():
    fb._doorbell_want.clear()
    fb._doorbell_lat.clear()
    fb._DOORBELL.clear()
    fb._doorbell_up[0] = 0.0
    _p = patch.object(fb, "_doorbell_watched", _watched_from_frame)
    _p.start()
    yield
    _p.stop()
    fb._doorbell_want.clear()
    fb._doorbell_lat.clear()
    fb._DOORBELL.clear()
    fb._doorbell_up[0] = 0.0


def test_real_frame_rings_with_chain_hash():
    n = fb._doorbell_frame(base64.b64decode(_FIX["b64"]))
    assert n == 1
    assert fb._DOORBELL.is_set()
    assert list(fb._doorbell_want) == [_FIX["transmit_hash"]]


def test_frame_without_selector_is_silent():
    raw = brotli.compress(json.dumps({"diff": {"transactions": ["0x02f8aa0182deadbeef"]}}).encode())
    assert fb._doorbell_frame(raw) == 0
    assert not fb._DOORBELL.is_set() and fb._doorbell_want == {}


def test_atlas_metacall_selector_rings_only_for_watched_feed():
    ours = "0x02f8" + "00" * 10 + "4317ca01" + "11" * 8 + _AGG[2:] + "22" * 8
    foreign = "0x02f8" + "00" * 10 + "4317ca01" + "11" * 40
    assert fb._doorbell_frame(json.dumps({"diff": {"transactions": [foreign]}})) == 0
    assert fb.get_feed_stats().get("doorbell_foreign", 0) >= 1
    assert fb._doorbell_frame(json.dumps({"diff": {"transactions": [ours]}})) == 1


def test_real_frame_foreign_feed_is_silent():
    with patch.object(fb, "_doorbell_watched", lambda: (_AGG[2:],)):
        assert fb._doorbell_frame(base64.b64decode(_FIX["b64"])) == 0
    assert not fb._DOORBELL.is_set()


def test_poll_marks_rung_tx_seen_and_records_latency():
    fb._doorbell_frame(base64.b64decode(_FIX["b64"]))
    log = {"topics": ["0x0"], "blockNumber": "0x1", "transactionHash": _FIX["transmit_hash"].upper().replace("0X", "0x")}
    with patch.object(fb, "_rpc", lambda s, m, p: [log]), \
         patch.object(fb, "_catchup_liquidations", lambda *a, **k: None), \
         patch.object(fb, "_check_own_tx", lambda *a, **k: None), \
         patch.object(fb, "_block_is_stale", lambda b: True):
        fb._poll_once(None, {})
    assert fb._doorbell_want == {} and len(fb._doorbell_lat) == 1


def test_pending_until_seen_then_expires():
    fb._doorbell_frame(base64.b64decode(_FIX["b64"]))
    assert fb._doorbell_pending() is True
    with patch.object(fb, "_DOORBELL_TTL_SEC", 0.0):
        time.sleep(0.001)
        assert fb._doorbell_pending() is False
    assert fb.get_feed_stats().get("doorbell_expired", 0) >= 1


def test_live_requires_flag_and_fresh_frames():
    assert fb._doorbell_live() is False                       # кадров не было
    fb._doorbell_up[0] = time.monotonic()
    assert fb._doorbell_live() is True
    with patch.object(config, "FLASHBLOCKS_DOORBELL", False):
        assert fb._doorbell_live() is False
    fb._doorbell_up[0] = time.monotonic() - 10.0             # поток замолчал → таймер, как было
    assert fb._doorbell_live() is False


def test_worker_wired_in_main():
    import inspect
    import main
    assert "flashblocks_doorbell" in inspect.getsource(main.start_workers)
