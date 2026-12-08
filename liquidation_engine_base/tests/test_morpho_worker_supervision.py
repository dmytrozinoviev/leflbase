"""Readiness №3 (fixplan 2026-08-14) — Morpho-воркеры под супервизором.

Пункт: семь Morpho-тредов стартовали в __main__ голым `threading.Thread(...)` и в реестр
супервизора не попадали вообще (он перебирал словарь, локальный для start_workers и
закрытый к моменту их старта). Смерть `morpho_refresh` = watchlist замерзает на последнем
снимке, `liquidatable` навсегда 0, ни алерта, ни респавна — то есть сценарий
FIX-SUPERVISE-ALL (2026-07-04), но под риском ВСЕ воркеры единственного живого протокола.

Исключение — `morpho_backfill`: он самозавершается после полного скана (как hf_batch), и
респавн такого воркера = бесконечный цикл «поднят → сразу вышел» с алертом каждые 30s.
"""

from __future__ import annotations

import inspect
import re
import threading
import time

import main


def _cleanup(*names: str) -> None:
    for n in names:
        main._SUPERVISED.discard(n)
        main._WORKER_SPECS.pop(n, None)
        main._WORKER_THREADS.pop(n, None)


def test_supervisor_respawns_a_dead_supervised_worker():
    """Ровно критерий приёмки пункта: убить поток — супервизор обязан поднять новый."""
    started = threading.Event()
    die = threading.Event()

    def _worker():
        started.set()
        die.wait(2.0)

    try:
        t1 = main.start_worker("test_morpho_refresh", _worker, supervise=True)
        assert started.wait(1.0)
        die.set()
        t1.join(2.0)
        assert not t1.is_alive()

        started.clear()
        die.clear()
        assert "test_morpho_refresh" in main._supervise_once()
        t2 = main._WORKER_THREADS["test_morpho_refresh"]
        assert t2 is not t1 and started.wait(1.0)
    finally:
        die.set()
        _cleanup("test_morpho_refresh")


def test_self_terminating_worker_is_not_respawned():
    """`morpho_backfill`-класс: штатно завершился — оставить в покое, иначе вечный цикл."""
    runs = []

    def _one_shot():
        runs.append(time.time())

    try:
        t = main.start_worker("test_morpho_backfill", _one_shot)
        t.join(2.0)
        assert main._supervise_once() == []
        main._supervise_once()
        assert len(runs) == 1
    finally:
        _cleanup("test_morpho_backfill")


def test_registration_survives_a_worker_started_after_start_workers():
    """Суть фикса: реестр модульный, а не локальный — поздний старт (Morpho идёт из
    __main__ уже ПОСЛЕ start_workers) регистрируется в том же супервизоре."""
    assert isinstance(main._WORKER_SPECS, dict)
    src = inspect.getsource(main.start_workers)
    assert "_WORKER_SPECS" not in src or "start_worker(" in src, \
        "start_workers обязан регистрировать через общий start_worker"


def test_every_morpho_worker_is_registered_and_the_backfill_is_not_supervised():
    """Статическая проверка блока запуска Morpho в __main__: все семь тредов идут через
    start_worker, шесть перманентных — под супервизией, backfill — намеренно нет."""
    src = inspect.getsource(main)
    block = src[src.index("Morpho Blue v3 (Phase C)"):src.index("Morpho v3 pipeline started")]

    registered = {m.group(1): m.group(0)
                  for m in re.finditer(r'start_worker\("(morpho_\w+)"[^\n]*', block)}
    assert set(registered) == {
        "morpho_discovery", "morpho_census", "morpho_backfill", "morpho_ws",
        "morpho_refresh", "morpho_attack", "morpho_hf",
    }
    code = "\n".join(ln for ln in block.splitlines() if not ln.lstrip().startswith("#"))
    assert "threading.Thread" not in code, "Morpho-тред в обход реестра супервизора"

    for name in ("morpho_discovery", "morpho_census", "morpho_refresh",
                 "morpho_attack", "morpho_hf"):
        assert "supervise=True" in registered[name], f"{name} должен быть под супервизором"
    assert "supervise" not in registered["morpho_backfill"], \
        "morpho_backfill самозавершается — респавн даст вечный цикл"
    # morpho_ws супервизируется условно: без WSS-эндпоинта он тоже самозавершается.
    assert "supervise=_ws_alive" in registered["morpho_ws"]
