"""TG-команды ядра: long-polling getUpdates (S7, 16.10.2026; по образцу le-base / v3 tg/bot.py, без библиотек).

Команды и тексты — у движка (`main.py`): сюда приходит словарь {команда: (описание, функция(args) → текст, опасная)}.
Опасная команда (рестарт, режим live) выполняется только после ответа YES в течение 60 с (как /stop_engine v3).
Доступ — `TELEGRAM_ALLOWED_USER_IDS` (через запятую), по умолчанию — `TELEGRAM_CHAT_ID` (личный чат владельца =
его user id). /start и /help открыты всем, остальное — «⛔ Нет доступа».

На старте backlog апдейтов пропускается (offset = последний + 1): иначе `/restart`, подтверждённый перед выходом
процесса, прочитался бы снова после рестарта → петля рестартов.
🔴 Один бот — один читатель getUpdates: второй процесс ядра (другая сеть) на тот же токен получит 409 Conflict →
команды второй сети — через отдельного бота или общий диспетчер (S8, когда будет вторая сеть).
"""
from __future__ import annotations

import threading
import time
from typing import Callable

from core.tg import API, TG

Handler = Callable[[str], str]


class Bot:
    def __init__(self, tg: TG, commands: dict[str, tuple[str, Handler, bool]], allowed: set[int], log=print,
                 poll_s: int = 25):
        self.tg = tg
        self.commands = commands
        self.allowed = allowed
        self.log = log
        self.poll_s = poll_s
        self.offset = 0
        self.confirm: dict[int, tuple[str, str, float]] = {}      # user → (команда, args, до какого времени)
        self.stats = {"updates": 0, "commands": 0, "errors": 0, "denied": 0}
        self.t_tick = time.monotonic()                              # сторож: цикл опроса жив

    # ── API ─────────────────────────────────────────────────────────────────────────────────────
    def _api(self, method: str, http_timeout: float = 10, **payload):
        r = self.tg.session().post(f"{API}/bot{self.tg.token}/{method}", json=payload, timeout=(3, http_timeout))
        r.raise_for_status()
        return r.json().get("result")

    def set_menu(self) -> None:
        cmds = [{"command": c, "description": d[:100]} for c, (d, _, _) in self.commands.items()]
        try:
            self._api("setMyCommands", commands=cmds)
            self.log(f"TG: меню {len(cmds)} команд")
        except Exception as e:                                      # noqa: BLE001
            self.log(f"TG: setMyCommands {type(e).__name__}: {str(e)[:120]}")

    def skip_backlog(self) -> None:
        try:
            res = self._api("getUpdates", offset=-1, timeout=0) or []
            if res:
                self.offset = res[-1]["update_id"] + 1
        except Exception as e:                                      # noqa: BLE001
            self.log(f"TG: пропуск backlog {type(e).__name__}: {str(e)[:120]}")

    def reply(self, chat: int, text: str) -> None:
        self.tg.send_now(text, str(chat))

    # ── разбор ──────────────────────────────────────────────────────────────────────────────────
    def help(self) -> str:
        lines = ["Команды ядра:"]
        lines += [f"/{c} — {d}" + (" (подтверждение YES)" if danger else "")
                  for c, (d, _, danger) in self.commands.items()]
        return "\n".join(lines)

    def handle(self, chat: int, user: int, text: str) -> str | None:
        """Текст ответа (None — молчим). Отдельно от сети — для тестов."""
        text = text.strip()
        if user in self.confirm:
            cmd, args, until = self.confirm.pop(user)
            if text.upper() == "YES" and time.time() < until:
                return self._run(cmd, args)
            if not text.startswith("/"):
                return f"Отменено: /{cmd}"
        if not text.startswith("/"):
            return None
        parts = text.split(maxsplit=1)
        cmd = parts[0][1:].split("@")[0].lower()
        args = parts[1].strip() if len(parts) > 1 else ""
        if cmd in ("start", "help"):
            return self.help()
        if user not in self.allowed:
            self.stats["denied"] += 1
            return "⛔ Нет доступа"
        if cmd not in self.commands:
            return f"Неизвестная команда /{cmd}\n\n" + self.help()
        if self.commands[cmd][2]:
            self.confirm[user] = (cmd, args, time.time() + 60)
            return f"⚠️ /{cmd} {args}".rstrip() + " — ответьте YES в течение 60 с (любой другой текст — отмена)"
        return self._run(cmd, args)

    def _run(self, cmd: str, args: str) -> str:
        self.stats["commands"] += 1
        try:
            return self.commands[cmd][1](args)
        except Exception as e:                                      # noqa: BLE001 — команда не роняет бота
            self.stats["errors"] += 1
            return f"Ошибка /{cmd}: {type(e).__name__}: {str(e)[:300]}"

    # ── цикл ────────────────────────────────────────────────────────────────────────────────────
    def loop(self, stop: threading.Event) -> None:
        while not stop.is_set():
            self.t_tick = time.monotonic()
            try:
                ups = self._api("getUpdates", http_timeout=self.poll_s + 10, offset=self.offset, timeout=self.poll_s,
                                allowed_updates=["message"]) or []
            except Exception as e:                                  # noqa: BLE001
                self.stats["errors"] += 1
                if "409" in str(e):
                    self.log("TG: 409 Conflict — этот токен уже читает другой процесс")
                self.tg._local.s = None
                stop.wait(5)
                continue
            for u in ups:
                self.offset = u["update_id"] + 1
                self.stats["updates"] += 1
                m = u.get("message") or {}
                text, chat, user = m.get("text") or "", (m.get("chat") or {}).get("id"), (m.get("from") or {}).get("id")
                if not text or chat is None:
                    continue
                out = self.handle(chat, user, text)
                if out:
                    self.reply(chat, out)

    def start(self, stop: threading.Event) -> threading.Thread | None:
        if not self.tg.configured:
            return None
        self.skip_backlog()
        self.set_menu()
        t = threading.Thread(target=self.loop, args=(stop,), daemon=True, name="tg-bot")
        t.start()
        return t
