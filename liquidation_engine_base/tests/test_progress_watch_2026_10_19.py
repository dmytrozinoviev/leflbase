"""PW (19.10): сторож продвижения — путь, переставший двигаться, даёт тревогу в TG (18.10 discovery стоял 14 ч молча)."""
import pytest

import config
from services import progress_watch as pw


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    pw._last.clear()
    monkeypatch.setattr(pw, "_t_start", 1_000.0)
    monkeypatch.setattr(config, "PROGRESS_WATCH_GRACE_SEC", 300.0, raising=False)
    yield
    pw._last.clear()


def _mark_all(t):
    for n in pw._CHECKS:
        pw._last[n] = t


def test_all_moving_is_quiet():
    _mark_all(2_000.0)
    assert pw.stale(now=2_050.0) == []


def test_discovery_stalled_18_10_is_reported():
    _mark_all(2_000.0)
    pw._last["discovery"] = 2_000.0 - 700          # курсор не сдвигался 700 с при пороге 600
    hits = pw.stale(now=2_000.0)
    assert [h[0] for h in hits] == ["discovery"] and hits[0][1] == pytest.approx(700)


def test_required_path_never_marked_alerts_after_grace_optional_does_not():
    assert pw.stale(now=1_200.0) == []            # старт: в пределах grace
    names = {h[0] for h in pw.stale(now=1_000.0 + 700)}
    assert names == {"discovery", "oracle_logs", "attack_sweep"}   # flashblocks/moonwell могут быть выключены


def test_optional_path_alerts_once_it_has_moved():
    _mark_all(2_000.0)
    pw._last["flashblocks"] = 2_000.0 - 61
    assert [h[0] for h in pw.stale(now=2_000.0)] == ["flashblocks"]


def test_threshold_override_from_config(monkeypatch):
    monkeypatch.setattr(config, "PROGRESS_WATCH_DISCOVERY_SEC", 60.0, raising=False)
    _mark_all(2_070.0)
    pw._last["discovery"] = 2_000.0
    assert [h[0] for h in pw.stale(now=2_070.0)] == ["discovery"]


def _advance_others(clock, t):
    clock["t"] = t
    for n in pw._CHECKS:
        if n != "discovery":
            pw._last[n] = t


def test_watchdog_alerts_repeats_and_clears(monkeypatch):
    from core import kill_switch
    sent = []
    import tg.notifier as n
    monkeypatch.setattr(n, "send_direct", lambda text: sent.append(text))
    monkeypatch.setattr(config, "PROGRESS_WATCH_PERIOD_SEC", 5.0, raising=False)
    monkeypatch.setattr(config, "PROGRESS_WATCH_REPEAT_SEC", 1800.0, raising=False)
    clock = {"t": 5_000.0}
    monkeypatch.setattr(pw.time, "monotonic", lambda: clock["t"])
    _mark_all(5_000.0)
    pw._last["discovery"] = 5_000.0 - 900
    script = [lambda: None,                                         # тик 1: тревога
              lambda: clock.update(t=5_010.0),                      # тик 2: без повтора
              lambda: _advance_others(clock, 5_000.0 + 1_801),     # тик 3: повтор «всё ещё»
              lambda: (_mark_all(clock["t"]))]                     # тик 4: снова движется
    calls = {"i": 0}

    def _wait(_period):
        i = calls["i"]
        calls["i"] += 1
        if i >= len(script):
            return True
        script[i]()
        return False
    monkeypatch.setattr(kill_switch.KILL_EVENT, "wait", _wait)
    pw.watchdog()
    assert len(sent) == 3
    assert "discovery Morpho" in sent[0] and "стоит 15 мин" in sent[0]
    assert "(всё ещё)" in sent[1]
    assert "🟢" in sent[2] and "discovery" in sent[2]
