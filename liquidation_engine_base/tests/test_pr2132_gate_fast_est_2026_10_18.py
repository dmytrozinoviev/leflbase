"""
PR2132-B (пролив 17.10 21:38) — оценка гейта Morpho вне цикла событий.

Раунд cbXRP 32 цели: план v5 на снимке строился в цикле событий для каждой цели на каждом
проходе, ДО проверки «чужая ликвидация уже во флешблоке» → LOOP_STALL 0.3–1 с, гейт дошёл до
целей бэкранеров через 1.6–6.2 с после их ликвидации. MORPHO_GATE_FAST_EST=1: preconf_liquidated —
до оценки; оценка — в пуле morpho_est с кэшем; план на подтверждённом состоянии — там же.
"""

from __future__ import annotations

import threading

import pytest

import config
import services.flashblocks_feed as fb
from cache import morpho_record_cache as _mrec
import workers.morpho_gate as mg
from tests.test_morpho_gate import (  # noqa: F401  (фикстуры и стенд гейта)
    ORACLE_PRICE_3000, _FakeConfirm, _addr, _pos, _record, _run, _wire, adapter,
)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    # PLE (08.11): ранний выход гейта — свой тест (test_pf_ple_round_lag); здесь — стадии pre_confirm/pre_sign
    monkeypatch.setattr(config, "MORPHO_PRECONF_EARLY_SKIP", False, raising=False)
    with fb._preconf_liq_lock:
        fb._preconf_liq.clear()
    mg._est_cache.clear()
    yield
    with fb._preconf_liq_lock:
        fb._preconf_liq.clear()
    mg._est_cache.clear()


def _count_estimates(monkeypatch):
    calls = []
    orig = mg._estimate_profit_usd

    def est(adapter, record, plan=None):
        calls.append((threading.current_thread().name, plan is not None))
        return orig(adapter, record, plan)
    monkeypatch.setattr(mg, "_estimate_profit_usd", est)
    return calls


def test_preconf_liquidated_skips_before_any_plan(adapter, monkeypatch, capsys):
    monkeypatch.setattr(config, "MORPHO_GATE_FAST_EST", True, raising=False)
    calls = _count_estimates(monkeypatch)
    borrower = _addr(0x2132a)
    _mrec.put(borrower, _record(base_debt_tokens=2600.0, borrow_raw=2600 * 10 ** 6))
    fb._record_preconf_liq(borrower, "morpho")
    assert _run(adapter, borrower, _pos()) is False
    assert calls == []                                       # план v5 не строился вовсе
    assert "est=n/a" in capsys.readouterr().out


def test_flag_off_estimates_first_as_before(adapter, monkeypatch):
    monkeypatch.setattr(config, "MORPHO_GATE_FAST_EST", False, raising=False)
    calls = _count_estimates(monkeypatch)
    borrower = _addr(0x2132b)
    _mrec.put(borrower, _record(base_debt_tokens=2600.0, borrow_raw=2600 * 10 ** 6))
    fb._record_preconf_liq(borrower, "morpho")
    assert _run(adapter, borrower, _pos()) is False
    assert len(calls) == 1 and not calls[0][0].startswith("morpho_est")


def test_fast_fires_with_estimates_off_the_loop(adapter, monkeypatch, capsys):
    monkeypatch.setattr(config, "MORPHO_GATE_FAST_EST", True, raising=False)
    calls = _count_estimates(monkeypatch)
    borrower = _addr(0x2132c)
    _mrec.put(borrower, _record(base_debt_tokens=2600.0, borrow_raw=2600 * 10 ** 6))
    fresh = {"oracle_price": ORACLE_PRICE_3000, "collateral_raw": 10 ** 18, "borrow_raw": 2600 * 10 ** 6}
    monkeypatch.setattr(mg, "_get_confirm_fetchers",
                        lambda: [("fake", _FakeConfirm(True, fresh["oracle_price"], fresh), None)])
    assert _run(adapter, borrower, _pos()) is True
    assert "[DRY_RUN] FIRE morpho" in capsys.readouterr().out
    assert calls and all(name.startswith("morpho_est") for name, _ in calls)
    assert any(p for _, p in calls)                          # план на подтверждённом состоянии — тоже в пуле


def test_snapshot_estimate_is_cached_while_position_unchanged(adapter, monkeypatch):
    monkeypatch.setattr(config, "MORPHO_GATE_FAST_EST", True, raising=False)
    calls = _count_estimates(monkeypatch)
    borrower = _addr(0x2132d)
    rec = _record(base_debt_tokens=2600.0, borrow_raw=2600 * 10 ** 6)
    _mrec.put(borrower, rec)
    _run(adapter, borrower, _pos())
    snap = sum(1 for _, p in calls if not p)
    _run(adapter, borrower, _pos())
    assert sum(1 for _, p in calls if not p) == snap        # второй проход — из кэша


def test_cache_invalidated_when_position_changes(adapter, monkeypatch):
    monkeypatch.setattr(config, "MORPHO_GATE_FAST_EST", True, raising=False)
    calls = _count_estimates(monkeypatch)
    borrower = _addr(0x2132e)
    _mrec.put(borrower, _record(base_debt_tokens=2600.0, borrow_raw=2600 * 10 ** 6))
    _run(adapter, borrower, _pos())
    snap = sum(1 for _, p in calls if not p)
    _mrec.put(borrower, _record(base_debt_tokens=2700.0, borrow_raw=2700 * 10 ** 6))
    _run(adapter, borrower, _pos())
    assert sum(1 for _, p in calls if not p) == snap + 1


def test_est_stats_line_in_both_states(adapter, monkeypatch, capsys):
    for flag in (True, False):
        monkeypatch.setattr(config, "MORPHO_GATE_FAST_EST", flag, raising=False)
        mg._est_stats["last"] = 0.0
        borrower = _addr(0x2132f + int(flag))
        _mrec.put(borrower, _record(base_debt_tokens=2600.0, borrow_raw=2600 * 10 ** 6))
        _run(adapter, borrower, _pos())
        out = capsys.readouterr().out
        assert "est_stats 60s" in out and f"fast={'on' if flag else 'off'}" in out
