"""Telegram: очередь + фоновая отправка, только IPv4 (lec core/tg.py → asyncio).

~8% IPv6-подключений к api.telegram.org висели до таймаута → коннектор aiohttp с family=AF_INET. Движок TG не ждёт:
`send` кладёт в очередь, полная очередь — сообщение выбрасывается. Не настроен — молча no-op.
Время в текстах — Турция (UTC+3), правило владельца; в журнале — UTC.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import socket

import aiohttp

API = "https://api.telegram.org"
MAX_LEN = 4000
TR = dt.timezone(dt.timedelta(hours=3))


def tr_time(t: float | None = None) -> str:
    return (dt.datetime.fromtimestamp(t, TR) if t else dt.datetime.now(TR)).strftime("%d.%m %H:%M:%S")


class TG:
    def __init__(self, token: str, chat: str, prefix: str = ""):
        self.token, self.chat, self.prefix = token, chat, prefix
        self._q: asyncio.Queue[str] = asyncio.Queue(maxsize=200)
        self._session: aiohttp.ClientSession | None = None
        self.sent = self.failed = self.dropped = 0

    @property
    def configured(self) -> bool:
        return bool(self.token and self.chat)

    def send(self, text: str) -> None:
        if not self.configured:
            return
        try:
            self._q.put_nowait(self.prefix + text)
        except asyncio.QueueFull:
            self.dropped += 1

    async def send_now(self, text: str, chat: str | None = None) -> bool:
        return self.configured and await self._post(self.prefix + text, chat)

    def _s(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(family=socket.AF_INET),
                                                  timeout=aiohttp.ClientTimeout(sock_connect=3, total=10))
        return self._session

    async def _post(self, text: str, chat: str | None = None) -> bool:
        if len(text) > MAX_LEN:
            text = text[:MAX_LEN - 20] + "\n…(обрезано)"
        last = ""
        for attempt in range(3):
            try:
                async with self._s().post(f"{API}/bot{self.token}/sendMessage",
                                          json={"chat_id": chat or self.chat, "text": text,
                                                "disable_web_page_preview": True}) as r:
                    if r.status == 200:
                        self.sent += 1
                        return True
                    last = f"{r.status} {(await r.text())[:160]}"
                    if 400 <= r.status < 500 and r.status != 429:
                        break
            except Exception as e:                      # noqa: BLE001
                last = f"{type(e).__name__}: {str(e)[:120]}"
            if attempt < 2:
                await asyncio.sleep(1)
        self.failed += 1
        print(f"[TG] не доставлено: {last}", flush=True)     # токен в текст ошибки не попадает (URL не печатаем)
        return False

    async def run(self) -> None:
        while True:
            text = await self._q.get()
            try:
                await self._post(text)
            except Exception:                           # noqa: BLE001 — задача TG не имеет права умереть
                pass

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
