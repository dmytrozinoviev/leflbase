"""G1 full — периодический снапшот watchlist_cache → таблицу watchlist_live в
основной Postgres БД движка (le-base, 2026-08-04: раньше был отдельный SQLite
watchlist_live.db — второй, ранее незамеченный источник WAL-contention того же
класса багов, что и основная БД; см. feedback-память по SQLite. Folded в общий
пул соединений — обычный DELETE+INSERT раз в 2с не создаёт заметной нагрузки на
Postgres, а MVCC снимает саму возможность file-lock конфликта.)

Единственный писатель этой таблицы — daemon-тред ниже; дашборд-collector читает RO.
Изолировано от hot path:
  • daemon-тред (умирает с процессом),
  • любые ошибки логируются и проглатываются — никогда не бросает в исполнение,
  • читает только готовые snapshot()/has_*/is_* (те же, что уже зовёт TG /watchlist).

Снапшот несёт ровно те поля, которых нет в БД-таблице positions (G1-lite их не видит):
presigned-статус, cooldown/revert-block, tier, pre_profit, precompute-свежесть.
"""
from __future__ import annotations

import logging
import threading
import time

import db.database as db

log = logging.getLogger("wl_snapshot")

INTERVAL_SEC = 2.0

# Таблица создаётся один раз в schema.sql (composite PK (borrower, protocol) —
# один адрес может быть заёмщиком в Aave И Compound). Каждый тик делает
# DELETE-всё + re-INSERT свежих строк, так что конфликтов PK внутри одного
# батча не бывает (best{} уже дедуплицирует по (borrower, protocol)) — простой
# INSERT без ON CONFLICT достаточен.
_INSERT = ("INSERT INTO watchlist_live VALUES "
           "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)")  # 20 колонок (+protocol)


def _tier(pos, hf, presigned_fresh: bool, now: float) -> str:
    """Эвристика tier из доступных сигналов (G1: реальный tier движка не экспортируется
    отдельно — выводим из presign+HF+свежести precompute/liq_price)."""
    pre_at = getattr(pos, "pre_computed_at", 0.0) or 0.0
    lp_at = getattr(pos, "liq_price_updated_at", 0.0) or 0.0
    if presigned_fresh and hf is not None and hf < 1.02:
        return "HOT"
    if pre_at and (now - pre_at) < 90:
        return "MAINTAINED"
    if lp_at and (now - lp_at) < 900:
        return "OBSERVATION"
    return "DB-only"


def _build_rows(now: float) -> list[tuple]:
    from cache import (compound_watchlist, execution_state, presigned_tx_cache,
                       watchlist_cache)
    from cache.price_cache import get_price

    # Aave (общий watchlist) + Compound (изолированный compound_watchlist, Phase B).
    # Обе snapshot() дают {asset → {borrower → Position}}; протокол берём с Position.
    sources = list(watchlist_cache.snapshot().items())
    try:
        sources += list(compound_watchlist.snapshot().items())
    except Exception:  # noqa: BLE001 — Compound выключен/недоступен → только Aave
        pass

    best: dict[tuple, tuple] = {}
    best_key: dict[tuple, float] = {}   # (borrower, protocol) → hf-ключ (самая рисковая)
    for asset, positions in sources:
        price = get_price(asset) or 0.0
        for borrower, pos in positions.items():
            proto = getattr(pos, "protocol", "aave") or "aave"
            liq = getattr(pos, "liq_price", 0.0) or 0.0
            hf = (price / liq) if (price and liq) else None
            key = hf if hf is not None else float("inf")
            dk = (borrower, proto)
            if dk in best_key and best_key[dk] <= key:
                continue
            try:
                presigned = bool(presigned_tx_cache.has_any(borrower))
                presigned_fresh = bool(presigned_tx_cache.has_fresh(borrower))
            except Exception:
                presigned = presigned_fresh = False
            best[dk] = (
                borrower,
                getattr(pos, "collateral_symbol", ""), getattr(pos, "debt_symbol", ""),
                getattr(pos, "collateral_amount", 0.0), getattr(pos, "debt_amount", 0.0),
                liq, getattr(pos, "liq_price_updated_at", 0.0),
                getattr(pos, "onchain_hf", 0.0), getattr(pos, "onchain_hf_at", 0.0),
                getattr(pos, "pre_profit", 0.0), getattr(pos, "pre_computed_at", 0.0),
                int(presigned), int(presigned_fresh),
                int(execution_state.is_executing(borrower)),
                int(execution_state.is_contract_revert_blocked(borrower)),
                int(execution_state.is_incl_blocked(borrower)),
                _tier(pos, hf, presigned_fresh, now), hf, now, proto,
            )
            best_key[dk] = key
    return list(best.values())


def _loop() -> None:
    log.info("watchlist_snapshot publisher started → shared Postgres pool")
    while True:
        try:
            now = time.time()
            rows = _build_rows(now)
            with db.get_connection() as conn:
                conn.execute("DELETE FROM watchlist_live")
                if rows:
                    conn.executemany(_INSERT, rows)
                conn.execute(
                    "INSERT INTO snapshot_meta (key,value) VALUES ('updated_at',?) "
                    "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                    (repr(now),),
                )
                conn.execute(
                    "INSERT INTO snapshot_meta (key,value) VALUES ('count',?) "
                    "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                    (str(len(rows)),),
                )
        except Exception as exc:  # noqa: BLE001 — fire-and-forget, никогда не валим движок
            log.error("wl_snapshot tick failed: %s", str(exc)[:160])
        time.sleep(INTERVAL_SEC)


def start() -> None:
    threading.Thread(target=_loop, daemon=True, name="watchlist_snapshot").start()
