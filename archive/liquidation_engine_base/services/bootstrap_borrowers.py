"""
Bootstrap Borrower Discovery — одноразовый исторический скан.

Сканирует BOOTSTRAP_LOOKBACK блоков истории на Aave Borrow events чтобы найти
всех заёмщиков, которые существовали до запуска бота (borrow_scanner отслеживает
только новые события с момента старта и последние ~500 блоков назад).

Запускается в фоновом потоке сразу после start_workers().
При повторных стартах пропускается: if scanner_state["bootstrap_done"] == "1".

Прогресс сохраняется в scanner_state["bootstrap_block"] каждые SAVE_INTERVAL чанков
(~100k блоков). При прерывании следующий запуск продолжит с последней точки.
"""

import time
from datetime import datetime

from web3 import Web3

import db.database as db
from config import RPC_COLD, AAVE_POOL_ADDRESS, EVENT_SCAN_CHUNK
from queues.positions_queue import add_addresses
from core.kill_switch import KILL_EVENT
from services.rpc_logs_pool import (
    acquire_logs_slot_low,
    get_logs_w3,
    get_logs_adaptive,
    on_logs_429,
)

# 2026-08-12: расширено с 144 дней (6_220_800) до полной истории Aave v3 Base.
# Причина: THEGRAPH_API_KEY не задан в .env → subgraph_sync_worker молча не стартует
# ("не задан — воркер не запущен"), значит сейчас именно bootstrap — ЕДИНСТВЕННЫЙ
# источник исторических заёмщиков для Aave, а не страховка поверх subgraph, как
# предполагал этот комментарий раньше. Блок деплоя Aave v3 Pool на Base
# (0xA238Dd80C259a72e81d7e4664a9801593F98d1c5) проверен eth_getCode бинарным поиском
# на mainnet.base.org: 2_357_134. Голова на момент проверки ~49_877_795, отсюда запас
# 47_600_000 (с небольшим овершутом до 2_277_795 — до реального деплоя лишние чанки
# просто вернут пустой eth_getLogs, не ошибку). Если появится THEGRAPH_API_KEY —
# subgraph_sync_worker станет дополнительной параллельной проверкой, не заменой.
BOOTSTRAP_LOOKBACK = 47_600_000

# Сохраняем checkpoint каждые 50 чанков (50 × 2000 = 100k блоков)
SAVE_INTERVAL = 50

# Пауза между чанками — B1 fix: 0.1→0.3s (3.3 req/s вместо 10 req/s).
# Предотвращает contention с rpc_logs_pool HIGH lane (4 req/s oracle_tx + aave_event_listener)
# на arb1 CDN (~10 req/s лимит). Суммарная нагрузка: 3.3 + 6 = 9.3 req/s — в норме.
CHUNK_SLEEP_SEC = 0.3

# Borrow(address indexed reserve, address user, address indexed onBehalfOf,
#        uint256 amount, uint8 interestRateMode, uint256 borrowRate, uint16 referralCode)
_POOL_BORROW_TOPIC = Web3.to_hex(
    Web3.keccak(text="Borrow(address,address,address,uint256,uint8,uint256,uint16)")
)


def _extract_borrower(log: dict) -> str | None:
    """Extract onBehalfOf (topics[2]) from a Borrow log."""
    topics = log.get("topics", [])
    if len(topics) < 3:
        return None
    raw  = topics[2]
    addr = "0x" + (raw.hex() if isinstance(raw, bytes) else raw[2:])[-40:]
    return Web3.to_checksum_address(addr)


def run_bootstrap(w3: Web3 | None = None):
    """
    Исторический скан Aave Borrow events за последние BOOTSTRAP_LOOKBACK блоков.

    Вызывается из main.py в фоновом потоке сразу после start_workers().
    Пропускается если bootstrap_done=1 уже записан в scanner_state.

    Новые заёмщики:
    - сохраняются в DB через insert_borrowers_bulk() (batch 500)
    - ставятся в positions_queue через add_addresses()
      → position_breakdown_worker обработает их в фоне
    """
    if db.get_scanner_state("bootstrap_done") == "1":
        existing = db.count_borrowers()
        print(f"[BOOTSTRAP] already completed — skipping (DB has {existing} borrowers)")
        return

    # F13: wait for price_cache warmup before dumping ~100k addresses into positions_queue.
    # Bootstrap doesn't call get_price() itself but the downstream breakdown worker does;
    # gating here avoids the queue piling up with cold-cache misses on first pass.
    # NB: USDC/stablecoins are not in this list — hardcoded $1 via is_stablecoin(),
    # never enter price_cache, so polling them would always timeout.
    from cache.price_cache import get_price as _get_price_warmup
    _critical = ["WETH", "WBTC"]
    _wait_start = time.time()
    while not all(_get_price_warmup(s) for s in _critical):
        if time.time() - _wait_start > 60:
            print("[BOOTSTRAP] price_cache warmup timeout after 60s — proceeding anyway")
            break
        _have = [s for s in _critical if _get_price_warmup(s)]
        print(f"[BOOTSTRAP] waiting for price_cache warmup... have {_have}")
        time.sleep(2)

    if w3 is None:
        w3 = Web3(Web3.HTTPProvider(RPC_COLD))

    current_block = w3.eth.block_number
    start_block   = current_block - BOOTSTRAP_LOOKBACK

    # Resume from saved checkpoint, or start from beginning
    saved = db.get_scanner_state("bootstrap_block")
    from_block = int(saved) + 1 if saved else start_block

    total_range = current_block - from_block
    n_chunks    = max(1, total_range // EVENT_SCAN_CHUNK)

    print(
        f"[BOOTSTRAP] starting historical scan: blocks {from_block:,}–{current_block:,} "
        f"({total_range:,} blocks, ~{n_chunks} chunks, ~{n_chunks * CHUNK_SLEEP_SEC / 60:.1f} min)"
    )

    # Pre-load known borrowers to skip DB writes for already-tracked addresses
    known       = set(db.get_active_borrowers())
    new_total   = 0
    chunk_count = 0
    block       = from_block

    # B1/B2 fix: use rpc_logs_pool for getLogs — rate limiting + provider rotation
    w3_logs = get_logs_w3()

    while block <= current_block and not KILL_EVENT.is_set():

        scan_to = min(block + EVENT_SCAN_CHUNK - 1, current_block)

        try:
            # B1 fix: acquire rate-limited slot (3.3 req/s max for bootstrap LOW lane)
            acquire_logs_slot_low()

            logs, _ = get_logs_adaptive(w3_logs, {
                "address":   Web3.to_checksum_address(AAVE_POOL_ADDRESS),
                "topics":    [_POOL_BORROW_TOPIC],
                "fromBlock": block,
                "toBlock":   scan_to,
            })

        except Exception as e:
            # B2 fix: rotate provider on 429/auth/network errors
            if on_logs_429(e):
                w3_logs = get_logs_w3()
                print(f"[BOOTSTRAP] provider rotated — retrying blocks {block:,}–{scan_to:,}")
            else:
                print(f"[BOOTSTRAP] get_logs error (blocks {block:,}–{scan_to:,}): {e} — retrying in 5s")
            # B3 fix: respond to KILL_EVENT during retry wait
            KILL_EVENT.wait(timeout=5)
            continue

        new_addrs = []
        for log in logs:
            addr = _extract_borrower(log)
            if addr and addr not in known:
                known.add(addr)
                new_addrs.append(addr)

        if new_addrs:
            # B4 fix: batch insert (500 per tx) instead of individual upsert_borrower()
            now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            db.insert_borrowers_bulk(new_addrs, now_str)
            add_addresses(new_addrs)
            new_total += len(new_addrs)

        block = scan_to + 1
        chunk_count += 1

        # Periodic checkpoint + progress log
        if chunk_count % SAVE_INTERVAL == 0:
            db.set_scanner_state("bootstrap_block", scan_to)
            pct = (scan_to - start_block) / max(1, current_block - start_block) * 100
            print(
                f"[BOOTSTRAP] {pct:.1f}% | block {scan_to:,} | "
                f"new borrowers: {new_total} | total known: {len(known)}"
            )

        time.sleep(CHUNK_SLEEP_SEC)

    if KILL_EVENT.is_set():
        db.set_scanner_state("bootstrap_block", block - 1)
        print(f"[BOOTSTRAP] interrupted at block {block:,} — {new_total} new borrowers found so far")
        return

    db.set_scanner_state("bootstrap_done", "1")
    db.set_scanner_state("bootstrap_block", current_block)
    print(
        f"[BOOTSTRAP] completed: {new_total} new borrowers discovered "
        f"| total in DB: {db.count_borrowers()}"
    )
