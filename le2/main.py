"""le2 — ликвидационный движок Base. Процессы на одном ядре (план сессий §3, разрезка 3а 16.12):

    python main.py                          наблюдатель: все книги, аудитор, снимки, TG-команды; tx не шлёт
    python main.py --engine morpho          движок Morpho: книга по рынкам с Dual, пулы, кошельки, стоящие validity tx
    python main.py [--engine …] --smoke     проверка окружения и сети за ≈10 с, затем выход (деплой гоняет её)

Режим — из .env LE2_MODE (shadow | live). Kill: файл data/STOP (общий); /pause пишет data/PAUSE (общий).
Сторож: цикл молчит > watchdog_stall_s → exit(3). Юниты: le2-base (наблюдатель), le2-morpho (движок).
"""
from __future__ import annotations

import argparse
import asyncio
import sys

from engines.morpho import MorphoEngine
from engines.observer import Observer
from ops import config as cfgmod

ENGINES = {"observer": Observer, "morpho": MorphoEngine}


async def _main(args: argparse.Namespace) -> int:
    cfg = cfgmod.load(args.network, args.env, keyed=True)
    eng = ENGINES[args.engine](cfg, echo=args.smoke)
    try:
        if args.smoke:
            res = await eng.smoke()
            print({k: v for k, v in res.items() if k != "wallets"}, flush=True)
            for w in res.get("wallets", []):
                print(w, flush=True)
            return 0
        await eng.run()
        return 0
    finally:
        await eng.close()


def main() -> None:
    ap = argparse.ArgumentParser(description="le2 — ликвидационный движок Base")
    ap.add_argument("--network", default="base")
    ap.add_argument("--env", default=None, help="путь к .env (по умолчанию le2/.env)")
    ap.add_argument("--engine", choices=sorted(ENGINES), default="observer")
    ap.add_argument("--smoke", action="store_true")
    sys.exit(asyncio.run(_main(ap.parse_args())))


if __name__ == "__main__":
    main()
