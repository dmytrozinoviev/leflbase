"""Тревоги журнала → пуш человеческим текстом (17.12; раньше в TG уходило «kind: k=v»).

Правило владельца: пуш без действия не нужен — у каждой тревоги «👉 Что сделать». Уровень: «r» — не глушится
(деньги, полосы, процесс), «y» — глушится /mute (книги, поток, узлы). ALERT_EACH — каждое событие (деньги), остальные —
не чаще ALERT_EVERY_S на вид и кошелёк (ревью 18.12: вторая снятая полоса в те же 5 мин — свой пуш). Текст — обычный: хеши tx и адреса станут ссылками (`bot.fmt.to_html`)."""
from __future__ import annotations

from typing import Callable

ALERT_EACH = {"vt_revert", "m1_quarantine", "m1_pause", "vt_foreign_nonce", "task_died"}
ALERT_EVERY_S = 300.0


def _g(f: dict, k: str, d="?"):
    v = f.get(k)
    return d if v is None else v


# вид → (уровень, заголовок(поля), что сделать)
ALERTS: dict[str, tuple[str, Callable[[dict], str], str]] = {
    "vt_revert": ("r", lambda f: f"🔴 Откат выстрела: {_g(f, 'key')}\ntx {_g(f, 'hash')}\nзаплачено газа "
                  f"{_g(f, 'cost_eth')} ETH, газ {_g(f, 'gas_used')} из лимита {_g(f, 'limit')}, причина по квитанции: "
                  f"{_g(f, 'cause')}{' (кончился газ)' if f.get('oog') else ''}",
                  "разобрать квитанцию (трасса — /shots); газ — поправка пула GasHop; Morpho/выход — см. карантин /quarantine"),
    "m1_quarantine": ("r", lambda f: f"🧯 Карантин M1 после отката {_g(f, 'hash')}: причина «{_g(f, 'cause')}», "
                      f"{'пулы ' + ', '.join(f.get('pools') or []) if f.get('pools') else 'рынок ' + str(_g(f, 'market'))}"
                      f" — до разбора не используются; откатов за сутки {_g(f, 'reverts_24h')}",
                      "разобрать откат; снять карантин — /quarantine → «снять» (движок перечитает за минуту)"),
    "m1_pause": ("r", lambda f: f"⏸ M1 на паузе: второй откат за сутки (последний {_g(f, 'last')})",
                 "разобрать оба отката (/shots, /quarantine); снять паузу — /resume"),
    "m1_not_operator": ("r", lambda f: f"👛 Полоса {_g(f, 'wallet')} снята: не оператор Lite V3 ({_g(f, 'address')})",
                        "setOperator с owner для этого адреса — полоса вернётся сама (проверка раз в минуту)"),
    "m1_operator_unread": ("y", lambda f: f"👛 Полоса {_g(f, 'wallet')} снята до чтения: оператор Lite V3 не прочитан",
                           "вернётся сама (повтор раз в минуту); держится — /rpc, узлы горячего пула"),
    "vt_foreign_nonce": ("r", lambda f: f"🛑 Кошелёк {_g(f, 'wallet')} снят: nonce {_g(f, 'nonce')} съела чужая tx",
                         "проверить, кто слал с этого ключа; вернуть кошелёк — /restart движка"),
    "vt_no_funds": ("r", lambda f: f"⛽ Не хватило баланса на ставку: {_g(f, 'wallet')} ({_g(f, 'key')})",
                    "пополнить полосу (/wallets — адрес и сколько нужно) — решение владельца"),
    "vt_settle_stuck": ("y", lambda f: f"⏳ Счётчик nonce не читается 10 с ({_g(f, 'key')}, ub {_g(f, 'ub')})",
                        "проверить узлы горячего пула — /rpc"),
    "feed_bad_chain": ("r", lambda f: f"🛑 WS-узел {_g(f, 'src')} отдаёт чужую цепь ({_g(f, 'chain')})",
                       "убрать узел из ws_heads / ws_logs в network.toml и выложить"),
    "clock_alarm": ("r", lambda f: f"🕰 Ритм блоков Base не 200 мс: блок {_g(f, 'n')}, сдвиг {_g(f, 'drift_ms')} мс",
                    "хардфорк? сверить base_time с цепью до любых выстрелов (/pause)"),
    "vt_tick_error": ("r", lambda f: f"🛑 Исключение в исполнителе: {_g(f, 'err')}",
                      "стоящие tx истекут сами; смотреть журнал движка; повторяется — /pause и разбор"),
    "task_died": ("r", lambda f: f"🛑 Упала задача {_g(f, 'task')}: {_g(f, 'err')}",
                  "процесс выходит, systemd поднимет через 10 с; повторяется — journalctl -u le2-*"),
    "audit_missed": ("y", lambda f: f"🕳 Ликвидирован заёмщик не из книги: {_g(f, 'pair')} {_g(f, 'borrower')}, "
                     f"tx {_g(f, 'tx')}",
                     "книга неполна: /book (посев, дочитка, drift); повторяется — разбор"),
    "book_stale": ("y", lambda f: f"📒 Книги не обновляются {_g(f, 'age_s')} с (ошибок {_g(f, 'errors')})",
                   "/rpc — холодный пул; в журнале book_error"),
    "book_gap": ("y", lambda f: f"📒 Снимок книг старше предела дочитки ({_g(f, 'blocks')} блоков, {_g(f, 'why', '')})",
                 "Morpho досеяна из census сама; Moonwell — python -m tools.seed_books и рестарт наблюдателя"),
    "feed_layout_bad": ("y", lambda f: f"📡 Раскладка слотов агрегатора не совпала с цепью: {_g(f, 'feeds')}",
                        "условные tx по этому фиду не ставим; разбор раскладки (oracle/aggregators.py)"),
    "feed_gap": ("y", lambda f: f"🕳 Дыра в логах: блоки {_g(f, 'frm')}…{_g(f, 'upto')} (пропущено {_g(f, 'skipped')})",
                 "новые заёмщики могли не попасть в книгу — ждать census (сутки) или рестарт без снимка"),
}


def render(kind: str, fields: dict, when: str) -> tuple[str, str] | None:
    """(уровень, текст) или None — вид не тревожный."""
    a = ALERTS.get(kind)
    if a is None:
        return None
    level, title, todo = a
    try:
        head = title(fields)
    except Exception:                                   # noqa: BLE001 — кривые поля не глушат тревогу
        head = f"⚠️ {kind}: " + ", ".join(f"{k}={v}" for k, v in fields.items())[:300]
    return level, f"{head}\n🕐 {when}\n👉 Что сделать: {todo}"
