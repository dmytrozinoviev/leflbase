"""Наблюдатель (план сессий §3): все книги для покрытия — Morpho целиком и Moonwell (счета — по флагу moonwell_off),
фиды, аудитор раундов (SQLite), снимок книг, TG-команды. Tx не шлёт: кошельков и исполнителя у него нет (адреса
флота знает только для разметки «наши» в аудиторе; ключи из конфига сбрасывает в конструкторе). Данные — корень data/ (журнал, audit.sqlite, book.json.gz),
как у единого процесса до разрезки 16.12: отчёт тени и юнит le2-base работают по-прежнему.
"""
from __future__ import annotations

import asyncio

from audit import store as audit_store
from audit.round_auditor import RoundAuditor
from chain.feed import Head
from engines.core import Core
from exec.wallet_fleet import WalletFleet
from ops import config as cfgmod
from ops import snapshot
from ops.tg_bot import Bot
from bot import pushes as bot_pushes
from bot import screens as bot_screens
from protocols.moonwell.book import MoonwellBook


class Observer(Core):
    def __init__(self, cfg: cfgmod.Config, echo: bool = False):
        # ключи флота наблюдателю не нужны: адреса («наши» для аудитора) — и ключи из конфига долой
        ours = {w.address for w in WalletFleet(cfg.keys, cfg.fleet.wallets, cfg.chain.id).wallets.values()}
        cfg = cfg.model_copy(update={"keys": {}})
        super().__init__(cfg, echo)
        c = cfg
        self.moonwell = MoonwellBook(self.read, c.chain.multicall3, c.moonwell.comptroller, c.moonwell.oracle,
                                     c.moonwell.min_debt_usd)
        # флаг moonwell_off (15.12, до сессии 11): счета Moonwell не ведём — ни логов, ни сверки, ни целей раунда, ни
        # блока в снимке; рынки и цены Moonwell остаются (на них стоит оценка аудитора в USD)
        self.mw_accounts = not c.flag("moonwell_off")
        self.store = audit_store.Store(c.data_dir / "audit.sqlite")
        self.auditor = RoundAuditor(read=self.read, store=self.store, feeds=self.feeds, morpho=self.morpho,
                                    moonwell=self.moonwell, moonwell_targets=self.mw_accounts, clock=self.clock,
                                    atlas=c.audit.atlas, window_blocks=c.audit.window_blocks, journal=self.j, ours=ours)
        self.botx = bot_screens.Ctx(self)
        users = set(c.tg_users) | ({int(c.tg_chat)} if c.tg_chat.lstrip("-").isdigit() else set())
        self.bot = Bot(self.tg, self.commands(), users, log=self.j, menu=bot_screens.MENU, keys=bot_screens.KEYS,
                       names=dict(c.tg_names),
                       announce=bot_screens.ANNOUNCE)
        self.listeners.append(bot_pushes.Boards(self.botx).on_rec)

    def _on_head(self, h: Head) -> None:
        super()._on_head(h)
        self.auditor.on_head(h.n, h.base_fee)

    def _on_log(self, lg: dict) -> None:
        """Один лог — один потребитель по адресу. Аудитор снимает состояние цели ДО того, как книга применит лог."""
        a = lg.get("address", "").lower()
        if a in self.feeds.by_agg:
            r = self.feeds.on_log(lg)
            if r is not None:
                self.auditor.on_round(r)
        elif a == self.morpho.morpho:
            pre = self.auditor.morpho_pre(lg)
            ev = self.morpho.apply_log(lg)
            if ev and ev["ev"] == "Liquidate":
                self.auditor.on_liq("morpho", ev, pre)
        else:
            ev = self.moonwell.apply_log(lg)
            if ev and ev["ev"] == "LiquidateBorrow":
                self.auditor.on_liq("moonwell", ev, self.auditor.moonwell_pre(ev["borrower"]))

    # ── крючки ядра ────────────────────────────────────────────────────────────────────────────────
    def _x_snapshot_load(self, snap: dict, head: int) -> None:
        self.auditor.load(snap.get("audit", {}))      # разлоки: класс смотрит на 150 блоков до блока снимка
        if self.mw_accounts:
            if not snap.get("moonwell"):                # снимок писался при moonwell_off — книги Moonwell в нём нет
                self.j("book_gap", snap_block=0, head=head, blocks=head, why="moonwell_empty_after_flag")
            self.moonwell.load(snap.get("moonwell", {}))

    def _x_seed(self) -> None:
        if self.mw_accounts:
            seed = snapshot.load(self.cfg.root / "networks" / self.cfg.chain.name / "moonwell_seed.json.gz")
            self.moonwell.load(seed or {})

    async def _x_load_markets(self, block: int, hourly: bool) -> int:
        return await self.moonwell.load_markets(block)

    def _x_proxies(self) -> set[str]:
        return self.moonwell.feed_proxies()

    def _x_log_addresses(self) -> list[str]:
        return self.moonwell.log_addresses() if self.mw_accounts else []

    def _x_refresh(self, tick: bool, block: int) -> list:
        if not self.mw_accounts:
            return []
        b = self.cfg.books
        return [self.moonwell.refresh(self.moonwell.verify_batch(b.verify_per_tick // 10 if tick else 0)
                                      [:b.refresh_max // 10], block)]

    def _x_tick(self, block: int) -> list:
        return [self.moonwell.tick(block)]

    def _x_after_tick(self) -> None:
        self.auditor.reprice()

    def _x_snapshot(self) -> tuple[list[int], dict]:
        # moonwell_off: книгу Moonwell не пишем (блок её тика ≠ блок логов) — при снятии флага seed_books начнёт с файла
        # посева v1 и дочитает всё
        return ([self.moonwell.block] if self.mw_accounts else [],
                {"audit": self.auditor.dump(), "moonwell": self.moonwell.dump() if self.mw_accounts else {}})

    def _x_summary(self) -> dict:
        return {"moonwell": self.moonwell.summary()}

    def _x_heartbeat(self) -> dict:
        return {"moonwell": self.moonwell.summary(), "audit": self.auditor.summary()}

    def _x_tasks(self, loop: asyncio.AbstractEventLoop) -> list:
        return [loop.create_task(self.bot.run(), name="tg_bot"),
                loop.create_task(bot_pushes.digest_loop(self.botx), name="tg_digest")]

    def _x_start_line(self) -> str:
        return ", наблюдатель (tx не шлёт)"

    def _x_closables(self) -> list:
        return [self.store]

    # ── TG-команды (только у наблюдателя: второй процесс с тем же токеном получил бы 409) ───────────────
    def commands(self) -> dict:
        """{команда: (описание, функция(args) → текст | Screen, с подтверждением)} — экраны бота (`bot/screens.py`)."""
        day = lambda: (self.feed.head.n if self.feed.head else 0) - self.clock.blocks(86400)   # noqa: E731

        async def rounds(_a: str) -> str:
            cov = await audit_store.coverage(self.store, day())
            return f"🧾 покрытие за сутки: {cov or 'ликвидаций нет'}\n" + await audit_store.report(self.store, day())

        return {**bot_screens.commands(self.botx), "rounds": ("аудит раундов за сутки (текстом)", rounds, False)}
