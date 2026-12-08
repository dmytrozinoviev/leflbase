"""С4c (31.10): morpho_gate и телеметрия после Denim (05.11 18:00 UTC, флешблоков нет).

- «зависимая» ставка (встать позади разлока Atlas в одном батче) после метки невозможна — разлок виден
  только в запечатанном блоке → гонка без потолка 0.9× ставки Atlas;
- confirm: preconf-голова `pending` после метки не опрашивается (`pending` = `latest`, узел может исчезнуть);
- `[DENIM] transmit_block / unlock_block` — замена кадровых строк звонка.
"""
from __future__ import annotations

import time
from unittest.mock import patch

import pytest

import config
import services.denim_feed as dn
import services.flashblocks_feed as fb
import workers.morpho_gate as mg
from cache import price_cache as pc
from services import base_time as bt

T = 1793901600
_AGG = "0x" + "ab" * 20
REC = {"collateral_symbol": "WETH", "debt_symbol": "USDC"}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(config, "DENIM_ACTIVATION_TS", T, raising=False)
    monkeypatch.setattr(config, "SVR_AFFECTED_ASSETS", frozenset({"WETH"}), raising=False)
    bt.reset()
    with pc._applied_oracle_lock:
        pc._svr_unlock_landed.clear()
        pc._svr_unlock.clear()
    yield
    with pc._applied_oracle_lock:
        pc._svr_unlock_landed.clear()
        pc._svr_unlock.clear()
    bt.reset()


def _confirm_denim():
    """С4d: Denim включает цепь, не часы — переходный шаг 1 с у первого блока (mainnet)."""
    nd = bt.denim_block()
    bt.observe_head(nd - 1, bt.ts_ms(nd - 1))
    assert bt.observe_head(nd, bt.ts_ms(nd - 1) + 1000) == "confirmed"


# ── ставка после разлока ────────────────────────────────────────────────────

def test_unlock_before_denim_is_dependent_after_is_race():
    now = T - 10.0
    pc.mark_svr_unlock("WETH", now, 27_000_000)
    race, cap, label = mg._tip_mode(REC, now)
    assert race is False and cap == int(27_000_000 * config.GAS_TIP_DEPENDENT_FRACTION) and "dependent" in label
    now = T + 10.0
    pc.mark_svr_unlock("WETH", now, 27_000_000)
    race, cap, label = mg._tip_mode(REC, now)          # С4d: метка прошла, цепь не подтвердила — по-старому
    assert race is False and "dependent" in label
    _confirm_denim()
    race, cap, label = mg._tip_mode(REC, now)
    assert race is True and cap is None and "Denim" in label


def test_after_denim_old_unlock_and_no_unlock_are_plain_race():
    _confirm_denim()
    now = T + 100.0
    assert mg._tip_mode(REC, now) == (True, None, "race")
    pc.mark_svr_unlock("WETH", now - 30.0, 27_000_000)            # давний разлок — обычная гонка
    assert mg._tip_mode(REC, now) == (True, None, "race")


# ── confirm без preconf-головы ──────────────────────────────────────────────

class _Node:
    def __init__(self, name, verdict=True):
        self.name, self.verdict, self.calls = name, verdict, 0

    def confirm_liquidatable(self, borrower, record, block_tag=None):
        self.calls += 1
        return (self.verdict, 1, {"hf": 0.99, "oracle_price": 1})


def _chain(monkeypatch, pre, rest):
    monkeypatch.setattr(mg, "_get_confirm_fetchers",
                        lambda: [(pre.name, pre, "pending")] + [(n.name, n, None) for n in rest])
    monkeypatch.setattr(mg, "_reserved_names", set())
    monkeypatch.setattr(mg, "_CONFIRM_MAX_ENDPOINTS", 2)
    monkeypatch.setattr(mg, "_shadow_submit", lambda fn: fn(), raising=False)
    monkeypatch.setattr(config, "MORPHO_CONFIRM_FRESH_GUARD", False, raising=False)
    monkeypatch.setattr(config, "MORPHO_CONFIRM_NEG_CONFIRM", False, raising=False)
    monkeypatch.setattr(mg, "_preconf_cb_open", lambda: False)
    mg._preconf_rr[0] = 0
    mg._rest_rr[0] = 0


def test_preconf_head_asked_before_denim(monkeypatch):
    pre, pn = _Node("preconf"), _Node("publicnode")
    _chain(monkeypatch, pre, [pn])
    monkeypatch.setattr(config, "DENIM_ACTIVATION_TS", int(time.time()) + 3600)
    v, _p, _s, src = mg._confirm_sync("0xf1BC87Ff", {})
    assert v is True and src == "preconf@pending" and pre.calls == 1 and pn.calls == 0


def test_preconf_head_skipped_after_denim(monkeypatch):
    pre, pn = _Node("preconf"), _Node("publicnode")
    _chain(monkeypatch, pre, [pn])
    monkeypatch.setattr(config, "DENIM_ACTIVATION_TS", int(time.time()) - 1)
    v, _p, _s, src = mg._confirm_sync("0xf1BC87Ff", {})              # С4d: часы не включают
    assert v is True and src == "preconf@pending" and pre.calls == 1
    _confirm_denim()
    v, _p, _s, src = mg._confirm_sync("0xf1BC87Ff", {})
    assert v is True and src == "publicnode" and pre.calls == 1


# ── телеметрия блока ────────────────────────────────────────────────────────

def _log(topic0, blk, tx="0x" + "aa" * 32):
    return {"address": _AGG, "topics": [topic0, "0x" + "00" * 32, "0x" + "00" * 32],
            "blockNumber": hex(blk), "logIndex": "0x0", "transactionHash": tx, "data": "0x"}


def test_block_lines_for_our_feeds_only(capsys):
    dn._state["active"] = True
    n0 = bt.denim_block() + 10                                  # timestampMs = …601.000 + 2.0 с
    t_recv = (bt.ts_ms(n0) - 25) / 1000.0
    try:
        with patch.object(fb, "_handle_answer_updated", lambda log, m: None), \
                patch.object(fb, "_handle_secondary_round", lambda log, m: None), \
                patch.object(fb, "_block_is_stale", lambda b: False), \
                patch.object(dn, "get_aggregator_map", lambda: {_AGG: "WETH"}):
            dn._dispatch([_log(fb._T_ANSWER_UPDATED, n0), _log(fb._T_SECONDARY_ROUND, n0, "0x" + "bb" * 32)],
                         t_recv)
            out = capsys.readouterr().out
            assert f"[DENIM] transmit_block WETH blk={n0} recv=-25ms" in out
            assert f"[DENIM] unlock_block WETH blk={n0} recv=-25ms" in out
        with patch.object(fb, "_handle_answer_updated", lambda log, m: None), \
                patch.object(fb, "_block_is_stale", lambda b: False), \
                patch.object(dn, "get_aggregator_map", lambda: {}):
            dn._dispatch([_log(fb._T_ANSWER_UPDATED, n0 + 1)], t_recv)
            assert "transmit_block" not in capsys.readouterr().out
    finally:
        dn._state["active"] = False
