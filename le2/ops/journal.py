"""Журнал: append-only jsonl, одна строка на событие (перенос lec core/journal.py).

Это хранилище le2 на старте (решение D4): события, решения, tx, исходы. БД нет. Запись — построчная буферизация,
без fsync: потеря хвоста при падении машины ломает только сверку, не деньги. Журнал режется по суткам UTC
(`journal-ГГГГ-ММ-ДД.jsonl`), чтобы файл не рос без конца и аудит читал день целиком.
"""
from __future__ import annotations

import datetime as dt
import json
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
    def __init__(self, folder: Path | str, echo: bool = False):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.echo = echo
        self._day = ""
        self._f = None
        self.n = 0

    def _file(self, t: float):
        day = dt.datetime.fromtimestamp(t, dt.UTC).strftime("%Y-%m-%d")
        if day != self._day:
            if self._f is not None:
                self._f.close()
            self._f = open(self.folder / f"journal-{day}.jsonl", "a", buffering=1, encoding="utf-8")
            self._day = day
        return self._f

    def write(self, kind: str, /, **fields: Any) -> dict:
        t = time.time()
        rec = {"t": round(t, 3), "k": kind, **fields}
        line = json.dumps(rec, ensure_ascii=False, default=_default, separators=(",", ":"))
        self._file(t).write(line + "\n")
        self.n += 1
        if self.echo:
            print(line, flush=True)
        return rec

    def close(self) -> None:
        if self._f is not None:
            self._f.close()
            self._f = None


def read(path: Path | str, kind: str | None = None) -> Iterator[dict]:
    """Строки журнала; оборванная последняя строка пропускается."""
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if kind is None or rec.get("k") == kind:
                yield rec
