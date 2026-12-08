"""WS (15.10): тёплый старт Morpho — снимки на диске, чтобы после рестарта книга не собиралась ~10 мин.

После каждого рестарта 15.10 (5 раз) watchlist рос 13 → ~7 000 за 9–10 мин: blue-api census заново
качал 342 рынка (~10 мин), и до него скоупинг-карта {рынок → заёмщики} была почти пуста — приём шёл
по 36 адресов за цикл. Теперь рестарт сторожей (DL-c / LV) может прийтись на пролив.

Два снимка (атомарная запись, json.gz):
  • scoping — карта дискавери {market_id → [borrower]}: на старте рынки регистрируются тем же
    `_resolve_and_register_markets`, карта кладётся сразу; census обновляет её фоном, как раньше;
  • watch — watchlist {borrower → hf}: на старте адреса сканируются ИЗ ЦЕПИ (не из снимка) в порядке
    возрастания HF, отдельной полосой до приёма. Снимок — только порядок и состав, не данные позиций.
"""
from __future__ import annotations

import gzip
import json
import os
import time

import config

_DIR = os.path.join(os.path.dirname(os.path.abspath(config.__file__)), "data")


def path(name: str) -> str:
    return os.path.join(getattr(config, "MORPHO_WARM_START_DIR", "") or _DIR, name)


def save(name: str, payload) -> int:
    """Атомарно: tmp + os.replace. Возвращает размер файла (байт); 0 — не записали."""
    p = path(name)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with gzip.open(tmp, "wt", encoding="utf-8") as fh:
        json.dump({"ts": time.time(), "data": payload}, fh, separators=(",", ":"))
    os.replace(tmp, p)
    return os.path.getsize(p)


def load(name: str, max_age_sec: float):
    """(data, age_sec) или (None, age|None): нет файла, битый, старше max_age_sec."""
    p = path(name)
    try:
        with gzip.open(p, "rt", encoding="utf-8") as fh:
            obj = json.load(fh)
        age = time.time() - float(obj.get("ts", 0))
    except Exception:
        return None, None
    if age < 0 or age > max_age_sec:
        return None, age
    return obj.get("data"), age
