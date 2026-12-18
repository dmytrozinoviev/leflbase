"""Telegram: очередь + фоновая отправка, только IPv4 (lec core/tg.py → asyncio). 17.12: HTML, кнопки, правки, доски.

~8% IPv6-подключений к api.telegram.org висели до таймаута → коннектор aiohttp с family=AF_INET. Движок TG не ждёт:
`send` кладёт в очередь, полная очередь — сообщение выбрасывается. Не настроен — молча no-op.
Время в текстах — Турция (UTC+3), правило владельца; в журнале — UTC.

Пуши уходят всем получателям (`chat` владельца и `users` — второй пользователь с теми же правами, как в lec и арб-боте).
Текст — обычный (экранируется, хеши / адреса / «блок N» становятся ссылками) или `bot.fmt.Html` (как есть). Отверг
Telegram разметку — уходит простым текстом.
Доска (`board`): сообщение по ключу (раунд пролива) дописывается правкой без звука, пока ему меньше BOARD_S и строк
меньше BOARD_LINES; иначе — новое сообщение. Правки одной доски — не чаще EDIT_GAP_S (пачка строк — одной правкой).
Уровни: «r» — всегда; «y» — молчит, пока лежит data/MUTE (`/mute`, общий для процессов); «g» — информация.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import socket
import time
from pathlib import Path

import aiohttp

from bot.fmt import Html, esc, plain, split, to_html

API = "https://api.telegram.org"
MAX_LEN = 4000
TR = dt.timezone(dt.timedelta(hours=3))
BOARD_S = 1800.0          # доске тише дольше — следующая строка откроет новое сообщение
BOARD_LINES = 40
EDIT_GAP_S = 1.5


def tr_time(t: float | None = None) -> str:
    return (dt.datetime.fromtimestamp(t, TR) if t else dt.datetime.now(TR)).strftime("%d.%m %H:%M:%S")


class _Board:
    def __init__(self, head: str):
        self.head, self.lines, self.mids = head, [], {}
        self.t, self.dirty, self.t_edit = time.time(), False, 0.0

    def html(self) -> str:
        return self.head + "\n" + "\n".join(self.lines)

    def fits(self, line: str) -> bool:
        """Влезет ли строка: считаем по HTML (он длиннее видимого текста) — доска не режется и ссылки не рвутся."""
        return len(self.head) + sum(len(x) + 1 for x in self.lines) + len(line) + 1 <= MAX_LEN


class TG:
    def __init__(self, token: str, chat: str, prefix: str = "", users=(), mute_file: Path | None = None):
        self.token, self.chat = token, str(chat)
        self.chats = list(dict.fromkeys([str(chat), *(str(u) for u in users)])) if chat else []
        self.prefix = esc(prefix)
        self.mute_file = mute_file
        self._q: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._session: aiohttp.ClientSession | None = None
        self.boards: dict[str, _Board] = {}
        self.sent = self.failed = self.dropped = self.muted = 0
        self.hold_until = 0.0                           # 429: Telegram просит подождать retry_after
        self.last_err = ""

    @property
    def configured(self) -> bool:
        return bool(self.token and self.chat)

    def mute_until(self) -> float:
        try:
            return float(self.mute_file.read_text().strip()) if self.mute_file else 0.0
        except (OSError, ValueError):
            return 0.0

    def _put(self, item: tuple) -> None:
        try:
            self._q.put_nowait(item)
        except asyncio.QueueFull:
            self.dropped += 1

    def send(self, text: str, level: str = "g") -> None:
        """Пуш всем получателям. level «y» молчит под /mute."""
        if not self.configured:
            return
        if level == "y" and time.time() < self.mute_until():
            self.muted += 1
            return
        self._put(("msg", Html(self.prefix + to_html(text))))

    def board(self, key: str, head: str, line: str) -> None:
        """Строка в доску `key` (первая строка доски — `head`)."""
        if self.configured:
            self._put(("board", key, Html(self.prefix + to_html(head)), to_html(line)))

    async def send_now(self, text: str, chat: str | None = None, markup: dict | None = None) -> bool:
        if not self.configured:
            return False
        ok = True
        for c in [chat] if chat else self.chats:
            ok = await self.call(Html(self.prefix + to_html(text)), c, markup=markup) is not None and ok
        return ok

    def _s(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(family=socket.AF_INET),
                                                  timeout=aiohttp.ClientTimeout(sock_connect=3, total=10))
        return self._session

    async def _api(self, method: str, payload: dict, timeout_s: float | None = None) -> tuple[int, dict | None, str]:
        """(статус, результат, ошибка). 429 — не повторяем: запоминаем retry_after (`hold_until`), вызывающий ждёт.
        timeout_s — свой потолок запроса (long-poll getUpdates держится `timeout` с: общий 10 с его обрывал, ревью 18.12)."""
        to = aiohttp.ClientTimeout(sock_connect=3, total=timeout_s) if timeout_s else None
        last = ""
        for attempt in range(3):
            wait = self.hold_until - time.time()
            if wait > 0:
                await asyncio.sleep(min(wait, 30.0))
            try:
                async with self._s().post(f"{API}/bot{self.token}/{method}", json=payload,
                                          **({"timeout": to} if to else {})) as r:
                    txt = await r.text()
                    if r.status == 200:
                        return 200, json.loads(txt).get("result"), ""
                    last = f"{r.status} {txt[:160]}"
                    if r.status == 429:
                        try:
                            ra = float(json.loads(txt).get("parameters", {}).get("retry_after", 5))
                        except ValueError:
                            ra = 5.0
                        self.hold_until = time.time() + min(ra, 60.0)
                        continue
                    if 400 <= r.status < 500:
                        return r.status, None, last
            except Exception as e:                      # noqa: BLE001
                last = f"{type(e).__name__}: {str(e)[:120]}"
            if attempt < 2:
                await asyncio.sleep(1 + attempt)
        return 0, None, last

    async def call(self, text: str, chat: str, mid: int | None = None, markup: dict | None = None) -> int | None:
        """Новое сообщение (или правка `mid`) — id сообщения или None. Длинный текст — несколькими (кнопки — у последнего)."""
        if mid is not None and len(text) > MAX_LEN:
            mid = None                                  # ревью 18.12: правка режет HTML посреди тега — длинный экран новым
        parts = split(text, MAX_LEN) if mid is None else [text]
        out = None
        for i, part in enumerate(parts):
            p = {"chat_id": chat, "text": part, "parse_mode": "HTML", "disable_web_page_preview": True}
            if markup is not None and i == len(parts) - 1:
                p["reply_markup"] = markup
            if mid is not None:
                p["message_id"] = mid
            st, res, err = await self._api("editMessageText" if mid is not None else "sendMessage", p)
            if st == 400 and "parse" in err.lower():    # разметку отвергли — простым текстом
                p.pop("parse_mode")
                p["text"] = plain(part)
                st, res, err = await self._api("editMessageText" if mid is not None else "sendMessage", p)
            if st == 400 and "not modified" in err:
                return mid
            if st != 200:
                self.failed += 1
                self.last_err = err
                print(f"[TG] не доставлено: {err}", flush=True)      # токен в текст не попадает (URL не печатаем)
                return None
            self.sent += 1
            out = (res or {}).get("message_id", mid)
        return out

    async def _board_item(self, key: str, head: str, line: str) -> None:
        b = self.boards.get(key)
        now = time.time()
        if b is None or now - b.t > BOARD_S or len(b.lines) >= BOARD_LINES or not b.fits(line):
            if b is not None and b.dirty:                   # недописанное старой доски — до новой
                await self._flush_one(b)
            b = self.boards[key] = _Board(head if b is None or now - b.t > BOARD_S else head + " (продолжение)")
            while len(self.boards) > 200:
                self.boards.pop(next(iter(self.boards)))
        b.lines.append(line)
        b.t, b.dirty = now, True

    async def _flush_boards(self) -> None:
        now = time.time()
        if now < self.hold_until:                        # 429 — доски подождут, правки копятся в одну
            return
        for b in list(self.boards.values()):
            if b.dirty and now - b.t_edit >= EDIT_GAP_S:
                await self._flush_one(b)

    async def _flush_one(self, b: _Board) -> None:
        b.dirty, b.t_edit = False, time.time()
        for c in self.chats:
            mid = b.mids.get(c)
            got = await self.call(Html(b.html()), c, mid=mid)
            if got is None and mid is not None and "not found" in self.last_err:   # сообщение удалили — новое
                got = await self.call(Html(b.html()), c)
            if got is not None:
                b.mids[c] = got
            elif mid is None or "not found" not in self.last_err:
                b.dirty = True                           # не дошло (сеть, 429) — повторим правкой позже

    async def run(self) -> None:
        while True:
            try:
                item = await asyncio.wait_for(self._q.get(), timeout=EDIT_GAP_S)
            except asyncio.TimeoutError:
                item = None
            try:
                if item and item[0] == "msg":
                    for c in self.chats:
                        await self.call(item[1], c)
                elif item:
                    await self._board_item(*item[1:])
                await self._flush_boards()
            except Exception:                           # noqa: BLE001 — задача TG не имеет права умереть
                pass

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
