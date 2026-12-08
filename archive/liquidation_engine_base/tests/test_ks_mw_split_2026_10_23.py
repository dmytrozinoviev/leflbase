"""KS-MW (23.10.2026) — у Moonwell свой kill switch.

22.10 20:59 залп пыли Moonwell (14 × MoonwellSkipped(4) deadline passed) дал «14 consecutive
reverts» → SOFT PAUSE 5 мин всего движка: Morpho тоже стоял. Теперь счётчики считаются по
executions.path раздельно, пауза Moonwell — MW_PAUSED_UNTIL, прочих путей — EXEC_PAUSED_UNTIL.
"""

from __future__ import annotations

import time

import pytest

import config
import core.kill_switch as ks
from core.execution_paths import EXEC_PATH_PROTOCOL_MOONWELL as MW

COMPETITOR = ("not_liquidatable", "competitor")


@pytest.fixture
def switch(monkeypatch):
    ks.EXEC_PAUSED_UNTIL = 0.0
    ks.MW_PAUSED_UNTIL = 0.0
    ks.KILL_EVENT.clear()
    monkeypatch.setattr(config, "KILL_SWITCH_SPLIT_MW", True)
    monkeypatch.setattr(ks.db, "count_opportunities", lambda hours=24: 0)
    monkeypatch.setattr(ks.db, "insert_kill_switch", lambda *a, **k: None)
    yield ks.KillSwitch()
    ks.EXEC_PAUSED_UNTIL = 0.0
    ks.MW_PAUSED_UNTIL = 0.0


def _db(monkeypatch, *, mw_reverts=0, other_reverts=0, mw_loss=(0.0, 0.0), other_loss=(0.0, 0.0)):
    """Подмена БД, различающая пути: (technical, total) для Moonwell и для прочих."""
    calls = []

    def _rev(since=0.0, path=None, exclude_path=None):
        calls.append(("rev", path, exclude_path))
        if path == MW:
            return mw_reverts
        assert exclude_path == MW, "без фильтра пути счётчик снова общий"
        return other_reverts

    def _loss(exclude_categories=(), path=None, exclude_path=None):
        calls.append(("loss", path, exclude_path))
        tech, total = mw_loss if path == MW else other_loss
        assert path == MW or exclude_path == MW
        return tech if exclude_categories == COMPETITOR else total

    monkeypatch.setattr(ks.db, "get_consecutive_reverts", _rev)
    monkeypatch.setattr(ks.db, "get_daily_loss_usd", _loss)
    return calls


def _main_paused():
    return ks.EXEC_PAUSED_UNTIL > time.time()


def test_moonwell_revert_streak_pauses_only_moonwell(switch, monkeypatch):
    """Сценарий 22.10 20:59: 14 ревертов Moonwell — Morpho не на паузе."""
    _db(monkeypatch, mw_reverts=14, other_reverts=0)
    switch.check()
    assert ks.mw_paused()
    assert not _main_paused()


def test_morpho_streak_does_not_pause_moonwell(switch, monkeypatch):
    _db(monkeypatch, mw_reverts=0, other_reverts=config.MAX_CONSECUTIVE_REVERTS)
    switch.check()
    assert _main_paused()
    assert not ks.mw_paused()


def test_moonwell_has_own_thresholds(switch, monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_MAX_CONSECUTIVE_REVERTS", 30)
    _db(monkeypatch, mw_reverts=14)
    switch.check()
    assert not ks.mw_paused()


def test_moonwell_race_loss_pauses_only_moonwell(switch, monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_MAX_DAILY_RACE_LOSS_USD", 5.0)
    monkeypatch.setattr(config, "MAX_DAILY_RACE_LOSS_USD", 5.0)
    _db(monkeypatch, mw_loss=(0.0, 6.0), other_loss=(0.0, 1.0))
    switch.check()
    assert ks.mw_paused()
    assert not _main_paused()


def test_moonwell_technical_loss_pauses_only_moonwell(switch, monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_MAX_DAILY_LOSS_USD", 5.0)
    _db(monkeypatch, mw_loss=(6.0, 6.0))
    switch.check()
    assert ks.mw_paused()
    assert not _main_paused()


def test_moonwell_not_rechecked_while_paused(switch, monkeypatch):
    """Пока пауза Moonwell идёт — без повторных пауз/TG каждые 10 с."""
    calls = _db(monkeypatch, mw_reverts=14)
    ks.MW_PAUSED_UNTIL = time.time() + 60
    switch.check()
    assert not any(c[1] == MW for c in calls)


def test_flag_off_restores_shared_switch(switch, monkeypatch):
    """KILL_SWITCH_SPLIT_MW=0: один счётчик без фильтра пути, пауза Moonwell = общая."""
    monkeypatch.setattr(config, "KILL_SWITCH_SPLIT_MW", False)
    seen = []

    def _rev(since=0.0, **kw):
        seen.append(kw)
        return 14

    monkeypatch.setattr(ks.db, "get_consecutive_reverts", _rev)
    monkeypatch.setattr(ks.db, "get_daily_loss_usd", lambda exclude_categories=(), **kw: 0.0)
    switch.check()
    assert seen == [{}]
    assert _main_paused()
    assert ks.mw_paused()                       # Moonwell смотрит общую паузу
    assert ks.MW_PAUSED_UNTIL == 0.0


def test_db_filters_by_path(monkeypatch):
    import db.database as dbm
    seen = []

    class _C:
        def execute(self, q, p):
            seen.append((q, tuple(p)))
            return type("R", (), {"fetchall": lambda _s: [], "fetchone": lambda _s: (0.0,)})()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(dbm, "get_connection", lambda: _C())
    dbm.get_consecutive_reverts(0.0, path=MW)
    dbm.get_daily_loss_usd(exclude_categories=COMPETITOR, exclude_path=MW)
    dbm.get_daily_loss_usd()
    assert "path = ?" in seen[0][0] and seen[0][1][-1] == MW
    assert "path <> ?" in seen[1][0] and seen[1][1][-1] == MW
    assert "path" not in seen[2][0]
