"""MW-TG дымовой прогон против живого узла — ТОЛЬКО ЧТЕНИЕ, в Telegram ничего не уходит (14.10.2026).

docs/2026-10_MOONWELL/2026-10-14_MW_TG.md §6 шаг 5 (правило 13.10: подменённый RPC не ловит ошибки web3).
  S1  moonwell_tg._receipt — настоящий web3 через rpc_protocol_pool на свежей tx цепи;
  S2  книга: рынки + снимок курсора/посев + tick + refresh первых N счетов (настоящий _call воркера);
  S3  LiquidateBorrow за последние блоки (настоящий _logs) → on_log;
  S4  рендер /moonwell, /moonwell_shots, /moonwell_missed и строки /status на этой книге (_reply → stdout).

    cd liquidation_engine_base && venv/bin/python scripts/mw_tg_smoke.py [--accounts 300] [--blocks 300]
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ap = argparse.ArgumentParser()
ap.add_argument("--accounts", type=int, default=300)
ap.add_argument("--blocks", type=int, default=300)
a = ap.parse_args()

import config  # noqa: E402

config.MOONWELL_TG = False                                # пуши только строкой журнала
from services import moonwell_book as mb  # noqa: E402
from services import rpc_protocol_pool as pool  # noqa: E402
from tg import bot  # noqa: E402
from workers import moonwell_tg as mwtg  # noqa: E402
from workers import moonwell_worker as mw  # noqa: E402

bot._reply = lambda chat_id, text: print("─" * 60 + "\n" + text + "\n")
ok = True

w3 = pool.get_protocol_w3()
blk = w3.eth.get_block("latest")
tx = blk["transactions"][0]
tx = tx.hex() if isinstance(tx, (bytes, bytearray)) else (tx if isinstance(tx, str) else bytes(tx).hex())
tx = tx if tx.startswith("0x") else "0x" + tx
try:
    r = mwtg._receipt(tx)
    print(f"S1 _receipt {tx[:14]} блок {blk['number']}: {r} OK")
except Exception as e:                                    # noqa: BLE001
    ok = False
    print(f"S1 _receipt FAIL {type(e).__name__}: {e}")

book = mb.MoonwellBook(mw._call(), log=lambda x: print("[MW]", x))
book.load_markets("latest")
live, dead, seed_block = book.seed_compact(mw._seed_path())
head, head_ts = book.tick("latest")
addrs = list(book.accounts)[:a.accounts]
book.refresh(addrs, head)
t = book.tiers()
print(f"S2 книга: рынков {len(book.markets)}, счетов {len(book.accounts)} (посев {live}/{dead} @ {seed_block}), "
      f"refresh {len(addrs)} → hot {len(t['hot'])} warm {len(t['warm'])} cold {len(t['cold'])} OK")

flt = book.log_filter()
flt["topics"] = [[mb.EV["LiquidateBorrow"]]]
n = 0
frm = head - a.blocks + 1
while frm <= head:
    to = min(head, frm + int(config.MOONWELL_CATCHUP_WINDOW) - 1)
    for attempt in range(4):                              # 403/429 — транспорт: пул сменит провайдера
        try:
            rows = mw._logs(frm, to, flt)
            break
        except Exception as e:                            # noqa: BLE001
            print(f"S3 getLogs {frm}-{to} попытка {attempt + 1}: {type(e).__name__} {str(e)[:80]}")
    else:
        sys.exit("S3 getLogs: все попытки — транспорт")
    for lg in rows:
        n += mwtg.on_log(book, None, dict(lg), head=head, head_ts=head_ts) is not None
    frm = to + 1
print(f"S3 LiquidateBorrow за {a.blocks} блоков: {n} OK")

mw._book = book
mw._stats["started_at"] = __import__("time").time()
mwtg._check_protocol(book)
bot._cmd_moonwell(0)
bot._cmd_moonwell_shots(0)
bot._cmd_moonwell_missed(0)
print("S4 /status:", bot._moonwell_status_line())
print("ИТОГ:", "OK" if ok else "FAIL")
sys.exit(0 if ok else 1)
