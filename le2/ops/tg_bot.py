"""TG-команды: long-polling getUpdates на asyncio (перенос lec core/tg_bot.py).

Команды и тексты — у движка: сюда приходит {команда: (описание, функция(args) → текст | корутина, опасная)}.
Опасная команда выполняется только после ответа YES в течение 60 с. Доступ — список user id (по умолчанию id чата
владельца); /start и /help открыты. На старте накопившиеся апдейты пропускаются: иначе команда, отданная перед
рестартом, выполнилась бы снова. Один бот — один читатель getUpdates (второй процесс получит 409).
"""
from __future__ import annotations

import asyncio
import inspect
import time
from typing import Callable

import aiohttp

from ops.tg import API, TG


class Bot:
    def __init__(self, tg: TG, commands: dict[str, tuple[str, Callable, bool]], allowed: set[int], poll_s: int = 25,
                 log: Callable[..., object] | None = None):
        self.tg, self.commands, self.allowed, self.poll_s = tg, commands, allowed, poll_s
        self._log = log or (lambda kind, **kw: None)
        self.offset = 0
        self.confirm: dict[int, tuple[str, str, float]] = {}
        self.stats = {"updates": 0, "commands": 0, "errors": 0, "denied": 0}

    async def _api(self, method: str, http_timeout: float = 10, **payload):
        async with self.tg._s().post(f"{API}/bot{self.tg.token}/{method}", json=payload,
                                     timeout=aiohttp.ClientTimeout(total=http_timeout)) as r:
            d = await r.json(content_type=None)
            if r.status != 200:
                raise RuntimeError(f"TG {method}: {r.status}")
            return d.get("result")

    def help(self) -> str:
        return "Команды le2:\n" + "\n".join(f"/{c} — {d}" + (" (подтверждение YES)" if danger else "")
                                             for c, (d, _f, danger) in self.commands.items())

    async def handle(self, user: int, text: str) -> str | None:
        """Текст ответа (None — молчим). Без сети — для тестов."""
        text = text.strip()
        if user in self.confirm:
            cmd, args, until = self.confirm.pop(user)
            if text.upper() == "YES" and time.time() < until:
                return await self._run(cmd, args)
            if not text.startswith("/"):
                return f"Отменено: /{cmd}"
        if not text.startswith("/"):
            return None
        head, _, args = text.partition(" ")
        cmd = head[1:].split("@")[0].lower()
        if cmd in ("start", "help"):
            return self.help()
        if user not in self.allowed:
            self.stats["denied"] += 1
            return "⛔ Нет доступа"
        if cmd not in self.commands:
            return f"Неизвестная команда /{cmd}\n\n" + self.help()
        if self.commands[cmd][2]:
            self.confirm[user] = (cmd, args.strip(), time.time() + 60)
            return f"⚠️ /{cmd} {args}".rstrip() + " — ответьте YES в течение 60 с (любой другой текст — отмена)"
        return await self._run(cmd, args.strip())

    async def _run(self, cmd: str, args: str) -> str:
        self.stats["commands"] += 1
        try:
            out = self.commands[cmd][1](args)
            return str(await out if inspect.isawaitable(out) else out)
        except Exception as e:                          # noqa: BLE001 — команда не роняет бота
            self.stats["errors"] += 1
            return f"Ошибка /{cmd}: {type(e).__name__}: {str(e)[:300]}"

    async def run(self) -> None:
        if not self.tg.configured:
            return
        try:
            res = await self._api("getUpdates", offset=-1, timeout=0) or []
            if res:
                self.offset = res[-1]["update_id"] + 1
            await self._api("setMyCommands", commands=[{"command": c, "description": d[:100]}
                                                       for c, (d, _f, _x) in self.commands.items()])
        except Exception as e:                          # noqa: BLE001
            self._log("tg_bot_error", err=f"старт: {type(e).__name__}: {str(e)[:120]}")
        while True:
            try:
                ups = await self._api("getUpdates", http_timeout=self.poll_s + 10, timeout=self.poll_s,
                                      offset=self.offset, allowed_updates=["message"]) or []
            except asyncio.CancelledError:
                raise
            except Exception as e:                      # noqa: BLE001 — сеть TG не роняет движок
                self.stats["errors"] += 1
                if "409" in str(e):
                    self._log("tg_bot_error", err="409 Conflict: токен уже читает другой процесс")
                await asyncio.sleep(5)
                continue
            for u in ups:
                self.offset = u["update_id"] + 1
                self.stats["updates"] += 1
                m = u.get("message") or {}
                text, chat, user = m.get("text") or "", (m.get("chat") or {}).get("id"), (m.get("from") or {}).get("id")
                if not text or chat is None:
                    continue
                out = await self.handle(user, text)
                if out:
                    await self.tg.send_now(out, chat=str(chat))
