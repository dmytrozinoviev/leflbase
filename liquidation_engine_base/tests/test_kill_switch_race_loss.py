"""Readiness №4 (fixplan 2026-08-14) — у проигранных гонок появился свой потолок.

FIX-2.5 вывел not_liquidatable/competitor из триггера daily-loss СОЗНАТЕЛЬНО и правильно —
для Arbitrum, где реверт гонки стоил ≈$0.05. Под C1 ставка привязана к призу: реверт,
дошедший до MORPHO.liquidate, сжигает 200–400k газа по tip'у, посчитанному от приза, —
$30–60 за гонку. При этом он невидим обоим прежним триггерам: из технического лосса
исключён, а в consecutive-счётчик после D1 не попадает. Здесь закреплено, что смысл
FIX-2.5 сохранён (гонки не глушат бот на обычных потерях), но потолок теперь есть.
"""

from __future__ import annotations

import pytest

import config
import core.kill_switch as ks


@pytest.fixture
def switch(monkeypatch):
    ks.EXEC_PAUSED_UNTIL = 0.0
    ks.MW_PAUSED_UNTIL = 0.0
    ks.KILL_EVENT.clear()
    s = ks.KillSwitch()
    monkeypatch.setattr(ks.db, "get_consecutive_reverts", lambda since=0, **kw: 0)
    monkeypatch.setattr(ks.db, "count_opportunities", lambda hours=24: 0)
    monkeypatch.setattr(ks.db, "insert_kill_switch", lambda *a, **k: None)
    return s


def _losses(monkeypatch, *, technical: float, total: float):
    def _get(exclude_categories: tuple = (), **kw):   # KS-MW: path / exclude_path
        return technical if exclude_categories else total
    monkeypatch.setattr(ks.db, "get_daily_loss_usd", _get)


def _paused() -> bool:
    import time
    return ks.EXEC_PAUSED_UNTIL > time.time()


def test_race_loss_above_the_cap_soft_pauses(switch, monkeypatch):
    monkeypatch.setattr(config, "MAX_DAILY_RACE_LOSS_USD", 300.0)
    # 20 проигранных гонок по $50 — ровно сценарий пункта: технический лосс нулевой.
    _losses(monkeypatch, technical=0.0, total=1000.0)
    triggered, _ = switch.check()
    assert triggered is False        # soft pause, не hard stop
    assert _paused()


def test_ordinary_race_losses_do_not_pause(switch, monkeypatch):
    """Смысл FIX-2.5 сохранён: под потолком гонки по-прежнему не глушат бот."""
    monkeypatch.setattr(config, "MAX_DAILY_RACE_LOSS_USD", 300.0)
    _losses(monkeypatch, technical=10.0, total=120.0)
    switch.check()
    assert not _paused()


def test_cap_zero_restores_the_previous_behaviour(switch, monkeypatch):
    """Откат одной env-переменной: 0 = только лог, как было до фикса."""
    monkeypatch.setattr(config, "MAX_DAILY_RACE_LOSS_USD", 0.0)
    _losses(monkeypatch, technical=0.0, total=100_000.0)
    switch.check()
    assert not _paused()


def test_technical_loss_still_pauses_on_its_own_threshold(switch, monkeypatch):
    """Триггер #2 не тронут: технический лосс держит СВОЙ порог."""
    monkeypatch.setattr(config, "MAX_DAILY_RACE_LOSS_USD", 0.0)
    _losses(monkeypatch, technical=config.MAX_DAILY_LOSS_USD + 1.0,
            total=config.MAX_DAILY_LOSS_USD + 1.0)
    switch.check()
    assert _paused()


def test_race_cap_does_not_count_technical_loss_twice(switch, monkeypatch):
    """race = total − technical. Технический лосс сам по себе не должен пробивать
    race-потолок (иначе один и тот же газ штрафуется дважды)."""
    monkeypatch.setattr(config, "MAX_DAILY_RACE_LOSS_USD", 100.0)
    monkeypatch.setattr(ks, "MAX_DAILY_LOSS_USD", 500.0)
    # Весь лосс технический и ниже своего порога, гонок нет → пауз быть не должно.
    _losses(monkeypatch, technical=400.0, total=400.0)
    switch.check()
    assert not _paused()
