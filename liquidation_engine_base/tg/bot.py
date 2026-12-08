"""
Telegram Bot — long-polling command handler (le-base, Base: Morpho Blue + Moonwell).

Включены (_ENABLED_COMMANDS, меню — _BOT_COMMANDS):
  /solver /bonds /solver_bids /solver_stop /solver_start — солвер Atlas (с 14.11.2026 основная стратегия;
             отдельный сервис atlas-solver, состояние — data/atlas_solver_state.json, см. tg/solver_cmds.py)
  /status    — состояние, стопы, пути, взятия 24ч (одиночные + пачки), полосы, Denim, RPC ключи
  /vt        — пачки V6/VT6 и VT2: сутки, счётчики, последние посадки (batch_results)
  /lite /lite_stop /lite_start — лайт-контракт одиночек Morpho (LITE 17.11): статус, сутки, стоп-файл
  /watchlist /radar /pressure /morpho — Morpho (Aave/Compound выключены в SUPPORTED_PROTOCOLS)
  /moonwell /moonwell_shots /moonwell_missed — Moonwell
  /denim     — поток Denim
Остальные обработчики (наследие v3/Aave) в коде, но не диспатчатся: отвечают «отключена».

Runs in a daemon thread. Uses Telegram Bot API directly via requests.

Security:
  - Only TELEGRAM_ALLOWED_USER_IDS can issue commands (пустой список = открыт всем — на старте предупреждение)
  - /stop_engine, /withdraw_eth require explicit YES (выключены)
"""
import subprocess
import threading
import time

import requests

import config
import db.database as db
from tg import tg_http
from cache.watchlist_cache import get_watchlist_summary, snapshot as wl_snapshot
from core.kill_switch import KILL_EVENT
import core.kill_switch as _ks
from tg import notifier
from tg import solver_cmds as _sv
from cache import sniper_targets as _sniper_cache
from tg.state import (
    get as get_state,
    set_running,
    set_mode,
    set_stop_pending,
    pop_stop_pending,
    pop_sniper_pending,
    set_withdraw_pending,
    pop_withdraw_pending,
    set_deposit_awaiting_amount,
    pop_deposit_awaiting_amount,
    set_deposit_pending,
    pop_deposit_pending,
)

_offset: int = 0

# Base bot scope-down (2026-08-12): весь dispatch и все _cmd_* хендлеры остаются в коде
# как есть, но реально отвечают в этом боте только эти команды.
_ENABLED_COMMANDS = {"start", "solver", "bonds", "solver_bids", "solver_stop", "solver_start", "status", "vt", "watchlist", "radar", "pressure", "morpho",
                     "lite", "lite_stop", "lite_start", "wallets", "liqmap",
                     "moonwell", "moonwell_shots", "moonwell_missed", "denim"}


# ── Telegram API helpers ──────────────────────────────────────────────────────

def _get_updates(offset: int) -> list:
    url = f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/getUpdates"
    try:
        r = tg_http.session().get(
            url,
            params={"offset": offset, "timeout": 30},
            timeout=tg_http.timeout(35),
        )
        if r.status_code == 200:
            return r.json().get("result", [])
    except Exception:
        pass
    return []


def _reply(chat_id: int, text: str):
    notifier.send_direct(text, str(chat_id))


def _is_authorized(user_id: int) -> bool:
    if not config.TELEGRAM_ALLOWED_USER_IDS:
        return True   # no whitelist = open (warn in docs)
    return user_id in config.TELEGRAM_ALLOWED_USER_IDS


# ── Helpers ───────────────────────────────────────────────────────────────────

_FOOTERS: dict[str, str] = {
    "solver":              "Солвер — сервис atlas-solver: WS аукционов Chainlink SVR → симуляция ликвидаций Morpho на новой цене (eth_call) → ставка из выручки той же tx. Цифры — журнал солвера (data/atlas_solver_state.json); профит = WETH/USDC, пришедшие owner'у в tx победы (дальше cron sweep разносит их по полосам).",
    "status":              "Одиночные — квитанции путей 1–5 Morpho и Moonwell (executions); пачки — посадки V6/VT6/VT2 (batch_results, с 06.11). Профит — по событиям контракта, не баланс owner (его переводит PSW на полосы). Полосы — кэш балансов движка, без RPC; «(N мин)» — давно не перечитывался. Сутки VT6 и его стоп восстанавливаются из БД на старте; потолок «стоящих» V6 (выкл.) — в памяти.",
    "vt":                  "VT6 — условная пачка за metacall Atlas (validity tx), V6 race — гонка после разлока, VT2 — стоящая условная tx за transmit. Сутки VT6 — из БД на старте + посадки после него; посадки — из БД. Стоп VT6 — только по чистому убытку за сутки UTC.",
    "watchlist_morpho":    "HF — on-chain из скан-воркера (per-market oracle). Разрез — только позиции с HF < 1.10; долг в $. Состояние воркера и пачки — /morpho.",
    "radar_morpho":        "% — приближённая просадка залога до HF=1 (у каждого рынка Morpho свой оракул, единой $-цены нет). ⚡ — ≥3 позиции в шаге.",
    "pressure_morpho":     "Сумма долга ($) позиций, которым до HF=1 не больше окна. Топ-3 заёмщика по долгу. ⚠️ CASCADE — порог CASCADE_PRESSURE_THRESHOLD.",
    "stats":               "Path A = price event будит _scan_loop. Phase 2 = receipt confirmed (path_b, baseline на Base). Sweeper = добивание по подтверждённому on-chain HF<1. SVR apply-window = выстрел в окно применения SVR-цены. Path D Phase 0 (pre-event, до oracle) на Base не работает — sequencer-feed WSS и Kairos EL аналогов не имеют. Реверты = газ потрачен, TX откатилась на чейне.",
    "profit":              "Expected = pre-computed profit_simulator. Нетто = expected − газ на реверты.",

    "last_liquidations":   "Профит — expected (profit_simulator), не on-chain верифицирован. Верификация — basescan.",
    "last_errors":         "Только on-chain реверты (tx_hash + failure). Gate skips (stale_liq_price, oracle_not_ready и др.) не отображаются — это нормальная работа пайплайна.",
    "watchlist":           "Collateral-side: цена актива падает → HF снижается. Debt-side: цена долга растёт → HF тоже снижается.",
    "radar":               "Кластеры по ценовым уровням. ⚡ = концентрация ≥3 позиций. Чем ближе текущая цена к кластеру — тем горячее.",
    "pressure":            "Суммарный долг который ликвидируется при прохождении указанного ценового расстояния. 🐋 = один заёмщик >70% бакета.",
    "predictive":          "Позиции «заряжены» заранее — TX подписана. Срабатывают немедленно при пересечении liq_price без задержки.",
    "missed":              "Пишется в decision_misses когда gate пропустил но TX не была отправлена. Причины: low_profit, pool_pre_fire, stale_liq_price и др.",
    "missed_liquidations": (
        "On-chain LiquidationCall события за 24ч, которые исполнил конкурент.\n\n"
        "<b>Иконки:</b>\n"
        "👻 not_discovered — заёмщик не был в watchlist к моменту ликвидации\n"
        "⚔️ watchlist + pre=✅ — calldata был готов, но мы не выстрелили (КРИТИЧНО)\n"
        "👁 watchlist — были в watchlist, но без готового calldata\n"
        "🗑 dust — правильно отфильтровано (profit отрицательный)\n\n"
        "<b>Поля:</b>\n"
        "• debt=$X — размер покрытого долга\n"
        "• profit≈$X — расчётная прибыль (profit_simulator)\n"
        "• pre=✅/❌ — был ли calldata pre-computed\n"
        "• wl=Xs — секунд в watchlist до ликвидации\n\n"
        "<b>Причины not_discovered:</b>\n"
        "• coll∉wl — коллатерал не в COLLATERAL_WHITELIST (норма)\n"
        "• debt∉wl — токен долга не в DEBT_TOKENS (норма)\n"
        "• scanner gap — borrower scanner пропустил (реальная потеря)\n"
        "• HF>порог — HF выше HF_WATCHLIST_THRESHOLD=1.30\n\n"
        "<b>Приоритет расследования:</b>\n"
        "⚔️ pre=✅ + profit > $5 → критический баг пайплайна.\n"
        "👻 scanner gap + profit > $5 → проверить borrow_scanner / debt_burn_scanner."
    ),
    "competitors":         "Адреса которые нас опередили. avg ahead = насколько их TX раньше нашей попала к секвенсору.",
    "fragility":           "fragility_score > 0.7 = критическая зона. LPI = индекс давления ликвидаций. Каскад при cascade_prob > 0.7.",
    "adaptive":            "CASCADE MODE автоматически снижает min_profit порог чтобы атаковать больше позиций во время рыночного шторма.",
    "cascade":             "Каскад = несколько ликвидаций одного актива в короткое окно. Арб профит = возможность после ценового удара.",
    "gmx_signal":          "Binance CEX опережает Chainlink на 34-45s при резком движении. Pre-sign TX до oracle update → instant broadcast при подтверждении.",
    "utilization":         "Utilization Aave резервов. 🔴 ≥99.5% = pool заблокирован. 🟡 ≥95% = flash риск. ✅ <90% = нормально.",
    "accrual":             "NEAR = 60s тир для HF 1.30–1.60 (градуальный accrual). FAR = 5min тир для HF 1.60–2.50 (interest cliff у крупных позиций). Алерт ⏱ = промоция в watchlist. Алерт 🚨 = прямо в ликвидируемое состояние.",
    "orderflow":           "Сигналы из 3 источников: oracle TX, крупные DEX свапы, события протоколов. Скор = приоритет в HF очереди.",
    "strategies":          "UOE ранжирует стратегии по score. Share = доля в исполненных за сессию. Win rate = успешные TX / все попытки.",
    "rpc":                 "Score < 800 = деградация RPC. CU = Compute Units (Alchemy лимит: 10k/сек). Sequencer 2ms — самый важный путь.",
    "sequencer":           "Base — единственный sequencer (Coinbase), приватный mempool, без Timeboost-аналога. Congested = block > норма. Block-stats эстиматор сейчас no-op stub (унаследовано из v3). Flashblocks — суб-блок каждые ~200ms: движок видит апдейт оракула и чужие ликвидации на ~2с раньше запечатанного блока, но это предподтверждение, а не финальность — стрелять по нему нельзя, только взводиться.",
    "workers":             "Воркер считается живым если пинговал health monitor < 60с назад. Dead worker = потеря сигналов и возможностей.",
    "latency":             "Цель latency: HF < 50ms, decision < 20ms, TX fire < 10ms. Total > 300ms = высокий риск проигрыша конкурентам.",
    "latency_recent":      "Последние 10 TX — быстрая проверка после деплоя или изменений конфига.",
    "latency_full":        "p95 = 95% TX уложились в это время. Плюс сетевое ~100-150ms до секвенсора и ~20-40ms приём.",
    "signal_quality":      "standard = обычная ликвидация. ratio_depeg = реальный депег LST. oracle_lag = мы быстрее Chainlink. cache_drift = liq_price устарел.",
    "db_stats":            "Зомби = is_active=0 (выплатили долг или переместились). Subgraph sync раз в неделю подтягивает ~90k заёмщиков Aave v3.",
    "morpho":              "Morpho Blue на Base — основной протокол. HF — per-market oracle (onchain_hf скан-воркера). Перепись — blue-api.morpho.org. Одиночные (пути 1–5) — свой контракт; пачки V6/VT6 — контракт пачки, подробно /vt.",
    "mode":                "PAPER = вся логика работает, TX не отправляется. LIVE = реальные деньги. Переключение мгновенное.",
    "mode_live":           "TX начнут отправляться немедленно. Убедись что баланс кошелька достаточен (минимум 0.003 ETH).",
    "mode_paper":          "TX не отправляется, но весь пайплайн работает. Используй для тестирования конфига без риска.",
    "start_engine":        "Если kill switch был активирован (/stop_engine YES) — только service_restart восстановит работу.",
    "stop_engine":         "Активирует KILL_EVENT — все воркеры корректно завершатся. Восстановление только через service_restart.",
    "pause":               "Пауза не останавливает воркеры — мониторинг продолжается. Блокируется только отправка TX.",
    "resume":              "Снимает паузу немедленно. Все позиции в watchlist снова активны для исполнения.",
    "service_stop":        "Полная остановка через systemctl. Воркеры завершатся корректно. Перезапуск через service_restart.",
    "service_restart":     "Полный перезапуск сервиса. Воркеры перечитают конфиг. Watchlist перестроится за ~30с после старта.",
    "sniper_list":         "Sniper-цели проверяются каждые 2с напрямую, без trigger buffer. TTL 30 мин — потом авто-удаление.",
    "sniper_remove":       "Удаляет все активные цели. Снайпер продолжит добавлять новые автоматически при HF < порога.",
    "moonwell":            "Счётчики — с рестарта воркера; HF — применённая цена книги (hot < 1.05, warm < 1.25). Пуши: раунд после N*, пропуск ≥ $MOONWELL_TG_MISSED_MIN_USD, здоровье.",
    "moonwell_shots":      "Память — последние 256 выстрелов с рестарта; исход — execution_attempts по tx_hash.",
    "denim":               "Denim на mainnet с 05.11 18:00 UTC (блок 53556127). После рестарта состояние снова подтверждается по первым заголовкам. Пуши перехода выключены (DTP 06.11); остаётся пуш «поток молчит ≥ DENIM_STALE_ALERT_SEC».",
    "moonwell_missed":     "Из курсора логов воркера (LiquidateBorrow) — только с его рестарта, не больше 24 ч. Премия ≈ repay × (LI·(1−seize share) − 1). «у нас» — что шот делал с заёмщиком ≤ 2 мин до события.",
}


def _la_label(trigger) -> str:
    try:
        from services.liq_attribution import path_label
        return path_label(trigger or "")
    except Exception:
        return str(trigger or "")


def _ft(cmd: str) -> str:
    """Return footer for a bot command reply."""
    text = _FOOTERS.get(cmd, "")
    return f"\n\n<i>ℹ️ {text}</i>" if text else ""


def _fmt_m(v: float) -> str:
    """Compact dollar amount: $1.2M / $45k / $900."""
    if v >= 1_000_000:
        return f"${v / 1_000_000:.1f}M"
    if v >= 1_000:
        return f"${v / 1_000:.0f}k"
    return f"${v:,.0f}"


def _fmt_price(p: float) -> str:
    """Format price with appropriate decimal places.
    < $1    → 4 decimals ($0.1016)
    < $10   → 3 decimals ($9.204)
    ≥ $10   → 2 decimals ($2,107.98)
    """
    if p < 1.0:
        return f"${p:,.4f}"
    elif p < 10.0:
        return f"${p:,.3f}"
    return f"${p:,.2f}"


# ── Command handlers ──────────────────────────────────────────────────────────

def _cmd_start(chat_id: int):
    _reply(chat_id, "🤖 <b>Liquidation Engine Bot (le-base)</b>\n\n"
                    "💼 /wallets — балансы всех кошельков (ETH и USDT), курс ETH, роль каждого\n"
                    "📉 /liqmap [BTC|ETH] — карта ликвидаций Morpho ниже цены, шаг 0.25%\n\n"
                    "Солвер Atlas — ⛔ выключен 20.11 (бонд выведен в полосы): /solver /bonds /solver_bids\n\n"
                    "Движок (Morpho/Moonwell, полосы V6/VT6/VT2): /status /vt /morpho /moonwell /watchlist /radar /pressure /denim\n"
                    "Лайт-контракт одиночек Morpho: /lite · /lite_stop · /lite_start\n\n"
                    "Пуши солвера: 📤 ставка · ✅ победа · 🥈 проигрыш (ставка победителя) · ❌ откат · 👀 раунд без ставки · "
                    "⚠️ бонд/поток/ошибки · 🗓 сутки")


# ── TGR (06.11.2026): общие блоки /status и /vt — всё из памяти процесса и БД, без RPC ──────────

def _on(name: str) -> bool:
    return bool(getattr(config, name, False))


def _lane_balance(addr: str) -> tuple:
    """(ETH | None, возраст с | None) — свежайшее из кэшей: v6_batch._bal_cache (полосы VT6) и operator_pool."""
    a = (addr or "").lower()
    best = None
    try:
        from workers import v6_batch as _v6
        e = _v6._bal_cache.get(a)
        if e:
            best = (int(e[0]), float(e[1]))
    except Exception:
        pass
    try:
        from cache import operator_pool as _op
        e = _op._balances.get(a)
        if e and (best is None or float(e[1]) > best[1]):
            best = (int(e[0]), float(e[1]))
    except Exception:
        pass
    if not best or best[0] <= 0:
        return None, None
    return best[0] / 1e18, time.time() - best[1]


def _lane_rows() -> list:
    """[(подпись, адрес, ETH|None, возраст|None)] — полосы Morpho/Moonwell: пул выстрелов, V6/VT6, VT6+, VT2."""
    rows, seen = [], set()

    def add(label: str, addr: str):
        a = (addr or "").strip().lower()
        if not a or a in seen:
            return
        seen.add(a)
        eth, age = _lane_balance(a)
        rows.append((label, a, eth, age))

    try:
        from core.adapters.registry import get_adapter
        for acct in get_adapter("morpho").pool_operators:
            add("пул", acct.address)
    except Exception:
        pass
    if _on("V6_BATCH_ENABLED"):
        add("V6/VT6", getattr(config, "V6_LANE", ""))
        if _on("V6_VT_ENABLED"):
            for a in getattr(config, "V6_VT_EXTRA_LANES", ()) or ():
                add("VT6+", a)
    if _on("VT2_ENABLED"):
        add("VT2", getattr(config, "VT2_LANE", ""))
    return rows


def _lanes_block() -> str:
    rows = _lane_rows()
    if not rows:
        return "Полосы: нет данных"
    out = []
    bmap = _sv.bonded_map()
    for label, a, eth, age in rows:
        bal = f"{eth:.4f}" if eth is not None else "?"
        old = f" ({age / 60:.0f} мин)" if age is not None and age > 900 else ""
        bond = f" + бонд Atlas {bmap[a]:.4f}" if a in bmap else ""
        out.append(f"  {label} <code>{a[:8]}</code> {bal}{old}{bond}")
    for a, b in bmap.items():                       # signers that are not listed as lanes
        if a not in {r[1] for r in rows}:
            out.append(f"  подписант Atlas <code>{a[:8]}</code> бонд {b:.4f}")
    total = sum(r[2] for r in rows if r[2] is not None)
    return f"Полосы, ETH (кэш, всего {total:.4f}):\n" + "\n".join(out)


def _paths_line() -> str:
    """Какие пути Morpho включены флагами (по MORPHO_PATHS)."""
    def f(name: str, on: bool) -> str:
        return f"{name} {'✅' if on else '—'}"
    v6 = _on("V6_BATCH_ENABLED") and bool(getattr(config, "MORPHO_V6_CONTRACT_ADDRESS", ""))
    return " · ".join([
        f("п.1 разлок", _on("SVR_SHOT_UNLOCK_FIRE")),
        f("п.1 N* без разлока", _on("SVR_NO_UNLOCK_NSTAR")),
        f("V6", v6),
        f("VT6", v6 and _on("V6_VT_ENABLED")),
        f("лайт", _lite_on()),
        f("V6 стоящие", v6 and _on("V6_STANDING_ENABLED")),
        f("VT2", _on("VT2_ENABLED")),
        f("Атлас-солвер", _sv._state().get("cfg", {}).get("live", False)),
    ])


def _stops_lines() -> list:
    """Стопы, которые «RUNNING» не показывает: суточные VT6/V6 и circuit breaker по протоколам."""
    out = []
    try:
        from workers import v6_batch as _v6
        if _v6.enabled() and _on("V6_VT_ENABLED"):
            d = _v6.vt_day()
            cap = float(getattr(config, "V6_VT_DAILY_NET_LOSS_USD", 60.0) or 0.0)
            if d.get("capped"):
                out.append(f"⏸ VT6 стоп до 00:00 UTC: чистый убыток ${d['gas_usd'] - d['profit_usd']:,.2f} ≥ ${cap:,.0f}")
        if _v6.standing_enabled() and _v6._day.get("capped"):
            out.append(f"⏸ V6 «стоящие»: потолок ${float(getattr(config, 'V6_DAILY_CAP_USD', 1.0)):.2f}/сут до 00:00 UTC")
    except Exception:
        pass
    try:
        from core.gates import circuit_breaker as _cb
        for proto in ("morpho", "moonwell"):
            blk, why = _cb.is_blocked(proto, "")
            if blk:
                out.append(f"⏸ circuit breaker {proto}: {why}")
    except Exception:
        pass
    return out


def _batch_lines(hours: float = 24) -> list:
    """Итоги пачек V6/VT6/VT2 из batch_results + сутки VT6 из памяти."""
    out = []
    try:
        b = db.get_batch_summary(hours=hours)
        out.append(f"Пачки V6/VT6/VT2 {hours:.0f}ч: посадок {b['n']}, взяли {b['ok']} (ликвидаций {b['n_liq']}), "
                   f"профит ≈${b['profit_usd']:,.2f}, газ ${b['gas_usd']:,.2f}")
    except Exception as e:
        out.append(f"Пачки V6/VT6/VT2: нет данных ({type(e).__name__})")
    try:
        from workers import v6_batch as _v6
        if _v6.enabled() and _on("V6_VT_ENABLED"):
            d = _v6.vt_day()
            cap = float(getattr(config, "V6_VT_DAILY_NET_LOSS_USD", 60.0) or 0.0)
            out.append(f"VT6 сутки UTC: посадок {d['rounds']}, профит ${d['profit_usd']:,.2f}, "
                       f"газ ${d['gas_usd']:,.2f}" + (f" · стоп при убытке ≥ ${cap:,.0f}" if cap > 0 else ""))
    except Exception:
        pass
    return out


def _denim_line() -> str:
    try:
        from services import denim_feed as _dn
        from services import base_time as _bt
        if _dn.mode() == "old":
            return "Denim: DENIM_MODE=old — поток не запущен"
        st = _bt.denim_state()
        blk = f" с блока {_bt.denim_block()}" if st == "confirmed" else ""
        return (f"Denim: {'✅' if st == 'confirmed' else st}{blk} · поток "
                f"{'жив' if _dn.healthy() else 'МОЛЧИТ'} · новый путь {'ВКЛ' if _dn.active() else 'тень'}")
    except Exception:
        return "Denim: нет данных"


def _rpc_budget_line() -> str:
    """Сутки UTC по ключам с потолком (RPC_BUDGET) — только метки с потолком."""
    try:
        from services import rpc_budget as _rb
        with _rb._lock:
            _rb._roll_day(time.time())
            day, caps = dict(_rb._day), dict(_rb._caps)
        parts = [f"{lab} {day.get(lab, 0) / cap:.0%}" for lab, cap in sorted(caps.items()) if cap]
        return ("RPC ключи (сутки): " + " · ".join(parts)) if parts else ""
    except Exception:
        return ""


def _cmd_status(chat_id: int):
    state    = get_state()
    running  = state["running"] and not KILL_EVENT.is_set()
    mode     = state["mode"]
    if _on("SNIPER_DRY_RUN"):
        mode += " · DRY RUN"

    paused_until = _ks.EXEC_PAUSED_UNTIL
    is_paused    = paused_until > time.time()
    pause_secs   = max(0, paused_until - time.time())

    if KILL_EVENT.is_set():
        status = "🛑 STOPPED (kill switch)"
    elif is_paused:
        status = f"⏸ PAUSED ({pause_secs:.0f}s осталось)"
    elif running:
        status = "🟢 RUNNING"
    else:
        status = "🔴 STOPPED"
    _mw_left = _ks.MW_PAUSED_UNTIL - time.time()            # KS-MW: своя пауза Moonwell
    if _mw_left > 0 and not KILL_EVENT.is_set() and _mw_left > pause_secs + 1:
        status += f" · ⏸ Moonwell ({_mw_left:.0f}s)"

    uptime_sec = time.time() - state.get("start_time", time.time())
    uptime_h   = int(uptime_sec // 3600)
    uptime_m   = int((uptime_sec % 3600) // 60)
    uptime_str = f"{uptime_h}ч {uptime_m}м" if uptime_h else f"{uptime_m}м"

    lines = [
        "<b>Статус le-base</b>\n",
        f"Состояние: {status}",
        f"Режим: <b>{mode}</b>  |  Uptime: {uptime_str}",
        *_stops_lines(),
        _denim_line(),
        f"Пути: {_paths_line()}\n",
        *_sv.status_lines(),
        "",
    ]

    # Одиночные выстрелы (пути 1–5 Morpho, Moonwell) — executions; пачки — batch_results
    try:
        ex = db.get_execution_stats(hours=24)
        ok, rv = int(ex.get("total_success") or 0), int(ex.get("total_reverts") or 0)
        lines.append(f"Одиночные 24ч: квитанций {int(ex.get('total_attempts') or 0)}, взяли {ok}, ревёрт {rv}, "
                     f"профит ≈${float(ex.get('total_profit') or 0):,.2f}, газ ревёртов "
                     f"${float(ex.get('total_gas_lost') or 0):,.2f}")
    except Exception:
        ex = {}
        lines.append("Одиночные 24ч: нет данных")
    lines += _batch_lines(24)
    try:
        b = db.get_batch_summary(hours=24)
        net = (float(ex.get("total_profit") or 0) - float(ex.get("total_gas_lost") or 0)
               + b["profit_usd"] - b["gas_usd"])
        lines.append(f"<b>Нетто 24ч ≈ ${net:,.2f}</b> <i>(оценка по событиям, не баланс owner)</i>\n")
    except Exception:
        lines.append("")

    _morpho_line = _morpho_status_line()
    if _morpho_line:
        lines.append(_morpho_line)
    _mw_line = _moonwell_status_line()
    if _mw_line:
        lines.append(_mw_line)
    if _aave_enabled():
        lines.append(f"Aave заёмщиков: {db.count_active_borrowers():,} — /watchlist")
    _compound_line = _compound_status_line()
    if _compound_line:
        lines.append(_compound_line)

    try:
        from cache.price_cache import get_price as _gp
        px = [f"{s} {_fmt_price(float(_gp(s) or 0))}" for s in ("WETH", "cbBTC", "cbXRP") if _gp(s)]
        if px:
            lines.append("\n" + "  |  ".join(px))
    except Exception:
        pass
    lines.append(_lanes_block())
    _rb = _rpc_budget_line()
    if _rb:
        lines.append(_rb)

    _reply(chat_id, "\n".join(lines) + _ft("status"))


def _lite_on() -> bool:
    try:
        from workers import v6_batch as _v6
        return _v6.lite_on()
    except Exception:
        return False


def _cmd_wallets(chat_id: int):
    """WLT (20.11): балансы всех кошельков (ETH и USDT по курсу), итог, курс ETH, роль каждого — tg/wallets_liqmap.py."""
    from tg import wallets_liqmap as _wl
    _reply(chat_id, _wl.wallets_text())


def _cmd_liqmap(chat_id: int, args: str = ""):
    """LQM (20.11): карта ликвидаций Morpho BTC/ETH ниже текущей цены, шаг 0.25% — tg/wallets_liqmap.py."""
    from tg import wallets_liqmap as _wl
    coins = [args.strip().upper()] if args.strip() else ["BTC", "ETH"]
    for c in coins:
        _reply(chat_id, _wl.liqmap_text(c))


def _cmd_lite(chat_id: int):
    """LITE (17.11): одиночные tx V6/LEFT/VT2G → MorphoLiteLiquidator; профит owner'у в той же tx → SWEEP."""
    from workers import v6_batch as _v6
    lc = _v6.lite_contract()
    stop = _v6.lite_stopped()
    flag = bool(getattr(config, "V6_LITE_ENABLED", False))
    state = ("✅ включён" if _v6.lite_on() else
             f"⏸ стоп: {stop.get('why', '?')}" if stop else
             "— выключен (.env V6_LITE_ENABLED=0)" if not flag else "— нет адреса контракта")
    lines = ["🪶 <b>Лайт-контракт Morpho (одиночки)</b>\n", f"Состояние: {state}"]
    if lc:
        lines.append(f"Контракт: <code>{lc}</code>")
    lines.append(f"Модель газа: база {int(getattr(config, 'V6_LITE_GAS_BASE', 0)) // 1000}k + ноги, "
                 f"лимит ×{float(getattr(config, 'V6_LITE_GAS_LIMIT_MULT', 0)):g}, хопов ≤ {getattr(config, 'V6_LITE_MAX_HOPS', 0)}")
    with _v6._lock:
        s = dict(_v6._stats)
    lines.append(f"\nС рестарта: планов {s.get('lite_plans', 0)}, отправлено {s.get('lite_sent', 0)}, "
                 f"легло {s.get('lite_landed', 0)}, взяли {s.get('lite_won', 0)}, "
                 f"профит ${float(s.get('lite_profit', 0.0)):,.2f}, газ ${float(s.get('lite_gas', 0.0)):,.2f}")
    try:
        d = db.get_lite_batch_summary(hours=24)
        lines.append(f"24ч: посадок {d['n']}, взяли {d['ok']} ({d['n_liq']} ликв.), "
                     f"профит ${d['profit_usd']:,.2f}, газ ${d['gas_usd']:,.2f}")
        rec = db.get_recent_lite_results(5)
        if rec:
            lines.append("\nПоследние:")
            for r in rec:
                lines.append(f"• {str(r.get('timestamp', ''))[5:16]} {r.get('asset')} {r.get('round_id')} "
                             f"{'✅' if r.get('ok') else '↩️'} ${float(r.get('profit_usd') or 0):,.2f} / газ "
                             f"${float(r.get('gas_usd') or 0):,.2f} idx {r.get('tx_index')}")
    except Exception as e:
        lines.append(f"24ч: БД недоступна ({type(e).__name__})")
    lines.append("\n/lite_stop — одиночки снова на V7 · /lite_start — снять стоп")
    _reply(chat_id, "\n".join(lines))


def _cmd_lite_stop(chat_id: int, args: str = ""):
    from workers import v6_batch as _v6
    _v6.lite_set_stop((args or "").strip() or "стоп из TG")
    _reply(chat_id, "⏸ Лайт остановлен: одиночные tx снова идут на V7 (со следующего раунда). /lite_start — снять.")


def _cmd_lite_start(chat_id: int):
    from workers import v6_batch as _v6
    _v6.lite_set_stop(None)
    _reply(chat_id, "▶️ Стоп лайта снят" + ("" if _v6.lite_on() else
                    " — но лайт не активен: проверь .env V6_LITE_ENABLED и MORPHO_LITE_CONTRACT_ADDRESS") + ".")


def _cmd_vt(chat_id: int):
    """TGR: пачки V6/VT6 и VT2 — флаги, сутки, счётчики с рестарта, последние посадки."""
    from datetime import datetime
    from services import liq_attribution as _la
    lines = ["🧺 <b>Пачки V6 / VT6 / VT2 (Morpho)</b>\n", f"Пути: {_paths_line()}", *_stops_lines()]
    v6c = (getattr(config, "MORPHO_V6_CONTRACT_ADDRESS", "") or "").strip()
    if v6c:
        lines.append(f"Контракт пачки: <code>{v6c}</code>")
    lc = (getattr(config, "MORPHO_LITE_CONTRACT_ADDRESS", "") or "").strip()
    if lc:
        lines.append(f"Лайт (одиночки): <code>{lc}</code> {'✅' if _lite_on() else '—'} (/lite)")
    lines += _batch_lines(24)
    try:
        b = db.get_batch_summary(hours=24)
        for p, d in sorted(b["by_path"].items()):
            lines.append(f"  {_la.path_label(p)}: {d['n']} посадок, взяли {d['ok']} ({d['n_liq']} ликв.), "
                         f"${d['profit_usd']:,.2f} / газ ${d['gas_usd']:,.2f}")
    except Exception:
        pass
    try:
        from workers import v6_batch as _v6
        with _v6._lock:
            s = dict(_v6._stats)
        sk = ", ".join(f"{k}={v}" for k, v in sorted((s.get("skips") or {}).items(), key=lambda kv: -kv[1])[:4])
        pm = s.get("p4m") or {}
        if pm.get("rounds"):
            lines.append(f"Страж P4 (с рестарта): раундов {pm['rounds']}, цепочка легла {pm['landed']}, "
                         f"страж убил цепочку {pm['killed']} (≈${float(pm.get('killed_usd', 0.0)):,.0f} взяли другие)")
        lines.append(f"\nС рестарта V6: раундов {s.get('rounds', 0)}, в планах {s.get('planned', 0)} поз., "
                     f"отправлено {s.get('sent', 0)} (vt {s.get('vt', 0)} · race {s.get('race', 0)} · "
                     f"стоящих {s.get('standing', 0)})" + (f"\n  пропуски: {sk}" if sk else ""))
    except Exception:
        pass
    if _on("VT2_ENABLED"):
        try:
            from workers import vt2_transmit as _vt2
            s2 = _vt2.stats()
            lines.append(f"VT2: поставлено {s2.get('placed', 0)}, заменено {s2.get('replaced', 0)}, "
                         f"легло {s2.get('landed', 0)}, истекло {s2.get('expired', 0)}")
        except Exception:
            pass
    lines.append("\n" + _lanes_block())
    try:
        rows = db.get_recent_batch_results(limit=8)
    except Exception:
        rows = []
    if rows:
        lines.append("\n<b>Последние посадки</b> (время сервера):")
        for r in rows:
            ts = r["timestamp"].strftime("%d.%m %H:%M") if isinstance(r["timestamp"], datetime) else str(r["timestamp"])[:16]
            icon = "✅" if r.get("ok") else "↩️"
            tip = f" tip {r['tip_gwei']:.2f}" if r.get("tip_gwei") is not None else ""
            lines.append(f"{icon} {ts} {r.get('asset') or '?'} r{r.get('round_id') or '?'} {r.get('path')} "
                         f"ликв. {r.get('n_liq') or 0} ${float(r.get('profit_usd') or 0):,.2f} / газ "
                         f"${float(r.get('gas_usd') or 0):,.2f} · блок {r.get('block')} idx {r.get('tx_index')}{tip}")
            if not r.get("ok") and r.get("note"):
                lines.append(f"   {str(r['note'])[:160]}")
    else:
        lines.append("\nПосадок в batch_results ещё нет (пишутся с TGR 06.11).")
    _reply(chat_id, "\n".join(lines) + _ft("vt"))


def _cmd_stats(chat_id: int):
    stats      = db.get_execution_stats(hours=24)
    opp_count  = db.count_opportunities(hours=24)
    success    = stats.get("total_success") or 0
    reverts    = stats.get("total_reverts") or 0
    avg_profit = stats.get("avg_profit") or 0
    gas_lost   = stats.get("total_gas_lost") or 0

    # Per-path fire counts
    try:
        path_summary = db.get_execution_path_summary(hours=24)
        path_map = {p["path"]: p for p in path_summary}
    except Exception:
        path_map = {}

    path_a  = path_map.get("sniper_loop", {}).get("attempts", 0)
    path_d0 = path_map.get("path_a", {}).get("attempts", 0)   # Phase 0: pre-event T≈0ms
    path_d2 = path_map.get("path_b", {}).get("attempts", 0)   # Phase 2: receipt confirmed
    path_d  = path_d0 + path_d2

    _comp_line = ""
    if _compound_enabled():
        _cf = sum((v.get("attempts", 0) or 0) for k, v in path_map.items()
                  if str(k).startswith("protocol_compound"))
        _cr = sum((v.get("reverts", 0) or 0) for k, v in path_map.items()
                  if str(k).startswith("protocol_compound"))
        _comp_line = f"\n🧪 Compound fires: {_cf}  |  reverts: {_cr}  <i>(/compound)</i>"

    _morpho_line = ""
    if _morpho_enabled():
        _mf = sum((v.get("attempts", 0) or 0) for k, v in path_map.items()
                  if str(k).startswith("protocol_morpho"))
        _mr = sum((v.get("reverts", 0) or 0) for k, v in path_map.items()
                  if str(k).startswith("protocol_morpho"))
        _morpho_line = f"\n🟣 Morpho fires: {_mf}  |  reverts: {_mr}  <i>(/morpho)</i>"

    _reply(chat_id, (
        f"📊 <b>Статистика за 24ч</b>\n\n"
        f"TX fires:\n"
        f"  Path A: {path_a}  <i>(price event → scan watchlist)</i>\n"
        f"  Path D: {path_d}  <i>(pre-event; на Base не активен — см. /sequencer)</i>\n"
        + (f"    Phase 0 (T≈0ms): {path_d0}  |  Phase 2 (receipt): {path_d2}\n" if path_d > 0 else "")
        + f"\nУспешно: {success}  |  Реверты: {reverts}\n\n"
        f"Средний профит: ${avg_profit:.0f}  <i>(ожид. по успешным)</i>\n"
        f"Потрачено на газ: ${gas_lost:.2f}  <i>(только на реверты)</i>\n\n"
        f"Обнаружено в DB: {opp_count}  <i>(HF 1.008–1.30, non-attack)</i>"
        + _comp_line
        + _morpho_line
        + _ft("stats")
    ))


def _cmd_profit(chat_id: int):
    stats     = db.get_execution_stats(hours=24)
    success   = stats.get("total_success") or 0
    avg       = stats.get("avg_profit") or 0
    total_24h = stats.get("total_profit") or 0
    total_all = db.get_total_profit_alltime()
    gas_lost  = stats.get("total_gas_lost") or 0

    # le-base Phase 6 cleanup (2026-08-11): this block used to subtract Kairos bid
    # cost (db.get_kairos_fire_counts() — didn't actually exist anywhere in this
    # fork, always silently caught by the try/except below; GATTACA_PAYMENT_WEI
    # is retired too). No Base equivalent — net profit is now just gross minus gas.
    net_24h = total_24h - gas_lost
    net_all = total_all

    _reply(chat_id, (
        f"💰 <b>Отчёт по прибыли</b>\n\n"
        f"За 24ч: ${total_24h:.2f}  |  Всего: ${total_all:.2f}\n\n"
        f"Успешных TX: {success}  |  Ср.профит: ${avg:.0f}\n\n"
        f"<b>Косты 24ч:</b>\n"
        f"  Газ (реверты): ${gas_lost:.2f}\n"
        f"  <b>Нетто 24ч: ${net_24h:.2f}</b>\n\n"
        f"<b>Всё время:</b>\n"
        f"  <b>Нетто: ${net_all:.2f}</b>"
        + _ft("profit")
    ))



def _aave_enabled() -> bool:
    return "aave" in getattr(config, "SUPPORTED_PROTOCOLS", ["aave"])


# ── Compound v3 (multi-protocol) ──────────────────────────────────────────────

def _compound_enabled() -> bool:
    return "compound" in getattr(config, "SUPPORTED_PROTOCOLS", ["aave"])


def _compound_tiers() -> tuple:
    """(hot<1.02, maintained 1.02–1.10, observation, liquidatable<1.0, total) from the
    isolated Compound watchlist via on-chain HF. (0,0,0,0,0) if disabled/empty."""
    try:
        from cache import compound_watchlist as _cwl
        hot = maint = obs = liq = 0
        for bucket in _cwl.snapshot().values():
            for pos in bucket.values():
                hf = float(getattr(pos, "onchain_hf", 0.0) or 0.0)
                if hf <= 0:
                    obs += 1
                    continue
                if hf < 1.0:
                    liq += 1
                if hf < 1.02:
                    hot += 1
                elif hf < 1.10:
                    maint += 1
                else:
                    obs += 1
        return hot, maint, obs, liq, _cwl.count()
    except Exception:
        return 0, 0, 0, 0, 0


def _compound_status_line() -> str:
    """One-line Compound summary for /status (empty string if Compound disabled)."""
    if not _compound_enabled():
        return ""
    hot, maint, obs, liq, total = _compound_tiers()
    return f"Compound ↓: {total} (⚡{liq} LIQ | {hot} HOT | {maint} MAINT | {obs} OBS)"


def _cmd_compound(chat_id: int):
    if not _compound_enabled():
        _reply(chat_id, "Compound отключён (SUPPORTED_PROTOCOLS не содержит 'compound').")
        return
    from cache.price_cache import get_price as _gp
    hot, maint, obs, liq, total = _compound_tiers()

    # census + refresh stats
    try:
        census = len(db.get_protocol_borrowers("compound", active_only=True))
    except Exception:
        census = -1
    try:
        from workers.compound_scan_worker import get_stats as _crs
        st = _crs()
    except Exception:
        st = {}
    try:
        from cache import compound_record_cache as _crec
        records = _crec.count()
    except Exception:
        records = -1

    # top positions (closest to liquidation, live hf = price / liq_price)
    top = []
    try:
        from cache import compound_watchlist as _cwl
        for asset, bucket in _cwl.snapshot().items():
            price = _gp(asset) or 0.0
            if not price:
                continue
            for borrower, pos in bucket.items():
                if pos.liq_price > 0:
                    top.append({
                        "borrower": borrower, "asset": asset,
                        "hf": price / pos.liq_price,
                        "liq_price": pos.liq_price,
                        "debt_usd": float(getattr(pos, "debt_amount", 0.0) or 0.0),
                        "debt_symbol": getattr(pos, "debt_symbol", "?") or "?",
                    })
    except Exception:
        pass
    top.sort(key=lambda x: x["hf"])
    top_lines = []
    for row in top[:5]:
        short = f"{row['borrower'][:6]}...{row['borrower'][-4:]}"
        top_lines.append(
            f"  <code>{short}</code> {row['asset']}/{row['debt_symbol']} "
            f"HF={row['hf']:.3f} liq=${row['liq_price']:,.0f}"
            + (f" debt=${row['debt_usd']:,.0f}" if row['debt_usd'] > 0 else "")
        )
    top_block = "\n".join(top_lines) if top_lines else "  (нет данных)"

    # compound fires (24h) from execution path summary
    fires = reverts = 0
    try:
        for p in db.get_execution_path_summary(hours=24):
            if str(p.get("path", "")).startswith("protocol_compound"):
                fires += p.get("attempts", 0) or 0
                reverts += p.get("reverts", 0) or 0
    except Exception:
        pass

    _reply(chat_id, (
        f"🧪 <b>Compound v3 (Comet)</b>\n\n"
        f"Watchlist: {total}  (⚡{liq} LIQ | {hot} HOT | {maint} MAINT | {obs} OBS)\n"
        f"Census (active): {census:,}  |  records: {records}\n"
        f"Refresh: refreshed={st.get('refreshed', 0)} admitted={st.get('admitted', 0)} "
        f"evicted={st.get('evicted', 0)} errors={st.get('errors', 0)}\n"
        f"Fires 24ч: {fires}  |  Reverts: {reverts}\n\n"
        f"<b>Ближайшие позиции:</b>\n{top_block}"
        + _ft("compound")
    ))


# ── Morpho Blue (multi-protocol, SR-TG) ───────────────────────────────────────

def _morpho_enabled() -> bool:
    return "morpho" in getattr(config, "SUPPORTED_PROTOCOLS", ["aave"])


def _morpho_tiers() -> tuple:
    """(hot<1.02, maintained 1.02–1.10, observation, liquidatable<1.0, total) from the
    isolated Morpho watchlist via per-market on-chain HF (§3.1 — NOT shared Chainlink).
    (0,0,0,0,0) if disabled/empty."""
    try:
        from cache import morpho_watchlist as _mwl
        hot = maint = obs = liq = 0
        for bucket in _mwl.snapshot().values():
            for pos in bucket.values():
                hf = float(getattr(pos, "onchain_hf", 0.0) or 0.0)
                if hf <= 0:
                    obs += 1
                    continue
                if hf < 1.0:
                    liq += 1
                if hf < 1.02:
                    hot += 1
                elif hf < 1.10:
                    maint += 1
                else:
                    obs += 1
        return hot, maint, obs, liq, _mwl.count()
    except Exception:
        return 0, 0, 0, 0, 0


def _morpho_status_line() -> str:
    """One-line Morpho summary for /status (empty string if Morpho disabled)."""
    if not _morpho_enabled():
        return ""
    hot, maint, obs, liq, total = _morpho_tiers()
    return f"Morpho ↓: {total} (⚡{liq} LIQ | {hot} HOT | {maint} MAINT | {obs} OBS)"


def _morpho_distance_pct(hf: float) -> float:
    """% price move to liquidation implied by on-chain HF (HF≤1 → 0.0, already liquidatable).

    Approximation: HF = collateral_value*LT/debt, a fractional drop x in collateral_value
    scales HF ~linearly (debt ~fixed over the price move) → HF_new ≈ HF*(1-x); HF_new=1 gives
    x = 1 - 1/HF. Used instead of a literal $ price bucket (like Aave's radar) because Morpho
    has no single shared spot price per asset — each market has its OWN oracle (§3.1), so a
    dollar-price cluster would silently mix incompatible price bases across markets.
    """
    if hf <= 0:
        return 100.0  # unknown HF — push to the back, not the front
    if hf <= 1.0:
        return 0.0
    return (1.0 - 1.0 / hf) * 100.0


def _morpho_pct_bucket(pct: float) -> float:
    """Floor pct to a magnitude-appropriate step (finer near liquidation)."""
    import math
    if pct < 2.0:
        step = 0.25
    elif pct < 10.0:
        step = 1.0
    else:
        step = 5.0
    return math.floor(pct / step) * step


def _morpho_radar_block(asset_filter: str | None = None) -> str:
    """Morpho equivalent of /radar's cluster map — buckets by %-distance-to-liquidation
    (derived from onchain_hf) instead of literal $ price levels (see _morpho_distance_pct)."""
    from cache import morpho_watchlist as _mwl

    assets = sorted(_mwl.all_assets())
    if asset_filter:
        assets = [a for a in assets if a == asset_filter]
        if not assets:
            return f"❌ Актив {asset_filter} не в Morpho watchlist"

    lines = ["📡 <b>Morpho Radar</b> (кластеры по % до ликвидации)\n"]
    any_data = False

    for asset in assets:
        positions = _mwl.get_positions(asset)
        if not positions:
            continue

        now_liq: list[str] = []
        buckets: dict[float, list[str]] = {}
        for borrower, pos in positions.items():
            hf = float(getattr(pos, "onchain_hf", 0.0) or 0.0)
            if hf <= 0:
                continue
            if hf <= 1.0:
                now_liq.append(borrower)
                continue
            pct = _morpho_distance_pct(hf)
            bucket = _morpho_pct_bucket(pct)
            buckets.setdefault(bucket, []).append(borrower)

        if not now_liq and not buckets:
            continue

        any_data = True
        lines.append(f"<b>{asset}</b>")
        if now_liq:
            lines.append(f"  ⚡ HOT: {len(now_liq)} ликвидируемы сейчас (HF≤1.0)")

        for bucket_pct in sorted(buckets.keys())[:8]:
            borrowers = buckets[bucket_pct]
            n = len(borrowers)
            icon = "⚡" if n >= 3 else "📍"
            lines.append(f"  {icon} -{bucket_pct:.2f}% → {n} поз")

        lines.append("")

    if not any_data:
        return "📡 <b>Morpho Radar</b>\n\nНет кластеров — watchlist пустой или онлайн-HF ещё не подтянут"

    lines.append("<i>⚡ кластер ≥3 позиций | 📍 1–2 позиции\n% — приближённая просадка коллатерала до HF=1.0 (§ per-market oracle, не единый spot price)</i>")
    return "\n".join(lines).rstrip()


def _morpho_pressure_block(asset_filter: str | None = None) -> str:
    """Morpho equivalent of /pressure — sums debt_usd for positions within
    PRESSURE_DEPTH_PCT of liquidation (by onchain_hf distance, see _morpho_distance_pct)."""
    from analysis.liquidation_pressure_engine import PRESSURE_DEPTH_PCT, CASCADE_PRESSURE_THRESHOLD
    from cache import morpho_watchlist as _mwl

    window_pct = PRESSURE_DEPTH_PCT * 100.0
    assets = sorted(_mwl.all_assets())
    if asset_filter:
        assets = [a for a in assets if a == asset_filter]
        if not assets:
            return f"❌ Актив {asset_filter} не в Morpho watchlist"

    lines = [f"📊 <b>Morpho — давление ликвидаций</b> (окно {window_pct:.0f}% от HF=1.0)\n"]
    any_data = False

    for asset in assets:
        positions = _mwl.get_positions(asset)
        if not positions:
            continue

        in_window: list[tuple[float, str]] = []  # (debt_usd, borrower)
        for borrower, pos in positions.items():
            hf = float(getattr(pos, "onchain_hf", 0.0) or 0.0)
            if hf <= 0:
                continue
            pct = _morpho_distance_pct(hf)
            if pct > window_pct:
                continue
            debt_usd = float(getattr(pos, "debt_amount", 0.0) or 0.0)
            in_window.append((debt_usd, borrower))

        if not in_window:
            continue

        any_data = True
        total = sum(d for d, _ in in_window)
        alert = " ⚠️ CASCADE" if total >= CASCADE_PRESSURE_THRESHOLD else ""
        in_window.sort(key=lambda x: -x[0])
        lines.append(f"<b>{asset}</b>{alert}")
        lines.append(f"  Долг в окне: ${total:,.0f}  ({len(in_window)} поз)")
        for debt_usd, borrower in in_window[:3]:
            short = f"{borrower[:6]}...{borrower[-4:]}"
            lines.append(f"    <code>{short}</code> ${debt_usd:,.0f}")
        lines.append("")

    if not any_data:
        return (
            f"📊 <b>Morpho — давление ликвидаций</b>\n\n"
            f"Давление отсутствует — нет позиций в окне {window_pct:.0f}% от HF=1.0"
        )

    lines.append(f"<i>⚠️ CASCADE — окно ≥ ${CASCADE_PRESSURE_THRESHOLD:,.0f} суммарного долга</i>")
    return "\n".join(lines).rstrip()


def _cmd_morpho(chat_id: int):
    if not _morpho_enabled():
        _reply(chat_id, "Morpho отключён (SUPPORTED_PROTOCOLS не содержит 'morpho').")
        return
    hot, maint, obs, liq, total = _morpho_tiers()

    # census + refresh stats
    try:
        census = db.count_active_protocol_borrowers("morpho")
    except Exception:
        census = -1
    try:
        from workers.morpho_scan_worker import get_stats as _mrs
        st = _mrs()
    except Exception:
        st = {}
    try:
        from cache import morpho_record_cache as _mrec
        records = _mrec.count()
    except Exception:
        records = -1

    # top positions (closest to liquidation). §3.1/§10.4: Morpho has no shared Chainlink —
    # rank by the per-market on-chain HF that morpho_scan_worker wrote, NOT get_price/liq_price.
    top = []
    try:
        from cache import morpho_watchlist as _mwl
        for asset, bucket in _mwl.snapshot().items():
            for borrower, pos in bucket.items():
                hf = float(getattr(pos, "onchain_hf", 0.0) or 0.0)
                if hf <= 0:
                    continue
                top.append({
                    "borrower": borrower, "asset": asset,
                    "hf": hf,
                    "liq_price": float(getattr(pos, "liq_price", 0.0) or 0.0),
                    "debt_usd": float(getattr(pos, "debt_amount", 0.0) or 0.0),
                    "debt_symbol": getattr(pos, "debt_symbol", "?") or "?",
                })
    except Exception:
        pass
    top.sort(key=lambda x: x["hf"])
    top_lines = []
    for row in top[:5]:
        short = f"{row['borrower'][:6]}...{row['borrower'][-4:]}"
        top_lines.append(
            f"  <code>{short}</code> {row['asset']}/{row['debt_symbol']} "
            f"HF={row['hf']:.3f}"
            + (f" liq={_fmt_price(row['liq_price'])}" if row['liq_price'] > 0 else "")
            + (f" debt=${row['debt_usd']:,.0f}" if row['debt_usd'] > 0 else "")
        )
    top_block = "\n".join(top_lines) if top_lines else "  (нет данных)"

    # morpho fires (24h) from execution path summary
    fires = reverts = 0
    try:
        for p in db.get_execution_path_summary(hours=24):
            if str(p.get("path", "")).startswith("protocol_morpho"):
                fires += p.get("attempts", 0) or 0
                reverts += p.get("reverts", 0) or 0
    except Exception:
        pass

    contract = getattr(config, "PROTOCOL_CONTRACTS", {}).get("morpho", "") or ""
    contract_line = f"Контракт одиночных: <code>{contract}</code>\n" if contract else ""
    v6c = (getattr(config, "MORPHO_V6_CONTRACT_ADDRESS", "") or "").strip()
    if v6c:
        contract_line += f"Контракт пачки V6: <code>{v6c}</code>\n"
    batch = "\n".join(_batch_lines(24))
    loop = f", цикл {float(st.get('loop_sec', 0) or 0):.1f} с" if st.get("loop_sec") else ""

    _reply(chat_id, (
        f"🟣 <b>Morpho Blue</b>\n\n"
        f"Watchlist: {total}  (⚡{liq} LIQ | {hot} HOT | {maint} MAINT | {obs} OBS)\n"
        f"Перепись (active): {census:,}  |  records: {records}\n"
        f"Скан: refreshed={st.get('refreshed', 0)} admitted={st.get('admitted', 0)} "
        f"evicted={st.get('evicted', 0)} errors={st.get('errors', 0)}{loop}\n"
        f"Одиночные 24ч (пути 1–5): выстрелов {fires}  |  ревёртов {reverts}\n"
        f"{batch}  <i>(/vt)</i>\n"
        f"{contract_line}\n"
        f"<b>Ближайшие позиции</b> (HF скан-воркера):\n{top_block}"
        + _ft("morpho")
    ))


# ── MW-TG (14.10.2026): Moonwell — docs/2026-10_MOONWELL/2026-10-14_MW_TG.md §3 ──────────────
# Всё из памяти процесса (воркер/шот/кольцо ликвидаций) и БД; RPC нет.

def _mw_mode() -> str:
    try:
        return config.moonwell_mode()
    except Exception:
        return "off"


def _mw_attempts(hours: float = 24) -> list[dict]:
    from core.execution_paths import EXEC_PATH_PROTOCOL_MOONWELL
    try:
        return db.get_path_attempts(EXEC_PATH_PROTOCOL_MOONWELL, hours=hours)
    except Exception:
        return []


def _mw_outcomes(rows: list[dict]) -> dict:
    out = {"n": len(rows), "success": 0, "revert": 0, "skipped": 0, "other": 0}
    for r in rows:
        st, lr = (r.get("status") or ""), (r.get("loss_reason") or "")
        if st == "success":
            out["success"] += 1
        elif "MoonwellSkipped" in lr:
            out["skipped"] += 1
        elif st.startswith("revert"):
            out["revert"] += 1
        else:
            out["other"] += 1
    return out


def _moonwell_status_line() -> str:
    mode = _mw_mode()
    if mode == "off":
        return ""
    try:
        from workers import moonwell_worker as _mw
        from workers import moonwell_shot as _shot
        st, sh, book = _mw.get_stats(), _shot.get_stats(), _mw.get_book()
        t = book.tiers() if book is not None else {}
        o = _mw_outcomes(_mw_attempts(24))
        tail = (f"would_fire {sh.get('would_fire', 0)}" if mode == "shadow"
                else f"24ч выстрелов {o['n']} (✅{o['success']})")
        return (f"🌙 Moonwell {mode.upper()}: hot {len(t.get('hot', []))} / warm {len(t.get('warm', []))}, "
                f"lag {st.get('lag', 0)}, {tail}")
    except Exception:
        return f"🌙 Moonwell {mode.upper()}: нет данных"


def _mw_pair_label(book, a: str) -> tuple[str, float]:
    """(«залог/долг» по крупнейшим ногам, долг $) — без котировки маршрута."""
    from analysis.moonwell_hf import usd as _usd
    with book._lock:
        acc, mk = book.accounts[a], book.markets
        debt = {m: _usd(b, mk[m].price) for m, b in acc.borrow.items() if m in mk}
        coll = {m: _usd(bal * mk[m].exchange_rate // 10 ** 18, mk[m].price)
                for m, bal in acc.m_balance.items() if m in mk and bal}
        sym = lambda d: mk[max(d, key=d.get)].symbol if d else "?"   # noqa: E731
        return f"{sym(coll)}/{sym(debt)}", sum(debt.values())


def _cmd_moonwell(chat_id: int):
    mode = _mw_mode()
    if mode == "off":
        _reply(chat_id, "🌙 Moonwell отключён (MOONWELL_ENABLED=off)." + _ft("moonwell"))
        return
    from workers import moonwell_worker as _mw
    from workers import moonwell_shot as _shot
    from workers import moonwell_tg as _mwtg
    st, sh, book = _mw.get_stats(), _shot.get_stats(), _mw.get_book()
    contract = getattr(config, "MOONWELL_CONTRACT_ADDRESS", "") or ""
    head = f"🌙 <b>Moonwell</b>  [{mode.upper()}]" + (f"  <code>{contract}</code>" if contract else "")
    if book is None:
        _reply(chat_id, f"{head}\n\nВоркер ещё не стартовал (книга не загружена)." + _ft("moonwell"))
        return
    t = book.tiers()
    with book._lock:
        n_mk, n_acc = len(book.markets), len(book.accounts)
        paused, li = book.seize_paused, book.liquidation_incentive
    up = time.time() - float(st.get("started_at") or time.time())
    up_s = f"{int(up // 3600)}ч {int(up % 3600 // 60)}м"
    skips = sorted((sh.get("skips") or {}).items(), key=lambda kv: -kv[1])[:3]
    skips_s = ", ".join(f"{k}={v}" for k, v in skips) or "—"
    o = _mw_outcomes(_mw_attempts(24))
    liq = _mwtg.liquidations(24)
    foreign = [x for x in liq if not x["ours"]]

    # операторы — кэш балансов operator_pool (без RPC)
    ops_s = ""
    try:
        rows = [r for r in _lane_rows() if r[0] in ("пул", "VT2")]     # одиночные Moonwell — пул; VT2 — свой
        ops_s = "Полосы выстрелов, ETH: " + " / ".join(
            f"{lab} {a[:8]} {eth:.4f}" if eth is not None else f"{lab} {a[:8]} ?" for lab, a, eth, _ in rows) + "\n"
    except Exception:
        pass

    vt2_s = ""
    try:                                              # W2: VT2 по Moonwell — в batch_results, не в execution_attempts
        bm = db.get_batch_summary(hours=24, protocol="moonwell")
        if bm["n"]:
            vt2_s = (f"VT2 24ч: посадок {bm['n']}, взяли {bm['ok']}, профит ≈${bm['profit_usd']:,.2f}, "
                     f"газ ${bm['gas_usd']:,.2f}\n")
    except Exception:
        pass
    near = []
    for a in t.get("hot", []) + t.get("warm", []):
        try:
            near.append((book.hf_of(a), a))
        except Exception:
            continue
    near.sort()
    near_lines = []
    for h, a in near[:5]:
        try:
            pair, debt = _mw_pair_label(book, a)
        except Exception:
            pair, debt = "?", 0.0
        near_lines.append(f"  <code>{a[:6]}…{a[-4:]}</code> HF={h:.3f}  ${debt:,.0f}  {pair}")

    _reply(chat_id, (
        f"{head}\n\n"
        f"Книга: {n_mk} рынков | счетов {n_acc:,} (hot {len(t.get('hot', []))} | warm {len(t.get('warm', []))} | "
        f"cold {len(t.get('cold', []))} | без долга {len(t.get('empty', []))})\n"
        f"Цепь: блок {st.get('last_block', 0)}, курсор {st.get('log_cursor', 0)}, lag {st.get('lag', 0)} | "
        f"OCR2-агрегаторов {len(_mw.ocr2_aggregators())} | LI {li / 1e18:.3f} | "
        f"seize {'⏸ ПАУЗА' if paused else 'ок'}\n"
        f"С рестарта ({up_s}): раундов {st.get('rounds', 0)} (с кандидатами {st.get('round_cands', 0)}), "
        f"реактивных {st.get('reactive', 0)}, тик-ошибок {st.get('errors', 0)}\n"
        f"  would/signed/sent/aborted: {sh.get('would_fire', 0)}/{sh.get('signed', 0)}/{sh.get('sent', 0)}/"
        f"{sh.get('aborted', 0)} | won/lost: {sh.get('won', 0)}/{sh.get('lost', 0)}\n"
        f"  пропуски шота: {skips_s}\n"
        f"24ч из БД: выстрелов {o['n']}, успех {o['success']}, реверт {o['revert']}, skipped {o['skipped']}\n"
        f"{vt2_s}"
        f"Чужих ликвидаций (24ч, но не раньше рестарта): {len(foreign)} (премия ≈ ${sum(x['premium_usd'] for x in foreign):,.0f}) — "
        f"/moonwell_missed\n"
        f"{ops_s}\n"
        f"<b>Ближайшие (HF, долг, залог/долг):</b>\n" + ("\n".join(near_lines) or "  (нет)")
        + _ft("moonwell")
    ))


def _cmd_moonwell_shots(chat_id: int):
    from datetime import datetime, timezone
    from workers import moonwell_shot as _shot
    by_tx = {(r.get("tx_hash") or "").lower(): r for r in _mw_attempts(72) if r.get("tx_hash")}
    lines = []
    for e in reversed(_shot.recent_entries(10)):
        t = e.get("t_fired") or e.get("t_send") or e.get("t_armed") or 0
        ts = datetime.fromtimestamp(t, timezone.utc).strftime("%d.%m %H:%M:%S") if t else "—"
        pair, pl = e.get("pair") or {}, e.get("plan") or {}
        tx = (e.get("tx_hash") or "").lower()
        db_row = by_tx.get(tx)
        res = (db_row.get("status") or "") if db_row else ""
        if db_row and db_row.get("loss_reason"):
            res += f" — {db_row['loss_reason'][:60]}"
        tip = f" tip {e['tip_wei'] / 1e9:.3g}" if e.get("tip_wei") else ""
        lines.append(f"{ts} {e.get('kind')} <code>{(e.get('borrower') or '')[:10]}</code> "
                     f"{pair.get('coll_sym', '?')}/{pair.get('loan_sym', '?')} est ${float(pl.get('est_usd', 0)):.2f}"
                     f"{tip} N={e.get('n_target')} [{e.get('status')}]" + (f" → {res}" if res else ""))
    if not lines:                                    # после рестарта память пуста — только БД
        for r in list(by_tx.values())[:10]:
            lines.append(f"{str(r.get('timestamp'))[:19]} <code>{(r.get('borrower') or '')[:10]}</code> "
                         f"{_la_label(r.get('trigger_reason'))} → {r.get('status')}"
                         + (f" — {r['loss_reason'][:60]}" if r.get("loss_reason") else ""))
    _reply(chat_id, "🔫 <b>Moonwell — последние выстрелы</b> (UTC)\n\n"
           + ("\n".join(lines) or "Выстрелов ещё не было.") + _ft("moonwell_shots"))


def _cmd_moonwell_missed(chat_id: int):
    from datetime import datetime, timezone
    from workers import moonwell_tg as _mwtg
    liq = _mwtg.liquidations(24)
    rows = sorted(liq, key=lambda x: -x["block"])[:15]
    try:
        from workers import moonwell_worker as _mw
        t0 = float(_mw.get_stats().get("started_at") or 0.0)
    except Exception:
        t0 = 0.0
    if t0 and time.time() - t0 < 24 * 3600:
        window = f"с рестарта воркера {datetime.fromtimestamp(t0, timezone.utc).strftime('%d.%m %H:%M')} UTC"
    else:
        window = "за 24ч"
    lines = []
    for x in rows:
        ts = datetime.fromtimestamp(x["t"], timezone.utc).strftime("%H:%M")
        who = "🏆 мы" if x["ours"] else f"<code>{x['liquidator'][:8]}</code>"
        lines.append(f"{ts} <code>{x['borrower'][:8]}</code> {x['coll_sym']}→{x['loan_sym']} "
                     f"${x['repay_usd']:,.0f} (≈${x['premium_usd']:,.0f}) {who}"
                     + ("" if x["ours"] else f"\n   у нас: {x['why']}"))
    foreign = [x for x in liq if not x["ours"]]
    _reply(chat_id, (
        f"🕳 <b>Moonwell — ликвидации {window}</b> (время UTC)\n"
        f"Всего {len(liq)}, чужих {len(foreign)} (премия ≈ ${sum(x['premium_usd'] for x in foreign):,.0f})\n\n"
        + ("\n".join(lines) or "Ликвидаций не было.") + _ft("moonwell_missed")
    ))


def _cmd_denim(chat_id: int):
    from services import denim_feed as _dn
    if _dn.mode() == "old":
        _reply(chat_id, "<b>Denim</b>: DENIM_MODE=old — поток не запущен, переход сам не произойдёт" + _ft("denim"))
        return
    _reply(chat_id, _dn.status_text() + _ft("denim"))


def _morpho_hf_age_line() -> str:
    """R3: HF в /radar /pressure /watchlist — из скан-воркера (onchain_hf_at), не из книги горячего пути."""
    try:
        from cache import morpho_watchlist as _mwl
        now = time.time()
        ages = sorted(now - float(getattr(p, "onchain_hf_at", 0.0) or 0.0)
                      for b in _mwl.snapshot().values() for p in b.values()
                      if float(getattr(p, "onchain_hf_at", 0.0) or 0.0) > 0)
        if not ages:
            return "HF скан-воркера: возраст неизвестен"
        return f"HF скан-воркера: возраст медиана {ages[len(ages) // 2]:.0f} с, макс {ages[-1]:.0f} с"
    except Exception:
        return ""


def _cmd_morpho_watchlist(chat_id: int):
    """M6: /watchlist для Morpho — разрез по активам и топ-15 ближайших (у /morpho — состояние воркера и топ-5)."""
    from cache import morpho_watchlist as _mwl
    by_asset: dict = {}
    rows = []
    for asset, bucket in _mwl.snapshot().items():
        for borrower, pos in bucket.items():
            hf = float(getattr(pos, "onchain_hf", 0.0) or 0.0)
            debt = float(getattr(pos, "debt_amount", 0.0) or 0.0)
            a = by_asset.setdefault(asset, {"n": 0, "near": 0, "near_debt": 0.0})
            a["n"] += 1
            if 0 < hf < 1.10:
                a["near"] += 1
                a["near_debt"] += debt
            if hf > 0:
                rows.append((hf, borrower, asset, getattr(pos, "debt_symbol", "?") or "?", debt,
                             float(getattr(pos, "liq_price", 0.0) or 0.0)))
    rows.sort()
    asset_lines = [f"  {a}: {d['n']} поз · HF&lt;1.10: {d['near']} (долг {_fmt_m(d['near_debt'])})"
                   for a, d in sorted(by_asset.items(), key=lambda kv: -kv[1]["near_debt"]) if d["near"]][:12]
    top_lines = [f"  <code>{b[:6]}…{b[-4:]}</code> {a}/{ds} HF={hf:.3f}"
                 + (f" liq={_fmt_price(lp)}" if lp > 0 else "") + (f" ${debt:,.0f}" if debt > 0 else "")
                 for hf, b, a, ds, debt, lp in rows[:15]]
    _reply(chat_id, (
        f"📊 <b>Morpho watchlist</b> — {_mwl.count()} позиций\n\n"
        f"<b>По залогу (HF &lt; 1.10, по долгу):</b>\n" + ("\n".join(asset_lines) or "  (нет)") + "\n\n"
        f"<b>Ближайшие 15:</b>\n" + ("\n".join(top_lines) or "  (нет)") + "\n\n"
        f"<i>{_morpho_hf_age_line()}</i>" + _ft("watchlist_morpho")
    ))


def _cmd_watchlist(chat_id: int):
    if not _aave_enabled():
        if _morpho_enabled():
            _cmd_morpho_watchlist(chat_id)
        else:
            _reply(chat_id, "Aave и Morpho оба отключены (SUPPORTED_PROTOCOLS) — watchlist пуст." + _ft("watchlist"))
        return
    from cache.watchlist_cache import get_debt_watchlist_summary
    from cache.price_cache import get_price as _gp2
    summary = get_watchlist_summary()
    debt_summary = get_debt_watchlist_summary()
    b       = summary["buckets"]
    unknown = summary["total"] - sum(b.values())

    # Collateral-side top positions (closest to liquidation)
    coll_top: list[dict] = []
    for asset, positions in wl_snapshot().items():
        price = _gp2(asset) or 0.0
        if not price:
            continue
        for borrower, pos in positions.items():
            if pos.liq_price > 0:
                hf = price / pos.liq_price
                coll_top.append({
                    "borrower": borrower,
                    "asset": asset,
                    "hf": hf,
                    "liq_price": pos.liq_price,
                    "debt_usd": float(getattr(pos, "debt_usd", 0.0) or 0.0),
                    "debt_symbol": getattr(pos, "debt_symbol", "?") or "?",
                })
    coll_top.sort(key=lambda x: x["hf"])
    coll_top_lines = []
    for row in coll_top[:3]:
        short = f"{row['borrower'][:6]}...{row['borrower'][-4:]}"
        pair  = f"{row['asset']}/{row['debt_symbol']}"
        coll_top_lines.append(
            f"  <code>{short}</code> {pair} HF={row['hf']:.3f}"
            f" liq=${row['liq_price']:,.0f}"
            + (f" debt=${row['debt_usd']:,.0f}" if row['debt_usd'] > 0 else "")
        )
    coll_top_block = "\n".join(coll_top_lines) if coll_top_lines else "  (нет данных)"

    debt_lines = []
    for sym, info in sorted(debt_summary["by_asset"].items()):
        cnt = info["total"]
        buckets = info["buckets"]
        if cnt > 0:
            debt_lines.append(
                f"  {sym}: {cnt} (⚡{buckets['<1.00']} | {buckets['1.00-1.02']} | {buckets['1.02-1.05']})"
            )
    debt_block = "\n".join(debt_lines) if debt_lines else "  (нет)"
    debt_b = debt_summary["buckets"]

    debt_top_lines = []
    for row in debt_summary["top_positions"][:3]:
        short = f"{row['borrower'][:6]}...{row['borrower'][-4:]}"
        pair = f"{row['collateral_symbol']}/{row['debt_symbol']}"
        debt_top_lines.append(
            f"  <code>{short}</code> {pair} HF={row['hf']:.3f} debt=${row['debt_usd']:,.0f}"
        )
    debt_top_block = "\n".join(debt_top_lines) if debt_top_lines else "  (нет)"

    unknown_line = f"\nБез цены: {unknown}" if unknown > 0 else ""
    _reply(chat_id, (
        f"📊 <b>Watchlist</b>\n\n"
        f"<b>Collateral-side ↓</b> ({summary['total']} позиций, цена падает):\n"
        f"⚡ HF &lt;1.00 (HOT): {b['<1.00']}\n"
        f"HF 1.00–1.02 (ATTACK): {b['1.00-1.02']}\n"
        f"HF 1.02–1.05 (MAINTAINED): {b['1.02-1.05']}\n"
        f"HF 1.05–1.08 (MAINTAINED): {b['1.05-1.08']}\n"
        f"HF 1.08+ (OBSERVATION): {b['1.08+']}{unknown_line}\n\n"
        f"<b>Ближайшие collateral-side:</b>\n"
        f"{coll_top_block}\n\n"
        f"<b>Debt-side ↑</b> ({debt_summary['unique_borrowers']} заёмщ. / {debt_summary['total_positions']} ног, цена долга растёт):\n"
        f"⚡ HF &lt;1.00 (HOT): {debt_b['<1.00']}\n"
        f"HF 1.00–1.02 (ATTACK): {debt_b['1.00-1.02']}\n"
        f"HF 1.02–1.05 (MAINTAINED): {debt_b['1.02-1.05']}\n"
        f"HF 1.05–1.08 (MAINTAINED): {debt_b['1.05-1.08']}\n"
        f"HF 1.08+ (OBSERVATION): {debt_b['1.08+']}\n\n"
        f"<b>По debt asset:</b>\n"
        f"{debt_block}\n\n"
        f"<b>Ближайшие debt-side позиции:</b>\n"
        f"{debt_top_block}"
        + _ft("watchlist")
    ))



def _cmd_latency(chat_id: int):
    from cache.latency_cache import get_stats as _lat_stats
    stats = _lat_stats(n=100)
    n = stats.get("n", 0)
    if n == 0:
        _reply(chat_id, "⚡ <b>Latency пайплайна</b>\n\nНет данных — транзакций ещё не было\n\nСмотри /watchlist /radar" + _ft("latency"))
        return
    _reply(chat_id, (
        f"⚡ <b>Latency пайплайна</b> (последние {n} tx)\n\n"
        f"HF детекция:   {stats['hf_avg_ms']:.0f} мс\n"
        f"Decision:      {stats['decision_avg_ms']:.0f} мс\n"
        f"Очередь:       {stats['queue_avg_ms']:.0f} мс\n"
        f"Исполнение:    {stats['execution_avg_ms']:.0f} мс\n\n"
        f"Итого avg/p95: {stats['total_avg_ms']:.0f} / {stats['total_p95_ms']:.0f} мс"
        + _ft("latency")
    ))


def _cmd_latency_recent(chat_id: int):
    from cache.latency_cache import get_stats as _lat_stats
    stats = _lat_stats(n=10)
    n = stats.get("n", 0)
    if n == 0:
        _reply(chat_id, "⚡ <b>Latency пайплайна (последние 10)</b>\n\nНет данных" + _ft("latency_recent"))
        return
    _reply(chat_id, (
        f"⚡ <b>Latency пайплайна</b> (последние {n} tx)\n\n"
        f"HF детекция:   {stats['hf_avg_ms']:.0f} мс\n"
        f"Decision:      {stats['decision_avg_ms']:.0f} мс\n"
        f"Очередь:       {stats['queue_avg_ms']:.0f} мс\n"
        f"Исполнение:    {stats['execution_avg_ms']:.0f} мс\n\n"
        f"Итого avg/p95: {stats['total_avg_ms']:.0f} / {stats['total_p95_ms']:.0f} мс"
        + _ft("latency_recent")
    ))


def _cmd_last_liquidations(chat_id: int):
    execs      = db.get_recent_executions(limit=5)
    fire_count = db.count_execution_attempts(hours=24 * 365)
    if not execs:
        fires_str = f"\nTX fires всего: {fire_count}" if fire_count else ""
        _reply(chat_id, f"📭 <b>Ликвидаций пока не было</b>{fires_str}\n\nСмотри /stats /watchlist")
        return

    # Phase 6 review (2026-08-11): path_w/path_s раньше отсутствовали и печатались
    # сырым слагом, при том что на Base это как раз ЖИВЫЕ пути, а path_a наоборот
    # недостижим (каждое место, где взводится _pre_event_fire, взводит и
    # _apply_window_fire, а тот выигрывает в выборе метки — sniper_gates.py ~L2034).
    _PATH_LABEL = {
        "sniper_loop": "Path A",
        "path_a":      "Path D ph.0 (retired)",
        "path_b":      "Path D ph.2",
        "path_s":      "Sweeper (on-chain HF<1)",
        "path_w":      "SVR apply-window",
    }

    lines = ["✅ <b>Последние ликвидации</b>\n"]
    for ex in execs:
        short    = f"{ex['borrower'][:6]}...{ex['borrower'][-4:]}"
        profit   = ex.get("expected_profit_usd") or 0
        gas      = ex.get("gas_cost_usd") or 0
        coll     = ex.get("collateral_symbol", "?")
        debt     = ex.get("debt_symbol", "?")
        tx_hash  = ex.get("tx_hash") or ""
        ts       = (ex.get("timestamp") or "")[:16]
        path     = ex.get("path") or "unknown"
        path_lbl = _PATH_LABEL.get(path, path)
        tx_link  = f"\n  <a href=\"https://basescan.org/tx/{tx_hash}\">basescan</a>" if tx_hash else ""
        lines.append(
            f"• <code>{short}</code>  {coll}/{debt}  {ts}\n"
            f"  Профит: ${profit:.2f}  |  Газ: ${gas:.2f}  [{path_lbl}]{tx_link}"
        )
    _reply(chat_id, "\n".join(lines) + _ft("last_liquidations"))


def _fmt_revert_reason(reason: str, category: str) -> str:
    """Clean up raw revert_reason stored in DB before display."""
    if not reason:
        return category or "unknown"
    # ContractLogicError tuple repr: ('0x930bb771', '0x930bb771')
    if reason.startswith("('0x") or reason.startswith('("0x'):
        sel = reason.split("'")[1] if "'" in reason else reason[:10]
        if "930bb771" in sel:
            return "HEALTH_FACTOR_NOT_BELOW_THRESHOLD"
        return sel
    # RPC error dict repr: {'code': -32000, 'message': 'header not found'}
    if reason.startswith("{") and "message" in reason:
        try:
            return reason.split("'message': '")[1].split("'")[0][:80]
        except Exception:
            pass
    return reason[:80]


def _cmd_last_errors(chat_id: int):
    errors = db.get_recent_errors(limit=5)
    if not errors:
        _reply(chat_id, "🟢 <b>Последние ошибки исполнения</b>\n\nНет ревертов" + _ft("last_errors"))
        return
    # Phase 6 review (2026-08-11): path_w/path_s раньше отсутствовали и печатались
    # сырым слагом, при том что на Base это как раз ЖИВЫЕ пути, а path_a наоборот
    # недостижим (каждое место, где взводится _pre_event_fire, взводит и
    # _apply_window_fire, а тот выигрывает в выборе метки — sniper_gates.py ~L2034).
    _PATH_LABEL = {
        "sniper_loop": "Path A",
        "path_a":      "Path D ph.0 (retired)",
        "path_b":      "Path D ph.2",
        "path_s":      "Sweeper (on-chain HF<1)",
        "path_w":      "SVR apply-window",
    }
    lines = ["❌ <b>Последние ошибки исполнения</b>\n"]
    for err in errors:
        cat      = err.get("revert_category") or "error"
        raw_r    = err.get("revert_reason") or err.get("error") or ""
        reason   = _fmt_revert_reason(raw_r, cat)
        short    = f"{err['borrower'][:6]}...{err['borrower'][-4:]}" if err.get("borrower") else "?"
        coll     = err.get("collateral_symbol") or "?"
        debt     = err.get("debt_symbol") or "?"
        ts       = (err.get("timestamp") or "")[:16]
        path     = _PATH_LABEL.get(err.get("path") or "", err.get("path") or "")
        tx_hash  = err.get("tx_hash") or ""
        tx_link  = f"\n  <a href=\"https://basescan.org/tx/{tx_hash}\">basescan</a>" if tx_hash else ""
        path_str = f"  [{path}]" if path else ""
        lines.append(
            f"• <b>{cat}</b>  <code>{short}</code>  {coll}/{debt}  {ts}{path_str}\n"
            f"  {reason}{tx_link}"
        )
    _reply(chat_id, "\n".join(lines) + _ft("last_errors"))


def _cmd_mode(chat_id: int):
    mode = get_state()["mode"]
    _reply(chat_id, f"Текущий режим: <b>{mode}</b>" + _ft("mode"))


def _cmd_mode_live(chat_id: int):
    set_mode("LIVE")
    _reply(chat_id, "✅ Режим переключён в <b>LIVE</b>" + _ft("mode_live"))


def _cmd_mode_paper(chat_id: int):
    set_mode("PAPER")
    _reply(chat_id, "✅ Режим переключён в <b>PAPER</b>" + _ft("mode_paper"))


def _cmd_radar(chat_id: int, args: str):
    if not _aave_enabled():
        if _morpho_enabled():
            asset_filter = args.strip().upper() if args.strip() else None
            _reply(chat_id, _morpho_radar_block(asset_filter) + f"\n<i>{_morpho_hf_age_line()}</i>" + _ft("radar_morpho"))
        else:
            _reply(chat_id, "Aave и Morpho оба отключены (SUPPORTED_PROTOCOLS) — radar пуст." + _ft("radar"))
        return
    from analysis.liquidation_radar import (
        get_cluster_map_precise,
        get_debt_cluster_map_precise,
        get_liquidatable_now,
        get_debt_liquidatable_now,
    )
    from cache.price_cache import get_price
    from cache.watchlist_cache import snapshot as _wl_snap, snapshot_debt_side as _debt_snap

    # Optional asset filter: /radar WETH
    asset_filter = args.strip().upper() if args.strip() else None
    coll_assets  = sorted(_wl_snap().keys())
    debt_assets  = sorted(_debt_snap().keys())

    if asset_filter:
        coll_assets = [a for a in coll_assets if a == asset_filter]
        debt_assets = [a for a in debt_assets if a == asset_filter]
        if not coll_assets and not debt_assets:
            _reply(chat_id, f"❌ Актив {asset_filter} не в watchlist")
            return

    lines    = ["📡 <b>Liquidation Radar</b>\n"]
    any_data = False
    coll_section_added = False

    for asset in coll_assets:
        price = get_price(asset)
        if not price:
            continue

        now_liq  = get_liquidatable_now(asset, price)
        clusters = get_cluster_map_precise(asset, price)

        if not now_liq and not clusters:
            continue

        if not coll_section_added:
            lines.append("<b>Collateral-side ↓</b> (цена падает)\n")
            coll_section_added = True

        any_data = True
        lines.append(f"<b>{asset}</b> ({_fmt_price(price)})")

        if now_liq:
            lines.append(f"  ⚡ HOT: {len(now_liq)} ликвидируемы сейчас")

        for bucket_price, borrowers in clusters[:8]:
            n        = len(borrowers)
            dist_pct = (price - bucket_price) / price * 100
            icon     = "⚡" if n >= 3 else "📍"
            lines.append(f"  {icon} {_fmt_price(bucket_price)} (-{dist_pct:.1f}%) → {n} поз")

        lines.append("")

    debt_section_added = False
    for debt_asset in debt_assets:
        price = get_price(debt_asset)
        if not price:
            continue

        now_liq  = get_debt_liquidatable_now(debt_asset, price)
        clusters = get_debt_cluster_map_precise(debt_asset, price)

        if not now_liq and not clusters:
            continue

        if not debt_section_added:
            lines.append("<b>Debt-side ↑</b> (цена растёт)\n")
            debt_section_added = True

        any_data = True
        lines.append(f"<b>{debt_asset}</b> ({_fmt_price(price)})")

        if now_liq:
            lines.append(f"  ⚡ HOT: {len(now_liq)} поз debt-side ликвидируемы сейчас")

        for bucket_price, borrowers in clusters[:8]:
            n        = len(borrowers)
            dist_pct = (bucket_price - price) / price * 100
            icon     = "⚡" if n >= 3 else "📍"
            lines.append(f"  {icon} {_fmt_price(bucket_price)} (+{dist_pct:.1f}%) → {n} поз")

        lines.append("")

    if not any_data:
        _reply(chat_id, "📡 <b>Liquidation Radar</b>\n\nНет кластеров — watchlist пустой или позиции далеко от ликвидации" + _ft("radar"))
        return

    lines.append("\n<i>⚡ кластер ≥3 позиций (высокая концентрация)\n📍 1–2 позиции</i>")
    _reply(chat_id, "\n".join(lines).rstrip() + _ft("radar"))


def _cmd_cascade(chat_id: int):
    summary = db.get_cascade_summary(hours=168)
    recents = db.get_recent_cascade_events(limit=5, hours=168)

    n        = summary["n"]
    total_arb = summary["total_arb_profit"]
    max_n    = summary["max_n_liquidations"]
    total_debt = summary["total_debt_sum"]

    if n == 0:
        _reply(chat_id, "🌊 <b>Каскадная аналитика</b> (7 дней)\n\nКаскадов не обнаружено — ликвидаций ещё не было." + _ft("cascade"))
        return

    lines = [
        f"🌊 <b>Каскадная аналитика</b> (7 дней)\n",
        f"Каскадов обнаружено: {n}",
        f"Суммарный долг: ${total_debt:,.0f}",
        f"Оценочный арбитраж: <b>${total_arb:,.2f}</b>",
        f"Крупнейший: {max_n} ликвидаций",
        f"\n<i>Только детекция — контракт в разработке</i>\n",
        "<b>Последние каскады:</b>",
    ]

    for r in recents:
        asset  = r["asset"]
        n_liq  = r["n_liquidations"]
        debt   = r["total_debt_usd"]
        arb    = r["estimated_arb_profit"]
        wsec   = r["window_sec"]
        ts     = r["created_at"][:16]
        lines.append(
            f"  {asset} {n_liq}x ${debt:,.0f} → <b>${arb:.2f}</b> ({wsec:.1f}s) {ts}"
        )

    _reply(chat_id, "\n".join(lines) + _ft("cascade"))


def _cmd_pressure(chat_id: int, args: str):
    if not _aave_enabled():
        if _morpho_enabled():
            asset_filter = args.strip().upper() if args.strip() else None
            _reply(chat_id, _morpho_pressure_block(asset_filter) + f"\n<i>{_morpho_hf_age_line()}</i>" + _ft("pressure_morpho"))
        else:
            _reply(chat_id, "Aave и Morpho оба отключены (SUPPORTED_PROTOCOLS) — pressure пуст." + _ft("pressure"))
        return
    from analysis.liquidation_pressure_engine import (
        compute_pressure, get_pressure_summary,
        compute_debt_pressure, get_debt_pressure_summary,
        CASCADE_PRESSURE_THRESHOLD, PRESSURE_DEPTH_PCT,
    )
    from cache.price_cache import get_price
    from cache.watchlist_cache import snapshot as _wl_snap2, snapshot_debt_side as _debt_snap

    asset_filter = args.strip().upper() if args.strip() else None
    depth_pct    = PRESSURE_DEPTH_PCT * 100

    if asset_filter:
        coll_assets = [a for a in _wl_snap2() if a == asset_filter]
        debt_assets = [a for a in _debt_snap() if a == asset_filter]
        if not coll_assets and not debt_assets:
            _reply(chat_id, f"❌ Актив {asset_filter} не в watchlist")
            return
        price = get_price(asset_filter)
        if not price:
            _reply(chat_id, f"❌ Нет цены для {asset_filter}")
            return
        coll_summaries = (
            [{"asset": asset_filter, "price": price, **compute_pressure(asset_filter, price)}]
            if coll_assets else []
        )
        debt_summaries = (
            [{"asset": asset_filter, "price": price, **compute_debt_pressure(asset_filter, price)}]
            if debt_assets else []
        )
    else:
        coll_summaries = get_pressure_summary()
        debt_summaries = get_debt_pressure_summary()

    if not coll_summaries and not debt_summaries:
        _reply(
            chat_id,
            f"📊 <b>Давление ликвидаций</b>\n\nДавление отсутствует — нет позиций в зоне риска (окно {depth_pct:.0f}%)" + _ft("pressure"),
        )
        return

    lines = [f"📊 <b>Давление ликвидаций</b> (окно {depth_pct:.0f}%)\n"]

    if coll_summaries:
        lines.append("<b>Collateral-side ↓</b>")

    for s in coll_summaries[:4]:   # cap at 4 assets to avoid TG message limit
        asset    = s["asset"]
        price    = s["price"]
        total    = s["total_debt_usd"]
        n        = s["n_positions"]
        pmap     = s["pressure_map"]
        nmap     = s.get("n_map", {})
        msmap    = s.get("max_single_map", {})
        alert    = " ⚠️" if total >= CASCADE_PRESSURE_THRESHOLD else ""
        lower    = price * (1.0 - PRESSURE_DEPTH_PCT)

        lines.append(
            f"<b>{asset}</b> {_fmt_price(price)}{alert}\n"
            f"  Окно: {_fmt_price(lower)} – {_fmt_price(price)}\n"
            f"  Долг под риском: <b>${total:,.0f}</b> ({n} поз)"
        )

        # Buckets sorted nearest-first (price DESC); cumulative grows with each row
        sorted_buckets = sorted(pmap.items(), key=lambda x: -x[0])[:4]
        cumulative = 0.0
        for bprice, debt in sorted_buckets:
            cumulative += debt
            dist      = (price - bprice) / price * 100
            n_pos     = nmap.get(bprice, 0)
            max_s     = msmap.get(bprice, 0.0)
            # heat icon by bucket size
            heat      = "🟥" if debt >= 1_000_000 else ("🟧" if debt >= 100_000 else "🟨")
            # whale flag when single borrower holds >70% of bucket
            whale_str = ""
            if debt > 0 and max_s / debt > 0.70:
                whale_str = f", 🐋 {max_s / debt * 100:.0f}%"
            lines.append(
                f"  {heat} {_fmt_price(bprice)} (-{dist:.1f}%): ${debt:,.0f}"
                f" ({n_pos} поз{whale_str}) · cum {_fmt_m(cumulative)}"
            )

        lines.append("")

    if debt_summaries:
        lines.append("<b>Debt-side ↑</b>")

    for s in debt_summaries[:4]:
        asset    = s["asset"]
        price    = s["price"]
        total    = s["total_debt_usd"]
        n        = s["n_positions"]
        pmap     = s["pressure_map"]
        nmap     = s.get("n_map", {})
        msmap    = s.get("max_single_map", {})
        alert    = " ⚠️" if total >= CASCADE_PRESSURE_THRESHOLD else ""
        upper    = price * (1.0 + PRESSURE_DEPTH_PCT)

        lines.append(
            f"<b>{asset}</b> {_fmt_price(price)}{alert}\n"
            f"  Окно: {_fmt_price(price)} – {_fmt_price(upper)}\n"
            f"  Debt-side под риском: <b>${total:,.0f}</b> ({n} поз)"
        )

        sorted_buckets = sorted(pmap.items(), key=lambda x: x[0])[:4]
        cumulative = 0.0
        for bprice, debt in sorted_buckets:
            cumulative += debt
            dist      = (bprice - price) / price * 100
            n_pos     = nmap.get(bprice, 0)
            max_s     = msmap.get(bprice, 0.0)
            heat      = "🟥" if debt >= 1_000_000 else ("🟧" if debt >= 100_000 else "🟨")
            whale_str = ""
            if debt > 0 and max_s / debt > 0.70:
                whale_str = f", 🐋 {max_s / debt * 100:.0f}%"
            lines.append(
                f"  {heat} {_fmt_price(bprice)} (+{dist:.1f}%): ${debt:,.0f}"
                f" ({n_pos} поз{whale_str}) · cum {_fmt_m(cumulative)}"
            )

        lines.append("")

    _reply(chat_id, "\n".join(lines).rstrip() + _ft("pressure"))


def _cmd_competitors(chat_id: int):
    rows = db.get_competitor_stats(hours=168)
    source_label = ""
    if not rows:
        rows = db.get_competitor_stats_from_missed(hours=168)
        source_label = "  <i>(on-chain missed liquidations)</i>"
    if not rows:
        _reply(chat_id, "🏁 <b>Конкуренты (7 дней)</b>\n\nНет данных — конкуренты не зафиксированы." + _ft("competitors"))
        return
    lines = [f"🏁 <b>Конкуренты (7 дней)</b>{source_label}\n"]
    for i, r in enumerate(rows, 1):
        addr      = r["competitor_address"] or "unknown"
        short     = f"{addr[:6]}...{addr[-4:]}" if len(addr) > 10 else addr
        ahead_ms  = r.get("avg_ahead_ms") or 0
        times     = r["times"]
        gas_gwei  = r.get("avg_gas_gwei")
        gas_str   = f" gas={gas_gwei:.2f}gwei" if gas_gwei else ""
        ahead_str = f" • avg {ahead_ms:.0f}ms впереди" if ahead_ms else ""
        lines.append(f"{i}. <code>{short}</code>\n   {times}x опередили{ahead_str}{gas_str}")
    _reply(chat_id, "\n".join(lines) + _ft("competitors"))


def _cmd_pause(chat_id: int, args: str):
    try:
        minutes = float(args.strip()) if args.strip() else 5.0
        minutes = max(1.0, min(minutes, 60.0))
    except ValueError:
        minutes = 5.0
    _ks.EXEC_PAUSED_UNTIL = time.time() + minutes * 60
    _ks.MW_PAUSED_UNTIL = _ks.EXEC_PAUSED_UNTIL          # KS-MW: ручная пауза — на оба протокола
    _reply(chat_id, f"⏸ <b>Исполнение приостановлено на {minutes:.0f} мин</b>\n\nАвто-возобновление через {minutes:.0f} мин.\nОтменить: /resume" + _ft("pause"))


def _cmd_resume(chat_id: int):
    if max(_ks.EXEC_PAUSED_UNTIL, _ks.MW_PAUSED_UNTIL) > time.time():
        _ks.EXEC_PAUSED_UNTIL = 0.0
        _ks.ack_moonwell()                                 # KS-MW + MWACK: пауза Moonwell снята, прошлый лосс квитирован
        _reply(chat_id, "▶️ <b>Пауза снята</b>\n\nИсполнение возобновляется немедленно." + _ft("resume"))
    else:
        _reply(chat_id, "ℹ️ Пауза не активна — исполнение уже работает." + _ft("resume"))


def _cmd_start_engine(chat_id: int):
    if KILL_EVENT.is_set():
        _reply(chat_id, (
            "⚠️ Kill switch активирован.\n\n"
            "Перезапустите процесс для возобновления исполнения."
        ) + _ft("start_engine"))
        return
    state = get_state()
    if state["running"]:
        _reply(chat_id, "✅ Движок уже запущен" + _ft("start_engine"))
    else:
        set_running(True)
        mode = state["mode"]
        _reply(chat_id, f"✅ <b>Движок запущен</b>\nРежим: {mode}" + _ft("start_engine"))


def _cmd_stop_engine(chat_id: int, user_id: int):
    set_stop_pending(user_id)
    _reply(chat_id, (
        "⚠️ <b>Подтвердите остановку движка?</b>\n\n"
        "Это активирует kill switch и полностью остановит исполнение.\n\n"
        "Ответьте <b>YES</b> для подтверждения или <b>NO</b> для отмены."
    ) + _ft("stop_engine"))


def _cmd_sniper_list(chat_id: int):
    targets = _sniper_cache.get_targets()
    if not targets:
        _reply(chat_id, "🎯 <b>Приоритетные цели</b>\n\nАктивных целей нет" + _ft("sniper_list"))
        return
    lines = [f"🎯 <b>Приоритетные цели ({len(targets)})</b>\n"
             f"<i>Прямой огонь при HF &lt; порога (без trigger buffer)</i>\n"]
    for t in targets:
        short = f"{t[:6]}...{t[-4:]}"
        lines.append(f"• <code>{short}</code>")
    _reply(chat_id, "\n".join(lines) + _ft("sniper_list"))


def _cmd_sniper_remove(chat_id: int):
    targets = _sniper_cache.get_targets()
    if not targets:
        _reply(chat_id, "Нет активных снайпер-целей" + _ft("sniper_remove"))
        return
    for t in targets:
        _sniper_cache.remove_target(t)
    _reply(chat_id, f"✅ Удалено {len(targets)} снайпер-целей" + _ft("sniper_remove"))


def _cmd_withdraw_eth(chat_id: int, user_id: int, args: str = ""):
    """Show contract ETH balance and ask for YES/NO confirmation.

    Usage:
      /withdraw_eth          — withdraw everything (full balance)
      /withdraw_eth 0.005    — withdraw exactly 0.005 ETH
    """
    addr = getattr(config, "CONTRACT_ADDRESS", "")
    if not addr:
        _reply(chat_id, "❌ CONTRACT_ADDRESS не задан")
        return

    # Parse optional amount from args
    amount_wei = 0
    amount_eth_req = 0.0
    if args.strip():
        try:
            amount_eth_req = float(args.strip().replace(",", "."))
            if amount_eth_req <= 0:
                raise ValueError("non-positive")
            amount_wei = int(amount_eth_req * 1e18)
        except ValueError:
            _reply(chat_id, "❌ Неверная сумма. Пример: <code>/withdraw_eth 0.005</code>")
            return

    try:
        _rpc = getattr(config, "RPC_NATIVE", "https://mainnet.base.org")
        resp = requests.post(
            _rpc,
            json={"jsonrpc": "2.0", "method": "eth_getBalance", "params": [addr, "latest"], "id": 1},
            timeout=3,
        )
        bal_wei = int(resp.json()["result"], 16)
        bal_eth = bal_wei / 1e18
    except Exception as e:
        _reply(chat_id, f"❌ Не удалось получить баланс: {e}")
        return

    if bal_wei == 0:
        _reply(chat_id, "💸 Баланс контракта: <b>0 ETH</b>\n\nВыводить нечего.")
        return

    from cache.price_cache import get_price as _gp_eth
    eth_price = _gp_eth("WETH") or 0
    bal_usd   = bal_eth * eth_price
    usd_str   = f" (${bal_usd:,.2f})" if eth_price else ""
    addr_short = f"{addr[:6]}…{addr[-4:]}"

    if amount_wei > 0:
        send_eth = min(amount_wei, bal_wei) / 1e18
        send_usd = f" (${send_eth * eth_price:,.2f})" if eth_price else ""
        action_str = f"<b>{send_eth:.6f} ETH{send_usd}</b>"
    else:
        action_str = f"<b>всё ETH ({bal_eth:.6f} ETH{usd_str})</b>"

    set_withdraw_pending(user_id, amount_wei)
    _reply(chat_id, (
        f"💸 <b>Вывод ETH с контракта</b>\n\n"
        f"Контракт: <code>{addr_short}</code>\n"
        f"Баланс: <b>{bal_eth:.6f} ETH{usd_str}</b>\n\n"
        f"Будет выведено {action_str} на кошелёк оунера.\n\n"
        f"Ответьте <b>YES</b> для подтверждения или <b>NO</b> для отмены."
    ))


def _do_withdraw_eth(chat_id: int, amount_wei: int = 0):
    """Execute withdrawETH(amount) on-chain after confirmation.

    amount_wei == 0 → withdraw all (passes 0 to contract which sweeps full balance).
    amount_wei  > 0 → withdraw exact amount.
    """
    import json as _json
    from web3 import Web3 as _Web3

    addr = getattr(config, "CONTRACT_ADDRESS", "")
    pk   = getattr(config, "PRIVATE_KEY", "")
    if not addr or not pk:
        _reply(chat_id, "❌ CONTRACT_ADDRESS или PRIVATE_KEY не задан")
        return

    try:
        _abi_path = os.path.join(os.path.dirname(__file__), "..", "abi", "FlashLiquidator.json")
        with open(_abi_path) as _f:
            _abi = _json.load(_f)

        _rpc = getattr(config, "RPC_EXEC_PRIMARY", "") or getattr(config, "RPC_NATIVE", "https://mainnet.base.org")
        w3 = _Web3(_Web3.HTTPProvider(_rpc))
        account = w3.eth.account.from_key(pk)
        contract = w3.eth.contract(address=_Web3.to_checksum_address(addr), abi=_abi)

        gas_price = w3.eth.gas_price
        nonce     = w3.eth.get_transaction_count(account.address, "pending")

        tx = contract.functions.withdrawETH(amount_wei).build_transaction({
            "from":     account.address,
            "gas":      60_000,
            "gasPrice": gas_price,
            "nonce":    nonce,
            "chainId":  config.CHAIN_ID,
        })
        signed  = account.sign_transaction(tx)
        tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)

        label = f"{amount_wei / 1e18:.6f} ETH" if amount_wei > 0 else "весь баланс"
        _reply(chat_id, (
            f"📤 <b>Транзакция отправлена</b>\n\n"
            f"Сумма: <b>{label}</b>\n"
            f"TX: <code>{tx_hash.hex()}</code>\n\n"
            f"Ждём подтверждения…"
        ))

        receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=60)
        if receipt["status"] == 1:
            _reply(chat_id, f"✅ <b>Вывод успешен</b>\n\nTX: <code>{tx_hash.hex()}</code>")
        else:
            _reply(chat_id, f"❌ <b>Транзакция reverted</b>\n\nTX: <code>{tx_hash.hex()}</code>")
    except Exception as e:
        _reply(chat_id, f"❌ Ошибка вывода: {e}")


def _cmd_deposit_eth(chat_id: int, user_id: int):
    """Step 1: ask user to type the amount in ETH."""
    set_deposit_awaiting_amount(user_id)
    _reply(chat_id, (
        "💰 <b>Пополнение контракта</b>\n\n"
        "Введите сумму в ETH для пополнения (например: <code>0.05</code>)\n\n"
        "Или отправьте /cancel для отмены."
    ))


def _handle_deposit_amount(chat_id: int, user_id: int, text: str):
    """Step 2: parse amount, show confirmation with wallet balance."""
    import json as _json
    from web3 import Web3 as _Web3

    try:
        amount_eth = float(text.replace(",", "."))
        if amount_eth <= 0:
            raise ValueError("zero")
    except ValueError:
        set_deposit_awaiting_amount(user_id)  # keep waiting
        _reply(chat_id, "❌ Неверная сумма. Введите число, например <code>0.05</code>")
        return

    amount_wei = int(amount_eth * 1e18)

    # Fetch wallet balance
    pk  = getattr(config, "PRIVATE_KEY", "")
    rpc = getattr(config, "RPC_NATIVE", "https://mainnet.base.org")
    try:
        w3      = _Web3(_Web3.HTTPProvider(rpc))
        account = w3.eth.account.from_key(pk)
        wallet_wei = w3.eth.get_balance(account.address)
        wallet_eth = wallet_wei / 1e18
    except Exception as e:
        _reply(chat_id, f"❌ Не удалось получить баланс кошелька: {e}")
        return

    if amount_wei >= wallet_wei:
        _reply(chat_id, (
            f"❌ Недостаточно ETH на кошельке\n\n"
            f"Хочешь отправить: <b>{amount_eth:.6f} ETH</b>\n"
            f"Баланс кошелька: <b>{wallet_eth:.6f} ETH</b>"
        ))
        return

    from cache.price_cache import get_price as _gp_eth
    eth_price = _gp_eth("WETH") or 0
    usd_str   = f" (${amount_eth * eth_price:,.2f})" if eth_price else ""
    addr      = getattr(config, "CONTRACT_ADDRESS", "")
    addr_short = f"{addr[:6]}…{addr[-4:]}"

    set_deposit_pending(user_id, amount_wei)
    _reply(chat_id, (
        f"💰 <b>Подтвердите пополнение</b>\n\n"
        f"Сумма: <b>{amount_eth:.6f} ETH{usd_str}</b>\n"
        f"Получатель: <code>{addr_short}</code>\n"
        f"Баланс кошелька: {wallet_eth:.6f} ETH\n\n"
        f"Ответьте <b>YES</b> для подтверждения или <b>NO</b> для отмены."
    ))


def _do_deposit_eth(chat_id: int, amount_wei: int):
    """Execute ETH transfer from owner wallet to contract."""
    import json as _json
    from web3 import Web3 as _Web3

    addr = getattr(config, "CONTRACT_ADDRESS", "")
    pk   = getattr(config, "PRIVATE_KEY", "")
    if not addr or not pk:
        _reply(chat_id, "❌ CONTRACT_ADDRESS или PRIVATE_KEY не задан")
        return

    try:
        rpc     = getattr(config, "RPC_EXEC_PRIMARY", "") or getattr(config, "RPC_NATIVE", "https://mainnet.base.org")
        w3      = _Web3(_Web3.HTTPProvider(rpc))
        account = w3.eth.account.from_key(pk)
        nonce   = w3.eth.get_transaction_count(account.address, "pending")
        gas_price = w3.eth.gas_price

        tx = {
            "to":       _Web3.to_checksum_address(addr),
            "value":    amount_wei,
            "gas":      30_000,
            "gasPrice": gas_price,
            "nonce":    nonce,
            "chainId":  config.CHAIN_ID,
        }
        signed  = account.sign_transaction(tx)
        tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)

        amount_eth = amount_wei / 1e18
        _reply(chat_id, (
            f"📤 <b>Транзакция отправлена</b>\n\n"
            f"Сумма: {amount_eth:.6f} ETH\n"
            f"TX: <code>{tx_hash.hex()}</code>\n\n"
            f"Ждём подтверждения…"
        ))

        receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=60)
        if receipt["status"] == 1:
            _reply(chat_id, f"✅ <b>Пополнение успешно</b>\n\nTX: <code>{tx_hash.hex()}</code>")
        else:
            _reply(chat_id, f"❌ <b>Транзакция reverted</b>\n\nTX: <code>{tx_hash.hex()}</code>")
    except Exception as e:
        _reply(chat_id, f"❌ Ошибка пополнения: {e}")


def _cmd_missed(chat_id: int):
    db_stats_24h = db.get_decision_miss_stats(hours=24.0)
    db_stats_7d  = db.get_decision_miss_stats(hours=168.0)

    lines = ["📭 <b>Пропущенные возможности</b>\n"]

    for label, st in [("24ч", db_stats_24h), ("7д", db_stats_7d)]:
        if st["total"] == 0:
            lines.append(f"<b>{label}:</b> нет данных")
            continue
        lines.append(f"<b>{label}:</b> {st['total']} пропусков")
        lines.append(f"  Упущено: <b>${st['total_missed_profit']:,.2f}</b>  avg ${st['avg_missed_profit']:.2f}")

        if st["by_reason"]:
            r_lines = "  " + ", ".join(f"{r}: {c}" for r, c in st["by_reason"].items())
            lines.append(f"  Причины: {r_lines}")

        if st["by_pair"]:
            p_lines = ", ".join(
                f"{p['pair']} ({p['cnt']}×, ${p['total_profit']:.0f})"
                for p in st["by_pair"][:5]
            )
            lines.append(f"  Пары: {p_lines}")

        if st["profit_histogram"]:
            h_lines = " | ".join(f"{h['bucket']}: {h['cnt']}" for h in st["profit_histogram"])
            lines.append(f"  Распр.: {h_lines}")

        lines.append("")

    _reply(chat_id, "\n".join(lines).rstrip() + _ft("missed"))


def _cmd_rpc(chat_id: int):
    from cache.rpc_state_cache import get_states
    from analysis.sequencer_latency_monitor import get_rpc_stats

    proactive = get_states()
    reactive  = get_rpc_stats()

    if not proactive and not reactive:
        _reply(chat_id, "📡 <b>RPC Status</b>\n\nНет данных — монитор ещё не запущен" + _ft("rpc"))
        return

    _hot_urls  = {config.RPC_EXEC_PRIMARY, config.WSS_EXEC}
    _warm_urls = {config.RPC_WARM, config.WS_ORACLE}

    def _path_label(url: str) -> str:
        if url in _hot_urls:  return "🔥 Горячий"
        if url in _warm_urls: return "🌡 Тёплый"
        return "❄ Холодный"

    def _provider_name(url: str) -> str:
        u = url.lower()
        if "alchemy" in u or "alchemyapi" in u:    return "Alchemy"
        if "mainnet.base.org" in u:                return "Base Native"
        if "llamarpc" in u:                        return "llamaRPC"
        if "rpc.ankr.com" in u:                     return "Ankr"
        if "drpc.org" in u:                         return "dRPC"
        if "publicnode" in u:                       return "publicnode"
        if "1rpc.io" in u:                          return "1RPC"
        return "RPC"

    hot_rpcs  = [(u, s) for u, s in proactive.items() if u in _hot_urls]
    warm_rpcs = [(u, s) for u, s in proactive.items() if u in _warm_urls]
    cold_rpcs = [(u, s) for u, s in proactive.items() if u not in _hot_urls and u not in _warm_urls]

    lines = ["📡 <b>RPC Status</b>\n"]

    def _render_section(label: str, items: list):
        if not items:
            return
        lines.append(f"<b>{label}:</b>")
        for url, s in sorted(items, key=lambda x: -x[1]["score"]):
            short    = url.rstrip("/").split("/")[-1][:22] if "/" in url else url[:22]
            provider = _provider_name(url)
            status   = "✅" if s["healthy"] else "❌ ДЕГРАДАЦИЯ"
            lines.append(
                f"  {status} <code>{short}</code> ({provider})\n"
                f"  probe: {s['latency_ms']:.0f}мс  score: {s['score']:.0f}"
            )
        lines.append("")

    _render_section("🔥 Горячий путь (исполнение)", hot_rpcs)
    _render_section("🌡 Тёплый путь (мониторинг)", warm_rpcs)
    _render_section("❄ Холодный путь (фоновые)", cold_rpcs)

    if not hot_rpcs and not warm_rpcs and not cold_rpcs:
        lines.append("<i>Нет данных о RPC — данные появятся после первых TX</i>\n")
    elif not hot_rpcs:
        lines.append("<i>Горячий путь не зарегистрирован (sequencer + exec RPCs не в мониторе)</i>\n")

    # WSS (не проверяются HTTP-монитором, показываем из конфига)
    wss_lines = []
    if config.WSS_EXEC:
        short = config.WSS_EXEC.split("/")[-1][:22]
        wss_lines.append(f"  🔥 горячий: <code>{short}</code>")
    if config.WS_ORACLE:
        short = config.WS_ORACLE.split("/")[-1][:22]
        wss_lines.append(f"  🌡 тёплый: <code>{short}</code>")
    if wss_lines:
        lines.append("<b>WSS пути (конфиг):</b>")
        lines.extend(wss_lines)
        lines.append("")

    if reactive:
        lines.append("<b>Задержка отправки tx (реактивная):</b>")
        for rpc, st in sorted(reactive.items(), key=lambda x: x[1]["avg_ms"]):
            lines.append(f"  {rpc}: avg={st['avg_ms']}мс p95={st['p95_ms']}мс ({st['count']} tx)")

    # ── CU usage section ──────────────────────────────────────────────────────
    try:
        from cache.rpc_usage_tracker import get_summary as _cu_summary
        cu = _cu_summary()
        if cu["daily_cu"] > 0:
            lines.append(f"\n<b>CU today ({cu['date']}):</b>")
            lines.append(
                f"  {cu['daily_cu']:,} CU  (~${cu['daily_cost_usd']:.3f}/day)"
            )
            lines.append(
                f"  Прогноз/мес: {cu['monthly_est_cu']:,} CU  (~${cu['monthly_est_cost_usd']:.2f})"
            )
            lines.append(f"  Calls: {cu['total_calls']:,}")
            # Top consumers
            top = list(cu["by_worker"].items())[:5]
            if top:
                lines.append("  <b>Топ воркеры:</b>")
                for w, c in top:
                    lines.append(f"    {w}: {c:,} CU")
            # Call type breakdown
            by_type = cu["by_type"]
            if by_type:
                type_strs = [f"{t}×{n}" for t, n in list(by_type.items())[:4]]
                lines.append(f"  Типы: {', '.join(type_strs)}")
        else:
            lines.append("\n<i>CU: вызовов ещё нет (счётчик сбрасывается ежедневно)</i>")
    except Exception:
        pass

    _reply(chat_id, "\n".join(lines) + _ft("rpc"))


def _cmd_latency_full(chat_id: int):
    from cache.latency_cache import get_stats

    stats = get_stats(n=200)
    n = stats.get("n", 0)
    if n == 0:
        _reply(chat_id, "⚡ <b>Бюджет задержки</b>\n\nНет данных — транзакций ещё не было")
        return

    _reply(chat_id, (
        f"⚡ <b>Бюджет задержки исполнения</b> (последние {n})\n\n"
        f"<b>Внутреннее (бот):</b>\n"
        f"  HF детекция:     {stats['hf_avg_ms']:.1f} мс\n"
        f"  Decision:        {stats['decision_avg_ms']:.1f} мс\n"
        f"  Ожидание очереди:{stats['queue_avg_ms']:.1f} мс\n"
        f"  Отправка исполн.:{stats['execution_avg_ms']:.1f} мс\n\n"
        f"<b>Итого бот (avg/p95):</b> {stats['total_avg_ms']:.1f} / {stats['total_p95_ms']:.1f} мс\n\n"
        f"<i>RPC распространение: ~100-150 мс (сеть)</i>\n"
        f"<i>Приём секвенсером: ~20-40 мс</i>"
    ) + _ft("latency_full"))




def _cmd_adaptive(chat_id: int):
    from analysis.adaptive_threshold_engine import get_pressure_state

    state     = get_pressure_state()
    cascade   = state["cascade_mode"]
    total_usd = state["total_usd"]
    assets    = state["assets"]
    trigger   = state["trigger_usd"]

    mode_icon = "🔴 CASCADE MODE" if cascade else "🟢 Normal"
    lines = [
        f"⚖️ <b>Adaptive Thresholds</b>\n",
        f"Режим: <b>{mode_icon}</b>",
        f"Суммарное давление: ${total_usd:,.0f} / ${trigger:,.0f}",
    ]

    if cascade:
        from analysis.adaptive_threshold_engine import CASCADE_MIN_PROFIT_USD, CASCADE_MIN_PGR
        lines.append(f"\nАктивные пороги: min_profit=${CASCADE_MIN_PROFIT_USD:.0f}, min_pgr={CASCADE_MIN_PGR:.1f}")
    else:
        from config import MIN_PROFIT_USD, MIN_PGR as _MIN_PGR
        lines.append(f"\nАктивные пороги: min_profit=${MIN_PROFIT_USD:.0f}, min_pgr={_MIN_PGR:.1f}")

    if assets:
        lines.append("\n<b>По активам:</b>")
        for a in assets:
            icon = "🔥" if a["active"] else "💤"
            age  = f"{a['age_sec']:.0f}s"
            lines.append(f"  {icon} {a['asset']}: ${a['debt_usd']:,.0f} ({age} ago)")

    _reply(chat_id, "\n".join(lines) + _ft("adaptive"))


def _cmd_gmx_signal(chat_id: int):
    """GMX Pyth → Chainlink cross-oracle pre-positioning signal status.

    WARM P1 #18: the CEX side is Binance (CEX-proxy), NOT real Pyth — there is no
    Pyth feed/decode in code; "GMX_PYTH_*" is the historical strategy name."""
    import datetime
    try:
        from workers.gmx_oracle_signal_worker import get_gmx_signal_stats
        stats = get_gmx_signal_stats()
    except Exception as e:
        _reply(chat_id, f"GMX Signal: ошибка загрузки статистики: {e}")
        return

    import config
    from cache.price_cache import get_price, get_oracle_price

    enabled = getattr(config, "GMX_PYTH_SIGNAL_ENABLED", True)
    assets = getattr(config, "GMX_PYTH_SIGNAL_ASSETS", [])
    threshold = getattr(config, "GMX_PYTH_SIGNAL_THRESHOLD", 0.004)
    overrides = getattr(config, "GMX_PYTH_SIGNAL_THRESHOLD_OVERRIDES", {})
    cooldown = getattr(config, "GMX_PYTH_SIGNAL_COOLDOWN_SEC", 300)
    ttl = getattr(config, "GMX_PYTH_SIGNAL_TTL_SEC", 45)

    lines = [f"<b>⚡ GMX Signal — Cross-Oracle Pre-positioning</b>"]
    lines.append(f"Статус: {'✅ активен' if enabled else '❌ выключен'}")
    lines.append(f"Активы: {', '.join(assets)} | Порог: {threshold:.1%} | Cooldown: {cooldown}s | TTL: {ttl}s")
    lines.append("")

    lines.append("<b>Текущие дельты (Binance − Chainlink):</b>")
    for asset in assets:
        cex_p = get_price(asset)
        cl_p = get_oracle_price(asset)
        if not cex_p or not cl_p or cl_p <= 0:
            lines.append(f"  {asset}: нет данных")
            continue
        delta = (cex_p - cl_p) / cl_p
        thr = overrides.get(asset, threshold)
        flag = " ⚡" if abs(delta) >= thr else ""
        lines.append(
            f"  {asset}: Δ={delta:+.3%}{flag} "
            f"(CEX={_fmt_price(cex_p)} CL={_fmt_price(cl_p)})"
        )

    lines.append("")
    lines.append(f"Сигналов всего: {stats['signals_detected']}")
    lines.append(f"Позиций pre-positioned: {stats['positions_pre_positioned']}")

    last_info = stats.get("last_signal_info", {})
    if last_info:
        lines.append("")
        lines.append("<b>Последние сигналы:</b>")
        for asset, info in last_info.items():
            ts_str = datetime.datetime.fromtimestamp(info["ts"]).strftime("%H:%M:%S")
            lines.append(
                f"  {asset} @ {ts_str}: Δ={info['delta_pct']:+.3%} "
                f"→ {info['candidates']} позиций"
            )

    _reply(chat_id, "\n".join(lines) + _ft("gmx_signal"))


def _cmd_utilization(chat_id: int):
    """Aave pool utilization for all collateral assets."""
    try:
        from workers.aave_utilization_monitor import get_utilization
    except Exception as exc:
        _reply(chat_id, f"Utilization monitor: ошибка импорта: {exc}")
        return

    from services.receipt_collector import get_asset_pool_exhausted

    exhausted = get_asset_pool_exhausted()
    now = time.time()

    assets = ["WETH", "WBTC", "wstETH", "ARB", "LINK", "rETH", "weETH", "tBTC", "AAVE"]
    lines = ["<b>⚡ Aave Reserve Utilization</b>"]

    for sym in assets:
        util = get_utilization(sym)
        blocked_until = exhausted.get(sym, 0)

        if util is None:
            icon = "❓"
            util_str = "нет данных"
        elif util >= 0.995:
            icon = "🔴"
            util_str = f"{util:.1%}"
        elif util >= 0.95:
            icon = "🟡"
            util_str = f"{util:.1%}"
        else:
            icon = "🟢"
            util_str = f"{util:.1%}"

        block_str = ""
        if blocked_until > now:
            remaining_h = (blocked_until - now) / 3600
            block_str = f" [БЛОК {remaining_h:.1f}ч]"

        lines.append(f"{icon} {sym}: {util_str}{block_str}")

    _reply(chat_id, "\n".join(lines) + _ft("utilization"))




def _cmd_accrual(chat_id: int):
    from workers.interest_accrual_scanner import get_stats as _accrual_stats
    from config import (
        ACCRUAL_SCAN_ENABLED, HF_WATCHLIST_THRESHOLD,
        ACCRUAL_NEAR_HF_MAX, ACCRUAL_FAR_HF_MAX,
        ACCRUAL_NEAR_MIN_DEBT_USD, ACCRUAL_FAR_MIN_DEBT_USD,
        ACCRUAL_NEAR_INTERVAL_SEC, ACCRUAL_FAR_INTERVAL_SEC,
    )
    import time as _t

    if not ACCRUAL_SCAN_ENABLED:
        _reply(chat_id, "⏱ <b>Interest-Accrual Scanner</b>\n\n⛔ Отключён (ACCRUAL_SCAN_ENABLED=False)")
        return

    s = _accrual_stats()

    def _age(ts: float) -> str:
        if ts == 0.0:
            return "ещё не сканировал"
        secs = int(_t.time() - ts)
        return f"{secs}s назад"

    # DB current snapshot
    near_candidates = db.get_accrual_scan_candidates(
        HF_WATCHLIST_THRESHOLD, ACCRUAL_NEAR_HF_MAX, ACCRUAL_NEAR_MIN_DEBT_USD, limit=500
    )
    far_candidates = db.get_accrual_scan_candidates(
        ACCRUAL_NEAR_HF_MAX, ACCRUAL_FAR_HF_MAX, ACCRUAL_FAR_MIN_DEBT_USD, limit=200
    )
    # Top 5 at-risk (closest to threshold, biggest debt)
    top5 = db.get_accrual_scan_candidates(
        HF_WATCHLIST_THRESHOLD, ACCRUAL_FAR_HF_MAX, 0.0, limit=5
    )

    lines = [
        "⏱ <b>Interest-Accrual Scanner</b>",
        "",
        "📊 <b>NEAR tier</b>",
        f"  Зона: HF {HF_WATCHLIST_THRESHOLD:.2f}–{ACCRUAL_NEAR_HF_MAX:.2f}  |  долг >${ACCRUAL_NEAR_MIN_DEBT_USD/1e3:.0f}k",
        f"  Интервал: {ACCRUAL_NEAR_INTERVAL_SEC}s  |  кандидаты сейчас: <b>{len(near_candidates)}</b>",
        f"  Последний скан: {_age(s['near_last_ts'])}  ({s['near_last_count']} в очереди)",
        f"  Всего просканировано: {s['near_total']} за {s['near_scans']} циклов",
        "",
        "📊 <b>FAR tier</b>",
        f"  Зона: HF {ACCRUAL_NEAR_HF_MAX:.2f}–{ACCRUAL_FAR_HF_MAX:.2f}  |  долг >${ACCRUAL_FAR_MIN_DEBT_USD/1e6:.1f}M",
        f"  Интервал: {ACCRUAL_FAR_INTERVAL_SEC}s  |  кандидаты сейчас: <b>{len(far_candidates)}</b>",
        f"  Последний скан: {_age(s['far_last_ts'])}  ({s['far_last_count']} в очереди)",
        f"  Всего просканировано: {s['far_total']} за {s['far_scans']} циклов",
    ]

    if top5:
        lines += ["", "🎯 <b>Топ-5 ближайших к порогу</b>"]
        for addr in top5:
            row = db.get_borrower(addr)
            if not row:
                continue
            short = f"{addr[:6]}...{addr[-4:]}"
            hf = row["last_hf"] or 0.0
            debt = row["total_debt_usd"] or 0.0
            lines.append(f"  • <code>{short}</code>  HF={hf:.3f}  долг=${debt:,.0f}")

    lines += [
        "",
        "<i>ℹ️ Реактивный на время, не на цену. Atlas-конкурент берёт 194 liq/мес этой нишей.</i>",
    ]
    _reply(chat_id, "\n".join(lines))


def _cmd_sequencer(chat_id: int):
    # le-base Phase 6 cleanup (2026-08-11) + review fix (same day): this command had
    # TWO dead imports, not one. analysis/gas_auction_engine.py doesn't exist in this
    # fork at all, and analysis/sequencer_queue_estimator.py is a 12-line stub that
    # never had get_block_stats (only record_block/get_queue_estimate/get_stats) — so
    # /sequencer raised ImportError on its very first line and the Telegram polling
    # loop swallowed it, leaving the user with no reply at all. Both are now optional:
    # the command reports what it can and says plainly what isn't implemented.
    try:
        from analysis.sequencer_queue_estimator import get_block_stats
        stats = get_block_stats() or {}
    except Exception:
        stats = {}
    try:
        from analysis.gas_auction_engine import get_stats as _gas_stats
        gas = _gas_stats()
    except Exception:
        gas = None
    sample_size = stats.get("sample_size", 0)
    avg_ms = stats.get("avg_block_time_ms", 0)
    normal_ms = stats.get("normal_ms", 2000)  # Base ~2.0s/block (was Arbitrum's 250ms)
    congested = stats.get("congested", False)
    state = "🔴 HIGH" if congested else "🟢 LOW"

    if sample_size == 0:
        block_line = "Avg блок: нет данных"
        score_line = "Перегрузка: нет данных"
    else:
        score = round(avg_ms / normal_ms, 3) if normal_ms else 0
        block_line = f"Avg блок: {avg_ms:.1f}ms (норма: {normal_ms:.0f}ms)"
        score_line = f"Индекс перегрузки: {score}"

    lines = [
        "📡 <b>Секвенсор</b>",
        f"Очередь: {state}",
        block_line,
        score_line,
        f"Выборка: {sample_size} блоков",
    ]
    if gas is not None:
        lines += [
            "",
            "⛽ <b>Gas Аукцион</b>",
            f"Активность конкурентов: {gas['competitor_activity']}",
            f"Revert rate: {gas['revert_rate']*100:.1f}%",
            f"Множитель газа: {gas['dynamic_multiplier']}×",
        ]
    else:
        lines += ["", "⛽ <b>Gas Аукцион</b>: нет данных (analysis/gas_auction_engine.py не реализован)"]

    # Flashblocks preconf feed (Base analogue of the retired Arbitrum sequencer feed).
    try:
        from services.flashblocks_feed import get_feed_stats, get_feed_uptime_pct
        fs = get_feed_stats()
        up = get_feed_uptime_pct()
        lines += [
            "",
            "⚡ <b>Flashblocks (preconf)</b>",
            f"Поллов: {fs['polls']}  ошибок: {fs['poll_errors']}"
            + (f" (подряд {fs['consecutive_errors']})" if fs["consecutive_errors"] else ""),
            f"Uptime: {up if up is not None else '—'}%",
            f"Оракул взведён: {fs['oracle_marks']}  чужих ликвидаций: {fs['competitor_marks']}",
            f"Наши TX в preconf: {fs['own_tx_preconf']}"
            + (f" (последний lead {fs['own_tx_lead_ms_last']}ms)"
               if fs["own_tx_lead_ms_last"] is not None else ""),
            f"Агрегаторов: {fs['aggregators']}",
        ]
        if fs["feeds_without_aggregator"]:
            lines.append(
                "⚠️ Без AnswerUpdated (Aave capped-адаптеры, не Chainlink-прокси): "
                + ", ".join(fs["feeds_without_aggregator"])
            )
        if fs.get("feeds_pending_resolve"):
            lines.append("⏳ Ещё не разрешены (RPC, будет ретрай): "
                         + ", ".join(fs["feeds_pending_resolve"]))
        if fs["last_error"]:
            lines.append(f"Последняя ошибка: {fs['last_error']}")
    except Exception as _fb_err:
        lines += ["", f"⚡ <b>Flashblocks</b>: нет данных ({type(_fb_err).__name__})"]

    _reply(chat_id, "\n".join(lines) + _ft("sequencer"))


def _cmd_workers(chat_id: int):
    from services.worker_health_monitor import get_stats as _wh_stats
    stats = _wh_stats()
    lines = [
        f"🔧 <b>Воркеры</b> ({stats['healthy']}/{stats['total']} активны)",
    ]
    for w in stats["workers"]:
        age = w["last_seen_sec"]
        age_str = f"{age:.0f}с назад" if age is not None else "никогда"
        icon = "✅" if w["healthy"] else "❌"
        lines.append(f"{icon} <code>{w['name']}</code> — {age_str}")
    _reply(chat_id, "\n".join(lines) + _ft("workers"))


def _cmd_fragility(chat_id: int):
    from analysis.market_fragility_engine import get_summary
    import time as _t

    summary = get_summary()

    if not summary["assets"] and not summary.get("debt_assets"):
        _reply(chat_id, (
            "🧩 <b>Market Fragility Engine</b>\n\n"
            "Нет данных — движок ещё не запущен или watchlist пустой.\n"
            "Попробуйте через 30 секунд."
        ) + _ft("fragility"))
        return

    last_ts = summary["last_update"]
    age     = int(_t.time() - last_ts) if last_ts > 0 else -1

    cascade_icon = "🔴" if summary["global_cascade_mode"] else "🟢"
    lines = [
        f"🧩 <b>Market Fragility Engine</b>\n",
        f"Глобально: {cascade_icon} {'КАСКАД' if summary['global_cascade_mode'] else 'Норма'}",
        f"Max fragility: {summary['max_fragility']:.3f}",
        f"Total debt at risk: ${summary['total_debt_at_risk']:,.0f}",
        f"Debt-side max: {summary.get('max_debt_fragility', 0.0):.3f}",
        f"Debt-side at risk: ${summary.get('total_debt_side_at_risk', 0.0):,.0f}",
        f"Updated: {age}s ago\n",
    ]

    if summary["assets"]:
        lines.append("<b>Collateral-side ↓</b>")

    for s in summary["assets"][:4]:
        asset  = s["asset"]
        score  = s["fragility_score"]
        zone   = s["zone"]
        n      = s["n_near"]
        debt   = s["near_zone_debt_usd"]
        lpi    = s["lpi"]
        casc_p = s["cascade_probability"]
        hist   = s["histogram"]

        zone_icon = "🔴" if zone == "critical" else ("⚠️" if zone == "fragile" else "🟢")
        lines.append(f"<b>{asset}</b> {zone_icon} {zone}")
        lines.append(f"  Score: <b>{score:.3f}</b>  LPI={lpi:.2f}")
        lines.append(f"  Near liq: {n} pos  Debt: ${debt:,.0f}")
        lines.append(f"  Cascade prob: {casc_p:.3f}")

        h_parts = []
        if hist.get("<1.00"):
            h_parts.append(f"&lt;1.00:{hist['<1.00']}")
        if hist.get("1.00-1.02"):
            h_parts.append(f"1.00-1.02:{hist['1.00-1.02']}")
        if hist.get("1.02-1.05"):
            h_parts.append(f"1.02-1.05:{hist['1.02-1.05']}")
        if hist.get("1.05-1.10"):
            h_parts.append(f"1.05-1.10:{hist['1.05-1.10']}")
        if h_parts:
            lines.append(f"  HF dist: {' | '.join(h_parts)}")
        lines.append("")

    debt_assets = summary.get("debt_assets", [])
    if debt_assets:
        lines.append("<b>Debt-side ↑</b>")

    for s in debt_assets[:4]:
        asset  = s["asset"]
        score  = s["fragility_score"]
        zone   = s["zone"]
        n      = s["n_near"]
        debt   = s["near_zone_debt_usd"]
        lpi    = s["lpi"]
        casc_p = s["cascade_probability"]
        hist   = s["histogram"]

        zone_icon = "🔴" if zone == "critical" else ("⚠️" if zone == "fragile" else "🟢")
        lines.append(f"<b>{asset}</b> {zone_icon} {zone}")
        lines.append(f"  Score: <b>{score:.3f}</b>  LPI={lpi:.2f}")
        lines.append(f"  Near debt-liq: {n} pos  Debt: ${debt:,.0f}")
        lines.append(f"  Cascade prob: {casc_p:.3f}")

        h_parts = []
        if hist.get("<1.00"):
            h_parts.append(f"&lt;1.00:{hist['<1.00']}")
        if hist.get("1.00-1.02"):
            h_parts.append(f"1.00-1.02:{hist['1.00-1.02']}")
        if hist.get("1.02-1.05"):
            h_parts.append(f"1.02-1.05:{hist['1.02-1.05']}")
        if hist.get("1.05-1.10"):
            h_parts.append(f"1.05-1.10:{hist['1.05-1.10']}")
        if h_parts:
            lines.append(f"  HF dist: {' | '.join(h_parts)}")
        lines.append("")

    _reply(chat_id, "\n".join(lines).rstrip() + _ft("fragility"))


def _cmd_strategies(chat_id: int):
    """Stage 12: show per-strategy statistics from strategy_stats table."""
    rows = db.get_strategy_stats()
    if not rows:
        _reply(chat_id, "📊 <b>Strategy Stats</b>\n\n⚠️ UOE worker отключён — данные не накапливаются")
        return

    try:
        from core.unified_opportunity_engine import get_engine
        shares = get_engine().get_strategy_shares()
        stats  = get_engine().get_stats()
    except Exception as e:
        _reply(chat_id, f"📊 <b>Strategy Stats</b>\n\n⚠️ UOE worker отключён: {e}")
        return

    lines = ["📊 <b>Unified Opportunity Engine — Стратегии</b>\n"]
    icons = {
        "liquidation": "💧",
    }
    for row in rows:
        s   = row["strategy"]
        ico = icons.get(s, "•")
        ex  = row["executions"]
        win = f"{row['win_rate']*100:.0f}%" if row["executions"] > 0 else "—"
        pft = f"${row['total_profit']:.2f}"
        avg = f"${row['avg_profit']:.2f}" if row["executions"] > 0 else "—"
        shr = f"{shares.get(s, 0)*100:.0f}%" if shares else "—"

        # Session stats from UOE engine
        sess = stats.get(s, {})
        raw  = sess.get("raw_received", 0)
        dedup = sess.get("deduplicated", 0)

        lines.append(
            f"{ico} <b>{s}</b>\n"
            f"  Исполнений: {ex}  Побед: {win}  Доля: {shr}\n"
            f"  Профит: {pft}  Ср.профит: {avg}\n"
            f"  Сессия: {raw} получено / {dedup} дедупл."
        )

    _reply(chat_id, "\n".join(lines) + _ft("strategies"))




def _cmd_missed_liquidations(chat_id: int):
    """Audit82: show recent on-chain liquidations missed by the bot with profit estimates."""
    rows = db.get_missed_liquidations_detail(hours=24, limit=15)

    if not rows:
        _reply(chat_id, (
            "🔍 <b>Missed Liquidations (24h)</b>\n\n"
            "Нет данных — либо все ликвидации были обнаружены,\n"
            "либо LiquidationCall монитор ещё не запущен."
        ) + _ft("missed_liquidations"))
        return

    # FIX-ATLAS-MISS (2026-07-26): Atlas/SVR — отдельная корзина. Solver разлочивает
    # SVR-раунд и ликвидирует в ОДНОЙ tx: до неё applied-цена позицию не ликвидирует,
    # окна для нас нет. Такие строки НЕ должны падать в «⚔️ РАССЛЕДОВАТЬ».
    atlas      = [r for r in rows if r.get("is_atlas")]
    # BR5: NULL = признак Atlas не проверен (сбой RPC) — ни промах, ни Atlas.
    unchecked  = [r for r in rows if r.get("is_atlas") is None]
    rest       = [r for r in rows if r.get("is_atlas") == 0]
    dust       = [r for r in rest if r.get("would_be_filtered") == 1]
    not_disc   = [r for r in rest if r.get("reason") == "not_discovered" and r.get("would_be_filtered") != 1]
    wl_rows    = [r for r in rest if r.get("reason") == "watchlist_missed" and r.get("would_be_filtered") != 1]
    need_inv   = [r for r in wl_rows if r.get("was_pre_computed") == 1]

    lines = [f"🔍 <b>Missed Liquidations (24h): {len(rows)}</b>"]

    def _fmt_row(r, icon: str) -> str:
        b          = r.get("borrower", "")
        short      = f"{b[:6]}...{b[-4:]}" if len(b) > 10 else b
        coll       = r.get("collateral_symbol", "?")
        debt_sym   = r.get("debt_symbol", "?")
        debt_usd   = r.get("debt_usd") or 0
        profit     = r.get("estimated_profit_usd")
        profit_s   = f"  profit≈<b>${profit:.2f}</b>" if profit is not None else ""
        filt_s     = f"  <i>[{r['filter_reason']}]</i>" if r.get("filter_reason") else ""
        pre_s      = "✅" if r.get("was_pre_computed") else "❌"
        wl_sec     = r.get("watchlist_duration_sec")
        wl_s       = ""
        if wl_sec is not None:
            wl_s = f"  wl={int(wl_sec)}s"
        comp       = r.get("competitor") or "unknown"
        comp_s     = f"{comp[:6]}...{comp[-4:]}" if len(comp) > 10 else comp
        ts         = (r.get("timestamp") or "")[:16]
        return (
            f"• {icon} <code>{short}</code>  {coll}/{debt_sym}  ${debt_usd:,.0f}"
            f"{profit_s}{filt_s}\n"
            f"  pre={pre_s}{wl_s}  comp={comp_s}  {ts}"
        )

    _why_short = {
        "collateral_not_whitelisted": "coll∉wl",
        "debt_not_whitelisted":       "debt∉wl",
        "in_db_not_watchlisted":      "HF>порог",
        "never_scanned":              "scanner gap",
    }
    if not_disc:
        lines.append(f"\n<b>👻 Не в DB: {len(not_disc)}</b>")
        for r in not_disc[:4]:
            why = _why_short.get(r.get("reason_not_in_db") or "", "")
            why_s = f"  <i>[{why}]</i>" if why else ""
            lines.append(_fmt_row(r, "👻") + why_s)

    if need_inv:
        lines.append(f"\n<b>⚔️ Watchlist + pre=✅ (РАССЛЕДОВАТЬ): {len(need_inv)}</b>")
        for r in need_inv[:4]:
            lines.append(_fmt_row(r, "⚔️"))

    normal_wl = [r for r in wl_rows if r.get("was_pre_computed") != 1]
    if normal_wl:
        lines.append(f"\n<b>👁 Watchlist (норма): {len(normal_wl)}</b>")
        for r in normal_wl[:3]:
            lines.append(_fmt_row(r, "👁"))

    if dust:
        lines.append(f"\n<b>🗑 Dust (правильно отфильтровано): {len(dust)}</b>")
        for r in dust[:3]:
            lines.append(_fmt_row(r, "🗑"))
        if len(dust) > 3:
            lines.append(f"  <i>... и ещё {len(dust) - 3}</i>")

    if atlas:
        lines.append(f"\n<b>🏛 Atlas/SVR (не промах): {len(atlas)}</b>")
        for r in atlas[:3]:
            lines.append(_fmt_row(r, "🏛"))
        if len(atlas) > 3:
            lines.append(f"  <i>... и ещё {len(atlas) - 3}</i>")

    if unchecked:
        lines.append(f"\n<b>❓ Atlas не проверен (сбой RPC, ждёт доразметки): {len(unchecked)}</b>")
        for r in unchecked[:3]:
            lines.append(_fmt_row(r, "❓"))

    # Summary line
    inv_warn = f"  ⚔️ {len(need_inv)} РАССЛЕДОВАТЬ!" if need_inv else ""
    atlas_s  = f"  atlas:{len(atlas)}" if atlas else ""
    atlas_s += f"  ❓:{len(unchecked)}" if unchecked else ""
    lines.append(
        f"\n📊 <i>dust:{len(dust)}  не_в_db:{len(not_disc)}  "
        f"watchlist:{len(wl_rows)}{atlas_s}{inv_warn}</i>"
    )

    _reply(chat_id, "\n".join(lines) + _ft("missed_liquidations"))


def _cmd_orderflow(chat_id: int):
    """Stage 19: Orderflow Strategy Layer — signal sources and pre-liquidation analytics."""
    import time as _t
    import config as _cfg

    enabled = getattr(_cfg, "ORACLE_TX_ENABLED", True)

    try:
        from analysis.liquidation_pre_signal_detector import get_stats as _pre_stats, get_recent_signals
        from workers.oracle_tx_worker import get_stats as _oracle_stats
        from workers.protocol_state_worker import get_stats as _proto_stats
        from cache.watchlist_cache import get_debt_watchlist_summary as _debt_summary
        pre    = _pre_stats()
        oracle = _oracle_stats()
        proto  = _proto_stats()
        debt_summary = _debt_summary()
        recent = get_recent_signals(5)
    except Exception as e:
        _reply(chat_id, f"📡 <b>Orderflow Layer</b>\n\nОшибка загрузки данных: {e}")
        return

    ora_en   = "🟢" if getattr(_cfg, "ORACLE_TX_ENABLED",     True) else "🔴"
    proto_en = "🟢" if getattr(_cfg, "PROTOCOL_STATE_ENABLED", True) else "🔴"

    total_queued = (
        oracle.get("borrowers_queued", 0) +
        proto.get("borrowers_queued", 0)
    )

    lines = [
        "📡 <b>Orderflow Strategy Layer</b>\n",
        "<b>Источники сигналов:</b>",
        f"{ora_en} Oracle:   scans={oracle['scans']}  updates={oracle['updates_detected']}"
        f"  liq_pre={oracle['liquidatable_pre']}  queued={oracle['borrowers_queued']}",
        f"{proto_en} Protocol: scans={proto['scans']}  new={proto['new_borrowers']}"
        f"  queued={proto['borrowers_queued']}",
        "",
        "<b>Агрегат (сессия):</b>",
        f"Oracle сигналов:   {pre['oracle_signals']}",
        f"Protocol сигналов: {pre['protocol_signals']}",
        f"Collateral-down:   {pre.get('collateral_down_signals', 0)}",
        f"Debt-up:           {pre.get('debt_up_signals', 0)}",
        f"Предиктивных liq:  {pre['liquidatable_pre']}",
        f"Near-liq pre:      {pre['near_liq_pre']}",
        f"Заёмщиков queued:  {total_queued}",
        "",
        "<b>Debt-side live state:</b>",
        (
            f"Index: {debt_summary['unique_borrowers']} заёмщ. / "
            f"{debt_summary['total_positions']} legs"
        ),
        (
            f"HF&lt;1: {debt_summary['buckets']['<1.00']}  |  "
            f"1.00-1.02: {debt_summary['buckets']['1.00-1.02']}  |  "
            f"1.02-1.05: {debt_summary['buckets']['1.02-1.05']}"
        ),
    ]

    if recent:
        lines.append("\n<b>Последние сигналы:</b>")
        for s in reversed(recent[-5:]):
            age   = int(_t.time() - s.ts)
            hf_s  = f"{s.predicted_hf:.4f}" if s.predicted_hf > 0 else "n/a"
            short = (
                f"{s.borrower[:6]}...{s.borrower[-4:]}"
                if s.borrower and len(s.borrower) > 10
                else (s.borrower or "")
            )
            side_tag = "DEBT↑" if getattr(s, "trigger_side", "") == "debt_up" else "COLL↓"
            pair = ""
            if getattr(s, "collateral_symbol", "") or getattr(s, "debt_symbol", ""):
                pair = f"  {s.collateral_symbol or s.asset}/{s.debt_symbol or '?'}"
            lines.append(
                f"  [{s.signal_type}|{side_tag}] {s.asset or '?'}  HF={hf_s}"
                f"  score={s.score:.0f}  {age}с назад"
                + pair
                + (f"  {short}" if short else "")
            )
    else:
        lines.append("\n<i>Сигналов ещё нет — появятся при первом oracle update или крупном свапе</i>")

    _reply(chat_id, "\n".join(lines) + _ft("orderflow"))


def _cmd_service_stop(chat_id: int):
    _reply(chat_id, "🛑 <b>Остановка сервиса...</b>\n\nsystemctl stop radar\n\nЧерез 2 секунды процесс завершится." + _ft("service_stop"))

    def _do_stop():
        time.sleep(2)
        subprocess.run(["systemctl", "stop", "radar"], check=False)

    threading.Thread(target=_do_stop, daemon=True).start()


def _cmd_service_restart(chat_id: int):
    _reply(chat_id, "🔄 <b>Перезапуск сервиса...</b>\n\nsystemctl restart radar\n\nЧерез 3 секунды бот поднимется заново." + _ft("service_restart"))

    def _do_restart():
        time.sleep(2)
        subprocess.run(["systemctl", "restart", "radar"], check=False)

    threading.Thread(target=_do_restart, daemon=True).start()


def _cmd_db_stats(chat_id: int):
    """Audit03: DB size + subgraph_sync status."""
    import time as _t

    total   = db.count_borrowers()
    active  = db.count_active_borrowers()
    zombies = total - active

    # Subgraph sync last run
    last_run_str = db.get_scanner_state("subgraph_sync_last_run")
    if last_run_str:
        last_run_ts = int(last_run_str)
        since_h     = (_t.time() - last_run_ts) / 3600
        from config import SUBGRAPH_SYNC_INTERVAL_SEC as _interval
        next_in_h   = max(0, (_interval - (_t.time() - last_run_ts)) / 3600)
        sync_str    = f"{since_h:.1f}ч назад | след. через {next_in_h:.1f}ч"
    else:
        sync_str = "никогда не запускался"

    # Subgraph API key presence
    from config import THEGRAPH_API_KEY as _key
    key_str = f"✅ задан ({_key[:8]}...)" if _key else "❌ не задан (синк отключён)"

    # Near-liq snapshot
    try:
        near_liq = db.count_active_borrowers()  # approximate, watchlist is in-memory
        from cache.watchlist_cache import snapshot as _wl_snap
        wl_total = sum(len(v) for v in _wl_snap().values())
    except Exception:
        wl_total = 0

    # Multi-protocol census counts (SR-TG: real numbers, not hardcoded 0)
    def _proto_counts(proto: str) -> tuple:
        try:
            a = len(db.get_protocol_borrowers(proto, active_only=True))
            t = len(db.get_protocol_borrowers(proto, active_only=False))
            return a, t
        except Exception:
            return 0, 0

    c_active, c_total = _proto_counts("compound")
    e_active, e_total = _proto_counts("euler")
    m_active, m_total = _proto_counts("morpho")

    lines = [
        "🗄 <b>База данных — состояние</b>\n",
        f"<b>Aave v3:</b>",
        f"  Всего: {total:,}  |  Активных: {active:,}  |  Зомби: {zombies:,}",
        f"<b>Compound v3:</b>",
        f"  Активных: {c_active:,}  |  Всего: {c_total:,}",
        f"<b>Euler v2:</b>",
        f"  Активных: {e_active:,}  |  Всего: {e_total:,}",
        f"<b>Morpho Blue:</b>",
        f"  Активных: {m_active:,}  |  Всего: {m_total:,}\n",
        f"Watchlist Aave (in-memory): {wl_total}\n",
        f"<b>Subgraph Sync (BUG-D1):</b>",
        f"  API key: {key_str}",
        f"  Последний синк: {sync_str}",
        f"  Subgraph: Aave v3 Arbitrum (~90k заёмщиков)",
    ]
    _reply(chat_id, "\n".join(lines) + _ft("db_stats"))


def _cmd_signal_quality(chat_id: int):
    """Signal quality breakdown by trigger_reason — session (in-memory) + historical (DB 7d)."""
    icons = {
        "standard":    "🔵",
        "ratio_depeg": "🟣",
        "oracle_lag":  "🟡",
        "cache_drift": "🔴",
    }
    legend = (
        "\n<b>Типы сигналов:</b>\n"
        "🔵 <code>standard</code>    — обычная ликвидация (WETH/USDC и т.д.)\n"
        "🟣 <code>ratio_depeg</code>  — on-chain ratio correlated пары ниже порога (реальный депег)\n"
        "🟡 <code>oracle_lag</code>   — correlated пара, liq_price свежий &lt;30s (Chainlink запаздывает)\n"
        "🔴 <code>cache_drift</code>  — correlated пара, liq_price 30s+ (возможный false-positive)"
    )

    lines = ["📡 <b>Signal Quality — trigger_reason</b>\n"]

    # ── Session stats (in-memory, resets on restart) ──────────────────────────
    try:
        from cache.sniper_stats import get_reason_stats
        session_stats = get_reason_stats()
    except Exception as e:
        session_stats = {}

    lines.append("<b>Сессия (с последнего рестарта):</b>")
    if session_stats:
        total_fired = sum(v["fired"] for v in session_stats.values())
        for reason, v in sorted(session_stats.items(), key=lambda x: -x[1]["fired"]):
            ico   = icons.get(reason, "⚪")
            fired = v["fired"]
            share = f"{fired/total_fired*100:.0f}%" if total_fired else "—"
            pending = fired - v["success"] - v["revert"]
            lines.append(
                f"{ico} <b>{reason}</b> ({share})\n"
                f"   Fired:{fired} ✅{v['success']} ❌{v['revert']} ⏳{pending} "
                f"Win:{v['win_rate']} Rev:{v['revert_rate']}"
            )
    else:
        lines.append("  Нет fires за эту сессию")

    # ── Historical stats (DB, last 7 days) ────────────────────────────────────
    lines.append("\n<b>История (7 дней, из DB):</b>")
    try:
        db_stats = db.get_trigger_reason_stats_from_db(hours=168)
        if db_stats:
            for row in db_stats:
                ico     = icons.get(row["reason"], "⚪")
                pending = row["fired"] - row["success"] - row["revert"]
                lines.append(
                    f"{ico} <b>{row['reason']}</b>\n"
                    f"   Fired:{row['fired']} ✅{row['success']} ❌{row['revert']} ⏳{pending} "
                    f"Win:{row['win_rate']} Rev:{row['revert_rate']}"
                )
        else:
            lines.append("  Нет данных за 7 дней (колонка trigger_reason появилась только сейчас)")
    except Exception as e:
        lines.append(f"  DB error: {e}")

    lines.append(legend)
    lines.append(
        "\n<b>Как интерпретировать:</b>\n"
        "• <code>cache_drift</code> revert &gt;60% → liq_price устаревает, нужен чаще refresh\n"
        "• <code>oracle_lag</code> win &gt;40% → хорошо, реально бьём Chainlink lag\n"
        "• <code>ratio_depeg</code> → реальный депег, любой win — отлично"
    )
    _reply(chat_id, "\n".join(lines) + _ft("signal_quality"))


# ── Message dispatcher ────────────────────────────────────────────────────────

def _handle_message(chat_id: int, user_id: int, text: str):
    text = text.strip()

    # YES/NO flow — sniper takes priority over stop_engine
    upper = text.upper()
    if upper == "YES":
        # Check sniper pending first
        borrower = pop_sniper_pending(user_id)
        if borrower:
            _sniper_cache.add_target(borrower)
            short = f"{borrower[:6]}...{borrower[-4:]}"
            _reply(chat_id, f"🎯 <b>Снайпер запущен</b>\n\nЦель: <code>{short}</code>\nПолинг каждые 2с. TTL 30 мин.")
            return
        # Then stop_engine
        if pop_stop_pending(user_id):
            set_running(False)
            KILL_EVENT.set()
            notifier.notify_engine_stopped_manual()
            _reply(chat_id, "🛑 <b>Движок остановлен</b>\n\nИсполнение отключено")
            return
        # Then withdraw_eth
        withdraw_amt = pop_withdraw_pending(user_id)
        if withdraw_amt is not None:
            threading.Thread(target=_do_withdraw_eth, args=(chat_id, withdraw_amt), daemon=True).start()
            return
        # Then deposit_eth
        amount_wei = pop_deposit_pending(user_id)
        if amount_wei is not None:
            threading.Thread(target=_do_deposit_eth, args=(chat_id, amount_wei), daemon=True).start()
            return
    if upper == "NO":
        borrower = pop_sniper_pending(user_id)
        if borrower:
            short = f"{borrower[:6]}...{borrower[-4:]}"
            _reply(chat_id, f"✅ Снайпер отклонён для <code>{short}</code>")
            return
        if pop_stop_pending(user_id):
            _reply(chat_id, "✅ Отменено — движок продолжает работу")
            return
        if pop_withdraw_pending(user_id) is not None:
            _reply(chat_id, "✅ Вывод отменён")
            return
        if pop_deposit_pending(user_id) is not None:
            _reply(chat_id, "✅ Пополнение отменено")
            return

    if not text.startswith("/"):
        # Intercept free-text input for deposit amount step
        if pop_deposit_awaiting_amount(user_id):
            _handle_deposit_amount(chat_id, user_id, text)
        return

    cmd = text.split()[0].lstrip("/").split("@")[0].lower()

    # /start is open to everyone (shows help)
    if cmd == "start":
        _cmd_start(chat_id)
        return

    if not _is_authorized(user_id):
        _reply(chat_id, "⛔ Нет доступа")
        return

    _args = text.split(maxsplit=1)[1] if len(text.split()) > 1 else ""

    dispatch = {
        # ── Atlas solver (основная стратегия с 14.11) ─────────────────────────
        "solver":             lambda: _sv.cmd_solver(lambda c, t: _reply(c, t + _ft("solver")), chat_id),
        "bonds":              lambda: _sv.cmd_bonds(_reply, chat_id),
        "solver_bids":        lambda: _sv.cmd_solver_bids(_reply, chat_id),
        "solver_stop":        lambda: _sv.cmd_solver_stop(_reply, chat_id),
        "solver_start":       lambda: _sv.cmd_solver_start(_reply, chat_id),
        # ── Aave v3 liquidation core ──────────────────────────────────────────
        "status":             lambda: _cmd_status(chat_id),
        "stats":              lambda: _cmd_stats(chat_id),
        "profit":             lambda: _cmd_profit(chat_id),
        "watchlist":          lambda: _cmd_watchlist(chat_id),
        "compound":           lambda: _cmd_compound(chat_id),
        "morpho":             lambda: _cmd_morpho(chat_id),
        "moonwell":           lambda: _cmd_moonwell(chat_id),
        "moonwell_shots":     lambda: _cmd_moonwell_shots(chat_id),
        "moonwell_missed":    lambda: _cmd_moonwell_missed(chat_id),
        "denim":              lambda: _cmd_denim(chat_id),
        "vt":                 lambda: _cmd_vt(chat_id),
        "lite":               lambda: _cmd_lite(chat_id),
        "wallets":            lambda: _cmd_wallets(chat_id),
        "liqmap":             lambda: _cmd_liqmap(chat_id, _args),
        "lite_stop":          lambda: _cmd_lite_stop(chat_id, _args),
        "lite_start":         lambda: _cmd_lite_start(chat_id),
        "latency":            lambda: _cmd_latency(chat_id),
        "latency_recent":     lambda: _cmd_latency_recent(chat_id),
        "last_liquidations":  lambda: _cmd_last_liquidations(chat_id),
        "last_errors":        lambda: _cmd_last_errors(chat_id),
        "radar":              lambda: _cmd_radar(chat_id, _args),
        "pressure":           lambda: _cmd_pressure(chat_id, _args),
        "competitors":        lambda: _cmd_competitors(chat_id),
        "missed":             lambda: _cmd_missed(chat_id),
        "missed_liquidations": lambda: _cmd_missed_liquidations(chat_id),
        "adaptive":           lambda: _cmd_adaptive(chat_id),
        "rpc":                lambda: _cmd_rpc(chat_id),
        "latency_full":       lambda: _cmd_latency_full(chat_id),
        "sequencer":          lambda: _cmd_sequencer(chat_id),
        "workers":            lambda: _cmd_workers(chat_id),
        # ── Global controls ───────────────────────────────────────────────────
        "mode":               lambda: _cmd_mode(chat_id),
        "mode_live":          lambda: _cmd_mode_live(chat_id),
        "mode_paper":         lambda: _cmd_mode_paper(chat_id),
        "start_engine":       lambda: _cmd_start_engine(chat_id),
        "stop_engine":        lambda: _cmd_stop_engine(chat_id, user_id),
        "pause":              lambda: _cmd_pause(chat_id, _args),
        "resume":             lambda: _cmd_resume(chat_id),
        "service_stop":       lambda: _cmd_service_stop(chat_id),
        "service_restart":    lambda: _cmd_service_restart(chat_id),
        "sniper_list":        lambda: _cmd_sniper_list(chat_id),
        "sniper_remove":      lambda: _cmd_sniper_remove(chat_id),
        "withdraw_eth":       lambda: _cmd_withdraw_eth(chat_id, user_id, _args),
        "deposit_eth":        lambda: _cmd_deposit_eth(chat_id, user_id),
        # ── Disabled strategies (return "отключён" immediately) ───────────────
        "cascade":            lambda: _cmd_cascade(chat_id),
        "fragility":          lambda: _cmd_fragility(chat_id),
        "gmx_signal":         lambda: _cmd_gmx_signal(chat_id),
        "utilization":        lambda: _cmd_utilization(chat_id),
        "accrual":            lambda: _cmd_accrual(chat_id),
        "orderflow":          lambda: _cmd_orderflow(chat_id),
        "strategies":         lambda: _cmd_strategies(chat_id),
        "db_stats":           lambda: _cmd_db_stats(chat_id),
        "signal_quality":     lambda: _cmd_signal_quality(chat_id),
    }

    handler = dispatch.get(cmd)
    if handler:
        if cmd not in _ENABLED_COMMANDS:
            _reply(chat_id, f"⛔ Команда /{cmd} отключена в этом боте.\n\nДоступно: "
                   + " ".join(f"/{c['command']}" for c in _BOT_COMMANDS))
            return
        handler()
    else:
        _reply(chat_id, f"Неизвестная команда: /{cmd}\n\nНажмите /start для справки.")


# ── Polling loop ──────────────────────────────────────────────────────────────

def _polling_loop():
    global _offset
    print("[TELEGRAM] bot polling started")
    while True:
        try:
            updates = _get_updates(_offset)
            for update in updates:
                _offset = update["update_id"] + 1
                msg = update.get("message")          # G4: правка старого сообщения команду не повторяет
                if not msg:
                    continue
                chat_id = msg["chat"]["id"]
                user_id = msg["from"]["id"]
                text    = msg.get("text", "")
                if text:
                    try:
                        _handle_message(chat_id, user_id, text)
                    except Exception as e:
                        print(f"[TELEGRAM] handler error: {e}")
        except Exception as e:
            print(f"[TELEGRAM] polling error: {e}")
            time.sleep(5)


# Base bot scope-down (2026-08-12): полный список команд ниже сохранён закомментированным
# для справки — в меню Telegram ("/" кнопка) регистрируются только команды из
# _ENABLED_COMMANDS. Остальные хендлеры остаются в коде рабочими на уровне функций, просто
# не диспатчатся (см. _handle_message) и не показываются в меню.
_BOT_COMMANDS = [
    # ── 0. СОЛВЕР ATLAS (основная стратегия с 14.11) ──────────────────────────
    {"command": "solver",              "description": "Солвер Atlas: режим, бонды, сутки, последние раунды"},
    {"command": "bonds",               "description": "Бонды Atlas подписантов KEY_3/KEY_4 — с цепи"},
    {"command": "solver_bids",         "description": "Раунды со ставкой и исход (победа/проигрыш/откат)"},
    {"command": "solver_stop",         "description": "Стоп ставок солвера (смотрим, не ставим)"},
    {"command": "solver_start",        "description": "Возобновить ставки солвера"},
    # ── 1. ОСНОВНОЕ ───────────────────────────────────────────────────────────
    {"command": "status",              "description": "Статус: солвер, стопы, пути, взятия 24ч, полосы+бонды, Denim"},
    {"command": "vt",                  "description": "Пачки V6/VT6 и VT2 — сутки, посадки, полосы"},
    {"command": "lite",                "description": "Лайт-контракт Morpho (одиночки без флеш-займа) — статус, сутки"},
    {"command": "lite_stop",           "description": "Стоп лайта: одиночки снова на V7"},
    {"command": "lite_start",          "description": "Снять стоп лайта"},
    # {"command": "stats",               "description": "Статистика за 24ч — попытки, успехи, реверты"},
    # {"command": "profit",              "description": "Прибыль за сегодня и за всё время"},
    # {"command": "last_liquidations",   "description": "Последние 5 успешных ликвидаций"},
    # {"command": "last_errors",         "description": "Последние 5 ошибок исполнения"},
    # ── 2. WATCHLIST И ПОЗИЦИИ ────────────────────────────────────────────────
    {"command": "watchlist",           "description": "Morpho watchlist — по залогам и 15 ближайших"},
    {"command": "radar",               "description": "Morpho — кластеры по % до HF=1"},
    {"command": "pressure",            "description": "Morpho — долг в окне до HF=1"},
    # ── 3. АНАЛИТИКА ──────────────────────────────────────────────────────────
    # {"command": "missed",              "description": "Пропущенные возможности за 1ч — причины"},
    # {"command": "missed_liquidations", "description": "On-chain ликвидации, которые мы пропустили (24ч)"},
    # {"command": "competitors",         "description": "Топ конкуренты за 7 дней — частота и скорость"},
    # {"command": "fragility",           "description": "Рыночная хрупкость — collateral + debt, cascade prob"},
    # {"command": "adaptive",            "description": "Адаптивные пороги — cascade mode vs нормальный"},
    # {"command": "cascade",             "description": "Каскадные ликвидации — аналитика (7д)"},
    # ── 4. СТРАТЕГИИ ──────────────────────────────────────────────────────────
    # {"command": "gmx_signal",          "description": "GMX Signal — CEX-Chainlink дельта, pre-positioning статус"},
    # {"command": "utilization",         "description": "Aave utilization — flash риск + статус блоков резервов"},
    # {"command": "accrual",             "description": "Interest-accrual scanner — зона, кандидаты, топ-5 риска"},
    # {"command": "orderflow",           "description": "Orderflow layer — сигналы + debt-side состояние"},
    # {"command": "strategies",          "description": "UOE стратегии — win rate, доля, статистика сессии"},
    # ── 5. ИНФРАСТРУКТУРА ─────────────────────────────────────────────────────
    # {"command": "rpc",                 "description": "Статус RPC — latency, score, здоровье, CU"},
    # {"command": "sequencer",           "description": "Секвенсор — очередь транзакций и gas аукцион"},
    # {"command": "workers",             "description": "Worker health monitor — статус всех воркеров"},
    # {"command": "latency",             "description": "Latency пайплайна — последние 100 TX"},
    # {"command": "latency_recent",      "description": "Latency — последние 10 TX"},
    # {"command": "latency_full",        "description": "Полный бюджет latency — все этапы, p95"},
    # {"command": "signal_quality",      "description": "Качество сигналов — разбивка по типу триггера"},
    # {"command": "db_stats",            "description": "БД: заёмщики, зомби, статус subgraph sync"},
    # ── 6. ПРОТОКОЛЫ ──────────────────────────────────────────────────────────
    # {"command": "compound",            "description": "Compound v3 — watchlist, census, fires, позиции"},
    {"command": "wallets",             "description": "Балансы всех кошельков (ETH и USDT), курс ETH, роль каждого"},
    {"command": "liqmap",              "description": "Карта ликвидаций Morpho BTC/ETH ниже цены, шаг 0.25%"},
    {"command": "morpho",              "description": "Morpho Blue — watchlist, census, fires, позиции"},
    {"command": "moonwell",            "description": "Moonwell — книга, раунды, выстрелы, ближайшие позиции"},
    {"command": "moonwell_shots",      "description": "Moonwell — последние выстрелы и исход"},
    {"command": "moonwell_missed",     "description": "Moonwell — ликвидации (24ч / с рестарта): кто взял"},
    {"command": "denim",               "description": "Base Denim — поток newHeads/logs, блок перехода"},
    # ── 7. УПРАВЛЕНИЕ ─────────────────────────────────────────────────────────
    # {"command": "mode",                "description": "Текущий режим — PAPER или LIVE"},
    # {"command": "mode_live",           "description": "Переключить в LIVE — реальные транзакции"},
    # {"command": "mode_paper",          "description": "Переключить в PAPER — только симуляция"},
    # {"command": "start_engine",        "description": "Запустить движок"},
    # {"command": "stop_engine",         "description": "Остановить движок (kill switch, требует YES)"},
    # {"command": "pause",               "description": "Пауза исполнения на N минут (по умолчанию 5)"},
    # {"command": "resume",              "description": "Снять паузу — немедленное возобновление"},
    # {"command": "service_stop",        "description": "Остановить сервис (systemctl stop)"},
    # {"command": "service_restart",     "description": "Перезапустить сервис (systemctl restart)"},
    # {"command": "sniper_list",         "description": "Активные снайпер-цели"},
    # {"command": "sniper_remove",       "description": "Удалить все снайпер-цели"},
    # {"command": "withdraw_eth",        "description": "Вывести ETH с контракта. Без аргумента — всё, /withdraw_eth 0.005 — частичный вывод"},
    # {"command": "deposit_eth",         "description": "Пополнить контракт ETH с кошелька оунера"},
]


def _set_my_commands():
    """Register the bot command menu visible in Telegram UI (the '/' button)."""
    url = f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/setMyCommands"
    try:
        r = tg_http.session().post(url, json={"commands": _BOT_COMMANDS}, timeout=tg_http.timeout(10))
        if r.status_code == 200 and r.json().get("result"):
            print(f"[TELEGRAM] bot menu registered ({len(_BOT_COMMANDS)} commands)")
        else:
            print(f"[TELEGRAM] setMyCommands failed: {r.text}")
    except Exception as e:
        print(f"[TELEGRAM] setMyCommands error: {e}")


def start():
    """Start the bot polling thread. Call once from main.py."""
    if not config.TELEGRAM_BOT_TOKEN:
        print("[TELEGRAM] BOT_TOKEN not set — bot disabled")
        return
    if not config.TELEGRAM_ALLOWED_USER_IDS:
        print("[TELEGRAM] ⚠️ TELEGRAM_ALLOWED_USER_IDS пуст — команды бота доступны ЛЮБОМУ пользователю")
    _set_my_commands()
    t = threading.Thread(target=_polling_loop, daemon=True, name="tg_bot")
    t.start()
