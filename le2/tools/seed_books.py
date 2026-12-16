"""Посев книг перед первым стартом и после долгого простоя (на сервере; сеть — только чтение, tx нет).

    python -m tools.seed_books            что будет сделано и во сколько запросов (сухо)
    python -m tools.seed_books --go       посев: Morpho — индексатор Morpho (blue-api), Moonwell — файл посева v1
                                          (блок 52523399) + дочитка событий Borrow до головы; итог — data/book.json.gz

Движок на старте сам дочитывает события от блока снимка, но не дальше `books.backfill_max_blocks` (≈28 ч): старше —
тревога `book_gap` и этот инструмент. Дочитка Moonwell с посева v1 — ≈15 млн блоков, десятки минут на бесключевых
узлах; идёт кусками, сбой куска — остановка с номером блока (повторный запуск продолжит от снимка).
При флаге `moonwell_off` (до сессии 11) Moonwell пропускается: в снимке книги Moonwell нет.
"""
from __future__ import annotations

import argparse
import asyncio

from engines.observer import Observer as Engine
from ops import config as cfgmod
from ops import snapshot
from protocols.moonwell.book import EV as MW_EV
from protocols.morpho import census


async def run(go: bool) -> int:
    cfg = cfgmod.load("base")
    eng = Engine(cfg, echo=True)
    try:
        head = (await eng.read.block_number()).unwrap() - 2
        snap = snapshot.load(eng.snap_path) or {}
        seed = snapshot.load(cfg.root / "networks" / cfg.chain.name / "moonwell_seed.json.gz") or {}
        # флаг moonwell_off (сессия 11): Moonwell не сеем и не дочитываем; снимок без книги Moonwell — при снятии
        # флага посев начнётся с файла v1 (блок 52523399) и дочитает весь пропуск
        frm = eng.moonwell.load(snap.get("moonwell") or seed) + 1 if eng.mw_accounts else head + 1
        await eng.moonwell.load_markets(head)
        eng.feed.set_addresses(eng.moonwell.log_addresses())
        chunks = (head - frm) // eng.feed.max_blocks + 1
        calls = chunks * (len(eng.feed.addresses) // eng.feed.max_addrs + 1)
        print(f"Moonwell: заёмщиков в посеве {len(eng.moonwell.accounts)}, дочитка Borrow {frm} → {head} "
              f"({head - frm} блоков, ≈{calls} запросов getLogs); Morpho: полный список позиций из blue-api")
        if not go:
            print("сухой прогон: добавьте --go")
            return 0
        borrow = [t for t, n in MW_EV.items() if n == "Borrow"]
        eng.feed.on_log(lambda lg: None)
        done = await eng.feed.backfill(frm, head, topics=[borrow], parallel=4)
        if eng.mw_accounts:
            eng.moonwell.block = done or frm - 1
        n = eng.morpho.add(await census.fetch(cfg.chain.id))
        eng.morpho.block = head
        blk = min(eng.morpho.block, eng.moonwell.block) if eng.mw_accounts else eng.morpho.block
        size = snapshot.save(eng.snap_path, {"block": blk,
                                             "morpho": eng.morpho.dump(),
                                             "moonwell": eng.moonwell.dump() if eng.mw_accounts else {}})
        mw = (f"Moonwell заёмщиков {len(eng.moonwell.accounts)} (дочитано до {eng.moonwell.block} из {head})"
              if eng.mw_accounts else "Moonwell — выкл (moonwell_off)")
        print(f"готово: Morpho позиций {n}, {mw}, снимок {size} байт")
        return 0 if done == head else 2
    finally:
        await eng.close()


def main() -> None:
    ap = argparse.ArgumentParser(description="посев книг le2")
    ap.add_argument("--go", action="store_true")
    raise SystemExit(asyncio.run(run(ap.parse_args().go)))


if __name__ == "__main__":
    main()
