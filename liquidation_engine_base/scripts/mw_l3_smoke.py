"""MW-L3 дымовой старт воркера Moonwell через реальные пулы движка — ТОЛЬКО ЧТЕНИЕ (13.10.2026).

docs/2026-10_MOONWELL/2026-10-13_L3_FIX_TZ.md §4. Повторяет порядок moonwell_worker(): рынки → посев → фиды → refresh книги →
базовая линия → проходы run_once (догон от посева до головы). Подписи нет: MOONWELL_ENABLED=shadow, адрес контракта пуст.

    cd liquidation_engine_base
    ../../Radar/liquidation_engine_base/venv/bin/python scripts/mw_l3_smoke.py [--passes 120] [--window 100]

A1 вызывает настоящий ``moonwell_worker._call`` через ``rpc_protocol_pool``. Проходы вызывают настоящий
``moonwell_worker._logs`` через ``rpc_logs_pool``: скрипт намеренно не подменяет ни один из этих путей.
"""
import argparse
import os
import sys
import time

os.environ["MOONWELL_ENABLED"] = "shadow"
os.environ["MOONWELL_CONTRACT_ADDRESS"] = ""
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ap = argparse.ArgumentParser()
ap.add_argument("--window", type=int, default=0, help="окно getLogs (0 = MOONWELL_CATCHUP_WINDOW из config)")
ap.add_argument("--passes", type=int, default=120)
a = ap.parse_args()

import config  # noqa: E402
from services import moonwell_book as mb, moonwell_feeds as mf  # noqa: E402
from workers import moonwell_worker as mw  # noqa: E402

if a.window:
    config.MOONWELL_CATCHUP_WINDOW = a.window
call = mw._call()
try:
    call(mb.COMPTROLLER, mb.S_CLOSE_FACTOR, "latest")
    print("A1 _call воркера через rpc_protocol_pool: OK")
except Exception as e:                                   # noqa: BLE001
    sys.exit(f"A1 _call через rpc_protocol_pool: {type(e).__name__} {str(e)[:100]}")

t0 = time.time()
book = mb.MoonwellBook(call, log=lambda x: print("[MW]", x))
book.load_markets("latest")
live, dead, seed = book.seed_compact(config.MOONWELL_SEED_PATH)
# Mirror worker startup: the price side of feed self-check is one sealed tick,
# and resolve reads the wrapper side at that same block number.
book.tick("latest")
feeds = mf.MoonwellFeeds(call)
cnt = feeds.resolve(book.markets, book.feeds, block=book.markets_block)
print(f"B1 рынков={len(book.markets)} посев={live}/{dead}@{seed} фиды={cnt} {time.time() - t0:.0f}s")
print("B2", feeds.summary())
state = mw.WorkerState()
state.last_log_block = seed
book.refresh(list(book.accounts), "latest")
mw._reactive(book, state, ts=int(time.time()))
print(f"B3 refresh книги + базовая линия {time.time() - t0:.0f}s; shortfall>0: "
      f"{sum(1 for v in state.shortfall.values() if v > 0)} (R4: 4 позиции ждут кэша)")


for i in range(a.passes):
    t1 = time.time()
    try:
        b = mw.run_once(book, feeds, state=state, log_reader=mw._logs)
    except Exception as e:                               # noqa: BLE001
        print(f"C{i} ОШИБКА прохода {type(e).__name__}: {str(e)[:160]} cursor={state.last_log_block}")
        time.sleep(1.0)
        continue
    lag = b - state.last_log_block
    print(f"C{i} head={b} cursor={state.last_log_block} lag={lag} pass={time.time() - t1:.1f}s {mw.get_stats()}")
    if lag == 0 and i > 2:
        break
print(f"D всего {time.time() - t0:.0f}s")
