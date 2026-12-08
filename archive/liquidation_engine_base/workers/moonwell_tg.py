"""MW-TG (14.10.2026) — наблюдаемость Moonwell для Telegram: docs/2026-10_MOONWELL/2026-10-14_MW_TG.md.

Хуки из workers/moonwell_worker (вызывающий оборачивает в try: наблюдаемость не останавливает воркер):
  on_log            — LiquidateBorrow из курсора логов (до apply_log — книга ещё «до ликвидации»):
                      кольцо ликвидаций для /moonwell_missed (§3.4) и пуш «Пропуск» (§4.3); догон — без пуша;
  on_tick           — смена параметров Comptroller / набора рынков (§4.5) и сверка раундов после N* (§4.2);
  on_started / on_startup_failed — §4.6 / §4.4;
  start_watchdog    — поток: lag, тики, серия тик-ошибок, фиды, переполнение очереди (§4.4), сутки (§4.7).
Строка журнала `[MW_TG] …` печатается всегда, TG — только при MOONWELL_TG. Новых RPC нет, кроме квитанций
наших tx в сверке (единицы в сутки, в отдельном потоке).
"""
from __future__ import annotations

import threading
import time
from collections import deque
from datetime import datetime, timezone

import config
from services import base_time as _bt
from analysis.moonwell_hf import EXP, usd
from core.kill_switch import KILL_EVENT

_VERIFY_AFTER_BLOCKS = 3          # сверка, когда курсор логов прошёл N*+3 (раунд победителя — fb1–fb2 N*, R3b)
_LIQ_MAX = 1000
_lock = threading.Lock()
_liqs: deque = deque(maxlen=_LIQ_MAX)   # ликвидации Moonwell (все, и наши): для /moonwell_missed и сверки
_verified: set = set()
_proto_prev: dict = {}
_wd_started = False
_daily = {"day": "", "prev": {}, "lag_max": 0}


def _tg_on() -> bool:
    return bool(getattr(config, "MOONWELL_TG", False))


def _notifier():
    from tg import notifier
    return notifier


def liquidations(hours: float = 24.0) -> list[dict]:
    cut = time.time() - hours * 3600
    with _lock:
        return [x for x in _liqs if x["t"] >= cut]


# ── §4.3 пропуски ─────────────────────────────────────────────────────────────

def _why(book, state, borrower: str) -> str:
    from workers import moonwell_shot as shot
    w = shot.last_attempt(borrower)
    if w:
        return w
    if state is not None and borrower in getattr(state, "round_armed", {}):
        return "кандидат раунда OCR2"
    accounts = getattr(book, "accounts", {}) or {}
    if borrower not in accounts:
        return "не в книге"
    try:
        h = book.hf_of(borrower)
    except Exception:
        return "в книге — не кандидат"
    dry = _dry_collateral(book, accounts[borrower]) if h < 1 else []
    if dry:
        # NC (16.10): кэш рынка залога 0 — флеш не закрыть (redeem нечем); liquidation_quote → repay 0, пары нет.
        # Берут только с инвентарём долга, оставляя себе mToken (USDC Moonwell: кэш 0 ≥ 7 дн., util ≈ 101%).
        return f"{NO_CASH_PREFIX} {'/'.join(dry)}: кэш рынка 0 — флеш не закрыть (HF={h:.3f})"
    return f"в книге, HF={h:.3f} — не кандидат"


NO_CASH_PREFIX = "залог"

# MTG3 (09.11): rest push (MRP, поток denim_feed) применяет чужую ликвидацию к книге (refresh на блоке ликвидации)
# раньше, чем курсор логов зовёт on_log → «почему» считалось по остатку: 0x2e29 cbBTC в TG «HF=1.060 — не кандидат»
# при HF 0.997 на цепи (остаток после ликвидации $34.5 запаса на $579 долга). Причину фиксируем до refresh.
_pre_why: dict = {}


def remember_pre_liq_why(book, state, borrower: str, block: int) -> None:
    with _lock:
        if (borrower, block) in _pre_why:
            return
    w = _why(book, state, borrower)
    with _lock:
        _pre_why[(borrower, block)] = w
        if len(_pre_why) > 512:
            for k in list(_pre_why)[:128]:
                del _pre_why[k]


def _take_pre_why(borrower: str, block: int) -> str | None:
    with _lock:
        return _pre_why.pop((borrower, block), None)


def _dry_collateral(book, acc) -> list[str]:
    """Символы рынков залога позиции, если у ВСЕХ её рынков залога кэш 0; иначе [] (хоть один выкупаем).
    NCD (25.10): «0» — кэш дешевле MOONWELL_NO_CASH_USD (cbETH 25.10: 2·10⁸ wei — контракт отвечал
    no_cash, а пропуск $33 шёл как «не кандидат» с пушем); цены нет — строго 0."""
    markets = getattr(book, "markets", {}) or {}
    coll = [markets.get(m) for m, bal in (getattr(acc, "m_balance", {}) or {}).items() if bal]
    if not coll or any(mk is None or not _cash_dry(mk) for mk in coll):
        return []
    return sorted({getattr(mk, "symbol", "") or mk.m[:10] for mk in coll})


def _cash_dry(mk) -> bool:
    cash = int(getattr(mk, "cash", 0) or 0)
    price = int(getattr(mk, "price", 0) or 0)
    if cash <= 0:
        return True
    return price > 0 and usd(cash, price) < float(getattr(config, "MOONWELL_NO_CASH_USD", 1.0))


def _our_tx_hashes(shot) -> set:
    try:
        return {str(e.get("tx_hash") or "").lower() for e in shot.recent_entries(256) if e.get("tx_hash")}
    except Exception:
        return set()


def _our_lanes() -> set:
    out = {str(getattr(config, k, "") or "").lower() for k in ("MW_VT_LANE", "MW_CV_LANE")}
    out |= {a.lower() for a in (getattr(config, "MW_CV_ALL_LANES", ()) or ())}
    out |= {a.lower() for a in (getattr(config, "MW_VT_ALL_LANES", ()) or ())}
    try:
        from cache import operator_pool as _op_pool
        out |= {a.address.lower() for a in _op_pool.list_operators()}
    except Exception:
        pass
    return {a for a in out if a}


def _tx_from_ours(tx: str) -> bool:
    """MTG2 (09.11 ревью): платная ликвидация MVT (validity tx с полосы MW_VT_LANE) не попадает в хэши moonwell_shot —
    08.11 21:54 наше взятие $220 ушло в TG как «foreign by=0xb6af8c9a (обёртка)». Отправитель tx — арбитр. Только для
    платных (редко): один eth_getTransactionByHash, сбой RPC → «не наш» (как было)."""
    if not tx:
        return False
    import requests
    h = tx if str(tx).startswith("0x") else "0x" + str(tx)
    for u in (getattr(config, "RPC_PUBLICNODE", ""), getattr(config, "RPC_NATIVE", "")):
        if not u:
            continue
        try:
            r = requests.post(u, json={"jsonrpc": "2.0", "id": 1, "method": "eth_getTransactionByHash", "params": [h]},
                              timeout=2).json().get("result") or {}
            if r.get("from"):
                return str(r["from"]).lower() in _our_lanes()
        except Exception:  # noqa: BLE001
            continue
    return False


def on_log(book, state, log: dict, *, head: int, head_ts: int) -> dict | None:
    from workers import moonwell_shot as shot
    topics = log.get("topics") or []
    if not topics:
        return None
    from workers import moonwell_gov as gov
    if gov.on() and gov.is_gov_log(log):          # MW-GOV: очередь/исполнение TemporalGovernor
        gov.on_log(book, log, head=head, head_ts=head_ts)
        return None
    t0 = topics[0] if isinstance(topics[0], str) else "0x" + bytes(topics[0]).hex()
    if t0.lower() != shot.LIQUIDATE_BORROW_TOPIC.lower():
        return None
    x = shot.parse_liquidate_borrow(log)
    if not x:
        return None
    markets = getattr(book, "markets", {}) or {}
    ml, mc = markets.get(x["m_loan"]), markets.get(x["m_coll"])
    repay_usd = usd(x["repay"], ml.price) if ml is not None and ml.price else 0.0
    li = int(getattr(book, "liquidation_incentive", 0) or 0)
    pss = int(getattr(mc, "protocol_seize_share", 3 * 10 ** 16) or 0) if mc is not None else 3 * 10 ** 16
    premium = repay_usd * (li / EXP) * (1 - pss / EXP) - repay_usd if li else 0.0
    our = str(getattr(config, "MOONWELL_CONTRACT_ADDRESS", "") or "").lower()
    # MW-PAID: на платном пути liquidateBorrow зовёт обёртка — liquidator = фид залога; наш — по хэшу tx
    paid = x["liquidator"] in {str(f).lower() for f in (getattr(book, "feeds", {}) or {}).values() if f}
    gov_c = str(getattr(config, "MOONWELL_GOV_CONTRACT", "") or "").lower()     # MGA (09.11): V2 пути 8 — тоже наш
    ours = (bool(our) and x["liquidator"] == our) or (bool(gov_c) and x["liquidator"] == gov_c) or (paid and (x["tx"] in _our_tx_hashes(shot)
                                                               or _tx_from_ours(x["tx"])))
    age = max(0, head - x["block"])
    fresh = age <= _bt.scale_blocks(int(config.MOONWELL_TG_MISSED_MAX_AGE_BLOCKS), x["block"])   # DN: секунды, не блоки
    pre = _take_pre_why(x["borrower"], x["block"])
    why = "мы" if ours else ((pre or _why(book, state, x["borrower"])) if fresh else "догон логов")
    no_cash = why.startswith(NO_CASH_PREFIX + " ")
    g = gov.reason(x) if gov.on() and not ours else None
    if g and g[0] in ("tx", "block") and why.startswith(("в книге", "не в книге", "догон")):
        why, no_cash = g[1], False                 # MW-GOV: governance снизил CF/сменил фид в той же tx или блоке
    elif g:
        why = f"{why} · {g[1]}"
    if paid:                                       # ликвидатору — fee_bps излишка, остальное протоколу
        premium *= int(getattr(config, "MOONWELL_PAID_FEE_BPS", 3000)) / 10_000
    rec = {**x, "t": (head_ts - (_bt.ts(head) - _bt.ts(x["block"]))) if head_ts else time.time(), "ours": ours, "why": why, "no_cash": no_cash,
           "paid": paid,
           "gov": bool(g), "loan_sym": getattr(ml, "symbol", "?") or "?", "coll_sym": getattr(mc, "symbol", "?") or "?",
           "repay_usd": repay_usd, "premium_usd": max(0.0, premium),
           "raw": {k: log.get(k) for k in ("address", "data", "transactionHash", "blockNumber", "transactionIndex")}}
    with _lock:
        _liqs.append(rec)
    if not ours and fresh:                         # MTK (04.11): снять наши подписанные по взятому заёмщику
        try:
            shot.mark_taken(x["borrower"], x["block"])
        except Exception as ex:                    # noqa: BLE001
            print(f"[MW_TG] mark_taken {x['borrower'][:10]}: {type(ex).__name__}: {str(ex)[:80]}")
    print(f"[MW_TG] liquidation {'OURS' if ours else 'foreign'} {x['borrower'][:10]} "
          f"{rec['coll_sym']}->{rec['loan_sym']} repay=${repay_usd:,.0f} prem≈${rec['premium_usd']:,.0f} "
          f"by={x['liquidator'][:10]}{' (платный, обёртка)' if paid else ''} block={x['block']}#{x['tx_index']} "
          f"age={age} why={why}")
    if (not ours and fresh and _tg_on()
            and rec["premium_usd"] >= float(config.MOONWELL_TG_MISSED_MIN_USD)
            and (not no_cash or bool(getattr(config, "MOONWELL_TG_MISSED_NO_CASH_PUSH", False)))
            and (paid or not bool(getattr(config, "MOONWELL_TG_MISSED_PAID_ONLY", False)))):
        _notifier().notify_mw_missed(rec)
    return rec


# ── §4.5 параметры Comptroller ───────────────────────────────────────────────

def _proto_snapshot(book) -> dict:
    markets = getattr(book, "markets", {}) or {}
    return {"seize_paused": bool(getattr(book, "seize_paused", False)),
            "close_factor": int(getattr(book, "close_factor", 0) or 0),
            "liquidation_incentive": int(getattr(book, "liquidation_incentive", 0) or 0),
            "markets": {m: (getattr(mk, "symbol", "") or m[:10]) for m, mk in markets.items()}}


def _check_protocol(book) -> list[str]:
    cur = _proto_snapshot(book)
    if not cur["markets"] or not cur["close_factor"]:
        return []                                  # книга ещё не загружена
    prev = dict(_proto_prev)
    _proto_prev.clear()
    _proto_prev.update(cur)
    if not prev:
        return []
    ch = []
    if cur["seize_paused"] != prev["seize_paused"]:
        ch.append(f"seize {'⏸ НА ПАУЗЕ (guardian)' if cur['seize_paused'] else '▶️ снят с паузы'}")
    for k, name in (("close_factor", "close factor"), ("liquidation_incentive", "liquidation incentive")):
        if cur[k] != prev[k]:
            ch.append(f"{name}: {prev[k] / EXP:.4f} → {cur[k] / EXP:.4f}")
    added = set(cur["markets"]) - set(prev["markets"])
    gone = set(prev["markets"]) - set(cur["markets"])
    if added:
        ch.append("новые рынки: " + ", ".join(cur["markets"][m] for m in sorted(added)))
    if gone:
        ch.append("рынки исчезли: " + ", ".join(prev["markets"][m] for m in sorted(gone)))
    if ch:
        print(f"[MW_TG] protocol changed: {'; '.join(ch)}")
        if _tg_on():
            _notifier().notify_mw_protocol(ch)
    return ch


# ── §4.2 сверка раундов ──────────────────────────────────────────────────────

def _round_key(e: dict):
    return e.get("round") or (e.get("kind"), e.get("borrower"), e.get("n_target"))


def _receipt(tx: str, tries: int = 3, pause: float = 0.5):
    """MV (15.10): повтор — один 429 давал ложное «нет квитанции» (02:24: tx в N*, OOG-откат)."""
    from services import rpc_protocol_pool as pool
    from services.receipt_collector import moonwell_skip
    last = None
    for i in range(max(1, tries)):
        try:
            r = pool.get_protocol_w3().eth.get_transaction_receipt(tx)
            break
        except Exception as e:
            last = e
            if i + 1 < tries:
                time.sleep(pause)
    else:
        raise last
    skip = moonwell_skip(r) if int(r["status"]) == 1 else None
    note = f"Skipped: {skip[1].split(': ', 1)[-1]}" if skip else ""
    return int(r["blockNumber"]), int(r["transactionIndex"]), int(r["status"]), note


def _verify(key, es: list[dict]) -> None:
    from workers import moonwell_shot as shot
    n_star = int(es[0]["n_target"])
    kind = str(es[0].get("kind") or "?")
    receipts, cands = {}, {}
    for e in es:
        tx = e.get("tx_hash")
        if e.get("status") == "sent" and tx:
            try:
                receipts[tx] = _receipt(tx)
            except Exception as exc:              # нет квитанции = «нет квитанции» в сверке, не ошибка
                print(f"[MW_TG] receipt {tx[:14]}: {type(exc).__name__}")
        c = cands.setdefault(e["borrower"], {
            "borrower": e["borrower"],
            "pair_txt": f"{e['pair']['coll_sym']}/{e['pair']['loan_sym']}",
            "est": float((e.get("plan") or {}).get("est_usd", 0.0)), "tx_hashes": []})
        if e.get("status") == "sent" and tx:
            c["tx_hashes"].append(tx)
    with _lock:
        # MV: с N*−6 (transmit..N*) — платный путь OEV берёт на T+1..T+2, т.е. раньше N*; было N*−1 → «взял: никто»
        # MTG2 (09.11): окно в 2-с блоках → блоки эпохи (после Denim ×10). 23:56 cbBTC 0x470b взят платным на N*−47
        # (≈9 с), окно N*−6 (1.2 с) → «взял: никто» при том, что строкой выше TG писал «взял 0x1b7b…»
        _before = _bt.scale_blocks(int(getattr(config, "MW_VERIFY_BEFORE_BLOCKS", 6)), n_star)
        logs = [x["raw"] for x in _liqs if n_star - _before <= x["block"] <= n_star + _VERIFY_AFTER_BLOCKS]
    info = {"n_star": n_star, "cands": list(cands.values())}
    rows = shot.verify_rows(info, logs, receipts)
    for line in shot.verify_lines(n_star, rows):
        print(line)
    not_sent = [e for e in es if e.get("status") != "sent"]
    for e in not_sent:                             # отменённые (late / kill_switch / dry_run) — видно в TG
        for r in rows:
            if r["borrower"] == e["borrower"] and not r["ours"]:
                r["ours"] = [{"tx": e.get("tx_hash") or "", "landed": False, "dn": None, "idx": None,
                              "status": None, "note": f"не отправлен ({e.get('status')})"}]
    if _tg_on():
        _notifier().notify_mw_round(kind, n_star, rows)


def _check_rounds(last_log_block: int) -> None:
    from workers import moonwell_shot as shot
    groups: dict = {}
    for e in shot.recent_entries(64):
        if not e.get("tx_hash") or e.get("n_target") is None:
            continue                                 # shadow: подписи нет — сверять нечего
        groups.setdefault(_round_key(e), []).append(e)
    for key, es in groups.items():
        if key in _verified or last_log_block < int(es[0]["n_target"]) + _VERIFY_AFTER_BLOCKS:
            continue
        if any(e.get("status") == "signed" for e in es):
            continue                                 # ещё ждёт t_send
        _verified.add(key)
        if len(_verified) > 4096:
            _verified.clear()
            _verified.add(key)
        threading.Thread(target=_safe, args=(_verify, key, es), daemon=True, name="mw_tg_verify").start()


def _safe(fn, *a) -> None:
    try:
        fn(*a)
    except Exception as exc:                         # noqa: BLE001
        print(f"[MW_TG] {getattr(fn, '__name__', fn)} error: {type(exc).__name__}: {str(exc)[:160]}")


def on_tick(book, state) -> None:
    _check_protocol(book)
    if state is not None and state.last_log_block:
        _check_rounds(state.last_log_block)


# ── §4.6 старт, §4.4 здоровье ────────────────────────────────────────────────

def on_started(book, *, src: str, live: int, dead: int, seed_block: int, aggs: int) -> None:
    mode = config.moonwell_mode()
    contract = str(getattr(config, "MOONWELL_CONTRACT_ADDRESS", "") or "")
    try:
        from workers import moonwell_shot as shot
        ops = len(shot._lanes())
    except Exception:
        ops = -1
    text = (f"{mode.upper()} запущен: рынков {len(getattr(book, 'markets', {}) or {})}, "
            f"книга {live:,} (из {'снимка курсора' if src == 'state' else 'посева'} на {seed_block}), "
            f"OCR2-агрегаторов {aggs}, операторов {ops}"
            + (f"\nКонтракт <code>{contract}</code>" if contract and mode == "live" else ""))
    print(f"[MW_TG] started {text.splitlines()[0]}")
    _check_protocol(book)                            # база для §4.5
    if _tg_on():
        _notifier().notify_mw_started(text)


def on_startup_failed(exc: Exception) -> None:
    print(f"[MW_TG] startup failed: {type(exc).__name__}")
    if _tg_on():
        _notifier().notify_mw_health("once:startup", True,
                                     f"воркер не стартовал: {type(exc).__name__}: {str(exc)[:160]}")


def _health(get_stats, now: float, started: float, seen: dict) -> None:
    """Один шаг сторожа: seen — состояние между шагами (тики, с какого момента lag высокий, dropped)."""
    st = get_stats()
    grace = now - started < float(config.MOONWELL_TG_GRACE_SEC)
    out = []                                         # (key, bad, text)
    # lag: высокий дольше LAG_SEC; после старта — догон, не тревога
    lag = int(st.get("lag", 0))
    if not grace:
        _daily["lag_max"] = max(_daily["lag_max"], lag)
    if lag > _bt.scale_blocks(int(config.MOONWELL_TG_LAG_BLOCKS)) and not grace:     # DN: порог — те же 60 с
        seen.setdefault("lag_since", now)
        if now - seen["lag_since"] >= float(config.MOONWELL_TG_LAG_SEC):
            out.append(("lag", True, f"отставание логов {lag} блоков ({lag * _bt.step_at(time.time()):.0f} с) дольше "
                                      f"{config.MOONWELL_TG_LAG_SEC:.0f} с — книга отстаёт от цепи"))
    else:
        seen.pop("lag_since", None)
        if lag <= _bt.scale_blocks(2):
            out.append(("lag", False, f"отставание логов снято (lag {lag})"))
    # тики стоят при живом потоке
    ticks = int(st.get("ticks", 0))
    if ticks != seen.get("ticks"):
        seen["ticks"], seen["ticks_at"] = ticks, now
        out.append(("stall", False, "проходы воркера возобновились"))
    elif now - seen.get("ticks_at", now) >= float(config.MOONWELL_TG_STALL_SEC):
        out.append(("stall", True, f"воркер не делает проходов {now - seen['ticks_at']:.0f} с "
                                   f"(поток жив?) — py-spy dump"))
    # серия тик-ошибок
    streak = int(st.get("err_streak", 0))
    if streak >= int(config.MOONWELL_TG_ERR_STREAK):
        out.append(("tick_err", True, f"тик-ошибки подряд: {streak} — см. [MW] tick error"))
    elif streak == 0:
        out.append(("tick_err", False, "тик-ошибки прекратились"))
    # фиды
    feeds_at = float(st.get("feeds_at", 0.0) or 0.0)
    if feeds_at:
        stale = now - feeds_at > 2 * float(config.MOONWELL_FEEDS_REFRESH_SEC) + 300
        out.append(("feeds", stale, (f"фиды не обновлялись {(now - feeds_at) / 60:.0f} мин" if stale
                                     else "фиды обновились")))
    # переполнение очереди раундов — разово
    dropped = int(st.get("round_dropped", 0))
    if dropped > seen.get("dropped", dropped):
        out.append(("once:queue", True, f"очередь раундов OCR2 переполнена: потеряно {dropped - seen['dropped']}"))
    seen["dropped"] = dropped
    for key, bad, text in out:
        if bad:
            print(f"[MW_TG] health {key} BAD: {text}")
        if _tg_on():
            _notifier().notify_mw_health(key, bad, text)


# ── §4.7 сутки ───────────────────────────────────────────────────────────────

_DAILY_KEYS = ("rounds", "round_cands", "reactive", "errors")
_SHOT_KEYS = ("signed", "sent", "aborted", "won", "lost", "would_fire")


def _counters(get_stats) -> dict:
    from workers import moonwell_shot as shot
    st, sh = get_stats(), shot.get_stats()
    return {**{k: int(st.get(k, 0)) for k in _DAILY_KEYS}, **{k: int(sh.get(k, 0)) for k in _SHOT_KEYS}}


def daily_text(get_stats, prev: dict) -> str:
    cur = _counters(get_stats)
    d = {k: cur[k] - prev.get(k, 0) for k in cur}
    liq = liquidations(24)
    ours = [x for x in liq if x["ours"]]
    foreign = [x for x in liq if not x["ours"]]
    dry = [x for x in foreign if x.get("no_cash")]
    gov = [x for x in foreign if x.get("gov")]
    return (f"Раундов OCR2: {d['rounds']} (с кандидатами {d['round_cands']}), реактивных: {d['reactive']}\n"
            f"Выстрелы: подписано {d['signed']}, отправлено {d['sent']}, отменено {d['aborted']}"
            + (f", would fire {d['would_fire']}" if d["would_fire"] else "") + "\n"
            f"Сверка: won {d['won']} / lost {d['lost']}\n"
            f"Ликвидации 24ч: наши {len(ours)} (премия ≈ ${sum(x['premium_usd'] for x in ours):,.0f}), "
            f"чужие {len(foreign)} (≈ ${sum(x['premium_usd'] for x in foreign):,.0f})"
            + (f", из них кэш залога 0 (флеш не закрыть): {len(dry)} (≈ ${sum(x['premium_usd'] for x in dry):,.0f})"
               if dry else "")
            + (f", из них рядом с governance: {len(gov)} (≈ ${sum(x['premium_usd'] for x in gov):,.0f})"
               if gov else "") + "\n"
            f"Тик-ошибок: {d['errors']}, макс. lag: {_daily['lag_max']}")


def _daily_step(get_stats, now: float) -> None:
    day = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")
    if not _daily["day"]:
        _daily["day"], _daily["prev"] = day, _counters(get_stats)
        return
    if day == _daily["day"]:
        return
    text = daily_text(get_stats, _daily["prev"])
    print(f"[MW_TG] daily {_daily['day']}: {text.replace(chr(10), ' | ')}")
    if _tg_on() and bool(getattr(config, "MOONWELL_TG_DAILY", True)):
        _notifier().notify_mw_daily(f"{_daily['day']} (UTC)\n{text}")
    _daily["day"], _daily["prev"], _daily["lag_max"] = day, _counters(get_stats), 0


def start_watchdog(get_stats, period: float = 15.0, get_book=None) -> None:
    global _wd_started
    if _wd_started:
        return
    _wd_started = True
    started = time.time()

    def _loop():
        seen: dict = {}
        while not KILL_EVENT.wait(period):
            now = time.time()
            _safe(_health, get_stats, now, started, seen)
            _safe(_daily_step, get_stats, now)
            book = get_book() if get_book else None
            if book is not None:                     # MW-GOV: напоминание до ETA, итог исполнения
                from workers import moonwell_gov as gov
                _safe(gov.tick, book, int(get_stats().get("log_cursor", 0)), liquidations)
            if _tg_on():
                _safe(_notifier().flush_mw_missed)

    threading.Thread(target=_loop, daemon=True, name="mw_tg_watchdog").start()
