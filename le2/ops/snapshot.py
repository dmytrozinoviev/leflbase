"""Снимок книг для тёплого старта (решение D4; урок 27: рестарт в пролив стоил $23.7k — старт обязан занимать секунды).

Один файл `data/book.json.gz`, запись атомарная (tmp + rename): рестарт посреди записи оставляет прежний снимок.
В снимке — состав книг и блок, на котором он снят; значения позиций после старта перечитываются с цепи, а события
от блока снимка до головы дочитываются (`Feed.backfill`). Снимок — кэш: потеря или порча = холодный старт с посева.
"""
from __future__ import annotations

import gzip
import json
import os
from pathlib import Path


def save(path: Path, data: dict) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with gzip.open(tmp, "wt", compresslevel=3) as f:
        json.dump(data, f, separators=(",", ":"))
    os.replace(tmp, path)
    return path.stat().st_size


def load(path: Path) -> dict | None:
    """Снимок или None (нет файла / не читается — холодный старт, не ошибка)."""
    try:
        with gzip.open(path, "rt") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError, EOFError):
        return None
