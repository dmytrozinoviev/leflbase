"""
MR / LF (02.11 17:47, JitoSOL round 5596, блок 53426141).

  MR — 12 выстрелов разлока на одной полосе 0x1C137093 подряд по nonce 219–230 (дорогие — младшими).
       Atlas ликвидировал 8 дорогих в metacall (idx 113); 4 хвоста ($1.9) на nonce 227–230 могли лечь
       только за 8 пустыми → флешблок 6 (idx 244–247), 0xa8458A69 взял их в 5-м (idx 162, tip 0.001).
       Заёмщики Atlas лежат в calldata metacall (бэктест 3 сут: 81/81, FP 2) → на разлоке цели НЕ из
       calldata переподписываются на младшие nonce полосы и уходят первыми; цели из calldata — на
       старшие, в путь отката (снять с вершины / дозаполнить).
  LF — svr_shot.oracle_feeds (кэш неизменяемых фидов) читается в loop без _lock: 926 мс loop стоял на
       замке, пока потоки подготовки подписывали выстрелы раунда.
"""
import threading
import time

import pytest
from eth_account import Account

import config
import services.flashblocks_feed as fb
from cache import operator_pool as op_pool
from workers import svr_shot
from tests.test_br20_unlock_transmit_shot_2026_10_13 import _br20, _signed  # noqa: F401
from tests.test_b4b_svr_shot_live_2026_09_28 import _env  # noqa: F401

BIG = "0x" + "b1" * 20
MID = "0x" + "c2" * 20
TAIL = "0x" + "d3" * 20


@pytest.fixture(autouse=True)
def _clean_meta():
    with fb._meta_lock:
        fb._meta_bodies.clear()
    yield
    with fb._meta_lock:
        fb._meta_bodies.clear()


def _nonce_of(raw: bytes) -> int:
    from eth_account.typed_transactions import TypedTransaction
    from hexbytes import HexBytes
    return TypedTransaction.from_bytes(HexBytes(raw)).as_dict()["nonce"]


def _three(monkeypatch, _env):
    ents, op, now = _signed(monkeypatch, _env, borrowers=(BIG, MID, TAIL))
    by = {e["borrower"]: e for e in ents}
    assert [by[b]["nonce"] for b in (BIG, MID, TAIL)] == [11, 12, 13]
    return by, op


def test_tail_not_in_metacall_moves_to_lowest_nonce(monkeypatch, _env, capsys):
    by, op = _three(monkeypatch, _env)
    old_hash = by[TAIL]["tx_hash"]
    fb.note_metacall("deadbeef" + BIG[2:] + "00" * 12 + MID[2:] + "ff")
    go = svr_shot.on_unlock("cbXRP", 684, "preconf")
    tail = by[TAIL]
    assert go == [tail] and tail["go"]
    assert tail["nonce"] == 11 and _nonce_of(tail["raw_tx"]) == 11 and tail["tx_hash"] != old_hash
    # мёртвые — на 12/13 и сняты с вершины полосы сверху вниз
    assert by[MID]["nonce"] == 13 and by[BIG]["nonce"] == 12
    assert by[BIG]["status"] == by[MID]["status"] == "atlas_took"
    assert op_pool.get_nonce_for_address(op.address) == 12
    out = capsys.readouterr().out
    assert "[SVR_SHOT] meta_reorder live=1 dead=2 moved=3" in out


def test_no_metacall_seen_keeps_signed_order(monkeypatch, _env):
    by, op = _three(monkeypatch, _env)
    go = svr_shot.on_unlock("cbXRP", 684, "sealed")
    assert [e["borrower"] for e in go] == [BIG, MID, TAIL]
    assert [by[b]["nonce"] for b in (BIG, MID, TAIL)] == [11, 12, 13]


def test_flag_off_keeps_signed_order(monkeypatch, _env):
    monkeypatch.setattr(config, "SVR_SHOT_META_REORDER", False, raising=False)
    by, op = _three(monkeypatch, _env)
    fb.note_metacall(BIG[2:] + MID[2:])
    go = svr_shot.on_unlock("cbXRP", 684, "preconf")
    assert [e["borrower"] for e in go] == [BIG, MID, TAIL]
    assert by[TAIL]["nonce"] == 13


def test_all_live_already_in_order_is_untouched(monkeypatch, _env):
    """Мёртвый уже на старшем nonce — переподписывать нечего."""
    by, op = _three(monkeypatch, _env)
    h = {b: by[b]["tx_hash"] for b in (BIG, MID)}
    fb.note_metacall(TAIL[2:])
    go = svr_shot.on_unlock("cbXRP", 684, "preconf")
    assert [e["borrower"] for e in go] == [BIG, MID]
    assert {b: by[b]["tx_hash"] for b in (BIG, MID)} == h
    assert by[TAIL]["status"] == "atlas_took" and op_pool.get_nonce_for_address(op.address) == 13


def test_in_recent_metacall_ttl(monkeypatch):
    assert fb.in_recent_metacall(BIG) is None
    fb.note_metacall("aa" + BIG[2:].upper().lower() + "bb")
    assert fb.in_recent_metacall(BIG.upper().replace("0X", "0x")) is True
    assert fb.in_recent_metacall(TAIL) is False
    real = time.monotonic
    monkeypatch.setattr(fb.time, "monotonic", lambda: real() + fb._META_TTL + 1)
    assert fb.in_recent_metacall(BIG) is None


def test_doorbell_unlock_registers_metacall_before_scheduler(monkeypatch):
    """Порядок важен: on_preconf_unlock → svr_shot.on_unlock читает реестр сразу."""
    seen = []
    from workers import svr_apply_scheduler as sched
    monkeypatch.setattr(sched, "on_preconf_unlock",
                        lambda asset, blk, h: seen.append(fb.in_recent_metacall(BIG)))
    monkeypatch.setattr(fb, "_mw_dual_unlock", lambda agg, blk: None)
    monkeypatch.setattr(fb, "_fx_transmit", lambda *a, **k: None)
    monkeypatch.setattr(fb, "_block_is_stale", lambda blk: False)
    agg = "0x" + "a9" * 20
    monkeypatch.setattr(config, "DUAL_AGGREGATOR_ASSETS", ("SOL",), raising=False)
    body = bytes.fromhex(fb._METACALL_SEL + "00" * 12 + agg[2:] + "00" * 12 + BIG[2:])
    monkeypatch.setattr(fb, "_raw_tx_to_input", lambda raw: ("0x583dcfef", body))
    assert fb._doorbell_unlock("0x02" + "11" * 40, 100, {agg: "SOL"}) == 1
    assert seen == [True]


def test_oracle_feeds_cached_read_does_not_wait_for_lock():
    key = "0x" + "0e" * 20
    svr_shot._oracle_feeds[key] = (("0x" + "f1" * 20, 1),)
    got = []
    with svr_shot._lock:                  # замок держит подготовка раунда
        t = threading.Thread(target=lambda: got.append(svr_shot.oracle_feeds(key, fetch=False)))
        t.start()
        t.join(timeout=1.0)
    assert got == [(("0x" + "f1" * 20, 1),)]
    svr_shot._oracle_feeds.pop(key, None)
