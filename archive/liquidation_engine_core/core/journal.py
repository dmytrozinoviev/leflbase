"""Журнал ядра: append-only jsonl, одна строка на событие (S1, 15.10.2026).

transmit → кандидаты → выстрел → квитанция → победитель. БД нет (решение плана §1.3); S7 сверяет по этому файлу.
fsync не нужен: потеря хвоста при падении машины не ломает деньги, только сверку.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Iterator


def _default(o: Any):
    if isinstance(o, (bytes, bytearray)):
        return "0x" + bytes(o).hex()
    if isinstance(o, (set, frozenset)):
        return sorted(o)
    return str(o)


class Journal:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._f = open(self.path, "a", buffering=1, encoding="utf-8")   # построчная буферизация
        self._lock = threading.Lock()
        self.n = 0

    def write(self, kind: str, **fields: Any) -> dict:
        rec = {"t": round(time.time(), 3), "k": kind, **fields}
        line = json.dumps(rec, ensure_ascii=False, default=_default, separators=(",", ":"))
        with self._lock:
            self._f.write(line + "\n")
            self.n += 1
        return rec

    def close(self) -> None:
        with self._lock:
            self._f.close()


def read(path: Path | str, kind: str | None = None) -> Iterator[dict]:
    """Строки журнала; битая последняя строка (оборванная запись) пропускается."""
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if kind is None or rec.get("k") == kind:
                yield rec
