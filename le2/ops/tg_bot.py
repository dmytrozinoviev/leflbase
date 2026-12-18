"""TG-команды: long-polling getUpdates на asyncio (lec core/tg_bot.py; 17.12 — кнопки и экраны по образцу lec О6б).

Команды и тексты — у бота процесса (`bot/screens.py`): сюда приходит {команда: (описание, функция(args) → текст |
Screen | корутина, с подтверждением)}. Ответ `Screen` несёт кнопки под сообщением: «s:<команда> <args>» перерисовывает
то же сообщение, https — ссылка. Команда с подтверждением выполняется после кнопки «✅ подтвердить» (живёт CONFIRM_S,
нажать может только тот, кто просил). О подтверждённом действии узнают остальные пользователи («кто что нажал»).
Постоянные кнопки внизу (`keys`) ставит /start. Доступ — список user id (владелец и второй пользователь, равные права);
посторонним бот не отвечает. На старте накопившиеся апдейты пропускаются: иначе команда, отданная перед рестартом,
выполнилась бы снова. Один бот — один читатель getUpdates (второй процесс получит 409): читает наблюдатель.
"""
from __future__ import annotations

import asyncio
import inspect
import secrets
import time
from collections import deque
from typing import Callable

from bot.fmt import Html, Screen, esc, plain
from ops.tg import TG

CONFIRM_S = 120


class Bot:
    def __init__(self, tg: TG, commands: dict[str, tuple[str, Callable, bool]], allowed: set[int], poll_s: int = 25,
                 log: Callable[..., object] | None = None, menu: tuple = (), keys: list | tuple = (),
                 announce: frozenset[str] = frozenset(), names: dict[int, str] | None = None):
        self.tg, self.commands, self.allowed, self.poll_s = tg, commands, allowed, poll_s
        self._log = log or (lambda kind, **kw: None)
        self.menu = menu or tuple(commands)
        self.keys = keys
        self.labels = {t: f"/{c}" for row in keys for t, c in row}
        self.announce = announce
        self.names = names or {}
        self.offset = 0
        self.fails = 0                                  # подряд неудачных getUpdates
        self.confirm: dict[str, tuple[int, str, str, float]] = {}
        self.used: deque[str] = deque(maxlen=50)
        self.stats = {"updates": 0, "commands": 0, "errors": 0, "denied": 0}

    async def _api(self, method: str, **payload):
        st, res, err = await self.tg._api(method, payload)
        if st != 200:
            raise RuntimeError(f"TG {method}: {err[:120]}")
        return res

    def help(self) -> str:
        if "help" in self.commands:
            return self.commands["help"][1]("")
        return "Команды le2:\n" + "\n".join(f"/{c} — {d}" for c, (d, _f, _x) in self.commands.items())

    def ask(self, user: int, cmd: str, args: str) -> Screen:
        now = time.time()
        self.confirm = {k: v for k, v in self.confirm.items() if v[3] > now}
        tok = secrets.token_hex(6)
        self.confirm[tok] = (user, cmd, args, now + CONFIRM_S)
        return Screen(f"⚠️ <b>{esc(self.commands[cmd][0])}</b>{(' ' + esc(args)) if args else ''}\n"
                      f"Подтвердите в течение {CONFIRM_S} с.", [("✅ подтвердить", f"ok:{tok}"), ("отмена", f"no:{tok}")])

    async def handle(self, user: int, text: str) -> str | None:
        """Ответ на текст (None — молчим). Без сети — для тестов."""
        if user not in self.allowed:
            self.stats["denied"] += 1
            return None
        text = self.labels.get(text.strip(), text.strip())
        if not text.startswith("/"):
            return None
        head, _, args = text.partition(" ")
        cmd = head[1:].split("@")[0].lower()
        if cmd in ("start", "help") and "help" not in self.commands:
            return self.help()
        if cmd == "start":
            cmd = "help"
        if cmd not in self.commands:
            return Html(f"Не знаю команды /{esc(cmd)} — /help")
        if self.commands[cmd][2]:
            return self.ask(user, cmd, args.strip())
        return await self._run(cmd, args.strip(), user)

    async def press(self, user: int, data: str) -> str | None:
        """Кнопка под сообщением → новый текст этого сообщения."""
        if user not in self.allowed:
            self.stats["denied"] += 1
            return None
        kind, _, rest = data.partition(":")
        if kind == "s":
            return await self.handle(user, "/" + rest)
        if kind in ("ok", "no"):
            if rest in self.used:
                return None
            act = self.confirm.get(rest)
            if act is None or act[0] != user or time.time() > act[3]:
                return "Подтверждение устарело — повторите команду"
            del self.confirm[rest]
            self.used.append(rest)
            return await self._run(act[1], act[2], user, confirmed=True) if kind == "ok" else f"Отменено: /{act[1]}"
        return None

    async def _run(self, cmd: str, args: str, user: int = 0, confirmed: bool = False) -> str:
        self.stats["commands"] += 1
        try:
            out = self.commands[cmd][1](args)
            out = await out if inspect.isawaitable(out) else out
        except Exception as e:                          # noqa: BLE001 — команда не роняет бота
            self.stats["errors"] += 1
            self._log("tg_bot_error", err=f"/{cmd}: {type(e).__name__}: {str(e)[:200]}")
            return Html(f"Ошибка /{esc(cmd)}: {type(e).__name__}: {esc(str(e)[:300])}")
        if confirmed or cmd in self.announce:
            self._log("tg_action", cmd=cmd, args=args, user=user)
            who = self.names.get(user, str(user))
            first = plain(str(out)).splitlines()[0] if str(out) else ""
            for u in self.allowed - {user}:
                await self.tg.send_now(Html(f"👤 {esc(who)}: /{cmd} {esc(args)}".rstrip() + f" → {esc(first[:200])}"), str(u))
        return out

    def _markup(self, out) -> dict | None:
        kb = getattr(out, "kb", None)
        if not kb:
            return None
        return {"inline_keyboard": [[{"text": t, ("url" if d.startswith("https://") else "callback_data"): d}
                                     for t, d in row] for row in kb]}

    async def reply(self, chat: int, out, mid: int | None = None) -> None:
        html = out if isinstance(out, Html) else Html(esc(out))
        if mid is not None and await self.tg.call(html, str(chat), mid=mid, markup=self._markup(out)) is not None:
            return
        await self.tg.call(html, str(chat), markup=self._markup(out))

    async def welcome(self, chat: int) -> None:
        kb = {"keyboard": [[{"text": t} for t, _ in row] for row in self.keys], "resize_keyboard": True,
              "is_persistent": True}
        await self.tg.call(Html("le2 — ликвидации Morpho на Base. Кнопки внизу, остальное — «☰ Ещё». Пишу сам, когда "
                                "есть событие или нужна помощь; сводка — раз в сутки."), str(chat), markup=kb)

    async def run(self) -> None:
        if not self.tg.configured:
            return
        try:
            res = await self._api("getUpdates", offset=-1, timeout=0) or []
            if res:
                self.offset = res[-1]["update_id"] + 1
            await self._api("setMyCommands", commands=[{"command": c, "description": self.commands[c][0][:100]}
                                                       for c in self.menu if c in self.commands])
        except Exception as e:                          # noqa: BLE001
            self._log("tg_bot_error", err=f"старт: {type(e).__name__}: {str(e)[:120]}")
        while True:
            try:
                st, ups, err = await self.tg._api("getUpdates", {"offset": self.offset, "timeout": self.poll_s,
                                                                 "allowed_updates": ["message", "callback_query"]},
                                                  timeout_s=self.poll_s + 10)
                if st != 200:
                    raise RuntimeError(err)
                self.fails = 0
            except asyncio.CancelledError:
                raise
            except Exception as e:                      # noqa: BLE001 — сеть TG не роняет движок
                self.stats["errors"] += 1
                self.fails += 1
                if "409" in str(e):
                    self._log("tg_bot_error", err="409 Conflict: токен уже читает другой процесс")
                elif self.fails in (3, 30) or self.fails % 360 == 0:   # обрыв связи с TG виден (≈20 с, ≈3 мин, раз в ≈35 мин)
                    self._log("tg_bot_error", err=f"getUpdates подряд не удался {self.fails} раз: {str(e)[:160]}")
                await asyncio.sleep(5)
                continue
            for u in ups or []:
                self.offset = u["update_id"] + 1
                self.stats["updates"] += 1
                try:
                    await self._update(u)
                except Exception as e:                  # noqa: BLE001
                    self.stats["errors"] += 1
                    self._log("tg_bot_error", err=f"{type(e).__name__}: {str(e)[:160]}")

    def _chat_ok(self, chat, user) -> bool:
        """Ревью 18.12: отвечаем только в личку пользователю из списка или в чат из списка (LE2_TG_CHAT может быть
        группой) — в чужой группе экраны (балансы, адреса) увидели бы все участники."""
        return chat is not None and (chat == user or chat in self.allowed)

    async def _update(self, u: dict) -> None:
        c = u.get("callback_query")
        if c:
            user = (c.get("from") or {}).get("id")
            await self.tg._api("answerCallbackQuery", {"callback_query_id": c["id"]})
            msg = c.get("message") or {}
            if not self._chat_ok(msg.get("chat", {}).get("id", user), user):
                self.stats["denied"] += 1
                return
            out = await self.press(user, c.get("data") or "")
            if out:
                kind = (c.get("data") or "")[:2]
                await self.reply(msg.get("chat", {}).get("id", user), out,
                                 mid=msg.get("message_id") if kind in ("s:", "ok", "no") else None)
            return
        m = u.get("message") or {}
        text, chat, user = m.get("text") or "", (m.get("chat") or {}).get("id"), (m.get("from") or {}).get("id")
        if not text or chat is None:
            return
        if not self._chat_ok(chat, user):
            self.stats["denied"] += 1
            return
        if text.strip().split("@")[0] == "/start" and user in self.allowed and self.keys:
            await self.welcome(chat)
        out = await self.handle(user, text)
        if out:
            await self.reply(chat, out)
