"""
Denim (R2 W1 С4a, 31.10): поток канонических блоков вместо флешблоков.

ЧТО МЕНЯЕТСЯ 05.11.2026 18:00 UTC (base/base v1.5.1)
────────────────────────────────────────────────────
Блок — 200 мс, флешблоков нет: `wss://mainnet.flashblocks.base.org/ws` замолчит, `pending` = последний блок
(docs.base.org/upgrades/denim/migrate-from-flashblocks: `newFlashblocks` → `newHeads`, `pendingLogs` → `logs`).
Тот же сигнал — AnswerUpdated, разлок Atlas, чужие ликвидации, наши tx — теперь приходит каноническими `logs`
и `newHeads`. Источник — publicnode WS из US-East (С3, Sepolia 29.10: блок за 22–25 мс до `timestampMs`,
первым в 99%); drpc молча теряет 97% `logs` — в этот список его не ставить.

РЕЖИМ (DENIM_MODE)
──────────────────
  auto — новый путь, когда цепь подтвердила Denim (С4d: шаг соседних заголовков < 2 с — base_time.observe_head),
         без рестарта; обратно не переключается. Метка `DENIM_ACTIVATION_TS` сама ничего не включает: при
         переносе хардфорка (два 2-с блока после метки) — `[DENIM] ⚠️` + TG, остаёмся в old; заголовков нет
         DENIM_CONFIRM_GRACE_SEC после метки — TG «не подтверждён». До решения поток в тени: подписки живы,
         логи считаются, но не разбираются (строка `[DENIM] 60s` в обоих состояниях);
  old  — поток не запускается, всё как до Denim (откат);
  new  — сразу (смоук против Sepolia).

ПОСЛЕ ПЕРЕКЛЮЧЕНИЯ
──────────────────
  logs  → те же обработчики flashblocks_feed (`_handle_answer_updated` / `_handle_liquidation` /
          `_handle_secondary_round`), тот же курсор блока и дедуп; порядок как у опроса — разлок после
          ликвидаций пачки (Atlas разлочивает и ликвидирует одной tx, выстрел по разлоку обязан знать, кого взяли);
  heads → живость пути (progress «flashblocks»), V6 `on_frame`, наши tx в теле блока, дочитка ликвидаций
          пропущенных блоков после переподключения;
  опрос `pending` и звонок потока молчат, пока поток здоров (`takes_over()`); заголовка нет дольше
  DENIM_STALE_SEC — опрос возвращается сам (pending = latest: хуже, но не слепота).
Время блока (`ts(n)`, cutoff SVR) — services/base_time (С4b), якорь — из заголовков здесь.
DS (01.11): ИСТОЧНИКИ ПАРАЛЛЕЛЬНО — DENIM_WS_LANES «виды=кольцо» (h — newHeads, l — logs); у каждой полосы
свой поток и своё кольцо запасных. Заголовок обрабатывается один раз (первый по номеру), лог — один раз
(блок, tx, logIndex, removed); дочитка пропусков — по общей голове. Строка `[DENIM] 60s` — `lanes=` (кто первым).
С4c: кадровые строки звонка (`transmit_frame` / `unlock_frame` / `fx_trail`) после метки молчат — вместо них
`[DENIM] transmit_block / unlock_block` (приём к timestampMs блока); `morpho_gate` после метки — без «зависимой»
ставки и без preconf-головы confirm.
С4e: статус перехода в TG (поток `denim_status`, только auto) — готовность за DENIM_STATUS_BEFORE_SEC до метки,
сводки через DENIM_STATUS_AFTER_SEC после включения, «поток молчит ≥ DENIM_STALE_ALERT_SEC» и «вернулся»;
/denim в боте — `status_text()`.
"""

from __future__ import annotations

import json
import os
import queue
import threading
import time

import requests

import config
import services.worker_health_monitor as _health
from core.kill_switch import KILL_EVENT
from services import base_time as _base_time
from services import flashblocks_feed as _fb
from services import progress_watch as _progress
from services.chainlink_aggregators import get_aggregator_map
from services.url_mask import mask_urls as _mask

_TOPICS = [_fb._T_ANSWER_UPDATED, _fb._T_SECONDARY_ROUND,
           _fb._T_AAVE_LIQ, _fb._T_MORPHO_LIQ, _fb._T_COMET_ABSORB]
_LIQ_TOPICS = [_fb._T_AAVE_LIQ, _fb._T_MORPHO_LIQ, _fb._T_COMET_ABSORB]
# MRP (06.11): LiquidateBorrow Moonwell (Compound v2: liquidator, borrower, repay, mColl, seize — без indexed) с mToken —
# пушем, добор остатка (путь 7) сразу, а не через проход книги (~2 с + getLogs). Адреса mToken — только в WS-подписке.
_T_MW_LIQ = "0x298637f684da70674f26509b10f07ec2fbc77a335ab1e7d6215a4b2484d8bb52"
_TOPICS = _TOPICS + [_T_MW_LIQ]
# CRP (09.11): Mint/RepayBorrow mToken — пополнение кэша сухого рынка залога (стоящие позиции открываются в N+2
# у конкурента, тик книги видел это в N+4). Фильтр по адресам mToken — только при MOONWELL_REST_PUSH (_watch).
_T_MW_MINT = "0x4c209b5fc8ad50758f13e2e1088ba56a560dff690a1c6fef26394f4c03821c4f"
_T_MW_REPAY = "0x1a2a22cb034d26d1854bdc6666a5b91fe25efbbb5dcad3b0355478d6f5c362a1"
# MWCL (13.11): и расход кэша — Redeem/Borrow (13.11 13:32 кэш cbETH выбрали за 3 блока, мы видели только Mint).
_T_MW_REDEEM = "0xe5b754fb1abb7f01b499791d0b820ae3b6af3424ac1c59768edb53f4ec31a929"
_T_MW_BORROW = "0x13ed6866d4e1ee6da46f845c46d7e54120883d75c5ea9a2dacc1c4ca8984ab80"
_T_MW_CASH = (_T_MW_MINT, _T_MW_REPAY, _T_MW_REDEEM, _T_MW_BORROW)
if getattr(config, "MOONWELL_CASH_PUSH", False):
    _TOPICS = _TOPICS + list(_T_MW_CASH)


def _watch(agg_map: dict) -> list:
    """Адреса подписки logs: фид flashblocks + mToken Moonwell (MOONWELL_REST_PUSH)."""
    out = list(_fb._watch_addresses(agg_map))
    if getattr(config, "MOONWELL_REST_PUSH", False):
        try:
            from workers import moonwell_worker as _mw
            out += [a for a in _mw.mtoken_addresses() if a not in out]
        except Exception:
            pass
    return out

_DRAIN_MAX = 2000                     # сообщений за одно дочитывание сокета (каскад — сотни логов в блок)

_state = {"active": False, "t_active": 0.0, "head": 0, "head_ts": 0, "t_head": 0.0, "url": "", "warned": ""}
_state_lock = threading.Lock()
_head_listeners: list = []           # SNH: fn(n) на каждую новую голову (после проверок HJ); дёшево, без I/O


def add_head_listener(fn) -> None:
    if fn not in _head_listeners:
        _head_listeners.append(fn)


_hj_last_warn = [0.0]                 # HJ: последняя строка об отброшенном заголовке (не чаще раза в 60 с)
_STATS: dict = {"heads": 0, "heads_rejected": 0,"logs": 0, "logs_dark": 0, "removed": 0, "batches": 0, "reconnects": 0,
                "gaps": 0, "rechecks": 0, "catchup_logs": 0, "catchup_errors": 0, "own_tx_checks": 0, "errors": 0}
_lag_ms: list = []                    # приём заголовка − время блока (timestampMs, иначе timestamp·1000)
_disp_ms: list = []                   # разбор пачки логов
_stats_lock = threading.Lock()


class _Recent:
    """Ограниченное множество «уже видели» (дедуп между полосами)."""

    def __init__(self, cap: int):
        self.cap, self.d, self.lock = cap, {}, threading.Lock()

    def claim(self, key) -> bool:
        """True — ключ новый (и запомнен), False — уже был."""
        with self.lock:
            if key in self.d:
                return False
            self.d[key] = None
            if len(self.d) > self.cap:
                for k in list(self.d)[: self.cap // 4]:
                    del self.d[k]
            return True

    def clear(self) -> None:
        with self.lock:
            self.d.clear()


_seen_heads = _Recent(4000)           # ≈13 мин блоков Denim
_seen_logs = _Recent(50000)
_dispatch_lock = threading.Lock()     # разбор логов — по одному (обработчики flashblocks_feed однопоточные)
_head_lock = threading.Lock()         # общая голова для дочитки пропусков
_lanes_st: dict = {}                  # имя полосы → {kinds, host, up, heads, logs, h1, l1, reconn}


def _reset_dedup() -> None:
    """Тесты."""
    _seen_heads.clear()
    _seen_logs.clear()
    _lanes_st.clear()


def _log_key(log: dict) -> tuple:
    return (log.get("blockHash") or _to_int(log.get("blockNumber")), (log.get("transactionHash") or "").lower(),
            _to_int(log.get("logIndex")), bool(log.get("removed")))


def _lane_bump(lane: str | None, field: str, n: int = 1) -> None:
    if lane and lane in _lanes_st:
        with _stats_lock:
            _lanes_st[lane][field] = _lanes_st[lane].get(field, 0) + n


def mode() -> str:
    m = str(getattr(config, "DENIM_MODE", "auto") or "auto").strip().lower()
    return m if m in ("auto", "old", "new") else "auto"


def active() -> bool:
    """Новый путь включён: DENIM_MODE=new или (auto и заголовок с меткой Denim уже был)."""
    m = mode()
    if m != "auto":
        return m == "new"
    return _state["active"]


def healthy(now: float | None = None) -> bool:
    t = _state["t_head"]
    return t > 0 and ((now or time.monotonic()) - t) < float(getattr(config, "DENIM_STALE_SEC", 2.0))


def takes_over() -> bool:
    """Опросу pending и звонку потока молчать: новый путь включён и поток живой."""
    return active() and healthy()


def get_stats() -> dict:
    with _stats_lock:
        snap = dict(_STATS)
    snap.update(mode=mode(), active=active(), healthy=healthy(), head=_state["head"],
                url=_src_text())
    return snap


def _bump(field: str, n: int = 1) -> None:
    with _stats_lock:
        _STATS[field] = _STATS.get(field, 0) + n


def _to_int(v) -> int:
    try:
        return int(v, 16) if isinstance(v, str) else int(v or 0)
    except (TypeError, ValueError):
        return 0


# ── заголовки ────────────────────────────────────────────────────────────────

def _tg(text: str) -> None:
    try:
        from tg import notifier
        notifier._enqueue(text)
    except Exception:
        pass


def _warn_once(kind: str, text: str) -> None:
    with _state_lock:
        if _state["warned"] == kind:
            return
        _state["warned"] = kind
    print(f"[DENIM] ⚠️ {text}")
    _tg(f"⚠️ Denim: {text}")


def _maybe_activate(h: dict) -> None:
    """Заголовок → base_time.observe_head (состояние Denim по цепи) → включение нового пути (auto).
    Вызывается до разбора логов пачки и повторно из _on_head — observe_head повтор номера не считает."""
    n = _to_int(h.get("number"))
    ts = _to_int(h.get("timestamp"))
    ms = _to_int(h.get("timestampMs"))
    if n <= 0 or ts <= 0:
        return
    changed = _base_time.observe_head(n, ms or ts * 1000, exact=bool(ms))
    if changed == "postponed" and ts <= int(getattr(config, "DENIM_ACTIVATION_TS", 1793901600)) \
            + float(getattr(config, "DENIM_OVERDUE_WINDOW_SEC", 6 * 3600)):
        _warn_once("postponed", f"метка {getattr(config, 'DENIM_ACTIVATION_TS', 1793901600)} прошла, блоки 2 с "
                                f"(блок {n}) — хардфорк НЕ наступил, остаёмся на флешблоках (old)")
    if mode() != "auto" or _state["active"] or not _base_time.denim_on():
        return
    with _state_lock:
        if _state["active"]:
            return
        _state["active"] = True
        _state["t_active"] = time.time()
    with _stats_lock:
        _status["at_active"] = dict(_STATS)
    print(f"[DENIM] 🔴 блок {n} ts={ts} — Denim подтверждён цепью (первый блок {_base_time.denim_block()}), "
          f"новый путь ВКЛЮЧЁН (logs/newHeads); опрос pending и звонок потока уходят в резерв")
    if _transition_pushes():
        _tg(f"🔴 Denim подтверждён цепью: первый блок {_base_time.denim_block()} — le-base на logs/newHeads")


def _check_overdue(now: float | None = None) -> None:
    """Метка + DENIM_CONFIRM_GRACE_SEC, а цепь не решила (нет пары соседних заголовков) — один пуш."""
    if mode() != "auto" or _base_time.denim_state() != "planned":
        return
    act = int(getattr(config, "DENIM_ACTIVATION_TS", 1793901600))
    t = now or time.time()
    if t < act + float(getattr(config, "DENIM_CONFIRM_GRACE_SEC", 30.0)):
        return
    # DNO (20.11): хардфорк прошёл 05.11; после окна метки «не подтвердила» — это лишь первые секунды после
    # рестарта (двух соседних заголовков ещё нет) → пуш на КАЖДЫЙ рестарт (20.11: 5 раз). Вне окна — молчим.
    if t > act + float(getattr(config, "DENIM_OVERDUE_WINDOW_SEC", 6 * 3600)):
        return
    _warn_once("overdue", f"метка {act} прошла, а цепь не подтвердила и не опровергла Denim "
                          f"(заголовков подряд нет; голова {_state['head']}) — проверить поток")


def _on_head(h: dict, t_recv: float, body_q: "queue.Queue | None") -> int:
    """Заголовок → номер блока (0 — мусор). Пропуск номеров отдаёт вызывающему (дочитка)."""
    n = _to_int(h.get("number"))
    if n <= 0:
        return 0
    ts = _to_int(h.get("timestamp"))
    ts_ms = _to_int(h.get("timestampMs")) or ts * 1000
    # HJ (13.11): 09:29 UTC Tenderly WS отдал заголовки ЧУЖОЙ цепи (№ 65.56M при голове Base 56.86M).
    # head только растёт, а t_head освежал любой заголовок → ложная голова застыла «свежей»; sealed_head()
    # отдавал её поллерам AnswerUpdated, oracle_logs_loop молча делал continue 40+ мин (цены не шли).
    # Теперь: (1) скачок сверх правдоподобного (DENIM_HEAD_MAX_JUMP + 10 блок/с простоя) — мусор;
    # (2) t_head освежает только заголовок не ниже головы — застрявшая голова стареет, потребители уходят
    # на RPC; (3) голова не росла DENIM_HEAD_RESET_SEC, а заголовки идут ниже — сброс на них.
    now_m = time.monotonic()
    reject = reset = None
    with _state_lock:
        cur, t_cur = _state["head"], _state["t_head"]
        if cur > 0 and n > cur:
            allowed = (int(getattr(config, "DENIM_HEAD_MAX_JUMP", 300))
                       + int(max(0.0, now_m - t_cur) * float(getattr(config, "DENIM_HEAD_MAX_BLOCKS_PER_SEC", 10.0))))
            if n - cur > allowed:
                reject = (cur, allowed)
        elif cur > 0 and n < cur and now_m - t_cur > float(getattr(config, "DENIM_HEAD_RESET_SEC", 10.0)):
            reset = (cur, now_m - t_cur)
            _state["head"] = 0
        advanced = False
        if reject is None and n >= _state["head"]:
            if n > _state["head"]:
                _state["head"], _state["head_ts"] = n, ts
                advanced = True
            _state["t_head"] = now_m
    if reject is not None:
        _bump("heads_rejected")
        if now_m - _hj_last_warn[0] >= 60.0:
            _hj_last_warn[0] = now_m
            print(f"[DENIM] ⚠️ HJ: заголовок №{n} отброшен — скачок {n - reject[0]} блоков от головы {reject[0]} "
                  f"(допустимо {reject[1]}); чужая цепь/мусор узла {_host(_state.get('url', ''))}")
        return 0
    if reset is not None:
        print(f"[DENIM] ⚠️ HJ: голова {reset[0]} не росла {reset[1]:.0f} с, а заголовки идут ниже (№{n}) — сброс на {n}")
    _bump("heads")
    if advanced:
        for fn in tuple(_head_listeners):            # SNH (13.11): SVR берёт головы отсюда, без своего newHeads WS
            try:
                fn(n)
            except Exception as e:
                print(f"[DENIM] head listener error: {type(e).__name__}: {str(e)[:80]}")
    with _stats_lock:
        _lag_ms.append(t_recv * 1000.0 - ts_ms)
    _health.heartbeat("denim_feed")
    if not active():
        return n
    _progress.mark("flashblocks")
    _fb._frame_meta[0] = (n, 0, ts)
    try:                                   # V6: «стоящий» выстрел перешлёт на каждом блоке (было — кадре)
        from workers import v6_batch
        v6_batch.on_frame()
    except Exception:
        pass
    if body_q is not None and _fb._pending_tx_snapshot():
        body_q.put_nowait(n)
    return n


def _body_worker(body_q: "queue.Queue") -> None:
    """Наши tx в теле блока (как `_check_own_tx` опроса), вне потока сокета — HTTP по цепочке фида."""
    session = requests.Session()
    while not KILL_EVENT.is_set():
        try:
            n = body_q.get(timeout=1.0)
        except queue.Empty:
            continue
        pending = _fb._pending_tx_snapshot()
        if not pending:
            continue
        try:
            block = _fb._rpc(session, "eth_getBlockByNumber", [hex(n), False]) or {}
        except Exception as e:
            _bump("errors")
            print(f"[DENIM] own-tx body {n} error: {type(e).__name__}: {_mask(e)[:100]}")
            continue
        _bump("own_tx_checks")
        hashes = {h.lower() for h in (block.get("transactions") or []) if isinstance(h, str)}
        for tx_hash, t_send in pending.items():
            if tx_hash in hashes:
                _fb._mark_own_tx_seen(tx_hash, t_send, source="denim", blk=str(n))


# ── логи ─────────────────────────────────────────────────────────────────────

def _block_line(kind: str, log: dict, agg_map: dict, t_recv: float) -> None:
    """С4c: замена `[FLASHBLOCKS] transmit_frame / unlock_frame` (их печатает только звонок — после Denim молчат):
    блок с transmit / разлоком нашего фида, приём относительно его timestampMs и время до конца разбора —
    по ним калибруются сдвиги отправки Denim (SVR −0.15, MW −0.15 с). Печать после обработчика: выстрелы уже ушли."""
    asset = agg_map.get((log.get("address") or "").lower())
    if not asset:
        return
    n = _to_int(log.get("blockNumber"))
    rel = t_recv * 1000.0 - _base_time.ts_ms(n) if n else 0.0
    print(f"[DENIM] {kind}_block {asset} blk={n} recv={rel:+.0f}ms к timestampMs "
          f"handled={(time.time() - t_recv) * 1000.0:.0f}ms tx={(log.get('transactionHash') or '')[:12]}")


def _dispatch(logs: list, t_recv: float) -> int:
    """Пачка канонических логов → обработчики flashblocks_feed. Число разобранных."""
    if not active():
        _bump("logs_dark", len(logs))
        return 0
    p0 = time.perf_counter()
    agg_map = get_aggregator_map()
    logs = sorted(logs, key=lambda l: (_to_int(l.get("blockNumber")), _to_int(l.get("logIndex"))))
    unlocks: list = []
    n = 0
    _fb._frame_recv_t[0] = t_recv          # FBLAT: recv→direct выстрелов этой пачки (note_direct)
    try:
        _fb._doorbell_seen({(l.get("transactionHash") or "").lower() for l in logs})
        for log in logs:
            try:
                if log.get("removed"):     # реорг: лог отозван — не арминг и не конкурент
                    _bump("removed")
                    continue
                topics = log.get("topics") or []
                if not topics or _fb._block_is_stale(_to_int(log.get("blockNumber"))):
                    continue
                log["_src"] = "denim"
                t0 = topics[0].lower()
                if t0 == _fb._T_ANSWER_UPDATED:
                    _fb._handle_answer_updated(log, agg_map)
                    _block_line("transmit", log, agg_map, t_recv)
                elif t0 == _fb._T_SECONDARY_ROUND:
                    unlocks.append(log)
                    continue
                elif t0 in _fb._LIQ_BORROWER_TOPIC_IDX:
                    _fb._handle_liquidation(log, t0)
                elif t0 == _T_MW_LIQ:
                    from workers import moonwell_worker as _mw
                    _mw.on_liquidate_push(log)
                elif t0 in _T_MW_CASH:
                    from workers import moonwell_worker as _mw
                    _mw.on_cash_push(log)
                n += 1
            except Exception as e:
                _bump("errors")
                print(f"[DENIM] log dispatch error: {type(e).__name__}: {e}")
        for log in unlocks:
            try:
                _fb._handle_secondary_round(log, agg_map)
                _block_line("unlock", log, agg_map, t_recv)
                n += 1
            except Exception as e:
                _bump("errors")
                print(f"[DENIM] log dispatch error: {type(e).__name__}: {e}")
    finally:
        _fb._frame_recv_t[0] = 0.0
    _bump("logs", len(logs))
    _bump("batches")
    with _stats_lock:
        _disp_ms.append((time.perf_counter() - p0) * 1000.0)
    return n


def _catchup(session: requests.Session | None, frm: int, to: int, kind: str = "gaps") -> None:
    """Пропущенные блоки (переподключение) — чужие ликвидации диапазоном, как BR16b у опроса.
    Цены и разлоки задним числом не разбираем: их отработает путь запечатанных блоков."""
    if to < frm or not active():
        return
    frm = max(frm, to - int(getattr(config, "DENIM_CATCHUP_MAX_BLOCKS", 50)) + 1)
    _bump(kind)
    session = session or requests.Session()
    try:
        logs = _fb._rpc(session, "eth_getLogs", [{
            "fromBlock": hex(frm), "toBlock": hex(to),
            "address": _fb._watch_addresses(get_aggregator_map()), "topics": [_LIQ_TOPICS],
        }]) or []
    except Exception as e:
        _bump("catchup_errors")
        print(f"[DENIM] catchup {frm}..{to} error: {type(e).__name__}: {_mask(e)[:100]}")
        return
    for log in logs:
        t0 = ((log.get("topics") or [""])[0]).lower()
        if t0 in _fb._LIQ_BORROWER_TOPIC_IDX and not log.get("removed"):
            _fb._handle_liquidation(log, t0)
    _bump("catchup_logs", len(logs))
    print(f"[DENIM] {'catchup' if kind == 'gaps' else 'recheck'} {frm}..{to}: {len(logs)} ликвидаций")


def _schedule_recheck(n0: int) -> None:
    """Смоук С4a (Sepolia 31.10): новая подписка `logs` publicnode «прогревается» — 1–3 с после
    (пере)подключения заголовки идут, а логов этих блоков нет (16/16 и 19/19 пропусков — все там).
    Через DENIM_RESUB_RECHECK_SEC сверяем ликвидации первых DENIM_RESUB_RECHECK_BLOCKS блоков соединения."""
    k = int(getattr(config, "DENIM_RESUB_RECHECK_BLOCKS", 25))
    if k <= 0:
        return

    def _run():
        _catchup(None, n0, min(_state["head"], n0 + k - 1), kind="rechecks")

    t = threading.Timer(float(getattr(config, "DENIM_RESUB_RECHECK_SEC", 6.0)), _run)
    t.daemon = True
    t.start()


# ── транспорт ────────────────────────────────────────────────────────────────

def _urls() -> list[str]:
    return [u.strip() for u in (getattr(config, "DENIM_WS_URLS", ()) or ()) if u and u.strip()]


def _host(url: str) -> str:
    return url.split("//")[-1].split("/")[0].split("?")[0]


def _resolve(x: str) -> str:
    """«env:ИМЯ» → URL из окружения (systemd не срезает хвостовой комментарий — берём первое слово);
    http(s) → ws(s), Infura /v3/ → /ws/v3/."""
    x = x.strip()
    if x.startswith("env:"):
        name = x[4:].strip()
        x = str(os.getenv(name) or getattr(config, name, "") or "").strip()
        x = x.split()[0] if x else ""
    if not x:
        return ""
    if x.startswith("https://"):
        x = "wss://" + x[len("https://"):]
    elif x.startswith("http://"):
        x = "ws://" + x[len("http://"):]
    if "infura.io" in x and "/ws/v3/" not in x:
        x = x.replace("/v3/", "/ws/v3/")
    return x


def _lanes() -> list[tuple[str, list[str]]]:
    """[(виды, кольцо URL)]. Пусто DENIM_WS_LANES — одна полоса hl по DENIM_WS_URLS (как до DS)."""
    spec = str(getattr(config, "DENIM_WS_LANES", "") or "").strip()
    if not spec:
        return [("hl", _urls())] if _urls() else []
    out = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        kinds, _, ring = part.partition("=")
        kinds = "".join(sorted(set(kinds.strip().lower())), )
        if not ring or not kinds or not set(kinds) <= {"h", "l"}:
            print(f"[DENIM] ⚠️ полоса «{_mask(part)[:60]}» не разобрана (нужно h|l|hl=url[|url])")
            continue
        urls = [u for u in (_resolve(r) for r in ring.split("|")) if u]
        if urls:
            out.append(("hl" if kinds == "hl" else kinds, urls))
        else:
            print(f"[DENIM] ⚠️ полоса {kinds}: ни один URL не задан ({_mask(ring)[:60]})")
    return out


def _src_text() -> str:
    """Источники для строк/TG: живые полосы «host(виды)»; без полос — последний URL."""
    with _stats_lock:
        lanes = [dict(v) for v in _lanes_st.values()]
    if not lanes:
        return _host(_state["url"]) or "-"
    return " ".join(f"{v['host']}({v['kinds']}){'' if v.get('up') else '✗'}" for v in lanes)


def _await_sub_id(ws, req_id: int, pending_msgs: list, timeout: float = 8.0) -> str:
    """Ответ ровно на eth_subscribe с `id == req_id` (FIX-SVR-SUB-ID 27.09: уведомление первой подписки
    может обогнать ответ второй). Уведомления, пришедшие раньше, — в pending_msgs, не теряются."""
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError(f"no eth_subscribe reply for id={req_id}")
        msg = json.loads(ws.recv(timeout=left))
        if not isinstance(msg, dict) or msg.get("id") != req_id:
            pending_msgs.append(msg)
            continue
        if msg.get("error"):
            raise RuntimeError(f"eth_subscribe id={req_id} error: {msg['error']}")
        sub = msg.get("result")
        if not isinstance(sub, str) or not sub:
            raise RuntimeError(f"eth_subscribe id={req_id} empty result: {msg!r:.120}")
        return sub


class _Conn:
    """Одно соединение: подписки newHeads + logs (фильтр фида), разбор сообщений."""

    def __init__(self, ws, watch: tuple, body_q, session, kinds: str = "hl"):
        self.ws, self.watch, self.body_q, self.session, self.kinds = ws, watch, body_q, session, kinds
        self.sub_heads = self.sub_logs = ""
        self.early: list = []

    def subscribe(self) -> None:
        from services import ws_chain as _wc
        if _wc.enabled():
            _wc.check_sync(self.ws, self.early)          # HJ2 (13.11): чужая цепь — до подписок, не после
        if "h" in self.kinds:
            self.ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_subscribe", "params": ["newHeads"]}))
            self.sub_heads = _await_sub_id(self.ws, 1, self.early)
        if "l" in self.kinds:
            self.ws.send(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "eth_subscribe",
                                     "params": ["logs", {"address": list(self.watch), "topics": [_TOPICS]}]}))
            self.sub_logs = _await_sub_id(self.ws, 2, self.early)

    def take(self, msg, t_recv: float, logs: list, heads: list) -> None:
        if not isinstance(msg, dict):
            return
        params = msg.get("params") or {}
        sid, res = params.get("subscription"), params.get("result")
        if not isinstance(res, dict):
            return
        if sid == self.sub_logs:
            logs.append(res)
        elif sid == self.sub_heads:
            _maybe_activate(res)                                       # до разбора логов пачки
            heads.append((res, t_recv))


def _run_conn(url: str, body_q, session, last_head: list, kinds: str = "hl", lane: str | None = None,
              reporter: bool = True) -> None:
    from websockets.sync.client import connect

    watch = tuple(_watch(get_aggregator_map()))
    logs_only = "h" not in kinds
    recv_timeout = float(getattr(config, "DENIM_LOGS_ONLY_IDLE_SEC" if logs_only else "DENIM_RECV_TIMEOUT_SEC",
                                  10.0 if logs_only else 5.0))
    drain_s = float(getattr(config, "DENIM_UNLOCK_DRAIN_MS", 3.0)) / 1000.0
    with connect(url, open_timeout=8.0, close_timeout=2.0, max_size=2 ** 24) as ws:
        c = _Conn(ws, watch, body_q, session, kinds)
        c.subscribe()
        _state["url"] = url
        if lane in _lanes_st:
            with _stats_lock:
                _lanes_st[lane].update(host=_host(url), up=True)
        what = " + ".join(x for x, k in (("newHeads", "h"), ("logs", "l")) if k in kinds)
        print(f"[DENIM] подписан: {_host(url)} {what}"
              + (f" ({len(watch)} адресов)" if "l" in kinds else "")
              + f" mode={mode()} active={int(active())}" + (f" lane={lane}" if lane else ""))
        backlog = [(m, time.time()) for m in c.early]
        last_rep = time.monotonic()
        first_head = "l" in kinds
        if logs_only and active() and _state["head"]:
            _schedule_recheck(_state["head"])            # прогрев подписки logs — заголовков у полосы нет
        while not KILL_EVENT.is_set():
            if backlog:
                first, backlog = backlog, []
            else:
                try:
                    raw = ws.recv(timeout=recv_timeout)      # полоса с заголовками: TimeoutError → переподключение
                except TimeoutError:
                    if not logs_only:
                        raise
                    if set(_watch(get_aggregator_map())) - set(watch):
                        print(f"[DENIM] в фиде новые адреса — переподписка (lane={lane})")
                        return
                    continue                                 # тишина логов — норма; мёртвый сокет поймает ping
                first = [(json.loads(raw), time.time())]
            logs: list = []
            heads: list = []
            for m, t in first:
                c.take(m, t, logs, heads)
            # дочитать то, что уже лежит в сокете: логи блока приходят пачкой; разлок — подождать хвост
            # пачки ещё DENIM_UNLOCK_DRAIN_MS (ликвидации Atlas той же tx идут за ним по logIndex)
            n_drain, waited = 0, False
            while n_drain < _DRAIN_MAX:
                try:
                    raw = ws.recv(timeout=0)
                except TimeoutError:
                    if waited or drain_s <= 0 or not any(
                            (l.get("topics") or [""])[0].lower() == _fb._T_SECONDARY_ROUND for l in logs):
                        break
                    waited = True
                    try:
                        raw = ws.recv(timeout=drain_s)
                    except TimeoutError:
                        break
                c.take(json.loads(raw), time.time(), logs, heads)
                n_drain += 1
            if logs:
                with _dispatch_lock:                         # DS: лог — один раз, от первой полосы
                    fresh = [l for l in logs if _seen_logs.claim(_log_key(l))]
                    _lane_bump(lane, "logs", len(logs))
                    _lane_bump(lane, "l1", len(fresh))
                    if fresh:
                        _dispatch(fresh, first[0][1])
            for h, t in heads:
                n = _to_int(h.get("number"))
                _lane_bump(lane, "heads")
                if n <= 0 or not _seen_heads.claim(n):     # DS: заголовок — один раз, от первой полосы
                    continue
                _lane_bump(lane, "h1")
                n = _on_head(h, t, body_q)
                if not n:
                    continue
                with _head_lock:
                    prev = last_head[0]
                    if prev > n and _state["head"] == n:   # HJ: _on_head сбросил ложную голову — без дочитки
                        prev = 0
                        last_head[0] = n
                    else:
                        last_head[0] = max(prev, n)
                if prev and n > prev + 1:
                    _catchup(session, prev + 1, n - 1)
                if first_head:
                    first_head = False
                    if active():
                        _schedule_recheck(n)
            # С4d: только новые адреса — повод переподписаться (каждая подписка logs 1–3 с прогревается);
            # лишний адрес в фильтре ничего не стоит
            if "l" in kinds and (heads or logs_only) and set(_watch(get_aggregator_map())) - set(watch):
                print("[DENIM] в фиде новые адреса — переподписка" + (f" (lane={lane})" if lane else ""))
                return
            if reporter and time.monotonic() - last_rep >= 60.0:
                last_rep = time.monotonic()
                _report()
                _check_overdue()


def _q(v: list) -> str:
    if not v:
        return "-"
    v = sorted(v)
    return f"p50={v[len(v) // 2]:.0f} p90={v[int(len(v) * 0.9)]:.0f} max={v[-1]:.0f}"


_rep_prev: dict = {}
_last_min: dict = {}                  # последняя строка `[DENIM] 60s` — для /denim и сводок С4e


# ── С4e: статус перехода в TG ────────────────────────────────────────────────

_status: dict = {"pushed": set(), "at_active": None, "stale_since": 0.0, "stale_alerted": False,
                 "stale_n": 0, "stale_push": 0.0, "stale_pushed": False}


def _hm(ts: float) -> str:
    return time.strftime("%d.%m %H:%M UTC", time.gmtime(ts))


def _minute_line() -> str:
    m = _last_min
    if not m:
        return "за минуту: строки ещё нет (поток стартовал меньше минуты назад)"
    return (f"за минуту: заголовков {m.get('heads', 0)} · logs {m.get('logs', 0)} · дочитка {m.get('gaps', 0)} · "
            f"переподкл. {m.get('reconnects', 0)} · err {m.get('errors', 0)} · lag {m.get('lag', '-')} мс")


def status_text(now: float | None = None) -> str:
    """Состояние перехода одним сообщением (HTML TG) — /denim и пуши С4e."""
    now = now or time.time()
    act = int(getattr(config, "DENIM_ACTIVATION_TS", 1793901600))
    st = _base_time.denim_state()
    src = _src_text()
    age = time.monotonic() - _state["t_head"] if _state["t_head"] else None
    live = f"жив ({src})" if healthy() else (f"молчит {age:.0f} с ({src})" if age is not None else "заголовков не было")
    if now < act:
        when = f"метка {_hm(act)} — через {(act - now) / 60:.0f} мин"
    else:
        when = f"метка {_hm(act)} — прошла {(now - act) / 60:.0f} мин назад"
    lines = [f"<b>Denim</b>: state={st} · режим {mode()} · новый путь {'ВКЛ' if active() else 'тень'}",
             when, f"поток: {live} · голова {_state['head'] or '-'}"]
    if st == "confirmed":
        lines.append(f"первый блок Denim {_base_time.denim_block()}"
                     + (f" · путь включён {_hm(_state['t_active'])}" if _state["t_active"] else ""))
        if _status["stale_n"]:
            lines.append(f"простоев потока ≥ {getattr(config, 'DENIM_STALE_ALERT_SEC', 15):.0f} с: "
                         f"{_status['stale_n']} (опрос pending был в резерве)")
    lines.append(_minute_line())
    return "\n".join(lines)


def _readiness_problems(now: float) -> list[str]:
    bad = []
    if mode() != "auto":
        bad.append(f"DENIM_MODE={mode()} — сам не переключится")
    if not healthy():
        bad.append("поток не живой")
    st = _base_time.denim_state()
    if st != "planned":
        bad.append(f"state={st} до метки")
    m = _last_min
    if m and m.get("heads", 0) < 20:
        bad.append(f"заголовков за минуту {m.get('heads', 0)} (норма ≈30)")
    return bad


def _summary_problems() -> tuple[list[str], float]:
    """После включения: заголовков в минуту с момента включения (норма ≈300) и что не так."""
    base = _status["at_active"] or {}
    with _stats_lock:
        cur = dict(_STATS)
    mins = max(1e-9, (time.time() - _state["t_active"]) / 60.0) if _state["t_active"] else 0.0
    d = {k: cur.get(k, 0) - base.get(k, 0) for k in cur}
    hpm = d["heads"] / mins if mins else 0.0
    bad = []
    if hpm < 250:
        bad.append(f"заголовков {hpm:.0f}/мин (норма ≈300)")
    if not healthy():
        bad.append("поток сейчас молчит")
    if d["errors"]:
        bad.append(f"err {d['errors']}")
    if _status["stale_n"]:
        bad.append(f"простоев потока {_status['stale_n']}")
    return bad, hpm


def _transition_pushes() -> bool:
    """DTP (06.11): переход состоялся 05.11 18:00 — пуши перехода («подтверждён цепью», «через N мин», сводки
    «+5/+60 мин (после рестарта)» на КАЖДЫЙ рестарт) выключены. Тревога «поток блоков молчит» — остаётся."""
    return bool(getattr(config, "DENIM_TRANSITION_PUSHES", False))


def _status_tick(now: float | None = None, mono: float | None = None) -> None:
    """Раз в несколько секунд (свой поток — сокет может висеть в recv): сводка готовности до метки, сводки
    после включения, тревога «поток молчит» после включения. Только auto (смоук new в TG не пишет)."""
    if mode() != "auto":
        return
    now = now or time.time()
    mono = mono or time.monotonic()
    act = int(getattr(config, "DENIM_ACTIVATION_TS", 1793901600))
    pushed = _status["pushed"]
    due = [x for x in getattr(config, "DENIM_STATUS_BEFORE_SEC", (3600, 300))
           if act - x <= now < act and ("before", x) not in pushed]
    if due and not _transition_pushes():
        pushed.update(("before", x) for x in due)
        due = []
    if due:
        pushed.update(("before", x) for x in due)
        bad = _readiness_problems(now)
        head = "✅ готов" if not bad else "🔴 НЕ готов: " + "; ".join(bad)
        msg = (f"⏳ Denim через {(act - now) / 60:.0f} мин: {head}\n{status_text(now)}\n"
               f"Переключение — само, по цепи: ждать «🔴 Denim подтверждён цепью» и сводку через "
               f"{min(getattr(config, 'DENIM_STATUS_AFTER_SEC', (300,)) or (300,)) / 60:.0f} мин.")
        print(f"[DENIM] статус до метки: {head}")
        _tg(msg)
    if not active() or not _state["t_active"]:
        return
    t_act = _state["t_active"]
    due = [x for x in getattr(config, "DENIM_STATUS_AFTER_SEC", (300, 3600))
           if now >= t_act + x and ("after", x) not in pushed]
    if due and not _transition_pushes():
        pushed.update(("after", x) for x in due)
        due = []
    if due:
        pushed.update(("after", x) for x in due)
        bad, hpm = _summary_problems()
        head = "✅ путь logs/newHeads работает" if not bad else "⚠️ " + "; ".join(bad)
        after = " (после рестарта)" if t_act > act + 600 else ""
        print(f"[DENIM] сводка +{max(due) / 60:.0f} мин{after}: {head} | заголовков {hpm:.0f}/мин")
        _tg(f"📊 Denim +{max(due) / 60:.0f} мин{after}: {head}\nзаголовков с включения {hpm:.0f}/мин\n"
            f"{status_text(now)}")
    # тревога: поток молчит — опрос pending в резерве (pending = latest: хуже, но не слепота)
    lim = float(getattr(config, "DENIM_STALE_ALERT_SEC", 15.0))
    cool = float(getattr(config, "DENIM_STALE_ALERT_COOLDOWN_SEC", 600.0))
    if not healthy(mono):
        if not _status["stale_since"]:
            _status["stale_since"] = mono
        dur = mono - _status["stale_since"]
        if dur >= lim and not _status["stale_alerted"]:
            _status["stale_alerted"] = True
            _status["stale_n"] += 1
            print(f"[DENIM] ⚠️ поток молчит {dur:.0f} с — опрос pending в резерве (простой #{_status['stale_n']})")
            if now - _status["stale_push"] >= cool:
                _status["stale_push"], _status["stale_pushed"] = now, True
                _tg(f"🔴 Поток блоков (WS) молчит {dur:.0f} с — работает опрос (хуже на блок). "
                    f"Простой #{_status['stale_n']}; голова {_state['head']}, источники {_src_text()}")
    elif _status["stale_since"]:
        dur = mono - _status["stale_since"]
        if _status["stale_alerted"]:
            print(f"[DENIM] поток вернулся через {dur:.0f} с")
            if _status["stale_pushed"]:
                _tg(f"✅ Поток блоков вернулся через {dur:.0f} с (простой #{_status['stale_n']})")
        _status.update(stale_since=0.0, stale_alerted=False, stale_pushed=False)


def _status_worker() -> None:
    last_rep = time.monotonic()
    while not KILL_EVENT.wait(timeout=5.0):
        try:
            _status_tick()
        except Exception as e:
            print(f"[DENIM] status tick: {type(e).__name__}: {e}")
        if _status.get("report_in_status") and time.monotonic() - last_rep >= 60.0:
            last_rep = time.monotonic()
            try:
                _report()
                _check_overdue()
            except Exception as e:
                print(f"[DENIM] report: {type(e).__name__}: {e}")


def _report() -> None:
    """Строка раз в 60 с — в обоих состояниях (тень до метки и после): транспорт судится до 05.11."""
    with _stats_lock:
        lag, disp = list(_lag_ms), list(_disp_ms)
        _lag_ms.clear()
        _disp_ms.clear()
        cur = dict(_STATS)
    d = {k: cur.get(k, 0) - _rep_prev.get(k, 0) for k in cur}
    _rep_prev.update(cur)
    _last_min.clear()
    _last_min.update(d, lag=_q(lag), t=time.time())
    print(f"[DENIM] 60s: mode={mode()} active={int(active())} state={_base_time.denim_state()} heads={d['heads']} logs={d['logs']} "
          f"dark={d['logs_dark']} removed={d['removed']} gaps={d['gaps']} recheck={d['rechecks']} "
          f"catchup={d['catchup_logs']} " + (f"rej={d['heads_rejected']} " if d.get("heads_rejected") else "")
          + f"reconn={d['reconnects']} err={d['errors']} | head lag {_q(lag)}ms | dispatch {_q(disp)}ms "
          f"| src={_src_text()}{_lanes_line()}")


_lanes_prev: dict = {}


def _lanes_line() -> str:
    """DS: по полосам за минуту — заголовков/первым, логов/первым (кто реально кормит обработчики)."""
    with _stats_lock:
        cur = {k: dict(v) for k, v in _lanes_st.items()}
    if len(cur) < 2:
        return ""
    parts = []
    for k, v in cur.items():
        p = _lanes_prev.get(k, {})
        d = {f: v.get(f, 0) - p.get(f, 0) for f in ("heads", "h1", "logs", "l1", "reconn")}
        seg = f"{v['host'].split('.')[0]}:"
        if "h" in v["kinds"]:
            seg += f"h{d['h1']}/{d['heads']}"
        if "l" in v["kinds"]:
            seg += f"{',' if 'h' in v['kinds'] else ''}l{d['l1']}/{d['logs']}"
        if d["reconn"]:
            seg += f",rc{d['reconn']}"
        parts.append(seg + ("" if v.get("up") else "✗"))
    _lanes_prev.clear()
    _lanes_prev.update(cur)
    return " | lanes " + " ".join(parts)


def denim_feed_worker() -> None:
    """Поток (main.start_workers). DENIM_MODE=old — не запускается."""
    if mode() == "old":
        print("[DENIM] disabled (DENIM_MODE=old)")
        return
    lanes = _lanes()
    if not config.FLASHBLOCKS_FEED_ENABLED or not lanes:
        print("[DENIM] disabled (FLASHBLOCKS_FEED_ENABLED / DENIM_WS_URLS|DENIM_WS_LANES unset)")
        return
    if not any("h" in k for k, _ in lanes):
        print("[DENIM] ⚠️ ни одна полоса не несёт newHeads — путь не узнает о Denim и будет «не живым»")
    _health.register("denim_feed")
    desc = " ‖ ".join(f"{k}: {' → '.join(_host(u) for u in urls)}" for k, urls in lanes)
    print(f"[DENIM] worker started — mode={mode()} метка {getattr(config, 'DENIM_ACTIVATION_TS', 1793901600)} "
          f"(включение — по цепи, state={_base_time.denim_state()}) sources: {desc}")
    body_q: queue.Queue = queue.Queue(maxsize=64)
    threading.Thread(target=_body_worker, args=(body_q,), name="denim_body", daemon=True).start()
    threading.Thread(target=_status_worker, name="denim_status", daemon=True).start()
    last_head = [0]
    names = [f"L{i}{kinds}" for i, (kinds, _) in enumerate(lanes)]
    with _stats_lock:                      # все полосы — до старта потоков (multi, src)
        for name, (kinds, urls) in zip(names, lanes):
            _lanes_st[name] = {"kinds": kinds, "host": _host(urls[0]), "up": False}
    _status["report_in_status"] = True     # строка 60s — из denim_status, не из сокета одной полосы
    threads = []
    for name, (kinds, urls) in zip(names, lanes):
        t = threading.Thread(target=_lane_loop, args=(name, kinds, urls, body_q, last_head, False),
                             name=f"denim_{name}", daemon=True)
        t.start()
        threads.append(t)
    for t in threads:
        t.join()
    print("[DENIM] worker stopped")


def _lane_loop(lane: str, kinds: str, urls: list, body_q, last_head: list, reporter: bool) -> None:
    """Одна полоса: кольцо URL (следующий после обрыва), своя HTTP-сессия для дочитки."""
    session = requests.Session()
    idx, backoff = 0, 0.0
    multi = len(_lanes_st) > 1
    while not KILL_EVENT.is_set():
        url = urls[idx % len(urls)]
        t0 = time.monotonic()
        try:
            _run_conn(url, body_q, session, last_head, kinds=kinds, lane=lane, reporter=reporter)
        except Exception as e:
            if KILL_EVENT.is_set():
                break
            _bump("reconnects")
            with _stats_lock:
                if lane in _lanes_st:
                    _lanes_st[lane]["up"] = False
                    _lanes_st[lane]["reconn"] = _lanes_st[lane].get("reconn", 0) + 1
            print(f"[DENIM] {_host(url)} — {type(e).__name__}: {_mask(e)[:120]} — переподключение"
                  + (f" (lane={lane})" if multi else ""))
            idx += 1
            _check_overdue()
        # соединение, прожившее минуту, — не повод для отката
        backoff = 0.0 if time.monotonic() - t0 > 60.0 else min(5.0, (backoff or 0.25) * 2)
        KILL_EVENT.wait(timeout=backoff)
