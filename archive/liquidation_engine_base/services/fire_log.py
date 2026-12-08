"""fire_log — выжимка лога вокруг каждого файра в `logs/fires/` (BR5 le-base 2026-10-04, порт E1 Arbitrum).

Зачем: на Arbitrum логи файров 15.09 и 24.09 не пережили переезд 26.09. На Base логи не
ротируются, но один файл `engine_<дата старта>.log` растёт на всю жизнь процесса (22 МБ за 4 сут
тишины), а при переезде Virginia → Lightsail 27.09 логи ушли в архив. Разбор файра нужен
неделями позже — строки ±FIRE_LOG_WINDOW_SEC вокруг него (килобайты) храним отдельно.

Устройство:
  • `_TeeLogger` (core/logger) кладёт каждую законченную строку в кольцо `feed()`;
  • `mark_fire()` зовут: `sniper_broadcast` (строка `execution_attempts`, id попытки) и
    `svr_shot` (подписанный выстрел по времени B4b — в т.ч. отменённый разлоком Atlas);
    O(1), только `queue.put_nowait`;
  • фоновый тред ждёт, пока пройдёт окно после файра, и пишет файл
    `logs/fires/<YYYY-MM-DD>_<id>.log`.
Горячий путь не ждёт ни диска, ни треда. Флаг `FIRE_LOG_EXTRACT` (дефолт false).
"""

import collections
import pathlib
import queue
import re
import threading
import time
from datetime import datetime

import config

_FIRES_DIR = pathlib.Path(__file__).parent.parent / "logs" / "fires"

_ring: "collections.deque" = collections.deque(
    maxlen=int(getattr(config, "FIRE_LOG_RING_LINES", 60_000)))
_ring_lock = threading.Lock()
_marks: "queue.Queue" = queue.Queue(maxsize=1000)
_thread: "threading.Thread | None" = None
_thread_lock = threading.Lock()
_stats = {"marked": 0, "written": 0, "dropped": 0, "errors": 0}


def enabled() -> bool:
    return bool(getattr(config, "FIRE_LOG_EXTRACT", False))


def feed(line: str, ts: float | None = None) -> None:
    """Одна законченная строка лога (без '\\n'). Зовёт только _TeeLogger."""
    with _ring_lock:
        _ring.append((time.time() if ts is None else ts, line))


def install() -> bool:
    """Подключить кольцо к _TeeLogger. Зовёт main.py после импортов (config загружен)."""
    import sys
    if not enabled() or not hasattr(sys.stdout, "_fire_feed"):
        return False
    sys.stdout._fire_feed = feed
    print(f"[FIRE_LOG] включён: ±{getattr(config, 'FIRE_LOG_WINDOW_SEC', 30.0):.0f}s вокруг "
          f"файра → {_FIRES_DIR}, кольцо {_ring.maxlen} строк")
    return True


def mark_fire(attempt_id, borrower: str = "", label: str = "",
              t_fire: float | None = None) -> None:
    """Отметить файр. `t_fire` — момент отправки, если отметка ставится позже (drain-тред).
    Никогда не бросает и не блокирует."""
    if not enabled():
        return
    try:
        _marks.put_nowait((time.time() if t_fire is None else float(t_fire),
                           attempt_id, borrower or "", label or ""))
        _stats["marked"] += 1
        _ensure_thread()
    except queue.Full:
        _stats["dropped"] += 1
    except Exception:
        _stats["errors"] += 1


def _ensure_thread() -> None:
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    with _thread_lock:
        if _thread is None or not _thread.is_alive():
            _thread = threading.Thread(target=_writer_loop, name="fire_log", daemon=True)
            _thread.start()


def _lines_between(t0: float, t1: float) -> list:
    with _ring_lock:
        snap = list(_ring)
    return [(ts, ln) for ts, ln in snap if t0 <= ts <= t1]


def write_extract(t_fire: float, attempt_id, borrower: str = "", label: str = "",
                  window: float | None = None, out_dir: pathlib.Path | None = None) -> pathlib.Path:
    """Записать строки [t_fire − window, t_fire + window] в отдельный файл."""
    window = float(getattr(config, "FIRE_LOG_WINDOW_SEC", 30.0) if window is None else window)
    out_dir = _FIRES_DIR if out_dir is None else out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    day = datetime.fromtimestamp(t_fire).strftime("%Y-%m-%d")
    safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", str(attempt_id))[:80]
    path = out_dir / f"{day}_{safe_id}.log"
    lines = _lines_between(t_fire - window, t_fire + window)
    head = (f"# fire attempt_id={attempt_id} borrower={borrower} {label}\n"
            f"# t_fire={datetime.fromtimestamp(t_fire).strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]}"
            f" window=±{window:.0f}s lines={len(lines)}\n")
    with open(path, "w", encoding="utf-8") as f:
        f.write(head)
        for ts, ln in lines:
            f.write(f"{datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]} | {ln}\n")
    return path


def _writer_loop() -> None:
    window = float(getattr(config, "FIRE_LOG_WINDOW_SEC", 30.0))
    while True:
        try:
            t_fire, aid, borrower, label = _marks.get()
        except Exception:
            continue
        wait = t_fire + window + 1.0 - time.time()
        if wait > 0:
            time.sleep(wait)   # файры идут по порядку — ждать приходится только первого
        try:
            p = write_extract(t_fire, aid, borrower, label, window)
            _stats["written"] += 1
            print(f"[FIRE_LOG] {p.name} записан (±{window:.0f}s)")
        except Exception as e:
            _stats["errors"] += 1
            print(f"[FIRE_LOG] запись выжимки attempt={aid} не удалась: {e}")


def stats() -> dict:
    return dict(_stats, ring=len(_ring), pending=_marks.qsize())
