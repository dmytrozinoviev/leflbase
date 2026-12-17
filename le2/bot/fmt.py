"""Разметка TG (HTML), ссылки Base, время Турции, деньги в ETH / $, таблицы под телефон (по образцу lec core/links.py).

Журнал и консоль — без ссылок и в UTC; HTML и время Турции — только здесь. `to_html` берёт обычный текст: экранирует
(«HF < 1» ломает разбор HTML) и сам делает ссылками полные хеши tx, полные адреса и «блок N». Готовую разметку
передают типом `Html` — она идёт как есть."""
from __future__ import annotations

import calendar
import html
import re
import time

SCAN = "https://basescan.org"
MORPHO_APP = "https://app.morpho.org/base/market"
TRACE = "https://app.blocksec.com/explorer/tx/base"         # Phalcon: трасса отката по шагам
TR_S = 3 * 3600                                               # Турция: UTC+3 круглый год

_AUTO = re.compile(r"(?<![0-9a-zA-Z])(?:(?P<tx>0x[0-9a-fA-F]{64})|(?P<addr>0x[0-9a-fA-F]{40}))(?![0-9a-zA-Z])"
                   r"|(?<=блок )(?P<blk>\d{6,})")


class Html(str):
    """Готовый HTML для TG."""


class Screen(Html):
    """Экран: HTML, ряды кнопок [(подпись, команда или https-ссылка)], пояснение внизу (свёрнутая цитата)."""
    kb: list = []

    def __new__(cls, text: str, *rows: list, about: str = ""):
        body = text + (f"\n\n<blockquote expandable>ℹ️ {esc(about)}</blockquote>" if about else "")
        s = super().__new__(cls, body)
        s.kb = [r for r in rows if r]
        return s


def go(label: str, cmd: str) -> tuple[str, str]:
    return label, f"s:{cmd}"


def esc(s) -> str:
    return html.escape(str(s), quote=False)


def short(a: str | None) -> str:
    return f"{a[:6]}…{a[-4:]}" if a and len(a) > 12 else (a or "—")


def _a(url: str, text: str) -> Html:
    return Html(f'<a href="{esc(url)}">{text}</a>')


def tx(h: str, text: str | None = None) -> Html:
    return _a(f"{SCAN}/tx/{h}", esc(text or short(h)))


def addr(a: str, text: str | None = None) -> Html:
    return _a(f"{SCAN}/address/{a}", esc(text or short(a)))


def block(n: int) -> Html:
    return _a(f"{SCAN}/block/{int(n)}", f"{int(n):,}".replace(",", " "))


def market(mid: str, text: str) -> Html:
    return _a(f"{MORPHO_APP}/{mid}", esc(text))


def trace(h: str) -> Html:
    return _a(f"{TRACE}/{h}", "трасса")


def to_html(text: str) -> Html:
    if isinstance(text, Html):
        return text

    def sub(m: re.Match) -> str:
        if m["tx"]:
            return tx(m["tx"])
        if m["addr"]:
            return addr(m["addr"], m["addr"])            # полностью: такой адрес просят пополнить или проверить
        return block(int(m["blk"]))
    return Html(_AUTO.sub(sub, esc(text)))


def plain(h: str) -> str:
    """HTML → простой текст: Telegram отверг разметку."""
    return html.unescape(re.sub(r"</?[a-zA-Z][^>]*>", "", h))


def tr(t: float | None = None, fmt: str = "%d.%m %H:%M:%S") -> str:
    return time.strftime(fmt, time.gmtime((time.time() if t is None else t) + TR_S))


def tr_day(t: float) -> str:
    """Сутки по Турции: «ГГГГ-ММ-ДД»."""
    return time.strftime("%Y-%m-%d", time.gmtime(t + TR_S))


def day_start(day: str) -> float:
    """Начало суток по Турции (unix)."""
    return calendar.timegm(time.strptime(day, "%Y-%m-%d")) - TR_S


def ago(t: float) -> str:
    s = max(0, int(time.time() - t))
    if s >= 86400:
        return f"{s // 86400} дн {s % 86400 // 3600} ч"
    return f"{s // 3600} ч {s % 3600 // 60} мин" if s >= 3600 else (f"{s // 60} мин" if s >= 60 else f"{s} с")


def usd(v: float | None, cents: bool = False) -> str:
    if v is None:
        return "—"
    a = abs(v)
    if a < 0.005:
        return "$0"
    s = f"${a:,.2f}" if cents or a < 100 else f"${a:,.0f}"
    return ("−" if v < 0 else "") + s.replace(",", " ")


def eth(v: float | None, d: int = 4) -> str:
    if v is None:
        return "—"
    return ("−" if v < 0 else "") + f"{abs(v):.{d}f} ETH"


class Money:
    """Деньги в выбранной единице: ETH (как есть) или $ по цене ETH/USD Chainlink (дневной курс — у учёта)."""

    def __init__(self, unit: str, px: float | None):
        self.unit = "usd" if unit == "usd" and px else "eth"
        self.px = px

    def __call__(self, v_eth: float | None, signed: bool = False, px: float | None = None) -> str:
        if v_eth is None:
            return "—"
        if self.unit == "usd":
            x = v_eth * (px or self.px or 0)
            s = usd(x)
            return ("+" + s) if signed and x > 0.004 else s
        s = eth(v_eth)
        return ("+" + s) if signed and v_eth > 0 else s

    def num(self, v_eth: float, px: float | None = None) -> str:
        """Короткое число для таблиц (без единицы)."""
        if self.unit == "usd":
            x = v_eth * (px or self.px or 0)
            return f"{x:+,.0f}".replace(",", " ") if abs(x) >= 1 else ("0" if abs(x) < 0.005 else f"{x:+.2f}")
        return "0" if abs(v_eth) < 5e-6 else f"{v_eth:+.4f}"

    @property
    def label(self) -> str:
        return "$" if self.unit == "usd" else "ETH"

    def toggle(self) -> str:
        return "eth" if self.unit == "usd" else "usd"


def table(head: list, rows: list) -> str:
    """Моноширинная, под ширину телефона: первая колонка влево, остальные вправо."""
    rows = [[str(x) for x in r] for r in [head] + rows]
    w = [max(len(r[i]) for r in rows) for i in range(len(head))]
    return "<pre>" + "\n".join(" ".join(esc(x.ljust(w[i]) if i == 0 else x.rjust(w[i])) for i, x in enumerate(r))
                               for r in rows) + "</pre>"


def pct(x: float, d: int = 2) -> str:
    return f"{x * 100:+.{d}f}%".replace("-", "−")


def split(h: str, limit: int) -> list[str]:
    """Режем по строкам. Теги наших сообщений не переходят через строку, кроме <pre> и <blockquote>: их закрываем и
    открываем заново. Одна строка длиннее лимита — кусками простого текста."""
    if len(h) <= limit:
        return [h]
    out: list[str] = []
    cur, opened = "", ""
    for line in h.split("\n"):
        room = limit - 40
        if len(line) > room:
            if cur:
                out.append(cur + _close(opened))
                cur, opened = "", ""
            txt = plain(line)
            out += [esc(txt[i:i + room // 5]) for i in range(0, len(txt), room // 5)]
            continue
        if cur and len(cur) + 1 + len(line) > room:
            out.append(cur + _close(opened))
            cur = (f"<{opened}>" if opened else "") + line
        else:
            cur = f"{cur}\n{line}" if cur else line
        for tag in ("pre", "blockquote"):
            o, c = line.rfind(f"<{tag}"), line.rfind(f"</{tag}>")
            if o > c:
                opened = tag
            elif c > o and opened == tag:
                opened = ""
    if cur:
        out.append(cur)
    return out


def _close(tag: str) -> str:
    return f"</{tag}>" if tag else ""
