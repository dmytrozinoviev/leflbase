"""
Telegram Notifier — fire-and-forget push notifications.

Usage from any worker:
    from tg import notifier
    notifier.notify_liquidation_found(...)

All public functions are non-blocking: they put into a Queue.
A background daemon thread drains the queue and sends to Telegram API.

Rate limits (per point 20 of spec):
    opportunity alerts  — max 1 per 10 sec
    warning alerts      — max 1 per 30 sec
    kill switch / exec  — always sent (no rate limit)
"""
import queue
import re
import threading
import time

import config
from tg import tg_http

_send_queue: queue.Queue = queue.Queue(maxsize=200)

# Rate limit state
_last_opportunity: float = 0.0
_last_immediate: float = 0.0   # separate rate limit for force=True (HF < 1.0) alerts
_last_warning: float = 0.0
_last_strategy_revert: dict = {}   # per-strategy revert rate limit
_last_rpc_alert: dict[str, float] = {}  # per-URL rate limit for RPC notifications
_exec_block_per_borrower: dict[str, float] = {}  # per-borrower rate limit for block alerts

_OPPORTUNITY_MIN     = 10.0   # seconds between opportunity alerts (approaching)
_IMMEDIATE_MIN       = 5.0    # seconds between force alerts (already liquidatable, HF < 1.0)
_WARNING_MIN         = 30.0   # seconds between warning alerts
_STRATEGY_REVERT_MIN = 120.0  # seconds between revert alerts per strategy
_RPC_ALERT_MIN       = 60.0   # seconds between RPC alerts per endpoint
_EXEC_BLOCK_MIN      = 60.0   # seconds between block alerts per borrower

# Per-borrower cooldown: prevents the same borrower from spamming every oracle round
# (e.g. LINK drops slowly → 4 messages/30s = 8/min). First alert fires immediately,
# re-alert only if HF dropped by ≥ 0.02 OR 5 minutes have passed.
_BORROWER_COOLDOWN   = 300.0  # 5 min between repeated alerts for the same borrower
_BORROWER_HF_DROP    = 0.02   # re-alert early if HF worsened by ≥ 2% (e.g. 0.99 → 0.97)
_borrower_alerted: dict[str, tuple[float, float]] = {}  # borrower → (last_ts, last_hf)

# Per-borrower fire/revert notification cooldown — prevents burst spam when same borrower
# fires multiple times in quick succession (same cluster, 3 fires in 1s).
_FIRE_BORROWER_COOLDOWN = 30.0  # 30s between fire notifications for the same borrower
_REVERT_BORROWER_COOLDOWN = 30.0
_fired_per_borrower: dict[str, float] = {}   # borrower → last fire notify ts
_revert_per_borrower: dict[str, float] = {}  # borrower → last revert notify ts

_svr_boost_notified: bool = False             # fire once per session only


def _is_configured() -> bool:
    return bool(config.TELEGRAM_BOT_TOKEN and config.TELEGRAM_CHAT_ID)


def protocol_from_exec_path(path: str) -> str:
    """Derive protocol name from an exec_path. Non-Aave protocols use 'protocol_<name>'
    (e.g. 'protocol_compound'); everything else is Aave."""
    if path and path.startswith("protocol_"):
        return path.split("protocol_", 1)[1] or "aave"
    return "aave"


def _proto_tag(protocol: str) -> str:
    """Render a [PROTOCOL] chip for non-Aave protocols ('' for Aave to keep messages clean)."""
    return f"[{protocol.upper()}] " if protocol and protocol != "aave" else ""


def _enqueue(text: str, chat_id: str = None):
    if not _is_configured():
        return
    try:
        if config.SERVER_NAME:
            text = f"[{config.SERVER_NAME}] {text}"
        _send_queue.put_nowait({"text": text, "chat_id": chat_id or config.TELEGRAM_CHAT_ID})
    except queue.Full:
        pass  # drop silently — never block the engine


# Telegram HTML: «<» и «&» вне тега/сущности → 400 «can't parse entities», сообщение теряется.
# Голый «<» (HF < 1.05, <90%) экранируем; разрешённые теги Telegram не трогаем.
_RAW_LT = re.compile(r"<(?!/?(?:b|strong|i|em|u|ins|s|strike|del|code|pre|a|tg-spoiler|span|blockquote)\b)", re.I)
_RAW_AMP = re.compile(r"&(?!#?\w+;)")
_TG_MAX = 4096


def sanitize_html(text: str) -> str:
    return _RAW_LT.sub("&lt;", _RAW_AMP.sub("&amp;", text))


def _send_raw(text: str, chat_id: str):
    """Send one message to Telegram API with 3-attempt retry.
    TGM 06.11: не-200 больше не глотается молча — печать описания; при ошибке разметки
    повтор тем же текстом без parse_mode (ответ дойдёт, пусть и с видимыми тегами)."""
    url = f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/sendMessage"
    text = sanitize_html(text)
    if len(text) > _TG_MAX:
        text = text[:_TG_MAX - 20] + "\n… (обрезано)"
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
    for attempt in range(3):
        try:
            r = tg_http.session().post(url, json=payload, timeout=tg_http.timeout(10))
            if r.status_code == 200:
                return
            try:
                desc = r.json().get("description", "")
            except Exception:
                desc = r.text[:200]
            print(f"[TELEGRAM] send failed {r.status_code}: {desc} | {text[:80]!r}")
            if r.status_code == 400 and "parse_mode" in payload:
                payload = {"chat_id": chat_id, "text": text}
                continue
            if r.status_code == 400:
                return
        except Exception:
            pass
        if attempt < 2:
            time.sleep(1)


def _loop():
    """Background daemon: drain queue and send messages."""
    while True:
        try:
            msg = _send_queue.get(timeout=5)
            _send_raw(msg["text"], msg["chat_id"])
        except queue.Empty:
            continue
        except Exception:
            pass


def start():
    """Start the background notifier thread. Call once from main.py."""
    t = threading.Thread(target=_loop, daemon=True, name="tg_notifier")
    t.start()


# ── Direct send (for bot command replies) ────────────────────────────────────

def send_direct(text: str, chat_id: str = None):
    """Send to a specific chat_id (used for bot command replies). Defaults to TELEGRAM_CHAT_ID."""
    _enqueue(text, chat_id=chat_id)


# ── Push notification functions ───────────────────────────────────────────────

def notify_svr_boost_activated(asset: str, gas_mul: float) -> None:
    """Fire once per session when SVR gas boost first activates."""
    global _svr_boost_notified
    if _svr_boost_notified:
        return
    _svr_boost_notified = True
    text = (
        f"⚡ <b>SVR Gas Boost активирован</b>\n\n"
        f"Asset: {asset}\n"
        f"Gas multiplier: {gas_mul:.2f}× (normal: 1.15×)\n"
        f"Boost активен при ≥3 бандлов/час от Chainlink SVR."
    )
    # _enqueue(text)  # Base bot: отключено — только Revert/Sniper Fire/Ликвидация исполнена


def notify_liquidation_found(
    borrower: str,
    hf: float,
    profit_usd: float,
    debt_usd: float,
    collateral_symbol: str,
    debt_symbol: str,
    trigger: str = "collateral_side",
    force: bool = False,
):
    """Rate-limited: max 1 per 10 sec (approaching) or 1 per 5 sec (force=True, HF < 1.0).
    Per-borrower cooldown: same borrower suppressed for 5 min unless HF drops ≥ 2%."""
    global _last_opportunity, _last_immediate, _borrower_alerted
    now = time.time()

    # Per-borrower dedup: suppress repeat alerts for the same address unless
    # either enough time has passed (5 min) or HF significantly worsened (≥ 2%).
    prev = _borrower_alerted.get(borrower)
    if prev is not None:
        prev_ts, prev_hf = prev
        age = now - prev_ts
        hf_drop = prev_hf - hf  # positive = worsened
        if age < _BORROWER_COOLDOWN and hf_drop < _BORROWER_HF_DROP:
            return
    _borrower_alerted[borrower] = (now, hf)

    # Global rate limit (cross-borrower burst protection)
    if force:
        if now - _last_immediate < _IMMEDIATE_MIN:
            return
        _last_immediate = now
    else:
        if now - _last_opportunity < _OPPORTUNITY_MIN:
            return
        _last_opportunity = now

    short = f"{borrower[:6]}...{borrower[-4:]}"
    tag   = " 📈[DEBT↑]" if trigger == "debt_side" else ""
    text = (
        f"🚨 <b>Возможность ликвидации{tag}</b>\n\n"
        f"Заёмщик: {short}\n"
        f"HF: {hf:.4f}\n"
        f"Профит: ${profit_usd:.0f}\n"
        f"Актив: {collateral_symbol}/{debt_symbol}\n"
        f"Долг: ${debt_usd:,.0f}"
    )
    # _enqueue(text)  # ВРЕМЕННО ОТКЛЮЧЕНО


def notify_hf_debt_cross(
    borrower: str,
    debt_symbol: str,
    collateral_symbol: str,
    debt_hf: float,
    debt_liq_price: float,
    debt_price: float,
):
    """Push when debt-side HF crossing detected (debt price rose past debt_liq_price).
    Rate-limited: max 1 per 10 sec (shared with opportunity alerts)."""
    global _last_opportunity
    now = time.time()
    if now - _last_opportunity < _OPPORTUNITY_MIN:
        return
    _last_opportunity = now

    short = f"{borrower[:6]}...{borrower[-4:]}"
    text = (
        f"📈 <b>Debt-side HF Crossing</b>\n\n"
        f"Заёмщик: {short}\n"
        f"Долг: {debt_symbol} (обеспечение: {collateral_symbol})\n"
        f"HF: {debt_hf:.4f}\n"
        f"Цена долга: ${debt_price:,.2f} (порог: ${debt_liq_price:,.2f})"
    )
    # _enqueue(text)  # Base bot: отключено — только Revert/Sniper Fire/Ликвидация исполнена


def notify_liquidation_executed(
    borrower: str,
    profit_usd: float,
    gas_cost_usd: float,
    collateral_symbol: str,
    debt_symbol: str,
    tx_hash: str = None,
    paper: bool = False,
    protocol: str = "aave",
    path_label: str = "",
):
    """Always sent — no rate limit. LTG (06.11): + путь исполнения."""
    if not paper and profit_usd > 0:       # PSW2 (06.11): профит owner → полосы сразу после взятия
        try:
            from services import owner_sweep_trigger
            owner_sweep_trigger.kick(f"{protocol} {borrower[:10]} ${profit_usd:,.2f}")
        except Exception:
            pass
    tag = "[PAPER] " if paper else ""
    proto_tag = f"[{protocol.upper()}] " if protocol != "aave" else ""
    short = f"{borrower[:6]}...{borrower[-4:]}"
    text = (
        f"✅ <b>{tag}{proto_tag}Ликвидация исполнена</b>\n\n"
        + (f"Путь: {path_label}\n" if path_label else "")
        + f"Заёмщик: {short}\n"
        f"Профит: ${profit_usd:.4f}\n"
        f"Газ: ${gas_cost_usd:.4f}\n"
        f"Актив: {collateral_symbol}/{debt_symbol}"
    )
    if tx_hash:
        text += f"\n\nTx: basescan.org/tx/{tx_hash}"
    _enqueue(text)


def notify_opportunity_lost(borrower: str, profit_usd: float, reason: str = "competition"):
    """Rate-limited: max 1 per 30 sec."""
    global _last_warning
    now = time.time()
    if now - _last_warning < _WARNING_MIN:
        return
    _last_warning = now

    short = f"{borrower[:6]}...{borrower[-4:]}"
    text = (
        f"⚠️ <b>Возможность упущена</b>\n\n"
        f"Заёмщик: {short}\n"
        f"Профит: ${profit_usd:.0f}\n"
        f"Причина: {reason}"
    )
    # _enqueue(text)  # Base bot: отключено — только Revert/Sniper Fire/Ликвидация исполнена


def notify_engine_error(module: str, error: str):
    """Rate-limited: max 1 per 30 sec."""
    global _last_warning
    now = time.time()
    if now - _last_warning < _WARNING_MIN:
        return
    _last_warning = now

    text = (
        f"❌ <b>Ошибка движка</b>\n\n"
        f"Модуль: {module}\n\n"
        f"Ошибка: {str(error)[:200]}"
    )
    # _enqueue(text)  # Base bot: отключено — только Revert/Sniper Fire/Ликвидация исполнена


def notify_reserve_discovery(symbols):
    """
    D12-1 (2026-05-29): detection-only уведомление о новом Aave reserve, которого нет в
    роутинге движка. Это НЕ ошибка движка — отдельный шаблон (🆕) и собственный rate-limit
    (1/час, через function-attribute), чтобы не маскироваться под краш и не делить лимит
    с notify_engine_error. Routing остаётся ручным — см. runbook_new_aave_reserve.md.
    """
    now = time.time()
    if now - getattr(notify_reserve_discovery, "_last", 0.0) < 3600:
        return
    notify_reserve_discovery._last = now

    syms = ", ".join(symbols) if not isinstance(symbols, str) else symbols
    text = (
        f"🆕 <b>Новый Aave reserve</b>\n\n"
        f"Не в роутинге движка: {syms}\n\n"
        f"Detection-only. Routing вручную — см. runbook_new_aave_reserve.md"
    )
    # _enqueue(text)  # Base bot: отключено — только Revert/Sniper Fire/Ликвидация исполнена


def notify_kill_switch(reason: str):
    """Always sent immediately — critical alert."""
    text = (
        f"🛑 <b>Движок остановлен</b>\n\n"
        f"Причина:\n{reason}"
    )
    # _enqueue(text)  # Base bot: отключено — только Revert/Sniper Fire/Ликвидация исполнена


def notify_engine_started(mode: str, watchlist_size: int = 0):
    text = (
        f"🟢 <b>Движок запущен</b>\n\n"
        f"Режим: {mode}\n"
        f"Watchlist: {watchlist_size}"
    )
    # _enqueue(text)  # Base bot: отключено — только Revert/Sniper Fire/Ликвидация исполнена


def notify_engine_stopped_manual():
    text = "🟡 <b>Движок остановлен</b>\n\nИсполнение отключено через Telegram"
    # _enqueue(text)  # Base bot: отключено — только Revert/Sniper Fire/Ликвидация исполнена


def notify_sniper_alert(
    borrower: str,
    profit_usd: float,
    hf: float,
    debt_usd: float,
    collateral_symbol: str,
    debt_symbol: str,
):
    """Ask user to add borrower to dynamic sniper. Always sent — no rate limit."""
    short = f"{borrower[:6]}...{borrower[-4:]}"
    text = (
        f"🎯 <b>Снайпер-цель обнаружена</b>\n\n"
        f"Адрес: <code>{short}</code>\n"
        f"HF: {hf:.4f}\n"
        f"Профит: ~${profit_usd:.0f}\n"
        f"Долг: ${debt_usd:,.0f}  {collateral_symbol}/{debt_symbol}\n\n"
        f"Добавить в снайпер?\n"
        f"Ответь <b>YES</b> — добавить  |  <b>NO</b> — пропустить"
    )
    # _enqueue(text)  # Base bot: отключено — только Revert/Sniper Fire/Ликвидация исполнена


def notify_sniper_auto_added(borrower: str, profit_usd: float, hf: float):
    """Confirm auto-add to dynamic sniper. Always sent."""
    short = f"{borrower[:6]}...{borrower[-4:]}"
    text = (
        f"🎯 <b>Приоритетная цель</b>\n\n"
        f"Адрес: <code>{short}</code>\n"
        f"HF: {hf:.4f}  |  Профит: ~${profit_usd:.0f}\n\n"
        f"В watchlist sniper_loop (профит ≥ $80)"
    )
    # _enqueue(text)  # ВРЕМЕННО ОТКЛЮЧЕНО


def notify_execution_blocked(
    borrower: str,
    collateral_symbol: str,
    debt_symbol: str,
    hf: float,
    reason: str,
    profit_usd: float = 0.0,
) -> None:
    """Notify when a liquidatable position (HF < 1.0) is blocked before TX fire.
    Per-borrower rate limit: 60s. Silent for HF ≥ 1.0 (normal operation / false positives)."""
    if hf >= 1.0:
        return
    global _exec_block_per_borrower
    now = time.time()
    if now - _exec_block_per_borrower.get(borrower, 0.0) < _EXEC_BLOCK_MIN:
        return
    _exec_block_per_borrower[borrower] = now

    short = f"{borrower[:6]}...{borrower[-4:]}"
    text = (
        f"🚫 <b>Исполнение заблокировано</b>\n\n"
        f"Заёмщик: {short}\n"
        f"HF: {hf:.4f}\n"
        f"Актив: {collateral_symbol}/{debt_symbol}\n"
        f"Причина: {reason}"
    )
    if profit_usd > 0:
        text += f"\nПрофит: ~${profit_usd:.0f}"
    # _enqueue(text)  # ВРЕМЕННО ОТКЛЮЧЕНО


def notify_strategy_revert(strategy: str, asset: str, profit_usd: float, reason: str = "конкурент опередил"):
    """Rate-limited per strategy: max 1 per 2 min per strategy key."""
    global _last_strategy_revert
    now = time.time()
    if now - _last_strategy_revert.get(strategy, 0) < _STRATEGY_REVERT_MIN:
        return
    _last_strategy_revert[strategy] = now
    text = (
        f"⚠️ <b>Реверт: {strategy}</b>\n\n"
        f"Актив: {asset}\n"
        f"Ожид. профит: ${profit_usd:.4f}\n"
        f"Причина: {reason}"
    )
    # _enqueue(text)  # Base bot: отключено — только Revert/Sniper Fire/Ликвидация исполнена
    # (примечание: notify_strategy_revert сейчас нигде не вызывается в liquidation_engine_base)


def _rpc_label(url: str) -> str:
    """Return human-readable label for an RPC URL using config role mapping."""
    try:
        import config as _cfg
        for attr, label in (
            ("RPC_EXEC_PRIMARY",  "Exec Primary"),
            ("RPC_COLD_BACKUP",   "Alchemy Cold"),
            ("RPC_NATIVE",        "Base Native"),
            ("RPC_WARM",          "llamaRPC Warm"),
        ):
            u = getattr(_cfg, attr, "") or ""
            if u and u.rstrip("/") == url.rstrip("/"):
                return label
    except Exception:
        pass
    # Fallback: derive from URL pattern
    u = url.lower()
    if "alchemy" in u:              return "Alchemy"
    if "mainnet.base.org" in u:     return "Base Native"
    if "llamarpc" in u:             return "llamaRPC"
    if "rpc.ankr.com" in u:         return "Ankr"
    if "drpc.org" in u:             return "dRPC"
    if "publicnode" in u:           return "publicnode"
    if "1rpc.io" in u:              return "1RPC"
    return "RPC"


def _rpc_host(url: str) -> str:
    """Return hostname of an RPC URL, truncated."""
    return url.split("//")[-1].split("/")[0][:40]


def notify_rpc_degraded(url: str, latency_ms: float, error_rate: float):
    pass  # disabled — too noisy for public-node fallbacks


def notify_rpc_recovered(url: str, latency_ms: float):
    pass  # disabled — too noisy for public-node fallbacks


def notify_sniper_fired(
    borrower: str,
    collateral_symbol: str,
    debt_symbol: str,
    profit_usd: float,
    hf: float,
    tx_hash: str | None,
    send_ms: float,
    trigger_reason: str = "standard",
    broadcast_error: str = "",
    exec_path: str = "",
) -> None:
    """Notify every sniper TX attempt — hash obtained or not.
    Per-borrower rate limit 30s so burst of 3 fires on same borrower → 1 notification.
    NO global rate limit: different borrowers in same cluster each get their own message."""
    global _fired_per_borrower
    now = time.time()
    if now - _fired_per_borrower.get(borrower, 0.0) < _FIRE_BORROWER_COOLDOWN:
        return
    _fired_per_borrower[borrower] = now

    short = f"{borrower[:6]}...{borrower[-4:]}"
    if tx_hash:
        status_icon = "🔫"
        status_line = f"TX: <code>{tx_hash[:20]}...</code>"
    else:
        status_icon = "⚠️"
        err_short = (broadcast_error or "no_hash")[:60]
        status_line = f"Hash не получен: {err_short}"

    proto_tag = _proto_tag(protocol_from_exec_path(exec_path))
    reason_str = f"  [{trigger_reason}]" if trigger_reason != "standard" else ""
    text = (
        f"{status_icon} <b>{proto_tag}Sniper Fire{reason_str}</b>\n\n"
        f"Заёмщик: {short}\n"
        f"Пара: {collateral_symbol}/{debt_symbol}\n"
        f"HF: {hf:.4f}  |  Профит: ~${profit_usd:.0f}\n"
        f"Send: {send_ms:.0f}ms\n"
        f"{status_line}"
    )
    _enqueue(text)


def notify_sniper_revert(
    borrower: str,
    collateral_symbol: str,
    debt_symbol: str,
    profit_usd: float,
    cause: str,
    n_reverts: int,
    gas_used: int,
    trigger_reason: str = "standard",
    exec_path: str = "",
    explain: str = "",
) -> None:
    """Notify every sniper revert — per-borrower rate limit 30s.
    LTG (06.11): explain — понятная причина (Atlas / конкурент вне Atlas / модель), services.liq_attribution.
    Replaces the old per-strategy 120s rate limit so all borrowers in a cluster are visible."""
    global _revert_per_borrower
    now = time.time()
    if now - _revert_per_borrower.get(borrower, 0.0) < _REVERT_BORROWER_COOLDOWN:
        return
    _revert_per_borrower[borrower] = now

    short = f"{borrower[:6]}...{borrower[-4:]}"
    proto_tag = _proto_tag(protocol_from_exec_path(exec_path))
    reason_str = f"  [{trigger_reason}]" if trigger_reason != "standard" else ""
    from services.liq_attribution import path_label as _pl
    text = (
        f"❌ <b>{proto_tag}Не взяли</b>  ({_pl(trigger_reason)})\n\n"
        f"Заёмщик: {short}\n"
        f"Пара: {collateral_symbol}/{debt_symbol}\n"
        + (f"Почему: {explain}\n" if explain else "")
        + f"Код: {cause}  |  Попытка №{n_reverts}\n"
        f"Gas: {gas_used:,}  |  Профит был: ~${profit_usd:.0f}"
    )
    _enqueue(text)


def notify_gmx_signal(
    asset: str,
    delta_pct: float,
    cex_price: float,
    oracle_price: float,
    n_positions: int,
) -> None:
    direction = "↓" if delta_pct < 0 else "↑"
    text = (
        f"⚡ <b>GMX_SIGNAL {asset}</b> Δ={delta_pct:.3%} {direction}\n"
        f"CEX: ${cex_price:,.4f} | Chainlink: ${oracle_price:,.4f}\n"
        f"→ {n_positions} позиций pre-positioned (presign начат)"
    )
    # _enqueue(text)  # Base bot: отключено — только Revert/Sniper Fire/Ликвидация исполнена


def notify_accrual_promoted(
    borrower: str,
    prev_hf: float,
    new_hf: float,
    debt_usd: float,
    collateral_symbol: str = "",
    debt_symbol: str = "",
) -> None:
    """Alert when a borrower transitions from above watchlist (HF>1.30) into
    watchlist zone through pure interest accrual — no price change involved.
    Rate-limited: max 1 per 30s (shared warning bucket)."""
    global _last_warning
    now = time.time()
    if now - _last_warning < _WARNING_MIN:
        return
    _last_warning = now

    short = f"{borrower[:6]}...{borrower[-4:]}"
    pair = f" {collateral_symbol}/{debt_symbol}" if collateral_symbol else ""
    text = (
        f"⏱ <b>Accrual: заёмщик в watchlist</b>{pair}\n\n"
        f"Заёмщик: <code>{short}</code>\n"
        f"HF: {prev_hf:.3f} → {new_hf:.3f} (без движения цены)\n"
        f"Долг: ${debt_usd:,.0f}\n\n"
        f"Механизм: рост variableDebt без Chainlink update"
    )
    # _enqueue(text)  # Base bot: отключено — только Revert/Sniper Fire/Ликвидация исполнена


def notify_accrual_jump(
    borrower: str,
    prev_hf: float,
    new_hf: float,
    debt_usd: float,
    collateral_symbol: str = "",
    debt_symbol: str = "",
) -> None:
    """🚨 HIGH PRIORITY — borrower jumped from above watchlist directly to HF<1.0
    (immediately liquidatable) through pure interest accrual.
    No rate limit — this is the $1.7M-class event from Audit#82."""
    short = f"{borrower[:6]}...{borrower[-4:]}"
    pair = f" {collateral_symbol}/{debt_symbol}" if collateral_symbol else ""
    text = (
        f"🚨 <b>Accrual JUMP — ликвидируем сейчас!{pair}</b>\n\n"
        f"Заёмщик: <code>{short}</code>\n"
        f"HF: {prev_hf:.3f} → {new_hf:.4f} (НИЖЕ 1.0)\n"
        f"Долг: ${debt_usd:,.0f}\n\n"
        f"Причина: рост долга без изменения цены (accrual cliff)"
    )
    # _enqueue(text)  # Base bot: отключено — только Revert/Sniper Fire/Ликвидация исполнена


def notify_daily_report(stats: dict):
    text = (
        f"📊 <b>Ежедневный отчёт</b>\n\n"
        f"Обнаружено: {stats.get('detected', 0)}\n"
        f"Исполнено: {stats.get('executed', 0)}\n\n"
        f"Средний профит: ${stats.get('avg_profit') or 0:.0f}\n"
        f"Суммарный профит: ${stats.get('total_profit') or 0:.0f}\n\n"
        f"Реверты: {stats.get('reverts', 0)}"
    )
    # _enqueue(text)  # Base bot: отключено — только Revert/Sniper Fire/Ликвидация исполнена


# ── MW-TG (14.10.2026): Moonwell — docs/2026-10_MOONWELL/2026-10-14_MW_TG.md §4 ──────────────
# Вызывающий (workers/moonwell_tg) печатает строку журнала всегда; сюда приходит только при MOONWELL_TG.

_MW_MISSED_PER_BORROWER = 300.0    # 5 мин на заёмщика
_MW_MISSED_WINDOW = 60.0           # каскад: в окне не больше _MW_MISSED_BURST сообщений, остальное — сводкой
_MW_MISSED_BURST = 3
_mw_missed_borrower: dict[str, float] = {}
_mw_missed_window = [0.0, 0]       # [начало окна, отправлено в окне]
_mw_missed_held = [0, 0.0]         # [не отправлено, сумма премии]
_mw_health_bad: set[str] = set()


def _short(a: str) -> str:
    return f"{a[:6]}…{a[-4:]}" if a and len(a) > 12 else (a or "?")


def notify_mw_round(kind: str, n_star: int, rows: list[dict]) -> None:
    """§4.2: сверка после N* по раунду, где мы подписали выстрел (аналог SVR «Наш раунд»)."""
    lines = []
    for r in rows:
        ours = "; ".join(
            (f"N*{o['dn']:+d} #{o['idx']} {'✅' if o['status'] == 1 else '❌'}"
             + (f" {o['note']}" if o.get("note") else "")) if o["landed"] else (o.get("note") or "нет квитанции")
            for o in r["ours"]) or "не стреляли"
        win = ", ".join(f"{'мы' if w['ours'] else _short(w['liquidator'])} @N*{w['dn']:+d}#{w['idx']}"
                        for w in r["winners"]) or "никто"
        icon = "🏆" if r["won"] else ("⚔️" if r["winners"] else "·")
        lines.append(f"{icon} <code>{_short(r['borrower'])}</code> {r['pair_txt']} est ${r['est']:,.2f}\n"
                     f"   мы: {ours}\n   взял: {win}")
    _enqueue(f"🎯 <b>[MOONWELL] Раунд {kind}</b> N*={n_star}\n\n" + "\n".join(lines))


def _mw_flush_held(now: float) -> None:
    if _mw_missed_held[0]:
        _enqueue(f"🕳 <b>[MOONWELL]</b> ещё пропусков: {_mw_missed_held[0]} "
                 f"(премия ≈ ${_mw_missed_held[1]:,.0f}) — /moonwell_missed")
        _mw_missed_held[0], _mw_missed_held[1] = 0, 0.0


def flush_mw_missed() -> None:
    """Сводка пропусков, задержанных лимитом каскада (зовёт сторож Moonwell)."""
    now = time.time()
    if now - _mw_missed_window[0] >= _MW_MISSED_WINDOW:
        _mw_flush_held(now)


def notify_mw_missed(liq: dict) -> None:
    """§4.3: чужая ликвидация Moonwell. Лимиты: 5 мин на заёмщика; каскад — ≤3/мин, остальное сводкой."""
    now = time.time()
    b = liq["borrower"]
    if now - _mw_missed_borrower.get(b, 0.0) < _MW_MISSED_PER_BORROWER:
        return
    _mw_missed_borrower[b] = now
    if len(_mw_missed_borrower) > 2048:
        _mw_missed_borrower.clear()
    if now - _mw_missed_window[0] >= _MW_MISSED_WINDOW:
        _mw_flush_held(now)
        _mw_missed_window[0], _mw_missed_window[1] = now, 0
    if _mw_missed_window[1] >= _MW_MISSED_BURST:
        _mw_missed_held[0] += 1
        _mw_missed_held[1] += float(liq.get("premium_usd") or 0.0)
        return
    _mw_missed_window[1] += 1
    _enqueue(
        f"🕳 <b>[MOONWELL] Пропуск</b>: <code>{_short(b)}</code> {liq['coll_sym']}→{liq['loan_sym']}\n"
        f"repay ${liq['repay_usd']:,.0f}, премия ≈ ${liq['premium_usd']:,.0f}\n"
        f"Взял <code>{_short(liq['liquidator'])}</code>"
        f"{' (платный разлок, это обёртка залога)' if liq.get('paid') else ''} в блоке {liq['block']} "
        f"(txIndex {liq['tx_index']})\n"
        f"У нас: {liq['why']}"
    )


def notify_mw_health(key: str, bad: bool, text: str) -> None:
    """§4.4: пара «🔴 сломалось → 🟢 восстановилось» по ключу, без повторов между ними.
    key, начинающийся с «once:», — разовое сообщение (без пары)."""
    if key.startswith("once:"):
        _enqueue(f"🔴 <b>[MOONWELL]</b> {text}")
        return
    if bad and key not in _mw_health_bad:
        _mw_health_bad.add(key)
        _enqueue(f"🔴 <b>[MOONWELL]</b> {text}")
    elif not bad and key in _mw_health_bad:
        _mw_health_bad.discard(key)
        _enqueue(f"🟢 <b>[MOONWELL]</b> {text}")


def notify_mw_protocol(changes: list[str]) -> None:
    """§4.5: параметры Comptroller / набор рынков изменились."""
    _enqueue("⏸ <b>[MOONWELL] Comptroller изменился</b>\n\n" + "\n".join(f"• {c}" for c in changes))


def notify_mw_gov(text: str) -> None:
    """MW-GOV (17.10): предложение TemporalGovernor в очереди / скоро исполнение / итог исполнения."""
    _enqueue(f"🏛 <b>[MOONWELL]</b> {text}")


def notify_mw_started(text: str) -> None:
    """§4.6: старт воркера (каждый рестарт и смена режима видны)."""
    _enqueue(f"🌙 <b>[MOONWELL]</b> {text}")


def notify_mw_daily(text: str) -> None:
    """§4.7: сутки Moonwell (общий notify_daily_report на Base выключен)."""
    _enqueue(f"📊 <b>[MOONWELL] Сутки</b>\n\n{text}")
