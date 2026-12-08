"""PSW2 (06.11): профит owner → полосы сразу после взятия (не cron раз в 6 ч)."""
import threading

import config
from services import owner_sweep_trigger as ost


def test_disabled_in_tests_by_default():
    assert config.SWEEP_ON_PROFIT is False            # conftest: настоящий .env, перевод не запускать
    assert ost.enabled() is False


def test_kick_runs_sweep_once_for_burst(monkeypatch):
    monkeypatch.setattr(config, "SWEEP_ON_PROFIT", True, raising=False)
    monkeypatch.setattr(config, "SNIPER_DRY_RUN", False, raising=False)
    monkeypatch.setattr(config, "SWEEP_KICK_DELAY_SEC", 0.2, raising=False)
    runs, done = [], threading.Event()
    monkeypatch.setattr(ost, "_run_once", lambda: (runs.append(1), done.set(), 0)[-1])
    monkeypatch.setattr(ost, "_started", [False])
    monkeypatch.setattr(ost, "_ev", threading.Event())
    ost.kick("V6 cbXRP 2301 $65.28")
    ost.kick("V6 cbXRP 2301 вторая пачка")            # то же окно — один запуск
    assert done.wait(3)
    import time
    time.sleep(0.4)
    assert runs == [1]


def test_cmd_uses_engine_env_and_go():
    cmd = ost._cmd()
    assert cmd[1].endswith("scripts/owner_profit_sweep.py") and cmd[2].endswith(".env") and cmd[3] == "--go"


def test_dry_run_never_kicks(monkeypatch):
    monkeypatch.setattr(config, "SWEEP_ON_PROFIT", True, raising=False)
    monkeypatch.setattr(config, "SNIPER_DRY_RUN", True, raising=False)
    assert ost.enabled() is False


def test_executed_push_kicks_on_profit(monkeypatch):
    from tg import notifier
    kicks = []
    monkeypatch.setattr(ost, "kick", lambda why="": kicks.append(why))
    monkeypatch.setattr(notifier, "_enqueue", lambda t: None)
    notifier.notify_liquidation_executed("0x" + "ab" * 20, 12.5, 0.1, "cbXRP", "USDC", protocol="morpho")
    notifier.notify_liquidation_executed("0x" + "ab" * 20, 12.5, 0.1, "cbXRP", "USDC", paper=True)
    notifier.notify_liquidation_executed("0x" + "ab" * 20, 0.0, 0.1, "cbXRP", "USDC")
    assert len(kicks) == 1
