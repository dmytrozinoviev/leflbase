"""
Logger setup for Liquidation Engine V2.

Replaces sys.stdout with a TeeLogger that:
  - Writes to terminal as before (all print() calls unchanged)
  - Writes to logs/engine_YYYY-MM-DD.log with timestamp prefix per line

No changes needed in workers — all print() output is captured automatically.

Log format (file only):
    2026-03-06 14:23:01 | [PRICE] WETH $2,064.50 (ws)
    2026-03-06 14:23:01 | [DECISION] 0xABCDef WETH/USDC HF=0.998 profit=$42.10
"""

import atexit
import collections
import os
import sys
import logging
import pathlib
import threading
import time
from datetime import datetime


_LOG_DIR = pathlib.Path(__file__).parent.parent / "logs"


class _TeeLogger:
    """Tees sys.stdout to a daily log file, prepending timestamps in the file.

    HL-LOG (28.10): background=True — write() только кладёт (время, текст) в очередь, запись в stdout
    (journald), файл и кольцо fire_log — поток log_writer. Было: каждый print под общим замком писал в
    stdout и разбирал строку ПОСИМВОЛЬНО в Python — hot loop и поток ленты платили за это GIL'ом
    (LOOP_STALL с 26.10: logger.py:write — 1.3 тыс. сэмплов) и ждали замок, пока печатал другой поток.
    Время строки в файле и в кольце — момент write(), не записи."""

    def __init__(self, log_path: pathlib.Path, background: bool = False):
        self._terminal = sys.stdout
        self._file     = open(log_path, "a", buffering=1, encoding="utf-8")
        self._lock     = threading.Lock()
        self._bol      = True   # True when we're at the beginning of a new line
        # BR5 (2026-10-04, порт E1 Arbitrum): кольцо строк для выжимки лога вокруг файра.
        # Ставит services.fire_log.install() ПОСЛЕ импорта config (здесь config импортировать
        # нельзя: его печать ушла бы мимо файла). None = путь записи байт в байт прежний.
        self._fire_feed = None
        self._fire_buf  = ""
        self._q = None
        if background:
            self._q    = collections.deque()
            self._ev   = threading.Event()
            self._busy = False
            self._writer_err = 0
            threading.Thread(target=self._writer, name="log_writer", daemon=True).start()
            atexit.register(self.drain)

    def write(self, msg: str):
        if not msg:
            return
        if self._q is not None:
            self._q.append((time.time(), msg))      # deque.append атомарен — замок не нужен
            self._ev.set()
            return
        with self._lock:
            self._emit(msg, None)

    def _emit(self, msg: str, t) -> None:
        """Под self._lock (или в потоке log_writer): stdout, файл с меткой на начале строки, кольцо."""
        self._terminal.write(msg)
        ts = None
        out = []
        for i, part in enumerate(msg.split("\n")):
            if i:
                out.append("\n")
                self._bol = True
            if not part:
                continue
            if self._bol:
                body = part.lstrip("\r")
                if body:                             # метка — перед первым символом не \r (как посимвольно)
                    if ts is None:
                        ts = (datetime.now() if t is None else datetime.fromtimestamp(t)).strftime(
                            "%Y-%m-%d %H:%M:%S")
                    out.append(part[:len(part) - len(body)] + f"{ts} | " + body)
                    self._bol = False
                    continue
            out.append(part)
        self._file.write("".join(out))
        if self._fire_feed is not None:
            buf = self._fire_buf + msg
            if "\n" in buf:
                *done, buf = buf.split("\n")
                for ln in done:
                    if ln:
                        if t is None:
                            self._fire_feed(ln)
                        else:
                            self._fire_feed(ln, t)
            self._fire_buf = buf[-4000:]

    def _writer(self) -> None:
        q = self._q
        while True:
            self._ev.wait()
            self._ev.clear()
            self._busy = True
            try:
                while q:
                    t, msg = q.popleft()
                    with self._lock:
                        self._emit(msg, t)
            except Exception as e:                   # noqa: BLE001 — поток записи не должен умереть
                self._writer_err += 1
                if self._writer_err in (1, 10, 100):
                    try:
                        sys.__stderr__.write(f"[LOGGER] writer error #{self._writer_err}: {type(e).__name__}: {e}\n")
                    except Exception:
                        pass
            finally:
                self._busy = False
            if q:
                self._ev.set()

    def flush(self):
        if self._q is not None:
            return                                   # HL-LOG: print(flush=True) не ждёт очередь (горячий путь)
        self._terminal.flush()
        self._file.flush()

    def drain(self, timeout: float = 2.0) -> None:
        """HL-LOG: дописать очередь (выход процесса, тесты); ≤ timeout — выход не вешаем."""
        if self._q is not None:
            end = time.monotonic() + timeout
            while (self._q or self._busy) and time.monotonic() < end:
                time.sleep(0.001)
        try:
            with self._lock:
                self._terminal.flush()
                self._file.flush()
        except (ValueError, OSError):                # выход: stdout/файл уже закрыты
            pass

    def fileno(self):
        # Some libraries call fileno() on stdout — delegate to terminal
        return self._terminal.fileno()


def setup_logging():
    """
    Call once at the very start of main.py (before any prints).
    Creates logs/engine_YYYY-MM-DD.log and tees all stdout output to it.
    """
    _LOG_DIR.mkdir(parents=True, exist_ok=True)

    date_str  = datetime.now().strftime("%Y-%m-%d")
    log_path  = _LOG_DIR / f"engine_{date_str}.log"

    # HL-LOG (28.10): запись в фоне; LOG_ASYNC=0 в .env — синхронно, как было
    sys.stdout = _TeeLogger(log_path, background=os.getenv("LOG_ASYNC", "1").lower() in ("1", "true", "yes"))

    # Write session separator so log file is easy to navigate across restarts
    sep = f"\n{'='*70}\n"
    ts  = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with sys.stdout._lock:
        sys.stdout._file.write(f"{sep}{ts} | === Liquidation Engine V2 — SESSION START ===\n{sep}\n")

    # Route Python logging module → stdout (→ TeeLogger → log file).
    # Without this, logging.info() from protocol workers goes to stderr and is lost.
    # format="%(name)s: %(message)s" — TeeLogger prepends timestamp automatically.
    logging.basicConfig(
        stream=sys.stdout,
        level=logging.INFO,
        format="%(name)s: %(message)s",
    )
    # Suppress noisy third-party loggers
    for _noisy in ("web3", "urllib3", "requests", "asyncio", "websocket"):
        logging.getLogger(_noisy).setLevel(logging.WARNING)

    print(f"[LOGGER] logging to {log_path}")
