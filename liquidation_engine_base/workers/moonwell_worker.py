"""L3 MW-L: книга Moonwell, OCR2-раунды и реактивный детектор.

Воркер намеренно отделён от flashblocks-поллера: preconf-хук кладёт только
AnswerUpdated в короткую очередь, а RPC/модель/подготовка выстрела выполняются
здесь.  При ``MOONWELL_ENABLED=off`` модуль не стартует вовсе (M1).
"""
from __future__ import annotations

import math
import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

import config
from eth_utils import to_checksum_address
from analysis.moonwell_hf import hf, liquidity
from core.kill_switch import KILL_EVENT
from services import base_time as _bt
from services import hot_prep as _hot_prep
from services import progress_watch as _progress
from services.moonwell_book import MoonwellBook
from services.moonwell_feeds import MoonwellFeeds, decode_answer_updated, n_star
from workers import moonwell_gov as mwgov
from workers import moonwell_tg as mwtg

_rounds: "queue.Queue[dict]" = queue.Queue(maxsize=256)
_round_keys: set[tuple] = set()
_round_lock = threading.Lock()
_stats = {"rounds": 0, "round_cands": 0, "round_late": 0, "round_dedup": 0, "round_dropped": 0, "reactive": 0,
          "ticks": 0, "errors": 0, "last_block": 0, "log_cursor": 0, "lag": 0,
          "err_streak": 0, "feeds_at": 0.0, "started_at": 0.0, "logs_ahead": 0, "round_undecoded": 0,
          "preflight_resv": 0, "preflight_resv_err": 0}
_ocr2_aggs: set[str] = set()
# MW-PAID-D: Dual-агрегатор → (блок transmit, N* удержанных выстрелов, {заёмщики с подписанным платным});
# Dual-агрегатор → блок последнего разлока Atlas, увиденного во флешблоке. Под _round_lock.
_dual_paid: dict[str, tuple] = {}
_dual_unlock_blk: dict[str, int] = {}
_rpc_lock = threading.Lock()
_rpc_last = 0.0
_round_ready = threading.Event()
_drain_lock = threading.Lock()
# MW-RQ3: снимок прохода для раунда — (time.time(), {заёмщик: (acc.block, hf)}, {рынок: (price, cf)}). Пишет _reactive
# (воркер) целиком одной ссылкой, читает _candidates раунда (поток раундов).
_near: tuple | None = None      # MW-RQ: поток раундов и проход воркера не разбирают очередь одновременно
_book: MoonwellBook | None = None   # MW-TG: книга для команд бота (только чтение, под book._lock)
_feeds_ref: list = [None]          # VT2: MoonwellFeeds живого воркера
_REFRESH_BATCH = 100
# Base block time.  Reactive shortfall is evaluated at the timestamp of the block
# being built (head + 2 s): interest-only transitions appear exactly there (L4 §1:
# 2 of 43 historical events, $1 356 of $3 110, were invisible at the head ts).
_BLOCK_SEC = 2
_HF_PREFILTER = 1.001


@dataclass
class WorkerState:
    """Состояние между проходами; это не состояние цепи и при рестарте безопасно строится заново."""
    last_log_block: int = 0
    last_hot: float = 0.0
    last_full: float = 0.0
    last_feeds: float = 0.0
    feeds_inflight: bool = False
    shortfall: dict[str, int] = field(default_factory=dict)
    reactive_at: dict[str, float] = field(default_factory=dict)
    round_armed: dict[str, int] = field(default_factory=dict)  # borrower -> N* of OCR2 arm
    # R6: borrower -> (N*, {m: (applied price at arm, pending price)}) — early-unlock watch until N*
    round_pending: dict[str, tuple] = field(default_factory=dict)
    full_cursor: int = 0
    last_heartbeat: float = 0.0
    hb_prev: dict = field(default_factory=dict)       # counters at the previous heartbeat
    pass_ms: list[float] = field(default_factory=list)
    last_state_save: float = 0.0
    state_inflight: bool = False
    liq_seen: dict[str, int] = field(default_factory=dict)  # MW-REST: borrower -> блок LiquidateBorrow, уже повторённый
    cash_dry: dict[str, bool] = field(default_factory=dict)  # CR: mToken -> кэш 0 на прошлом проходе


def enabled() -> bool:
    return config.moonwell_mode() != "off"


def get_stats() -> dict:
    with _round_lock:
        return {**_stats, "queued": _rounds.qsize()}


def get_book() -> MoonwellBook | None:
    return _book


def get_feeds():
    """VT2: реестр фидов (только чтение; resolve перечитывает под своим локом)."""
    return _feeds_ref[0]


def ocr2_aggregators() -> list[str]:
    with _round_lock:
        return sorted(_ocr2_aggs)


def on_preconf_answer(log: dict) -> None:
    """Неблокирующий hook из flashblocks_feed для OCR2-агрегаторов Moonwell."""
    if not enabled():
        return
    event = decode_answer_updated(log)
    if event is None:
        # MW-STREAM: молча терять раунд нельзя — счётчик в heartbeat (`undecoded=`)
        with _round_lock:
            _stats["round_undecoded"] += 1
        return
    agg, _answer, _round_id, updated, _block = event
    with _round_lock:
        if agg not in _ocr2_aggs:
            return
    try:                                   # VT2 (06.11): стоящая tx пути 2 на этом агрегаторе — проверить раунд
        from workers import vt2_transmit as _vt2
        _vt2.on_round_agg(agg)
    except Exception:
        pass
    try:                                   # MVT (06.11): цепочка условных Moonwell — раунд пришёл
        from workers import mw_vt as _mvt
        _mvt.on_round_agg(agg)
    except Exception:
        pass
    # MW-STREAM: ключ — updatedAt (= ts блока transmit), а не roundId: у stream-копии раунд угадан
    # (последний + 1, 22.10 вышло 9533 при 9532 в цепи) и занял бы ключ следующего настоящего раунда.
    key = (agg, updated)
    with _round_lock:
        if key in _round_keys:
            _stats["round_dedup"] += 1
            return
        _round_keys.add(key)
        # bounded memory even if a broken upstream emits unique ids indefinitely
        if len(_round_keys) > 4096:
            _round_keys.clear()
            _round_keys.add(key)
    try:
        _rounds.put_nowait({**log, "_mw_enq": time.time()})   # MW-RQ: q= в строке раунда
        _round_ready.set()
    except queue.Full:
        with _round_lock:
            _stats["round_dropped"] += 1
        print("[MW] OCR2 queue full — round dropped (no unsafe fallback)")


# MRP (06.11): добор остатка (путь 7) по пушу LiquidateBorrow из denim_feed — без ожидания прохода книги.
_rest_q: "queue.Queue[tuple]" = queue.Queue(maxsize=256)


def mtoken_addresses() -> list:
    """mToken книги (lower) — для WS-подписки denim_feed; книга ещё не поднята — пусто."""
    b = _book
    if b is None:
        return []
    with b._lock:
        return sorted(m.lower() for m in b.markets)


def on_liquidate_push(log: dict) -> None:
    """Неблокирующий хук denim_feed: LiquidateBorrow(liquidator, borrower, repay, mColl, seize) на mToken книги."""
    if not enabled() or not getattr(config, "MOONWELL_REST_PUSH", False):
        return
    data = log.get("data") or "0x"
    if not isinstance(data, str):
        data = "0x" + bytes(data).hex()
    if len(data) < 2 + 64 * 2:
        return
    borrower = "0x" + data[2 + 64 + 24: 2 + 128]
    bn = log.get("blockNumber") or 0
    bn = int(bn, 16) if isinstance(bn, str) else int(bn)
    # MTKP (14.11): метка «взят» — из пуша флешблока, а не из сверки MW_TG (~9 с): ночью платные 0x35a1481b /
    # 0x16a99195 подписаны ПОСЛЕ чужой ликвидации (за 2–3 блока до нашей) → Skipped(8) за 0.84–1.17M газа.
    # mark_taken — только память под замком (снять подписанные, не подписывать MOONWELL_TAKEN_HOLD_SEC).
    if getattr(config, "MOONWELL_TAKEN_PUSH", True):
        try:
            from workers import moonwell_shot as _shot
            _shot.mark_taken(borrower, bn)
        except Exception as ex:                          # noqa: BLE001 — хук ленты не падает
            print(f"[MW] taken push {borrower[:10]}: {type(ex).__name__}: {str(ex)[:80]}")
    try:
        _rest_q.put_nowait((borrower.lower(), bn, time.time()))
    except queue.Full:
        pass


def rest_push_once(book: MoonwellBook, state: WorkerState, borrower: str, block: int) -> str:
    """Один пуш: счёт — на блоке ликвидации, остаток под водой и не пыль → предпроверка контракта → реактивный
    выстрел в строящийся блок. Возвращает исход для строки журнала."""
    if state.liq_seen.get(borrower, 0) >= block:
        return "seen"
    try:   # MTG3 (09.11): «почему не мы» — по книге ДО ликвидации; курсор логов (on_log) придёт уже после refresh
        mwtg.remember_pre_liq_why(book, state, borrower, block)
    except Exception:                                     # noqa: BLE001 — наблюдаемость не тормозит добор
        pass
    book.refresh([borrower], block)                       # состояние ПОСЛЕ чужой ликвидации
    with book._lock:
        known = borrower in book.accounts
        book.liquidated[borrower] = max(book.liquidated.get(borrower, 0), block)
    state.liq_seen[borrower] = block                      # проход книги не повторит этот же блок
    if not known:
        return "not_in_book"
    n_target = _bt.first_block_at(time.time()) + 1
    ts_target = _bt.ts(n_target)
    cands = _candidates(book, ts=ts_target, only={borrower})
    if not cands:
        return "healthy"
    cand = cands[0]
    if _standing_value(book, cand) < float(getattr(config, "MOONWELL_STANDING_MIN_USD", 5.0)):
        return "dust"
    verdict = (_check_liquidatable(book, cand, ts=ts_target, number=n_target)
               if config.moonwell_mode() == "live" else "yes")
    if verdict != "yes":
        return f"preflight_{verdict}"
    from workers import moonwell_shot as shot
    n_target = _bt.first_block_at(time.time()) + 1        # после предпроверки — блок, что строится сейчас
    shot.submit(shot.arm, cand, book, kind="reactive", t_sends=[time.time()], ts_target=_bt.ts(n_target),
                n_target=n_target, round_key=("rest_push", borrower, n_target), lane_idx=0, urgent=True)
    state.reactive_at[borrower] = time.time()
    return "fire"


# CRP (09.11): пополнение кэша СУХОГО рынка залога — пушем Mint/RepayBorrow из denim_feed, а не тиком книги.
# 09.11 08:37 cbBTC: Mint 0.044 cbBTC в 55115241#30 → конкурент взял 0x2e29 ($39) в 55115243#2, наш тик заметил
# кэш только в 55115245 (`[MW] cash refill … standing=25`). Пуш: кэш/supply/borrows рынка — из данных события
# (без RPC; следующий тик перезапишет с цепи), стоящие под водой с этим залогом → предпроверка → выстрел.
_T_MINT = "0x4c209b5fc8ad50758f13e2e1088ba56a560dff690a1c6fef26394f4c03821c4f"          # Mint(address,uint256,uint256)
_T_REPAY_BORROW = "0x1a2a22cb034d26d1854bdc6666a5b91fe25efbbb5dcad3b0355478d6f5c362a1"  # RepayBorrow(address,address,uint256,uint256,uint256)
# MWCL (13.11): кэш уходит теми же пушами. 13.11 13:32 cbETH: Mint и чужая ликвидация с redeem — ОДНА tx в
# 56931956 (кэш после неё 0.0495, книга по Mint считала больше), 58/59 — Redeem конкурентов (остаток 0.00003);
# мы видели только Mint и стреляли $227 по пустому рынку (−$16.8). Теперь кэш рынка ведётся по всем четырём.
_T_REDEEM = "0xe5b754fb1abb7f01b499791d0b820ae3b6af3424ac1c59768edb53f4ec31a929"        # Redeem(address,uint256,uint256)
_T_BORROW = "0x13ed6866d4e1ee6da46f845c46d7e54120883d75c5ea9a2dacc1c4ca8984ab80"        # Borrow(address,uint256,uint256,uint256)
_cash_q: "queue.Queue[tuple]" = queue.Queue(maxsize=256)
# m → {"chain": кэш с цепи на тике книги, "tick": book.markets_block того тика, "ev": [(блок, Δкэш)]}.
# Кэш сейчас = кэш тика + события ПОСЛЕ блока тика: тик читает отстающий latest, а пуши идут из флешблоков;
# новый тик сам переякоривает леджер (пропущенное событие живёт не дольше одного тика).
_cash_ledger: dict = {}
_ledger_lock = threading.Lock()


def _words(data) -> list[int]:
    if not isinstance(data, str):
        data = "0x" + bytes(data).hex()
    d = data[2:] if data.startswith("0x") else data
    return [int(d[i:i + 64], 16) for i in range(0, len(d) - 63, 64)]


def cash_delta(t0: str, w: list) -> dict | None:
    """Событие mToken → изменение кэша рынка (подписанное) и прочих полей; None — не наше / мало данных."""
    if t0 == _T_MINT and len(w) >= 3:
        return {"cash": w[1], "supply": w[2]}
    if t0 == _T_REPAY_BORROW and len(w) >= 5:
        return {"cash": w[2], "total_borrows": w[4]}
    if t0 == _T_REDEEM and len(w) >= 3:
        return {"cash": -w[1], "supply": -w[2]}
    if t0 == _T_BORROW and len(w) >= 4:
        return {"cash": -w[1], "total_borrows": w[3]}
    return None


def _ledger_cash(book, m: str, mk) -> int:
    """Под book._lock. Кэш рынка = кэш последнего тика + события после его блока."""
    tick = int(getattr(book, "markets_block", 0) or 0)
    with _ledger_lock:
        e = _cash_ledger.get(m)
        if e is None or e["tick"] != tick:            # тик переписал mk.cash с цепи — новый якорь
            e = {"chain": int(mk.cash or 0), "tick": tick,
                 "ev": [x for x in (e["ev"] if e else []) if x[0] > tick]}
            _cash_ledger[m] = e
        return max(0, e["chain"] + sum(d for _b, d in e["ev"] if _b > tick))


def cash_now(book, m: str) -> int | None:
    """Кэш рынка m с учётом пушей после последнего тика книги; None — рынка нет."""
    m = (m or "").lower()
    with book._lock:
        mk = book.markets.get(m)
        if mk is None:
            return None
        return _ledger_cash(book, m, mk)


def apply_cash_event(book, m: str, delta: dict, block: int) -> tuple:
    """Событие → леджер и книга (синхронно, в потоке фида — раньше разбора пуша). → (было_сухо, стало_сухо)."""
    with book._lock:
        mk = book.markets.get(m)
        if mk is None:
            return False, False
        was_dry = mwtg._cash_dry(mk)
        _ledger_cash(book, m, mk)                         # якорь на текущий тик
        with _ledger_lock:
            e = _cash_ledger[m]
            e["ev"].append((int(block), int(delta.get("cash", 0))))
            if len(e["ev"]) > 512:
                del e["ev"][:len(e["ev"]) - 512]
        mk.cash = _ledger_cash(book, m, mk)               # производное; якорь — кэш тика, его не трогаем
        if "supply" in delta:
            mk.total_supply = max(0, int(mk.total_supply or 0) + int(delta["supply"]))
        if "total_borrows" in delta:
            mk.total_borrows = int(delta["total_borrows"])
        return was_dry, mwtg._cash_dry(mk)


def on_cash_push(log: dict) -> None:
    """Неблокирующий хук denim_feed: Mint/RepayBorrow/Redeem/Borrow на mToken книги. Кэш — в леджер сразу;
    в очередь разбора — только переход «сухо → есть кэш»."""
    if not enabled() or not getattr(config, "MOONWELL_CASH_PUSH", False):
        return
    b = _book
    if b is None:
        return
    topics = log.get("topics") or []
    if not topics:
        return
    t0 = (topics[0] if isinstance(topics[0], str) else "0x" + bytes(topics[0]).hex()).lower()
    m = str(log.get("address") or "").lower()
    if m not in b.markets:
        return
    delta = cash_delta(t0, _words(log.get("data") or "0x"))
    if delta is None:
        return
    bn = log.get("blockNumber") or 0
    bn = int(bn, 16) if isinstance(bn, str) else int(bn)
    was_dry, dry = apply_cash_event(b, m, delta, bn)
    try:                                                  # MCV: кэш рынка сменился — цепочке пересчитаться
        from workers import mw_cash_vt as _mcv
        _mcv.on_cash_event(m)
    except Exception:
        pass
    if not (was_dry and not dry):
        return                                            # рынок с кэшем — пополнение ничего не открывает
    try:
        _cash_q.put_nowait((m, delta, bn, time.time()))
    except queue.Full:
        pass


def cash_push_once(book: MoonwellBook, state: WorkerState, m: str, delta: dict, block: int) -> str:
    """Пополнение кэша сухого рынка m (уже в леджере и книге) → стоящие под водой с залогом m: предпроверка
    контракта → выстрел. Кэш общий: каждый выстрел занимает свой redeem (moonwell_shot.claim_cash)."""
    with book._lock:
        mk = book.markets.get(m)
        if mk is None:
            return "unknown_market"
        sym = mk.symbol or m[:10]
        dry = mwtg._cash_dry(mk)
        only = {b for b, acc in book.accounts.items() if acc.borrow and acc.m_balance.get(m)}
    if dry:
        return f"still_dry {sym}"                         # выбрали раньше, чем дошла очередь
    state.cash_dry[m] = False                             # проход книги не повторит этот же переход (CR)
    n_target = _bt.first_block_at(time.time()) + 1
    cands = [c for c in _candidates(book, ts=_bt.ts(n_target), only=only)]
    if not cands:
        return f"{sym} no_cands (с залогом {len(only)})"
    min_standing = float(getattr(config, "MOONWELL_STANDING_MIN_USD", 5.0))
    max_shots = int(getattr(config, "MOONWELL_CASH_PUSH_MAX_SHOTS", 2))
    retries = int(getattr(config, "MOONWELL_CASH_PUSH_PREFLIGHT_RETRIES", 3))
    from workers import moonwell_shot as shot
    fired, dust, outs = 0, 0, []
    for cand in cands:
        if fired >= max_shots:
            break
        with book._lock:
            if mwtg._cash_dry(book.markets[m]):
                outs.append("cash_gone")
                break                                     # Redeem конкурента уже в леджере — дальше пусто
        b = cand["borrower"]
        if _standing_value(book, cand) < min_standing:
            dust += 1
            continue
        verdict = "error"
        for i in range(max(1, retries)):
            # MWCL: «нет кэша» (5) по отставшему latest — не приговор: кэш пришёл пушем; HF/долг/залог контракт
            # проверил раньше кэша. Было: повторы по 0.12 с до latest-блока Mint — 712 мс, конкуренты в +2/+3.
            n_target = _bt.first_block_at(time.time()) + 1
            verdict = (_check_liquidatable(book, cand, ts=_bt.ts(n_target), number=n_target, accept_no_cash=True)
                       if config.moonwell_mode() == "live" else "yes")
            if verdict == "yes" or i + 1 >= retries:
                break
            time.sleep(float(getattr(config, "MOONWELL_CASH_PUSH_RETRY_SEC", 0.12)))
        outs.append(f"{b[:10]}:{verdict}")
        if verdict != "yes":
            continue
        n_target = _bt.first_block_at(time.time()) + 1
        shot.submit(shot.arm, cand, book, kind="reactive", t_sends=[time.time()], ts_target=_bt.ts(n_target),
                    n_target=n_target, round_key=("cash_push", b, n_target), lane_idx=fired, urgent=True)
        state.reactive_at[b] = time.time()
        fired += 1
    return f"{sym} cands={len(cands)} fire={fired} dust={dust} [{' '.join(outs)}]"


def _cash_loop(book: MoonwellBook, state: WorkerState, stop: threading.Event) -> None:
    while not stop.is_set() and not KILL_EVENT.is_set():
        try:
            m, delta, block, t_recv = _cash_q.get(timeout=1.0)
        except queue.Empty:
            continue
        try:
            t0 = time.time()
            res = cash_push_once(book, state, m, delta, block)
            if res != "not_dry":
                print(f"[MW] cash push {m[:10]} blk={block} → {res} "
                      f"({(time.time() - t_recv) * 1000:.0f}ms от пуша, {(time.time() - t0) * 1000:.0f}ms разбор)")
        except Exception as exc:                          # noqa: BLE001 — поток не умирает от события
            print(f"[MW] cash push {m[:10]}: {type(exc).__name__}: {str(exc)[:120]}")


def _rest_loop(book: MoonwellBook, state: WorkerState, stop: threading.Event) -> None:
    while not stop.is_set() and not KILL_EVENT.is_set():
        try:
            borrower, block, t_recv = _rest_q.get(timeout=1.0)
        except queue.Empty:
            continue
        try:
            t0 = time.time()
            res = rest_push_once(book, state, borrower, block)
            if res != "seen":
                print(f"[MW] rest push {borrower[:10]} blk={block} → {res} "
                      f"({(time.time() - t_recv) * 1000:.0f}ms от пуша, {(time.time() - t0) * 1000:.0f}ms разбор)")
        except Exception as exc:                          # noqa: BLE001 — поток не умирает от события
            print(f"[MW] rest push {borrower[:10]}: {type(exc).__name__}: {str(exc)[:120]}")


def _paid_dual_on() -> bool:
    return bool(config.MOONWELL_PAID_UNLOCK and config.MOONWELL_DUAL_WRAPPER
                and getattr(config, "MOONWELL_PAID_DUAL", False))


def on_dual_unlock(agg: str, block: int) -> int:
    """MW-PAID-D: разлок Atlas по Dual-агрегатору во флешблоке (flashblocks_feed) → подписанные платные выстрелы
    раунда уходят сейчас, в блок разлока R, а не в N* = R+4. Неблокирующий: только будит fire_at."""
    if not (enabled() and _paid_dual_on()):
        return 0
    a = (agg or "").lower()
    with _round_lock:
        _dual_unlock_blk[a] = max(int(block), _dual_unlock_blk.get(a, 0))
        ent = _dual_paid.get(a)
        borrowers = list(ent[2]) if ent and int(block) >= ent[0] else []
    if not borrowers:
        return 0
    from workers import moonwell_shot as shot
    woke = sum(shot.fire_now(b, ent[1]) for b in borrowers)
    print(f"[MW] Dual paid {a[:10]} unlock blk={block} → {woke} выстр. сейчас")
    return woke


def _arm_paid_dual(cand: dict, book: MoonwellBook, *, agg: str, t_block: int, wrappers: dict, hold_until: float,
                   ts_target: int, n_hold: int, round_key, lane_idx: int) -> list:
    """Пул выстрелов: платный выстрел Dual-раунда подписан и удержан; разлок уже прошёл, пока план и подпись, —
    уходит сразу."""
    from workers import moonwell_shot as shot
    ents = shot.arm_paid(cand, book, wrappers=wrappers, t_sends=[hold_until], ts_target=ts_target, n_target=n_hold,
                         round_key=round_key, lane_idx=lane_idx, hold_until=hold_until)
    if not any(e.get("status") == "signed" for e in ents):
        return ents
    b = cand["borrower"]
    with _round_lock:
        ent = _dual_paid.get(agg)
        if ent is not None and ent[0] == t_block:
            ent[2].add(b)
        unlocked = _dual_unlock_blk.get(agg, 0) >= t_block
    if unlocked:
        shot.fire_now(b, n_hold)
    return ents


def _eth_call(w3, to: str, data: bytes, tag, overrides: dict | None = None) -> bytes:
    """eth_call одного узла; revert → ContractLogicError (ответ контракта), прочее — исключение транспорта."""
    # web3.py validates transaction addresses even though the book keeps
    # every chain address normalized to lower case.  Convert only at its
    # boundary; lower case remains the canonical form in the book/maps.
    tx = {"to": to_checksum_address(to), "data": "0x" + data.hex()}
    if not overrides:
        return bytes(w3.eth.call(tx, tag))
    # web3.eth.call has no blockOverrides; the 4th eth_call param sets the
    # execution context (time/number) of the block being built (L4 §2).
    resp = w3.provider.make_request("eth_call", [tx, tag, {}, overrides])
    err = resp.get("error") if isinstance(resp, dict) else None
    if err:
        msg = str(err.get("message", err)) if isinstance(err, dict) else str(err)
        if "revert" in msg.lower():
            from web3.exceptions import ContractLogicError
            raise ContractLogicError(msg)
        raise RuntimeError(f"eth_call override: {msg}")
    res = resp.get("result") if isinstance(resp, dict) else None
    if not isinstance(res, str):
        raise RuntimeError("eth_call override: empty result")
    return bytes.fromhex(res[2:])


def _call() -> Callable:
    """Адаптер MoonwellBook к изолированному protocol pool."""
    from services import rpc_protocol_pool as pool

    def call(to: str, data: bytes, block, overrides: dict | None = None) -> bytes:
        # Moonwell has a separate cadence budget; consuming the Morpho/Compound
        # protocol-pool slot here would starve their live maintenance.
        global _rpc_last
        with _rpc_lock:
            wait = _rpc_last + 1.0 / max(0.1, float(config.MOONWELL_RPC_MAX_RPS)) - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            _rpc_last = time.monotonic()
        tag = hex(block) if isinstance(block, int) else block
        attempts = max(1, int(config.MOONWELL_CALL_RETRIES))
        for attempt in range(attempts):
            w3 = pool.get_protocol_w3()
            try:
                return _eth_call(w3, to, data, tag, overrides)
            except Exception as exc:
                # A contract revert is an answer for checkLiquidatable, not an
                # RPC-health incident.  Only a transport/rate-limit failure rotates
                # a provider and gets another bounded attempt.
                if not _is_transport_error(exc):
                    raise
                pool.on_protocol_429(exc, w3)
                if attempt + 1 == attempts:
                    raise
    return call


def _logs(frm: int, to: int, flt: dict) -> list:
    from services import rpc_logs_pool as pool
    w3 = pool.get_logs_w3()
    pool.acquire_logs_slot_low()
    # MoonwellBook normalizes addresses to lower case for map keys.  web3.py
    # validates eth_getLogs filters before sending them, so convert only here
    # at the RPC boundary (the same rule as _call()).
    params = dict(flt)
    addresses = params.get("address")
    if isinstance(addresses, str):
        params["address"] = to_checksum_address(addresses)
    elif addresses is not None:
        params["address"] = [to_checksum_address(a) for a in addresses]
    try:
        rows, _ = pool.get_logs_adaptive(w3, {**params, "fromBlock": frm, "toBlock": to})
        return list(rows)
    except Exception as exc:
        # rpc_logs_pool owns its selected provider internally; unlike the
        # protocol pool its rotation hook accepts only the original exception.
        # Syntax/validation errors are local bugs, not provider failures: retain
        # the original exception for run_once without cooling a shared provider.
        if _is_transport_error(exc):
            pool.on_logs_429(exc)
        raise


def _snapshot(book: MoonwellBook):
    with book._lock:  # atomic model inputs; book itself owns the lock
        return dict(book.accounts), dict(book.markets), book.close_factor, book.liquidation_incentive


def _near_threshold(markets: dict, prices: dict | None, near_mk: dict) -> float:
    """MW-RQ3: порог HF прохода, ниже которого счёт раунда надо считать. Цена/CF рынка с прохода сдвинулись
    не больше чем в r раз → и залог, и долг — не больше чем в r → HF раунда ≥ HF прохода / r². Запас 1.002 —
    начисление за секунды и округления. Рынок без снимка или с нулём — inf (полный перебор)."""
    r = 1.0
    for m, mk in markets.items():
        p_now = (prices or {}).get(m, mk.price)
        p0, cf0 = near_mk.get(m, (0, 0))
        if not (p_now and p0):
            return float("inf")
        rp = max(p_now / p0, p0 / p_now)
        rc = max(mk.cf / cf0, cf0 / mk.cf) if (mk.cf and cf0) else (1.0 if mk.cf == cf0 else float("inf"))
        r = max(r, rp * rc)
    return _HF_PREFILTER * r * r * 1.002


def _candidates(book: MoonwellBook, *, ts: int, prices: dict | None = None, only=None,
                round_markets: set[str] | None = None, scan: dict | None = None) -> list[dict]:
    t_scan = time.perf_counter()
    accounts, markets, close_factor, incentive = _snapshot(book)
    # MW-RQ3: раунд считает только счета у границы по снимку прохода; блок счёта сменился (refresh) или новый
    # счёт — считаем всегда (тот же блок = то же состояние цепи). Снимок старше MAX_AGE — полный перебор.
    near_map, thr = None, float("inf")
    near = _near
    if (round_markets is not None and only is None and near is not None
            and getattr(config, "MOONWELL_ROUND_NEAR", False)
            and time.time() - near[0] <= float(getattr(config, "MOONWELL_ROUND_NEAR_MAX_AGE_SEC", 60.0))):
        thr = _near_threshold(markets, prices, near[2])
        if thr != float("inf"):
            near_map = near[1]
    n_eval = 0
    # MW-RQ3 (27.10): рынки начислены к ts один раз за раунд — hf(accrue=assets_in, ts) делал копию рынка
    # (dataclasses.replace) на каждый счёт × рынок: arm=72–389 мс при 0 кандидатов. Числа те же до wei.
    accrued = {m: mk.accrued(ts) for m, mk in markets.items()} if ts else markets
    from workers import moonwell_shot as shot
    out = []
    for i, (borrower, acc) in enumerate(accounts.items()):
        if not i & 63:
            _hot_prep.wait_if_hot(bg=True)  # HY-BG: перебор книги (2099 счетов) уступает подписи transmit / MW
        if only is not None and borrower not in only:
            continue
        if not acc.borrow:
            continue
        # OCR2 is useful only for a fresh price transition.  A borrower already
        # in shortfall cannot be attributed to this round and otherwise crowds
        # out real N* candidates (often cache-limited no-route positions).
        if round_markets is not None and not round_markets.intersection(acc.assets_in):
            continue
        if near_map is not None:
            rec = near_map.get(borrower)
            blk = getattr(acc, "block", 0)
            if rec is not None and blk and rec[0] == blk and rec[1] >= thr:
                continue
        n_eval += 1
        try:
            # Cheap prefilter with every market accrued; for a round the 0.1% margin keeps a borrower
            # whose pair-only accrual (R10, below) is decisive at the boundary.
            h = hf(acc, accrued, prices=prices)
            if h >= (_HF_PREFILTER if round_markets is not None else 1):
                continue
            ranked = shot.rank_pairs(acc, markets, close_factor=close_factor,
                                     liquidation_incentive=incentive, ts=ts, prices=prices)
            if not ranked:
                continue
            pair = ranked[0]
            # R10: the contract's liquidateBorrow accrues only the pair's two markets; an all-markets
            # accrual overstates debt and a false "applied shortfall" would drop a real round candidate.
            # (Reactive keeps hf < 1: the live path is gated by the contract's own preflight.)
            if round_markets is not None:
                if shot.shortfall_at(acc, markets, ts=ts, pair=pair) != 0:
                    continue
                if shot.shortfall_at(acc, markets, ts=ts, prices=prices, pair=pair) <= 0:
                    continue
        except (KeyError, ValueError, ZeroDivisionError) as exc:
            print(f"[MW] candidate skip {borrower[:10]}: {type(exc).__name__}")
            continue
        n_alts = (int(getattr(config, "MOONWELL_PAIR_PLAN_MAX", 8)) - 1 if getattr(config, "MOONWELL_PAIR_BY_PLAN", False)
                  else int(getattr(config, "MOONWELL_PAIR_ALTS", 3)))
        alts = ranked[1:1 + max(0, n_alts)]   # R3; MW-REST: залог с ценой оракула ≈ 0 стоит в конце — берём шире
        out.append({"borrower": borrower, "pair": pair, "alts": alts, "hf": h})
    if scan is not None:
        scan.update(mode="near" if near_map is not None else "full", n=n_eval, total=len(accounts),
                    ms=(time.perf_counter() - t_scan) * 1000.0)
    return sorted(out, key=lambda c: c["pair"]["gross_usd"], reverse=True)


def _with_eth_composites(book: MoonwellBook, feeds: MoonwellFeeds, prices: dict) -> dict:
    """MC (24.10): раунд ETH/USD двигает и composite-рынки ETH-LST (курс LST/ETH × ETH/USD) — в том же отношении,
    что WETH. Без них залог cbETH оставался по старой цене при новой цене долга WETH (ложный shortfall)."""
    if not getattr(config, "MOONWELL_COMPOSITE_ETH", False) or not prices:
        return prices
    lst = set(getattr(config, "MOONWELL_ETH_COMPOSITE_SYMBOLS", None) or getattr(config, "LST_COLLATERAL_SYMBOLS", ()) or ())
    markets, by_market = getattr(book, "markets", None), getattr(feeds, "by_market", None)
    if not markets or not by_market:
        return prices
    with book._lock:
        mk = dict(markets)
    weth = [m for m in prices if getattr(mk.get(m), "symbol", "") == "WETH" and int(getattr(mk.get(m), "price", 0) or 0) > 0]
    if not weth:
        return prices
    num, den = int(prices[weth[0]]), int(mk[weth[0]].price)
    with feeds._lock:
        comps = [fi.m for fi in by_market.values() if fi.klass == "composite" and fi.symbol in lst]
    out = dict(prices)
    for m in comps:
        p = int(getattr(mk.get(m), "price", 0) or 0)
        if p > 0 and m not in out:
            out[m] = p * num // den
    return out


def _next_block_ts(block: int, ts: int) -> int:
    """block.timestamp строящегося блока (head + 1): до Denim ts + 2, после — base_time (секунды, 5 блоков на секунду)."""
    if block and block + 1 >= _bt.denim_block():
        return _bt.ts(block + 1)
    return int(ts) + _BLOCK_SEC


def _first_block(ts_min: int, origin: int) -> int:
    """Первый блок с ts ≥ ts_min: до Denim — от начала слотов книги (как было), после — services/base_time (С4b:
    head_ts − 2·head после Denim уже не начало слотов)."""
    n = n_star(ts_min, 0, origin)
    return _bt.first_block_at(ts_min) if n >= _bt.denim_block() else n


def _block_ts(n: int, origin: int) -> int:
    return _bt.ts(n) if n >= _bt.denim_block() else origin + 2 * n


def _send_offset(n_target: int) -> float:
    """С4b: после Denim окна fb1 нет — свой сдвиг от t(N*) (блок 200 мс)."""
    if n_target >= _bt.denim_block():
        return float(getattr(config, "MOONWELL_SEND_OFFSET_DENIM_SEC", -0.30))
    return float(config.MOONWELL_SEND_OFFSET_SEC)


def _reactive_target(head: int, ts: int, t_pass: float) -> tuple[int, int]:
    """MWRV2: (блок, его ts) — тот, что строится сейчас: head + 1 + дрейф прохода. С4b: после Denim — шаг 200 мс."""
    if not config.MOONWELL_REACTIVE_TARGET_DRIFT:
        return head + 1, ts
    el = time.monotonic() - t_pass
    if head + 1 >= _bt.denim_block():
        n = head + 1 + int(el // _bt.step_sec(head + 2))
        return n, _bt.ts(n)
    drift = int(el // 2)
    return head + 1 + drift, ts + 2 * drift


def _round_timing(log: dict, t_arm: float) -> str:
    """MW-RQ: q — очередь (хук → начало постановки), arm — постановка (кандидаты + отдача в подготовку выстрела),
    fb — кадр transmit: index и приём кадра → начало постановки. Нет меток (опрос, тест) — пусто."""
    out = ""
    enq = float(log.get("_mw_enq") or 0.0)
    if enq > 0:
        out += f" q={(t_arm - enq) * 1000:.0f}ms"
    out += f" arm={(time.time() - t_arm) * 1000:.0f}ms"
    sc = log.get("_scan") or {}
    if sc:
        out += f" scan={sc.get('mode')}:{sc.get('n')}/{sc.get('total')}:{sc.get('ms', 0):.0f}ms"
    recv = float(log.get("_fb_recv") or 0.0)
    if recv > 0:
        out += f" fb=idx{log.get('_fb_idx', -1)}+{(t_arm - recv) * 1000:.0f}ms"
    return out


def _fast_seed() -> set:
    """FP: быстрые агрегаторы — из .env и из файла прошлых доказательств."""
    out = set(getattr(config, "MOONWELL_FAST_PROXY_AGGS", ()) or ())
    path = str(getattr(config, "MOONWELL_FAST_PROXY_PATH", "") or "")
    if path:
        try:
            import json
            with open(path) as f:
                out |= {str(a).lower() for a in (json.load(f).get("fast") or [])}
        except FileNotFoundError:
            pass
        except Exception as exc:                         # noqa: BLE001
            print(f"[MW] fast proxy file {path}: {type(exc).__name__}: {str(exc)[:80]}")
    return out


def _save_fast(feeds: MoonwellFeeds) -> None:
    path = str(getattr(config, "MOONWELL_FAST_PROXY_PATH", "") or "")
    if not path:
        return
    try:
        import json
        import os
        with feeds._lock:
            fast = sorted(feeds.fast_aggs)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"fast": fast, "t": int(time.time())}, f)
        os.replace(tmp, path)
    except Exception as exc:                             # noqa: BLE001
        print(f"[MW] fast proxy save: {type(exc).__name__}: {str(exc)[:80]}")


_fast_probing: set = set()


def fast_proxy_verdict(proxy_round: int, secondary: int, round_id: int) -> str:
    """FP: «fast» — прокси обёртки уже отдаёт раунд R, а Atlas его не разлочил (secondary < R): так видит только
    быстрый прокси. «gated» — прокси ещё на старом раунде при неразлоченном R. Иначе «unknown» (разлок успел)."""
    agg_round = int(proxy_round) & ((1 << 64) - 1)       # roundId прокси = phaseId << 64 | раунд агрегатора
    if int(secondary) >= int(round_id):
        return "unknown"
    return "fast" if agg_round >= int(round_id) else "gated"


def _probe_fast(book: MoonwellBook, feeds: MoonwellFeeds, agg: str, proxy: str, round_id: int, t_block: int) -> None:
    """FP: доказательство по цепи (фоновый поток, 2 чтения): в блоке T+k прокси обёртки против slot 0xd агрегатора."""
    from services import validity_tx as _vt
    from services.moonwell_feeds import S_LATEST
    k = max(1, int(getattr(config, "MOONWELL_FAST_PROXY_PROBE_BLOCKS", 3)))
    b = int(t_block) + k
    try:
        time.sleep((k + 2) * 0.2)
        verdict, pr, sec = "unknown", 0, 0
        for attempt in range(3):
            try:
                raw = book._call(proxy, S_LATEST, b)
                pr = int.from_bytes(raw[0:32], "big") if raw and len(raw) >= 32 else 0
                _latest, sec = _vt.read_dual_hot(agg, block=hex(b))
                verdict = fast_proxy_verdict(pr, sec, round_id)
                break
            except Exception as exc:                     # noqa: BLE001 — блок ещё не у узла: повтор
                if attempt == 2:
                    print(f"[MW] fast proxy probe {agg[:10]} R={round_id}: {type(exc).__name__}: {str(exc)[:80]}")
                    return
                time.sleep(0.6)
        print(f"[MW] fast proxy probe {agg[:10]} R={round_id} blk=T+{k}: proxy={pr & ((1 << 64) - 1)} "
              f"secondary={sec} → {verdict}")
        if verdict == "fast" and feeds.mark_fast(agg):
            _save_fast(feeds)
            print(f"[MW] 🔺 {agg[:10]} — быстрый прокси Dual: дальше как OCR2 (платный разлок на transmit)")
    finally:
        with _round_lock:
            _fast_probing.discard(agg)


def _maybe_probe_fast(book: MoonwellBook, feeds: MoonwellFeeds, agg: str, markets: list, round_id: int,
                      t_block: int) -> None:
    if not getattr(config, "MOONWELL_DUAL_FAST_PROXY", False) or not t_block or feeds.is_fast(agg):
        return
    proxy = next((fi.proxy for fi in markets if getattr(fi, "proxy", "")), "")
    if not proxy:
        return
    with _round_lock:
        if agg in _fast_probing:
            return
        _fast_probing.add(agg)
    threading.Thread(target=_probe_fast, args=(book, feeds, agg, proxy, round_id, t_block),
                     daemon=True, name="mw_fast_probe").start()


def _arm_round(book: MoonwellBook, feeds: MoonwellFeeds, log: dict, *, state: WorkerState | None = None,
               now: float | None = None) -> None:
    event = decode_answer_updated(log)
    if event is None:
        return
    agg, answer, round_id, updated_at, block = event
    t_arm = time.time()
    dual_on = bool(config.MOONWELL_DUAL_WRAPPER)
    markets = feeds.markets_of(agg, True) if dual_on else feeds.markets_of(agg)
    if not markets or answer <= 0:
        return
    is_dual = dual_on and any(getattr(fi, "klass", "") == "dual_wrapper" for fi in markets)
    if is_dual:
        _maybe_probe_fast(book, feeds, agg, markets, round_id, block)   # FP: следующий раунд — уже как OCR2
    delay = max(x.delay for x in markets)
    # One formula for every wrapper: derive the current Base slot origin from the
    # atomic book tick, then ask moonwell_feeds for the first eligible block.
    with book._lock:
        head, head_ts = book.markets_block, getattr(book, "markets_ts", 0)
    target = _first_block(updated_at + delay, head_ts - 2 * head) if head and head_ts \
        else _bt.first_block_at(updated_at + delay)            # DN: без головы — base_time, не «delay/2 блоков»
    prices = feeds.pending_prices(agg, answer, True) if dual_on else feeds.pending_prices(agg, answer)
    prices = _with_eth_composites(book, feeds, prices)
    # accrue to the timestamp where Comptroller will apply the pending price.
    ts_target = updated_at + delay
    scan: dict = {}
    # MWE (13.11): раунд двигает и рынки composite (prices после _with_eth_composites) — счёт «wrsETH/wstETH-залог,
    # долг USDC» без рынка WETH отсекался фильтром рынков раунда (12.11 14:28 wrsETH $204, 10.11 wstETH $12 — «не кандидат»)
    cands = _candidates(book, ts=ts_target, prices=prices, round_markets={fi.m for fi in markets} | set(prices or {}),
                        scan=scan)
    log = {**log, "_scan": scan}
    info = {"agg": agg, "round": round_id, "n_star": target, "cands": cands}
    # Every round is printed, also with 0 candidates: a silent shadow must be
    # distinguishable from a hook that never delivers (L3_PREP §18).
    lead = ts_target - (time.time() if now is None else now)
    with _round_lock:
        _stats["rounds"] += 1
        _stats["round_cands"] += bool(cands)
        _stats["round_late"] += lead < 0
    tag = "Dual" if is_dual else "OCR2"
    if not cands:
        print(f"[MW] {tag} {agg[:10]} round={round_id} N*={target} candidates=0 lead={lead:+.1f}s"
              f"{_round_timing(log, t_arm)}")
        return
    from workers import moonwell_shot as shot
    offsets = shot.send_offsets(config.MOONWELL_SERIES, _send_offset(target),
                                config.MOONWELL_SERIES_GAP_SEC)
    if is_dual:
        paid_w = ({fi.m: fi.feed for fi in markets if getattr(fi, "klass", "") == "dual_wrapper" and fi.feed}
                  if _paid_dual_on() else {})
        n_cut = _arm_dual(book, markets, cands, agg=agg, round_id=round_id, updated_at=updated_at,
                          n_unlock=target, ts_unlock=ts_target, head=head, head_ts=head_ts, offsets=offsets,
                          state=state, now=now, pending_prices=prices, paid_wrappers=paid_w, t_block=block)
        print(f"[MW] Dual {agg[:10]} round={round_id} N*={target}|{n_cut} candidates={len(cands)} "
              f"lead={lead:+.1f}s{_round_timing(log, t_arm)}")
        return
    # event's updatedAt is authoritative for the wrapper condition; Base nominal slots
    # map target block to it deterministically for the scheduler.
    t_sends = [ts_target + o for o in offsets]
    # MW-PAID: обёртка раунда = фид залога → платный разлок сейчас (arm_paid сам откатится к N*, если мало)
    wrappers = ({fi.m: fi.feed for fi in markets if getattr(fi, "klass", "") == "ocr2_wrapper" and fi.feed}
                if getattr(config, "MOONWELL_PAID_UNLOCK", False) else {})
    for i, cand in enumerate(cands[:int(config.MOONWELL_MAX_SHOTS_PER_ROUND)]):
        if wrappers:
            shot.submit(shot.arm_paid, cand, book, wrappers=wrappers, t_sends=t_sends, ts_target=ts_target,
                        n_target=target, round_key=(agg, round_id), lane_idx=i, urgent=True)
        else:
            shot.submit(shot.arm, cand, book, kind="ocr2", t_sends=t_sends, ts_target=ts_target,
                        n_target=target, round_key=(agg, round_id), lane_idx=i)
        if state is not None:
            suppress_blocks = max(1, int(float(config.MOONWELL_REACTIVE_COOLDOWN_SEC) / _bt.step_sec(target) + 0.999))
            state.round_armed[cand["borrower"]] = target + suppress_blocks
            _watch_early(book, state, cand["borrower"], target, prices, {fi.m for fi in markets})
    print(f"[MW] OCR2 {agg[:10]} round={round_id} N*={target} candidates={len(cands)} lead={lead:+.1f}s"
          f"{_round_timing(log, t_arm)}")


def _dual_unlocked(book: MoonwellBook, proxy: str, updated_at: int) -> str:
    """Раунд Dual уже виден прокси (разлок Atlas)? ``yes`` / ``no`` / ``error`` — обёртка читает именно прокси,
    и после разлока его updatedAt = U transmit (R2: updatedAt = ts блока transmit 1 200/1 200)."""
    from services.moonwell_feeds import S_LATEST
    try:
        raw = book._call(proxy, S_LATEST, "latest")
        if not raw or len(raw) < 128:
            return "error"
        return "yes" if int.from_bytes(raw[96:128], "big") >= int(updated_at) else "no"
    except Exception as exc:                             # noqa: BLE001
        print(f"[MW] Dual unlock read {proxy[:10]}: {type(exc).__name__}: {str(exc)[:80]}")
        return "error"


def _arm_dual(book: MoonwellBook, markets: list, cands: list, *, agg: str, round_id: int, updated_at: int,
              n_unlock: int, ts_unlock: int, head: int, head_ts: int, offsets: list, state: WorkerState | None,
              now: float | None, pending_prices: dict | None = None, paid_wrappers: dict | None = None,
              t_block: int = 0) -> int:
    """MW-D: Dual-обёртка открывает цену в max(R, U+10). Разлок Atlas приходит в T+1 → N* = n_unlock (T+5);
    иначе cutoff Dual (ts > U + CUTOFF) → n_cut (T+6). Решаем за DECIDE с до отправки на n_unlock — по прокси;
    выстрел на пустой n_unlock стоил бы газ гонки (до десятков gwei, R3), поэтому один выбор, а не оба.
    MW-PAID-D (paid_wrappers): кандидат с залогом на обёртке раунда и оценкой ≥ порога получает платный выстрел,
    удержанный до cutoff; разлок Atlas (on_dual_unlock) или decide «yes» отправляют его сразу. Такой кандидат
    в decide не стреляется второй раз. Возвращает n_cut."""
    origin = head_ts - 2 * head if head and head_ts else 0
    if origin:
        n_cut = max(n_unlock, _first_block(updated_at + int(config.MOONWELL_DUAL_CUTOFF_SEC) + 1, origin))
        ts_cut = _block_ts(n_cut, origin)
    else:
        n_cut, ts_cut = n_unlock + 1, ts_unlock + 2
    if state is not None:
        suppress_blocks = max(1, int(float(config.MOONWELL_REACTIVE_COOLDOWN_SEC) / _bt.step_sec(n_cut) + 0.999))
        prices = pending_prices if pending_prices is not None else {}
        for cand in cands[:int(config.MOONWELL_MAX_SHOTS_PER_ROUND)]:
            state.round_armed[cand["borrower"]] = n_cut + suppress_blocks
            _watch_early(book, state, cand["borrower"], n_unlock, prices, {fi.m for fi in markets})
    proxy = markets[0].proxy
    t_decide = ts_unlock + min(offsets) - float(config.MOONWELL_DUAL_DECIDE_SEC)
    wait = t_decide - (time.time() if now is None else now)
    if paid_wrappers:
        from workers import moonwell_shot as shot
        with _round_lock:
            _dual_paid[agg] = (int(t_block), n_cut, set())
        for i, cand in enumerate(cands[:int(config.MOONWELL_MAX_SHOTS_PER_ROUND)]):
            shot.submit(_arm_paid_dual, cand, book, agg=agg, t_block=int(t_block), wrappers=paid_wrappers,
                        hold_until=ts_cut + min(offsets), ts_target=ts_cut, n_hold=n_cut,
                        round_key=(agg, round_id), lane_idx=i)

    def decide():
        verdict = _dual_unlocked(book, proxy, updated_at) if proxy else "error"
        if verdict == "yes":
            n, ts = n_unlock, ts_unlock
        else:
            n, ts = n_cut, ts_cut
        from workers import moonwell_shot as shot
        with _round_lock:
            ent = _dual_paid.get(agg)
            paid = set(ent[2]) if paid_wrappers and ent and ent[0] == int(t_block) else set()
        if verdict == "yes":                     # разлок прошёл мимо ленты — платные уходят сейчас
            for b in paid:
                shot.fire_now(b, n_cut)
        shots = 0
        for i, cand in enumerate(cands[:int(config.MOONWELL_MAX_SHOTS_PER_ROUND)]):
            if cand["borrower"] in paid:
                continue
            shot.submit(shot.arm, cand, book, kind="dual", t_sends=[ts + o for o in offsets], ts_target=ts,
                        n_target=n, round_key=(agg, round_id), lane_idx=i)
            shots += 1
        print(f"[MW] Dual {agg[:10]} round={round_id} unlock={verdict} → N*={n} shots={shots}"
              + (f" paid={len(paid)}" if paid_wrappers else ""))

    if wait <= 0:
        decide()
    else:
        t = threading.Timer(wait, decide)
        t.daemon = True
        t.start()
    return n_cut


def _watch_early(book: MoonwellBook, state: WorkerState, borrower: str, n_target: int, prices: dict,
                 round_markets: set) -> None:
    """R6: remember the round's pending price per market (with the applied one at arm time)."""
    if not getattr(config, "MOONWELL_EARLY_UNLOCK", False) or not prices:
        return
    markets = getattr(book, "markets", None)
    lock = getattr(book, "_lock", None)
    if not markets or lock is None:
        return
    with lock:
        watch = {m: (markets[m].price, int(prices[m])) for m in round_markets if m in prices and m in markets}
    if watch:
        state.round_pending[borrower] = (int(n_target), watch)


def _price_applied(applied: int, before: int, pending: int) -> bool:
    """The book's applied price has moved to the pending one (to 1e-6: getUnderlyingPrice rounding)."""
    if pending <= 0 or applied == before:
        return False
    return abs(applied - pending) * 10 ** 6 <= pending


def _early_unlock(book: MoonwellBook, state: WorkerState) -> None:
    """R6: a paid early unlock (`updatePriceEarlyAndLiquidate`) applies the round price for everyone before N*.
    Our signed shot then fires now; without one, reactive suppression is lifted for the borrower."""
    if not state.round_pending:
        return
    from workers import moonwell_shot as shot
    with book._lock:
        head = book.markets_block
        applied = {m: mk.price for m, mk in book.markets.items()}
    for borrower, (n_target, watch) in list(state.round_pending.items()):
        if head >= n_target:                     # N* reached: the regular path owns it
            state.round_pending.pop(borrower, None)
            continue
        if not all(_price_applied(applied.get(m, 0), before, pend) for m, (before, pend) in watch.items()):
            continue
        state.round_pending.pop(borrower, None)
        woke = shot.fire_now(borrower, n_target)
        if not woke:
            state.round_armed.pop(borrower, None)
        with _round_lock:
            _stats["early_unlock"] = _stats.get("early_unlock", 0) + 1
        print(f"[MW] early unlock {borrower[:10]} head={head} N*={n_target}: "
              f"{'fire now ' + str(woke) if woke else 'reactive unsuppressed'}")


# SVC (18.11): кэш оценки стоящей позиции. До него каждая позиция под водой раз в STANDING_RETRY_SEC гоняла
# best_plan → plan_split по всем парам (чистый Python по пулам) только чтобы решить «пыль < $5»: поток moonwell
# 15.4 с CPU/мин, из них ≈77% — эта оценка; с ростом числа позиций под водой (сухие рынки 17.11) машина ушла
# за потолок Lightsail (кредиты 0, steal 50%). План зависит от квоты пары (repay/redeem: долг, цены оракула,
# кэш рынка — пополнение кэша меняет квоту) и от пулов. Ключ — пары + квоты в корзинах 5% (log-шаг): изменилась
# позиция/цена/кэш — пересчёт сразу; изменились только пулы — пересчёт не позже MOONWELL_STANDING_VALUE_TTL_SEC.
_sv_cache: dict[str, tuple] = {}          # borrower -> (key, t, value)
_sv_lock = threading.Lock()
_sv_stats = {"hit": 0, "miss": 0}


def _sv_bucket(x) -> int:
    try:
        v = int(x)
    except (TypeError, ValueError):
        return -1
    return 0 if v <= 0 else int(round(math.log(v) / _SV_LOG_STEP)) + 1


_SV_LOG_STEP = math.log(1.05)


def _sv_key(pairs: list):
    """Отпечаток квот пар кандидата; None — нечем отпечатать (считать без кэша)."""
    key = []
    for p in pairs:
        q = p.get("quote") if isinstance(p, dict) else None
        if not isinstance(q, dict) or "m_loan" not in p or "m_coll" not in p:
            return None
        key.append((str(p["m_loan"]).lower(), str(p["m_coll"]).lower(),
                    _sv_bucket(q.get("repay")), _sv_bucket(q.get("redeem"))))
    return tuple(key)


def _sv_heartbeat(state) -> str:
    """Хвост heartbeat: попадания/промахи кэша оценки стоящих позиций с прошлого heartbeat."""
    with _sv_lock:
        hit, miss, size = _sv_stats["hit"], _sv_stats["miss"], len(_sv_cache)
    prev = state.hb_prev
    return (f" sv_cache hit={hit - prev.get('_sv_hit', 0)} miss={miss - prev.get('_sv_miss', 0)} size={size}"
            if hit or miss else "")


def _sv_clear() -> None:
    with _sv_lock:
        _sv_cache.clear()


def _standing_value(book: MoonwellBook, cand: dict) -> float:
    """Оценка стоящей позиции для фильтра пыли. Премия оракула занижает разлок с ценой залога ≈ 0 (15.02 cbETH:
    оракул $0.2–3, рынок $4k–65k на повтор) → MW-REST: лучший план по пулам (без RPC); нет маршрута — 0.
    SVC: результат кэшируется по отпечатку квот (см. _sv_cache)."""
    gross = float(cand["pair"].get("gross_usd", 0) or 0)
    if not getattr(config, "MOONWELL_PAIR_BY_PLAN", False):
        return gross
    from workers import moonwell_shot as shot
    pairs = shot.cand_pairs(cand)
    ttl = float(getattr(config, "MOONWELL_STANDING_VALUE_TTL_SEC", 0.0) or 0.0)
    borrower = str(cand.get("borrower") or "").lower()
    key = _sv_key(pairs) if ttl > 0 and borrower else None
    now = time.monotonic()
    if key is not None:
        with _sv_lock:
            hit = _sv_cache.get(borrower)
            if hit is not None and hit[0] == key and now - hit[1] < ttl:
                _sv_stats["hit"] += 1
                return hit[2]
    with book._lock:
        markets = dict(book.markets)
    pl, _pair, _err = shot.best_plan(pairs, markets)
    value = float(pl["est_usd"]) if pl is not None else 0.0
    if key is not None:
        with _sv_lock:
            _sv_stats["miss"] += 1
            _sv_cache[borrower] = (key, now, value)
            if len(_sv_cache) > 20_000:                     # не расти бесконечно: выкинуть просроченные
                for b in [b for b, v in _sv_cache.items() if now - v[1] >= ttl]:
                    del _sv_cache[b]
    return value


def _reactive(book: MoonwellBook, state: WorkerState, *, ts: int, now: float | None = None) -> None:
    global _near
    if not config.MOONWELL_REACTIVE:
        return
    accounts, markets, _cf, _li = _snapshot(book)
    now = time.time() if now is None else now
    crossed = set()
    standing = set()       # SF (15.10): уже под водой без перехода — повтор раз в STANDING_RETRY_SEC
    standing_retry = float(getattr(config, "MOONWELL_STANDING_RETRY_SEC", 30.0) or 0.0)
    previous_by_borrower: dict[str, int | None] = {}
    on_liq = bool(getattr(config, "MOONWELL_STANDING_ON_LIQ", False))
    book_liq = dict(getattr(book, "liquidated", None) or {}) if on_liq else {}
    from workers import moonwell_shot as shot
    # LS (24.10): начисление рынка зависит только от рынка и ts — один раз за тик, а не на каждый счёт
    # (~1.9k счетов × рынки × dataclasses.replace = ~10% CPU le-base при исчерпанных кредитах Lightsail).
    # ts=0 ниже — liquidity не начисляет повторно; результат до единицы тот же, что shortfall_at(..., ts=ts).
    accrued = {m: mk.accrued(ts) for m, mk in markets.items()}
    near_on = bool(getattr(config, "MOONWELL_ROUND_NEAR", False))
    near_map: dict[str, tuple] = {}
    # CR (30.10): кэш рынка залога 0 → появился. Переход под воду при сухом залоге даёт пару-пыль (кулдаун),
    # а выкупаемым залог становится на чужом Mint — это не переход, и SF ждал 30 с; конкурент брал в +0/+1 бл.
    refilled: set[str] = set()
    if getattr(config, "MOONWELL_CASH_REFILL", False):
        for m, mk in markets.items():
            dry = mwtg._cash_dry(mk)
            if state.cash_dry.get(m) and not dry:
                refilled.add(m)
            state.cash_dry[m] = dry
    n_refill = 0
    for borrower, acc in accounts.items():
        if not acc.borrow:
            continue
        try:
            sf = shot.shortfall_at(acc, accrued, ts=0)
        except (KeyError, ValueError, ZeroDivisionError) as exc:
            print(f"[MW] reactive skip {borrower[:10]}: {type(exc).__name__}")
            continue
        if near_on:
            try:   # нет записи — раунд посчитает счёт сам (безопасная сторона)
                near_map[borrower] = (getattr(acc, "block", 0), hf(acc, accrued))
            except Exception:                            # noqa: BLE001
                pass
        previous = state.shortfall.get(borrower)
        previous_by_borrower[borrower] = previous
        # The same price transition was already prepared from OCR2; at N* it must
        # not become a second reactive shot.
        # Suppress the same OCR2 transition through a short post-N* window. This
        # also covers a first observed tick at N*+1 when N* itself was missed.
        if state.round_armed.get(borrower, -1) >= book.markets_block:
            state.shortfall[borrower] = sf
            continue
        state.shortfall[borrower] = sf
        since = now - state.reactive_at.get(borrower, 0.0)
        if previous is not None and previous <= 0 < sf and since >= float(config.MOONWELL_REACTIVE_COOLDOWN_SEC):
            crossed.add(borrower)
        elif sf > 0 and on_liq and book_liq.get(borrower, 0) > state.liq_seen.get(borrower, 0):
            # MW-REST: позицию только что ликвидировали (чужие или мы), остаток под водой — повтор сразу.
            # 15.02: 75 из 98 повторных ликвидаций — на +2…+15 бл. от предыдущей, SF раз в 30 с их не достаёт.
            state.liq_seen[borrower] = book_liq[borrower]
            standing.add(borrower)
        elif sf > 0 and refilled and not refilled.isdisjoint(acc.m_balance):
            standing.add(borrower)
            n_refill += 1
        elif sf > 0 and standing_retry > 0 and since >= standing_retry:
            # SF (пролив 15.10): 0x2d7a6b61 USDC→AERO стоял с HF=0.77 с рестарта 17 мин, перехода
            # 0→shortfall не было ни разу (первое наблюдение уже под водой / пулы AERO появились
            # после) — конкурент взял $1 326 премии, у нас «не кандидат». Стоящую позицию
            # повторяем раз в STANDING_RETRY_SEC через ту же предпроверку контракта.
            standing.add(borrower)
    if near_on:
        _near = (time.time(), near_map, {m: (mk.price, mk.cf) for m, mk in markets.items()})
    if n_refill:                                   # USDC мигает 0↔кэш часто — печать только при стоящих позициях
        print(f"[MW] cash refill {','.join(markets[m].symbol or m[:10] for m in sorted(refilled))} "
              f"block={book.markets_block} standing={n_refill}")
    if not crossed and not standing:
        return
    cands = _candidates(book, ts=ts, only=crossed | standing)
    min_standing = float(getattr(config, "MOONWELL_STANDING_MIN_USD", 5.0))
    armed = 0
    n_standing = 0
    n_dust = 0
    dust_usd = float(getattr(config, "MOONWELL_DUST_USD", 0.0) or 0.0)
    dust_cap = int(getattr(config, "MOONWELL_DUST_PER_PASS", 0) or 0)
    t_pass = time.monotonic()
    for cand in cands:
        if cand["borrower"] in standing:
            if _standing_value(book, cand) < min_standing:
                state.reactive_at[cand["borrower"]] = now      # пыль: не гонять предпроверку
                continue
            n_standing += 1
        if dust_usd > 0 and float(cand["pair"].get("gross_usd", 0) or 0) < dust_usd:
            # MWRV2: пыли не больше dust_cap за проход (кандидаты по убыванию премии — крупные раньше)
            if n_dust >= dust_cap:
                state.reactive_at[cand["borrower"]] = now
                continue
            n_dust += 1
        # MWRV2: цель — блок, который строится сейчас, а не голова начала прохода (предпроверки идут по очереди)
        n_target, ts_target = _reactive_target(book.markets_block, ts, t_pass)
        # Live requires the contract's own latest-state preflight before a signature.
        # Shadow deliberately keeps observing candidates without a signing-capable call.
        verdict = (_check_liquidatable(book, cand, ts=ts_target, number=n_target)
                   if config.moonwell_mode() == "live" else "yes")
        if verdict == "error":
            # Three-valued gate: RPC/preflight failure is not a negative transition.
            # Restore the previous observation so the next successful read can retry.
            previous = previous_by_borrower.get(cand["borrower"])
            if previous is None:
                state.shortfall.pop(cand["borrower"], None)
            else:
                state.shortfall[cand["borrower"]] = previous
            continue
        if verdict == "no":
            state.reactive_at[cand["borrower"]] = now
            continue
        # The tx is sent now and lands in the block being built: target = head + 1 (+ drift прохода).
        if config.MOONWELL_REACTIVE_TARGET_DRIFT:
            n_target, ts_target = _reactive_target(book.markets_block, ts, t_pass)
        shot.submit(shot.arm, cand, book, kind="reactive", t_sends=[time.time()], ts_target=ts_target,
                    n_target=n_target, round_key=("reactive", cand["borrower"], n_target),
                    lane_idx=armed, urgent=True)
        state.reactive_at[cand["borrower"]] = now
        armed += 1
    for borrower in standing - {c["borrower"] for c in cands}:
        state.reactive_at[borrower] = now                       # без пары/маршрута — тоже не чаще
    with _round_lock:
        _stats["reactive"] += armed
        _stats["standing"] = _stats.get("standing", 0) + n_standing
    if armed:
        print(f"[MW] reactive crosses={armed} block={book.markets_block}"
              + (f" standing={n_standing}" if n_standing else ""))


def _is_transport_error(exc: Exception) -> bool:
    raw = str(exc)
    # Keep quota/auth semantics exactly aligned with rpc_protocol_pool: these
    # are provider availability failures, not deterministic contract answers.
    from services.rpc_protocol_pool import _is_quota_or_auth_error
    if _is_quota_or_auth_error(raw):
        return True
    msg = raw.lower()
    if "revert" in msg:
        return False
    # 20.10: -32603 «Internal error» и -32001 «block not found» (узел отстал от номера
    # тика, взятого у соседа по round-robin) — сбой узла, не ответ контракта. Без них
    # тик падал на первом же сбойном узле: 1 433 tick error за ночь, без ротации.
    return any(x in msg for x in ("429", "403", "timeout", "connection", "rate limit", "http 5", "503",
                                  "32603", "internal error", "32001", "block not found", "header not found"))


def _preflight_reserved(data: bytes, overrides: dict | None, accept: tuple = (0,)) -> bool:
    """MW-ANKR (23.10): предпроверка reactive через выделенный узел confirm Morpho (Ankr) — мимо лимита
    MOONWELL_RPC_MAX_RPS и общего пула (22.10 22:20 взяли в N*+2, до конца N*+1 не хватило ~200 мс).
    True — контракт ответил «ликвидируем». Всё прочее (нет узла / потолок / сбой / «нет» / revert) → False,
    и решает бесплатный пул как раньше: «нет» отставшего на блок узла не должно хоронить свежий переход."""
    if not getattr(config, "MOONWELL_PREFLIGHT_RESERVED", False):
        return False
    try:
        from workers import morpho_gate
        w3 = morpho_gate.take_reserved_w3()
    except Exception:
        w3 = None
    if w3 is None:
        return False
    from workers import moonwell_shot as shot
    t0 = time.monotonic()
    try:
        ok = shot.decode_check(_eth_call(w3, config.MOONWELL_CONTRACT_ADDRESS, data, "latest", overrides))[0] in accept
    except Exception as exc:
        ok = False
        if "revert" not in str(exc).lower():
            with _round_lock:
                _stats["preflight_resv_err"] += 1
            print(f"[MW] reactive preflight reserved: {type(exc).__name__}: {str(exc)[:80]} → бесплатный пул")
            return False
    with _round_lock:
        _stats["preflight_resv"] += 1
    print(f"[MW] reactive preflight reserved {'yes' if ok else 'no → бесплатный пул'} "
          f"{1000 * (time.monotonic() - t0):.0f}ms")
    return ok


def _check_liquidatable(book: MoonwellBook, cand: dict, *, ts: int | None = None, number: int | None = None,
                        accept_no_cash: bool = False) -> str:
    """Return ``yes``, ``no`` (contract answer), or ``error`` (transport only).
    ``ts``/``number`` — context of the block being built (blockOverrides): a shortfall
    that exists only with interest up to ts(N) is "healthy" at plain ``latest``.
    accept_no_cash (MWCL, cash push): reason 5 «нет кэша» = ликвидируема, кэш пришёл пушем после latest."""
    if not config.MOONWELL_CONTRACT_ADDRESS:
        return "error"
    from workers import moonwell_shot as shot
    pair = cand["pair"]
    try:
        data = shot.encode_check(pair["m_loan"], pair["m_coll"], cand["borrower"], pair["quote"]["repay"])
        ov = None
        if ts is not None:
            ov = {"time": hex(int(ts))}
            if number is not None:
                ov["number"] = hex(int(number))
        accept = (0, 5) if accept_no_cash else (0,)
        if _preflight_reserved(data, ov, accept):
            return "yes"
        raw = (book._call(config.MOONWELL_CONTRACT_ADDRESS, data, "latest") if ov is None
               else book._call(config.MOONWELL_CONTRACT_ADDRESS, data, "latest", overrides=ov))
        # decode_check deliberately remains inside the guarded call: a short or
        # malformed response is an unread RPC result, not a contract rejection.
        return "yes" if shot.decode_check(raw)[0] in accept else "no"
    except Exception as exc:
        print(f"[MW] reactive preflight {cand['borrower'][:10]}: {type(exc).__name__}")
        try:
            from web3.exceptions import ContractLogicError
            is_revert = isinstance(exc, ContractLogicError)
        except Exception:
            is_revert = False
        is_revert = is_revert or "execution reverted" in str(exc).lower()
        return "no" if is_revert else "error"


def _drain_rounds(book: MoonwellBook, feeds: MoonwellFeeds, state: WorkerState) -> None:
    """OCR2 is latency-sensitive: drain before any logs/refresh work."""
    with _drain_lock:
        # MW-RQ: сброс до разбора — раунд, пришедший во время разбора, снова поднимет событие
        _round_ready.clear()
        while True:
            try:
                log = _rounds.get_nowait()
            except queue.Empty:
                break
            _arm_round(book, feeds, log, state=state)


def _drain_between(book: MoonwellBook, feeds: MoonwellFeeds, state: WorkerState) -> None:
    """R7: drain queued rounds between pass phases (logs / refresh) — a pass is 1.4 s p50, up to 6.5 s;
    a round arriving at its start would otherwise lose that much of its ~10 s lead."""
    if _round_ready.is_set() or not _rounds.empty():
        _drain_rounds(book, feeds, state)


def _round_loop(book: MoonwellBook, feeds: MoonwellFeeds, state: WorkerState, stop: threading.Event) -> None:
    """MW-RQ: свой поток раундов — раунд ставится в миг хука, а не между фазами прохода (p50 1.4 с).
    Проход по-прежнему разбирает очередь (_drain_between) — страховка, если поток упал."""
    while not (KILL_EVENT.is_set() or stop.is_set()):
        if not _round_ready.wait(1.0) or stop.is_set():
            continue
        try:
            _drain_rounds(book, feeds, state)
        except Exception as exc:                         # noqa: BLE001 — поток раундов не умирает от раунда
            print(f"[MW] round thread error: {type(exc).__name__}: {str(exc)[:160]}")


def _refresh_feeds_async(book: MoonwellBook, feeds: MoonwellFeeds, state: WorkerState) -> None:
    """Hourly chain walk is cold work; never block an OCR2 lead window on it."""
    try:
        # The wrapper answer and Comptroller price must be from one sealed block.
        # A ``latest`` call for each can cross a transmit and incorrectly exile a
        # good market for the next hour.
        with book._lock:
            block = book.markets_block
        feeds.resolve(book.markets, book.feeds, block=block or "latest")
        with _round_lock:
            _ocr2_aggs.clear()
            _ocr2_aggs.update(feeds.ocr2_aggregators(True) if config.MOONWELL_DUAL_WRAPPER else feeds.ocr2_aggregators())
        state.last_feeds = time.time()
    except Exception as exc:
        print(f"[MW] feeds refresh: {type(exc).__name__}: {str(exc)[:120]}")
    finally:
        state.feeds_inflight = False


def run_once(book: MoonwellBook, feeds: MoonwellFeeds, *, state: WorkerState | None = None, log_reader=_logs) -> int:
    """Один блоковый проход; вынесен для тестов без сети и потоков."""
    state = state or WorkerState()
    block, ts = book.tick("latest")
    _drain_rounds(book, feeds, state)
    flt = mwgov.extend_filter(book.log_filter())   # MW-GOV: + TemporalGovernor, без новых getLogs
    # Cursor, never just the current head: a 1s loop otherwise silently misses a
    # sealed Base block and repeats a still-pending one.
    # A free endpoint may allow only a 100-block range.  Read several such
    # ranges while recovering the seed backlog, but leave enough time for the
    # next tick/round drain.  A failed range is deliberately not advanced: the
    # book maintenance below still runs and the same cursor is retried later.
    batches = max(1, int(config.MOONWELL_CATCHUP_BATCHES))
    for _ in range(batches):
        frm = state.last_log_block + 1 if state.last_log_block else block
        if frm > block:
            break
        to = min(block, frm + max(1, int(config.MOONWELL_CATCHUP_WINDOW)) - 1)
        try:
            rows = log_reader(frm, to, flt)
        except Exception as exc:
            # 22.10: голова — от узла protocol pool, логи — от узла logs pool, отставшего на блок
            # (-32602 «block range extends beyond current head»): не сбой, повтор на следующем проходе.
            if "beyond current head" in str(exc).lower():
                with _round_lock:
                    _stats["logs_ahead"] += 1
                break
            print(f"[MW] logs {frm}-{to}: {type(exc).__name__}: {str(exc)[:120]} (cursor retained)")
            break
        for log in rows:
            try:  # MW-TG §4.3: до apply_log — книга ещё «до ликвидации» (кто был кандидатом)
                mwtg.on_log(book, state, log, head=block, head_ts=ts)
            except Exception as exc:  # observability must never stop the worker
                print(f"[MW_TG] on_log: {type(exc).__name__}: {str(exc)[:120]}")
            book.apply_log(dict(log))
        state.last_log_block = max(state.last_log_block, to)
        _drain_between(book, feeds, state)        # R7: a round never waits for the whole catch-up
    try:
        _early_unlock(book, state)                # R6: right after the tick that read applied prices
    except Exception as exc:  # never stop the pass on the watch
        print(f"[MW] early unlock: {type(exc).__name__}: {str(exc)[:120]}")
    dirty = list(book.dirty)
    if dirty:
        book.refresh(dirty, block)
        _drain_between(book, feeds, state)
    now = time.time()
    if now - state.last_hot >= float(config.MOONWELL_HOT_REFRESH_SEC):
        book.refresh(book.tiers()["hot"], block)
        state.last_hot = now
        _drain_between(book, feeds, state)
    if now - state.last_full >= float(config.MOONWELL_FULL_REFRESH_SEC):
        addrs = list(book.accounts)
        part = addrs[state.full_cursor:state.full_cursor + _REFRESH_BATCH]
        book.refresh(part, block)
        state.full_cursor = 0 if state.full_cursor + _REFRESH_BATCH >= len(addrs) else state.full_cursor + _REFRESH_BATCH
        if state.full_cursor == 0:
            state.last_full = now
        _drain_between(book, feeds, state)
    _reactive(book, state, ts=_next_block_ts(block, ts), now=now)   # DN: после Denim следующий блок — +0.2 с
    with _round_lock:
        _stats["ticks"] += 1
        _stats["last_block"] = block
        if state.last_log_block > _stats["log_cursor"]:
            _progress.mark("moonwell")
        _stats["log_cursor"] = state.last_log_block
        _stats["lag"] = max(0, block - state.last_log_block)
        _stats["feeds_at"] = state.last_feeds
    try:  # MW-TG §4.2/§4.5
        mwtg.on_tick(book, state)
    except Exception as exc:
        print(f"[MW_TG] on_tick: {type(exc).__name__}: {str(exc)[:120]}")
    return block


def _heartbeat(state: WorkerState, now: float) -> None:
    """Completeness line for shadow acceptance: what arrived since the previous one."""
    from workers import moonwell_shot as shot
    with _round_lock:
        cur = dict(_stats, queued=_rounds.qsize())
    sh = shot.get_stats()
    cur["would_fire"] = sh.get("would_fire", 0)
    d = {k: cur[k] - state.hb_prev.get(k, 0) for k in
         ("rounds", "round_cands", "round_late", "round_dedup", "round_dropped", "reactive", "errors", "ticks",
          "would_fire", "logs_ahead", "round_undecoded", "preflight_resv", "preflight_resv_err")}
    ms = sorted(state.pass_ms)
    p50 = ms[len(ms) // 2] if ms else 0.0
    mx = ms[-1] if ms else 0.0
    skips = ",".join(f"{k}={v}" for k, v in sorted(sh.get("skips", {}).items())) or "-"
    print(f"[MW] heartbeat {(now - state.last_heartbeat) / 60 if state.last_heartbeat else 0:.0f}m: "
          f"rounds={d['rounds']} cands={d['round_cands']} late={d['round_late']} dedup={d['round_dedup']} "
          f"dropped={d['round_dropped']} queued={cur['queued']} reactive={d['reactive']} would_fire={d['would_fire']} "
          f"tick_err={d['errors']} ticks={d['ticks']} pass_ms p50={p50:.0f} max={mx:.0f} "
          f"block={cur['last_block']} cursor={cur['log_cursor']} lag={cur['lag']} logs_ahead={d['logs_ahead']} "
          f"aggs={len(_ocr2_aggs)} skips_total[{skips}]"
          + (f" undecoded={d['round_undecoded']}" if d["round_undecoded"] else "")
          + (f" preflight_resv={d['preflight_resv']}/err={d['preflight_resv_err']}"
             if d["preflight_resv"] or d["preflight_resv_err"] else "")
          + _sv_heartbeat(state))
    state.hb_prev = {k: cur[k] for k in d}
    with _sv_lock:
        state.hb_prev.update(_sv_hit=_sv_stats["hit"], _sv_miss=_sv_stats["miss"])
    state.pass_ms.clear()
    state.last_heartbeat = now


def _seed_path() -> str:
    """Свежее из двух: посев (config) или снимок воркера на курсоре логов. Битый/чужой снимок — посев."""
    import gzip
    import json
    import os
    path = config.MOONWELL_STATE_PATH
    if not path or not os.path.exists(path):
        return config.MOONWELL_SEED_PATH
    try:
        with gzip.open(path, "rt") as f:
            st = int(json.load(f)["block"])
        with gzip.open(config.MOONWELL_SEED_PATH, "rt") as f:
            sd = int(json.load(f)["block"])
    except Exception as exc:                            # noqa: BLE001
        print(f"[MW] state snapshot unreadable ({type(exc).__name__}: {str(exc)[:80]}) — seed")
        return config.MOONWELL_SEED_PATH
    return path if st > sd else config.MOONWELL_SEED_PATH


def _save_state_async(book: MoonwellBook, state: WorkerState, now: float) -> None:
    """Снимок набора адресов на курсоре — только без отставания (иначе курсор отстаёт от набора); запись в фоне."""
    path = config.MOONWELL_STATE_PATH
    if (not path or state.state_inflight or now - state.last_state_save < float(config.MOONWELL_STATE_SAVE_SEC)):
        return
    with _round_lock:
        caught_up = _stats["lag"] == 0
    if not caught_up or not state.last_log_block:
        return
    d = book.compact(state.last_log_block)            # копия под замком книги, в этом потоке — консистентно с курсором
    state.state_inflight = True
    state.last_state_save = now

    def _write():
        try:
            book.write_compact(path, d)
        except Exception as exc:                        # noqa: BLE001
            print(f"[MW] state save failed: {type(exc).__name__}: {str(exc)[:120]}")
        finally:
            state.state_inflight = False

    threading.Thread(target=_write, daemon=True, name="mw_state_save").start()


def moonwell_worker() -> None:
    if not enabled():
        print("[MW] disabled (MOONWELL_ENABLED=off)")
        return
    # A free RPC can reject a single startup request.  Do not make the outer
    # supervisor declare the worker dead (and send TG) until bounded retries
    # through the normal protocol-pool rotation have been exhausted.
    retries = max(1, int(config.MOONWELL_STARTUP_RETRIES))
    for attempt in range(1, retries + 1):
        book = MoonwellBook(_call(), log=lambda x: print(f"[MW] {x}"))
        state = WorkerState()
        try:
            book.load_markets("latest")
            seed_path = _seed_path()
            live, dead, seed_block = book.seed_compact(seed_path)
            # Pin both halves of the self-check to this one sealed market snapshot.
            book.tick("latest")
            feeds = MoonwellFeeds(book._call)
            feeds.fast_aggs = _fast_seed()          # FP: до resolve — быстрые Dual сразу как OCR2
            feeds.resolve(book.markets, book.feeds, block=book.markets_block)
            _feeds_ref[0] = feeds
            state.last_feeds = time.time()
            with _round_lock:
                _ocr2_aggs.update(feeds.ocr2_aggregators(True) if config.MOONWELL_DUAL_WRAPPER else feeds.ocr2_aggregators())
            # first refresh establishes baseline shortfall: no historical shortfall fires.
            book.refresh(list(book.accounts), "latest")
            state.last_log_block = seed_block
            # Baseline must use the exact same accrued model as future reactive checks.
            _reactive(book, state, ts=_next_block_ts(int(getattr(book, "markets_block", 0) or 0),
                                                     getattr(book, "markets_ts", 0) or int(time.time())))
            src = "state" if seed_path != config.MOONWELL_SEED_PATH else "seed"
            print(f"[MW] started markets={len(book.markets)} {src}={live}/{dead} at {seed_block}; {feeds.summary()}")
            try:                                          # MWL: свои полосы — до первого выстрела
                from workers import moonwell_shot as _mws
                threading.Thread(target=_mws.warm_own_lanes, daemon=True, name="mw_own_lanes").start()
            except Exception as e:                        # noqa: BLE001
                print(f"[MW] own lanes warm error: {type(e).__name__}: {str(e)[:100]}")
            try:  # MW-TG §4.6
                mwtg.on_started(book, src=src, live=live, dead=dead, seed_block=seed_block,
                                aggs=len(ocr2_aggregators()))
            except Exception as exc:
                print(f"[MW_TG] on_started: {type(exc).__name__}: {str(exc)[:120]}")
            break
        except Exception as exc:
            if not _is_transport_error(exc) or attempt == retries:
                print(f"[MW] startup failed: {type(exc).__name__}: {exc}")
                try:
                    mwtg.on_startup_failed(exc)
                except Exception:
                    pass
                raise
            delay = float(config.MOONWELL_STARTUP_RETRY_SEC)
            print(f"[MW] startup transient {type(exc).__name__}: {str(exc)[:120]}; retry {attempt}/{retries} in {delay:g}s")
            if KILL_EVENT.wait(delay):
                return
    state.last_heartbeat = time.time()
    global _book
    _book = book
    with _round_lock:
        _stats["started_at"] = time.time()
        _stats["feeds_at"] = state.last_feeds
    mwtg.start_watchdog(get_stats, get_book=get_book)
    round_thread = bool(getattr(config, "MOONWELL_ROUND_THREAD", False))
    stop = threading.Event()                            # поток раундов живёт ровно столько, сколько проход
    if round_thread:
        threading.Thread(target=_round_loop, args=(book, feeds, state, stop), daemon=True,
                         name="mw_rounds").start()
        print("[MW] round thread started (MW-RQ)")
    if getattr(config, "MOONWELL_REST_PUSH", False):
        threading.Thread(target=_rest_loop, args=(book, state, stop), daemon=True, name="mw_rest_push").start()
        print("[MW] rest push thread started (MRP)")
    if getattr(config, "MOONWELL_CASH_PUSH", False):
        threading.Thread(target=_cash_loop, args=(book, state, stop), daemon=True, name="mw_cash_push").start()
        print("[MW] cash push thread started (CRP)")
    try:
        while not KILL_EVENT.is_set():
            try:
                t0 = time.time()
                run_once(book, feeds, state=state)
                with _round_lock:
                    _stats["err_streak"] = 0
                state.pass_ms.append((time.time() - t0) * 1000.0)
                _save_state_async(book, state, time.time())
                for borrower, until in list(state.round_armed.items()):
                    if state.last_log_block > until:
                        state.round_armed.pop(borrower, None)
                now = time.time()
                # Resolve in cold background; an OCR2 lead must never wait 30s for it.
                if not state.feeds_inflight and now - state.last_feeds >= float(config.MOONWELL_FEEDS_REFRESH_SEC):
                    state.feeds_inflight = True
                    threading.Thread(target=_refresh_feeds_async, args=(book, feeds, state), daemon=True,
                                     name="mw_feeds_refresh").start()
            except Exception as exc:  # RPC failure is not a verdict; preserve prior book.
                with _round_lock:
                    _stats["errors"] += 1
                    _stats["err_streak"] += 1
                print(f"[MW] tick error: {type(exc).__name__}: {str(exc)[:160]}")
            try:
                now = time.time()
                if now - state.last_heartbeat >= float(config.MOONWELL_HEARTBEAT_SEC):
                    _heartbeat(state, now)
            except Exception as exc:  # observability must never stop the worker
                print(f"[MW] heartbeat error: {type(exc).__name__}: {str(exc)[:120]}")
            # A preconf round has a finite 10s lead: wake immediately instead of donating
            # up to one second to the idle cadence. MW-RQ: раунды ставит свой поток — проход держит каденцию.
            # CUT (18.11): каденция прохода — MOONWELL_PASS_SEC (было 1.0 в коде); раунды — свой поток, кэш/остатки — свои.
            (KILL_EVENT if round_thread else _round_ready).wait(float(getattr(config, "MOONWELL_PASS_SEC", 1.0)))
    finally:
        stop.set()
