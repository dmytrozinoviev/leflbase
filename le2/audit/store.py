"""Хранилище аудита раундов: SQLite-файл `data/audit.sqlite` (WAL), вне горячего пути (решение D4).

Пишет только аудитор и только из своего потока-исполнителя (один поток — одна запись за раз): цикл событий на fsync
не ждёт (в v1 синхронный psycopg2 стоял прямо в пути выстрела). Читают — TG-команда /rounds и `tools/audit_report`.
Журнал JSONL остаётся первичным; эта база — для вопросов вида «все раунды cbBTC за неделю, где мы были вторыми».
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS rounds (
  agg TEXT NOT NULL, round_id INTEGER NOT NULL, feed TEXT, kind TEXT, answer TEXT, block INTEGER, tx TEXT, tx_idx INTEGER,
  unlock_block INTEGER, unlock_tx TEXT, unlock_idx INTEGER, n_targets INTEGER DEFAULT 0, prize_usd REAL DEFAULT 0,
  targets TEXT, PRIMARY KEY (agg, round_id));
CREATE TABLE IF NOT EXISTS liqs (
  tx TEXT NOT NULL, log_idx INTEGER NOT NULL, block INTEGER, tx_idx INTEGER, proto TEXT, market TEXT, pair TEXT,
  borrower TEXT, sender TEXT, contract TEXT, atlas INTEGER, repaid TEXT, seized TEXT, repaid_usd REAL, bonus_usd REAL,
  gain_usd REAL, gas_used INTEGER, tip_gwei REAL, gas_eth REAL, agg TEXT, round_id INTEGER, d_blocks INTEGER,
  same_tx INTEGER, in_book INTEGER, in_targets INTEGER, hf_model REAL, plan TEXT, klass TEXT, d_unlock INTEGER,
  taker TEXT, PRIMARY KEY (tx, log_idx));
CREATE TABLE IF NOT EXISTS sales (
  tx TEXT NOT NULL, coll TEXT NOT NULL, sym TEXT, block INTEGER, seized TEXT, sold TEXT, frac REAL, seized_usd REAL,
  pools TEXT, PRIMARY KEY (tx, coll));
CREATE INDEX IF NOT EXISTS liqs_block ON liqs (block);
CREATE INDEX IF NOT EXISTS liqs_round ON liqs (agg, round_id);
CREATE INDEX IF NOT EXISTS rounds_block ON rounds (block);
CREATE INDEX IF NOT EXISTS sales_block ON sales (block);
"""

ADDED_LIQ_COLS = (("klass", "TEXT"), ("d_unlock", "INTEGER"), ("taker", "TEXT"))


class Store:
    def __init__(self, path: Path | str):
        self.path = str(path)
        self._ex = ThreadPoolExecutor(1, thread_name_prefix="audit-db")
        self._db: sqlite3.Connection | None = None

    def _conn(self) -> sqlite3.Connection:            # только из потока-исполнителя
        if self._db is None:
            if self.path != ":memory:":
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            self._db = sqlite3.connect(self.path)
            self._db.row_factory = sqlite3.Row
            self._db.executescript("PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;" + SCHEMA)
            have = {r[1] for r in self._db.execute("PRAGMA table_info(liqs)")}
            for col, typ in ADDED_LIQ_COLS:             # база, созданная до разметки классов (15.12), — дописать
                if col not in have:
                    self._db.execute(f"ALTER TABLE liqs ADD COLUMN {col} {typ}")
            self._db.commit()
        return self._db

    async def _run(self, fn, *a):
        return await asyncio.get_running_loop().run_in_executor(self._ex, fn, *a)

    def _upsert(self, table: str, row: dict, keys: tuple) -> None:
        cols = list(row)
        upd = ", ".join(f"{c}=excluded.{c}" for c in cols if c not in keys)
        db = self._conn()
        db.execute(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))}) "
                   f"ON CONFLICT ({', '.join(keys)}) DO UPDATE SET {upd}",
                   [json.dumps(v, default=str) if isinstance(v, (dict, list)) else v for v in row.values()])
        db.commit()

    async def put_round(self, row: dict) -> None:
        await self._run(self._upsert, "rounds", row, ("agg", "round_id"))

    async def put_liq(self, row: dict) -> None:
        await self._run(self._upsert, "liqs", row, ("tx", "log_idx"))

    async def put_sale(self, row: dict) -> None:
        await self._run(self._upsert, "sales", row, ("tx", "coll"))

    def _query(self, sql: str, args: tuple) -> list[dict]:
        return [dict(r) for r in self._conn().execute(sql, args).fetchall()]

    async def query(self, sql: str, args: tuple = ()) -> list[dict]:
        return await self._run(self._query, sql, args)

    async def close(self) -> None:
        def _c() -> None:
            if self._db is not None:
                self._db.close()
                self._db = None
        await self._run(_c)
        self._ex.shutdown(wait=False)


async def coverage(store: Store, from_block: int) -> dict:
    """Критерий выхода фазы 2: доля ликвидаций на цепи, чьи заёмщики были в книге ДО ликвидации."""
    r = (await store.query(
        "SELECT proto, COUNT(*) n, SUM(in_book) in_book, SUM(in_targets) in_targets, SUM(atlas) atlas, "
        "ROUND(SUM(bonus_usd)) bonus_usd FROM liqs WHERE block >= ? GROUP BY proto", (from_block,)))
    return {x["proto"]: {k: x[k] for k in ("n", "in_book", "in_targets", "atlas", "bonus_usd")} for x in r}


async def by_class(store: Store, from_block: int) -> list[dict]:
    """Деньги по классам и по тому, кто взял: число, премия по оракулу, факт по переводам."""
    return await store.query(
        "SELECT COALESCE(klass, '?') klass, COALESCE(taker, '?') taker, COUNT(*) n, ROUND(SUM(bonus_usd)) bonus_usd, "
        "ROUND(SUM(gain_usd)) gain_usd FROM liqs WHERE block >= ? GROUP BY 1, 2 ORDER BY 1, 2", (from_block,))


async def consume_by_coll(store: Store, from_block: int) -> list[dict]:
    """Продажа metacall в той же tx по залогу (калибровка `[m1] consume`): доля по деньгам и по числу tx."""
    return await store.query(
        "SELECT COALESCE(NULLIF(sym, ''), substr(coll, 1, 10)) sym, COUNT(*) n, ROUND(SUM(seized_usd)) seized_usd, "
        "ROUND(SUM(seized_usd * frac)) sold_usd, SUM(frac = 0) none FROM sales WHERE block >= ? GROUP BY 1 "
        "ORDER BY 3 DESC", (from_block,))


def class_lines(rows: list[dict]) -> list[str]:
    out: dict[str, list[str]] = {}
    for r in rows:
        out.setdefault(r["klass"], []).append(f"{r['taker']} {r['n']} (${r['bonus_usd'] or 0:,.0f} / факт ${r['gain_usd'] or 0:,.0f})")
    return [f"  {k}: " + ", ".join(v) for k, v in out.items()]


async def report(store: Store, from_block: int, limit: int = 15) -> str:
    """Таблица раундов: кто взял, на каком месте, с какой ставкой и газом, что видела наша модель."""
    rounds = await store.query(
        "SELECT r.agg, r.round_id, r.feed, r.kind, r.block, r.unlock_block, r.n_targets, r.prize_usd, COUNT(l.tx) n, "
        "SUM(l.atlas) atlas, ROUND(SUM(l.bonus_usd)) bonus, ROUND(SUM(l.gain_usd)) gain, SUM(l.in_targets) hit "
        "FROM rounds r JOIN liqs l ON l.agg = r.agg AND l.round_id = r.round_id WHERE l.block >= ? "
        "GROUP BY r.agg, r.round_id ORDER BY MAX(l.block) DESC LIMIT ?", (from_block, limit))
    out = ["классы (премия / факт):", *class_lines(await by_class(store, from_block))]
    cons = await consume_by_coll(store, from_block)
    if cons:
        out.append("продажа metacall в своей tx (consume): " + ", ".join(
            f"{c['sym']} {c['sold_usd'] / c['seized_usd']:.0%} из ${c['seized_usd']:,.0f} ({c['n']} tx, без продажи "
            f"{c['none']})" for c in cons[:6] if c["seized_usd"]))
    if not rounds:
        return "\n".join([*out, "раундов с ликвидациями нет"]) if len(out) > 1 else "раундов с ликвидациями нет"
    for r in rounds:
        out.append(f"● {r['feed'] or r['agg'][:10]} R{r['round_id']} блок {r['block']}"
                   + (f" разлок +{r['unlock_block'] - r['block']}" if r["unlock_block"] else "")
                   + f": взято {r['n']} (Atlas {r['atlas'] or 0}), премия ${r['bonus'] or 0:,.0f}, факт ${r['gain'] or 0:,.0f};"
                     f" модель: целей {r['n_targets']}, ${r['prize_usd'] or 0:,.0f}, совпало {r['hit'] or 0}")
        for x in await store.query(
                "SELECT * FROM liqs WHERE agg = ? AND round_id = ? AND atlas = 0 ORDER BY block, tx_idx LIMIT 6",
                (r["agg"], r["round_id"])):
            out.append(f"   {(x['contract'] or 'квитанции нет')[:10]} +{x['d_blocks'] or 0}бл idx {x['tx_idx']} "
                       f"tip {x['tip_gwei'] or 0:,.0f} gwei "
                       f"газ {(x['gas_used'] or 0) // 1000}k премия ${x['bonus_usd'] or 0:,.0f} факт ${x['gain_usd'] or 0:,.0f}"
                       + ("" if x["in_book"] else " ⚠ нет в книге"))
    return "\n".join(out)
