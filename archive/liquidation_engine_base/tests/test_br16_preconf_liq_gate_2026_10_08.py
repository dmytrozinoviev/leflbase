"""
BR16 (каскад 08.10 15:23–16:02): 20 выстрелов снайпера по Morpho — все в MorphoSkipped.

  BR16a — лента флешблоков видела чужую ликвидацию 12 из 20 целей за 0.4–3 с до выстрела,
          а гейт этим сигналом не пользовался. Теперь заёмщик с preconf-ликвидацией
          в окне MORPHO_SKIP_PRECONF_LIQ_SEC не доходит до confirm/выстрела.
  BR16b — getLogs(pending) не видит хвост запечатанного блока (52341831: 10 ликвидаций,
          0 в ленте). При смене pending-блока дочитываются ликвидации предыдущих блоков.
"""

from __future__ import annotations

import asyncio
import time

import pytest

import config
import services.flashblocks_feed as fb
from cache import morpho_record_cache as _mrec
import workers.morpho_gate as mg
from tests.test_morpho_gate import (  # noqa: F401  (фикстуры и стенд гейта)
    _addr, _pos, _record, _run, _wire, adapter,
)


@pytest.fixture(autouse=True)
def _clean_fb():
    with fb._preconf_liq_lock:
        fb._preconf_liq.clear()
    with fb._seen_lock:
        fb._seen.clear()
    fb._watch_cache.clear()
    fb._catchup_last_blk = 0
    yield
    with fb._preconf_liq_lock:
        fb._preconf_liq.clear()


# ── BR16a ──────────────────────────────────────────────────────────────────────────
def test_preconf_liquidated_borrower_is_skipped(adapter, capsys):
    borrower = _addr(0xb16a)
    _mrec.put(borrower, _record(base_debt_tokens=2600.0, borrow_raw=2600 * 10 ** 6))
    fb._record_preconf_liq(borrower, "morpho")
    assert _run(adapter, borrower, _pos()) is False
    out = capsys.readouterr().out
    assert "preconf_liquidated" in out
    assert "[DRY_RUN] FIRE morpho" not in out


def test_old_preconf_sighting_does_not_block(adapter, monkeypatch, capsys):
    borrower = _addr(0xb16b)
    _mrec.put(borrower, _record(base_debt_tokens=2600.0, borrow_raw=2600 * 10 ** 6))
    with fb._preconf_liq_lock:
        fb._preconf_liq[borrower.lower()] = (time.time() - 20.0, "morpho")
    monkeypatch.setattr(config, "MORPHO_SKIP_PRECONF_LIQ_SEC", 12.0, raising=False)
    assert _run(adapter, borrower, _pos()) is True
    assert "[DRY_RUN] FIRE morpho" in capsys.readouterr().out


def test_flag_off_keeps_old_behaviour(adapter, monkeypatch, capsys):
    borrower = _addr(0xb16c)
    _mrec.put(borrower, _record(base_debt_tokens=2600.0, borrow_raw=2600 * 10 ** 6))
    fb._record_preconf_liq(borrower, "morpho")
    monkeypatch.setattr(config, "MORPHO_SKIP_PRECONF_LIQ_SEC", 0.0, raising=False)
    assert _run(adapter, borrower, _pos()) is True


def test_preconf_liquidated_age_case_insensitive():
    b = "0x" + "aB" * 20
    assert fb.preconf_liquidated_age(b) is None
    fb._record_preconf_liq(b, "morpho")
    age = fb.preconf_liquidated_age(b.upper().replace("0X", "0x"))
    assert age is not None and 0.0 <= age < 1.0


# ── BR16b ──────────────────────────────────────────────────────────────────────────
def _liq_log(borrower: str, blk: int, tx: str) -> dict:
    return {
        "address": "0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb",
        "blockNumber": hex(blk),
        "transactionHash": tx,
        "topics": [fb._T_MORPHO_LIQ, "0x" + "11" * 32, "0x" + "00" * 12 + "22" * 20,
                   "0x" + "00" * 12 + borrower[2:].lower()],
        "data": "0x",
    }


def test_catchup_reads_sealed_tail_on_block_change(monkeypatch):
    missed = "0x" + "c3" * 20
    calls = []

    def fake_rpc(session, method, params):
        q = params[0]
        calls.append((q["fromBlock"], q["toBlock"]))
        if q["fromBlock"] == "pending":
            return [_liq_log("0x" + "d4" * 20, 101 if len(calls) >= 2 else 100,
                             "0x" + f"{len(calls):064x}")]
        return [_liq_log(missed, 100, "0x" + "ee" * 32)]

    monkeypatch.setattr(fb, "_rpc", fake_rpc)
    monkeypatch.setattr(fb, "_check_own_tx", lambda s: None)
    fb._poll_once(None, {})            # pending=100 → курсор, догонять нечего
    assert fb.preconf_liquidated_age(missed) is None
    fb._poll_once(None, {})            # pending=101 → дочитать 100..100
    assert (hex(100), hex(100)) in calls
    assert fb.preconf_liquidated_age(missed) is not None


def test_catchup_range_is_capped(monkeypatch):
    calls = []

    def fake_rpc(session, method, params):
        calls.append((params[0]["fromBlock"], params[0]["toBlock"]))
        return []

    monkeypatch.setattr(fb, "_rpc", fake_rpc)
    fb._catchup_last_blk = 100
    fb._catchup_liquidations(None, {}, 200)
    assert calls == [(hex(200 - fb._CATCHUP_MAX_BLOCKS), hex(199))]


# ── BR16c: перепроверка перед захватом/nonce/подписью ──────────────────────────────
class _SightDuringConfirm:
    """Confirm, во время которого лента замечает чужую ликвидацию (как 08.10 16:02)."""
    def __init__(self, borrower):
        self._b = borrower

    def confirm_liquidatable(self, borrower, record, block_tag=None):
        fb._record_preconf_liq(self._b, "morpho")
        from tests.test_morpho_gate import ORACLE_PRICE_3000
        return (True, ORACLE_PRICE_3000)


def test_recheck_catches_sighting_during_confirm(adapter, monkeypatch, capsys):
    borrower = _addr(0xb16d)
    _mrec.put(borrower, _record(base_debt_tokens=2600.0, borrow_raw=2600 * 10 ** 6))
    nonces = []
    monkeypatch.setattr(mg._op_pool, "allocate_nonce_for", lambda op: nonces.append(1) or 0)
    monkeypatch.setattr(mg, "_get_confirm_fetchers",
                        lambda: [("fake", _SightDuringConfirm(borrower), None)])
    assert _run(adapter, borrower, _pos()) is False
    out = capsys.readouterr().out
    assert "(pre_sign)" in out
    assert "[DRY_RUN] FIRE morpho" not in out
    assert nonces == []          # отказ ДО выделения nonce — откатывать нечего


def test_recheck_flag_off(adapter, monkeypatch):
    borrower = _addr(0xb16e)
    _mrec.put(borrower, _record(base_debt_tokens=2600.0, borrow_raw=2600 * 10 ** 6))
    monkeypatch.setattr(config, "MORPHO_PRECONF_LIQ_RECHECK", False, raising=False)
    monkeypatch.setattr(mg, "_get_confirm_fetchers",
                        lambda: [("fake", _SightDuringConfirm(borrower), None)])
    assert _run(adapter, borrower, _pos()) is True
