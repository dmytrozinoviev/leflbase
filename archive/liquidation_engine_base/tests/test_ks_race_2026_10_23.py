"""KS-RACE (23.10.2026) — пауза по потерям без перевыставления и гонки с конца прошлой паузы.

Было: при лоссе выше порога check() раз в 10 с ставил паузу заново (+45 мин и TG), а лосс — скользящие
24 ч → $5 проигранных гонок в крах = ~сутки простоя Morpho и алерт каждые 10 с.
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
    pauses = []
    monkeypatch.setattr(config, "KILL_SWITCH_LOSS_FIX", True)
    monkeypatch.setattr(config, "KILL_SWITCH_SPLIT_MW", True)
    monkeypatch.setattr(config, "KILL_SWITCH_RACE_PAUSE_MIN", 15.0)
    monkeypatch.setattr(config, "MAX_DAILY_RACE_LOSS_USD", 15.0)
    monkeypatch.setattr(config, "MOONWELL_MAX_DAILY_RACE_LOSS_USD", 5.0)
    monkeypatch.setattr(ks, "MAX_DAILY_LOSS_USD", 5.0)
    monkeypatch.setattr(config, "MOONWELL_MAX_DAILY_LOSS_USD", 5.0)
    monkeypatch.setattr(ks.db, "get_consecutive_reverts", lambda since=0.0, **kw: 0)
    monkeypatch.setattr(ks.db, "count_opportunities", lambda hours=24: 0)
    monkeypatch.setattr(ks.db, "insert_kill_switch", lambda r: pauses.append(r))
    s = ks.KillSwitch()
    s.pauses = pauses
    yield s
    ks.EXEC_PAUSED_UNTIL = 0.0
    ks.MW_PAUSED_UNTIL = 0.0


def _losses(monkeypatch, *, race_24h=0.0, race_since=0.0, mw_race_24h=0.0, mw_race_since=0.0):
    """Технический лосс 0; гонки — за 24 ч или с момента since (окно после прошлой паузы)."""
    def _get(exclude_categories=(), path=None, exclude_path=None, since=0.0):
        if exclude_categories == COMPETITOR:
            return 0.0
        if path == MW:
            return mw_race_since if since else mw_race_24h
        return race_since if since else race_24h
    monkeypatch.setattr(ks.db, "get_daily_loss_usd", _get)


def _recheck(s):
    s._last_check_ts = 0.0          # мимо 2-секундного кэша
    s.check()


def test_race_pause_is_not_reset_every_check(switch, monkeypatch):
    _losses(monkeypatch, race_24h=16.0)
    _recheck(switch)
    until = ks.EXEC_PAUSED_UNTIL
    assert until > time.time()
    _recheck(switch)
    _recheck(switch)
    assert ks.EXEC_PAUSED_UNTIL == until             # не продлевается
    assert len(switch.pauses) == 1                   # одна запись/один TG, а не каждые 10 с


def test_race_pause_uses_its_own_duration(switch, monkeypatch):
    _losses(monkeypatch, race_24h=16.0)
    t0 = time.time()
    _recheck(switch)
    assert 14 * 60 < ks.EXEC_PAUSED_UNTIL - t0 <= 15 * 60 + 1


def test_after_pause_races_counted_from_its_end(switch, monkeypatch):
    """Сутки простоя больше нет: после паузы считаются только новые гонки."""
    _losses(monkeypatch, race_24h=16.0, race_since=1.0)
    _recheck(switch)
    assert switch._race_since == ks.EXEC_PAUSED_UNTIL
    ks.EXEC_PAUSED_UNTIL = time.time() - 1           # пауза кончилась
    _recheck(switch)
    assert ks.EXEC_PAUSED_UNTIL < time.time()        # 24-ч лосс $16 уже не держит
    _losses(monkeypatch, race_24h=40.0, race_since=16.0)
    _recheck(switch)
    assert ks.EXEC_PAUSED_UNTIL > time.time()        # новые $16 сверх порога — снова перерыв
    assert len(switch.pauses) == 2


def test_morpho_cap_15_tolerates_what_used_to_pause(switch, monkeypatch):
    _losses(monkeypatch, race_24h=5.36)              # 30 дн гонок Morpho на 22.10 ($4.45 + $0.91)
    _recheck(switch)
    assert ks.EXEC_PAUSED_UNTIL < time.time()


def test_moonwell_race_window_and_duration(switch, monkeypatch):
    _losses(monkeypatch, mw_race_24h=6.0, mw_race_since=1.0)
    t0 = time.time()
    _recheck(switch)
    assert 14 * 60 < ks.MW_PAUSED_UNTIL - t0 <= 15 * 60 + 1
    assert ks.EXEC_PAUSED_UNTIL < time.time()        # Morpho не на паузе
    assert switch._mw_race_since == ks.MW_PAUSED_UNTIL
    ks.MW_PAUSED_UNTIL = time.time() - 1
    _recheck(switch)
    assert ks.MW_PAUSED_UNTIL < time.time()


def test_technical_pause_also_not_reset(switch, monkeypatch):
    monkeypatch.setattr(ks.db, "get_daily_loss_usd",
                        lambda exclude_categories=(), path=None, exclude_path=None, since=0.0:
                        0.0 if path == MW else 6.0)
    _recheck(switch)
    until = ks.EXEC_PAUSED_UNTIL
    _recheck(switch)
    assert ks.EXEC_PAUSED_UNTIL == until and len(switch.pauses) == 1


def test_flag_off_is_previous_behaviour(switch, monkeypatch):
    monkeypatch.setattr(config, "KILL_SWITCH_LOSS_FIX", False)
    _losses(monkeypatch, race_24h=16.0)
    t0 = time.time()
    _recheck(switch)
    _recheck(switch)
    assert len(switch.pauses) == 2                   # как было: перевыставляет
    assert ks.EXEC_PAUSED_UNTIL - t0 > 44 * 60       # и на 45 мин


def test_db_since_narrows_window(monkeypatch):
    import db.database as dbm
    seen = []

    class _C:
        def execute(self, q, p):
            seen.append(tuple(p))
            return type("R", (), {"fetchone": lambda _s: (0.0,)})()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(dbm, "get_connection", lambda: _C())
    dbm.get_daily_loss_usd()
    dbm.get_daily_loss_usd(since=time.time() - 60)
    dbm.get_daily_loss_usd(since=time.time() - 3 * 86400)   # старше суток — окно 24 ч
    assert seen[1][0] > seen[0][0]
    assert seen[2][0] == seen[0][0]
