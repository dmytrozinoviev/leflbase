"""le2 — ликвидационный движок Base. Один процесс, один цикл asyncio.

Фаза 1: ядро без стратегий — поток голов и логов, время блока, газ, флот EOA, исполнитель стоящих validity tx,
проба порога пула (выкл по умолчанию), журнал, TG, пауза, сторож, heartbeat.
Фаза 2: данные — фиды и агрегаторы, книги Morpho и Moonwell, состояние пулов DEX, аудитор раундов (SQLite),
снимок книг для тёплого старта, TG-команды. Стратегий нет: движок только смотрит.

    python main.py                 движок (режим из .env LE2_MODE: shadow | live)
    python main.py --smoke         проверка окружения и сети за ≈10 с, затем выход (деплой гоняет её на сервере)

Kill: файл data/STOP (пока лежит — новых постановок нет). Сторож: цикл молчит > watchdog_stall_s → exit(3).
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import time

from audit import store as audit_store
from audit.round_auditor import RoundAuditor
from chain import rpc
from chain.base_time import BaseClock
from chain.feed import Feed, Head, parse_head
from chain.gas import Gas
from chain.multicall import MulticallError
from chain.signer import require_coincurve
from dex.pools import Pools
from exec.validity import ValiditySender
from exec.vpool_probe import VpoolProbe
from exec.vt_lane import VtLane
from exec.wallet_fleet import WalletFleet
from ops import config as cfgmod
from ops import snapshot
from ops.control import Control, Watchdog
from ops.journal import Journal
from ops.tg import TG, tr_time
from ops.tg_bot import Bot
from oracle.aggregators import Feeds
from protocols.moonwell.book import MoonwellBook
from protocols.morpho import census
from protocols.morpho.book import MorphoBook

# События журнала, которые уходят в TG — с тем, что делать (правило владельца: пуш без действия не нужен).
ALERTS = {
    "vt_foreign_nonce": "кошелёк снят с работы: nonce съела чужая tx. Проверить, кто слал с ключа; вернуть — рестарт",
    "vt_settle_stuck": "счётчик nonce на блоке ub не читается 10 с: проверить узлы горячего пула (heartbeat rpc)",
    "feed_bad_chain": "WS-узел отдаёт чужую цепь: убрать его из ws_heads/ws_logs в network.toml",
    "clock_alarm": "ритм блоков Base не 200 мс: хардфорк? сверить base_time с цепью до любых выстрелов",
    "vt_tick_error": "исключение в исполнителе: смотреть журнал, стоящие tx истекут сами",
    "task_died": "задача движка упала, процесс выходит: systemd перезапустит; смотреть journalctl",
    "audit_missed": "на цепи ликвидирован заёмщик, которого не было в книге: смотреть /book (посев, дочитка, drift)",
    "book_stale": "книги не обновляются: смотреть heartbeat rpc (холодный пул) и book_error в журнале",
    "book_gap": "снимок книг старше предела дочитки: на сервере `python -m tools.seed_books`, затем рестарт",
    "feed_layout_bad": "раскладка слотов агрегатора не совпала с цепью: условные tx по этому фиду ставить нельзя",
    "feed_gap": "дыра в логах: новые заёмщики за это время могли не попасть в книгу — ждать сверку census (сутки) или "
                "`python -m tools.seed_books` и рестарт",
}
ALERT_EVERY_S = 300.0                   # одна и та же тревога — не чаще раза в 5 мин


class Engine:
    def __init__(self, cfg: cfgmod.Config, echo: bool = False):
        self.cfg = cfg
        c = cfg
        rpc.RATE_COOLDOWN_S = c.rpc.rate_cooldown_s
        self.journal = Journal(c.data_dir / "journal", echo=echo)
        self.tg = TG(c.tg_token, c.tg_chat, prefix="".join(f"[{x}] " for x in (c.server, c.tag) if x))
        self._alert_at: dict[str, float] = {}
        self.read = rpc.Pool(c.read_urls, "read", c.rpc.timeout_s, spread=True, reserve=c.rpc_keyed)
        self.hot = rpc.Pool(c.hot_urls, "hot", c.rpc.timeout_s)
        self.logs = rpc.Pool(c.rpc.logs, "logs", c.rpc.timeout_s, spread=True)
        self.clock = BaseClock(c.chain.denim_block, c.chain.denim_block, c.chain.denim_ms, c.chain.block_ms)
        self.gas = Gas(self.read, c.chain.gas_oracle)
        self.fleet = WalletFleet(c.keys, c.fleet.wallets, c.chain.id)
        self.sender = ValiditySender(c.rpc.sequencer, c.rpc.vt_fallback, c.vt.hedge_ms, c.vt.send_timeout_s)
        self.control = Control(c.data_dir / "STOP")
        self.lane = VtLane(fleet=self.fleet, sender=self.sender, clock=self.clock, gas=self.gas, pool=self.hot,
                           window_blocks=c.vt.window_blocks, basefee_mult=c.vt.basefee_mult,
                           replace_bump=c.vt.replace_bump, reserve_pct=c.vt.reserve_pct,
                           nonce_poll_blocks=c.vt.nonce_poll_blocks, journal=self.j, mode=c.mode,
                           paused=self.control.paused, tip_floor_wei=int(c.vt.tip_floor_gwei * 10**9),
                           max_fee_floor_wei=int(c.vt.max_fee_floor_gwei * 10**9),
                           live_tip_floor=lambda: self.probe.threshold_wei)
        self.feed = Feed(chain_id=c.chain.id, ws_heads=c.rpc.ws_heads, ws_logs=c.rpc.ws_logs, read=self.read,
                         logs=self.logs, clock=self.clock, logs_limits=c.rpc.logs_limits,
                         reconcile_blocks=c.rpc.logs_reconcile_blocks, max_head_jump=c.rpc.max_head_jump, log=self.j)
        self.feed.on_head(self._on_head)
        self.probe = VpoolProbe(self.lane, self.clock, tip_gwei=c.probe.tip_gwei, max_tip_gwei=c.probe.max_tip_gwei,
                                lead_blocks=c.probe.lead_blocks, interval_s=c.probe.interval_s, journal=self.j)
        self.watchdog = Watchdog(c.ops.watchdog_stall_s, on_fire=lambda why: self.j("watchdog", why=why),
                                 on_slow=lambda ms, where: self.j("loop_lag", ms=round(ms), where=where))
        self.t_start = time.time()
        # ── фаза 2: данные ──
        mc = c.chain.multicall3
        self.feeds = Feeds(self.read, mc)
        self.morpho = MorphoBook(self.read, mc, c.morpho.address)
        self.moonwell = MoonwellBook(self.read, mc, c.moonwell.comptroller, c.moonwell.oracle, c.moonwell.min_debt_usd)
        # флаг moonwell_off (15.12, до сессии 11): счета Moonwell не ведём — ни логов, ни сверки, ни целей раунда, ни
        # блока в снимке; рынки и цены Moonwell остаются (на них стоит оценка аудитора в USD)
        self.mw_accounts = not c.flag("moonwell_off")
        self.pools = Pools.from_file(self.read, mc, c.root / "networks" / c.chain.name / "pools.json",
                                     window_ticks=c.dex.window_ticks)
        self.store = audit_store.Store(c.data_dir / "audit.sqlite")
        self.auditor = RoundAuditor(read=self.read, store=self.store, feeds=self.feeds, morpho=self.morpho,
                                    moonwell=self.moonwell, moonwell_targets=self.mw_accounts, clock=self.clock,
                                    atlas=c.audit.atlas,
                                    window_blocks=c.audit.window_blocks, journal=self.j,
                                    ours={w.address for w in self.fleet.wallets.values()})
        self.feed.on_log(self._on_log)
        self.snap_path = c.data_dir / "book.json.gz"
        self.book_ok_at = 0.0                           # когда книги последний раз обновились целиком
        self.book_errors = 0
        self.bot = Bot(self.tg, self.commands(), set(c.tg_users) or ({int(c.tg_chat)} if c.tg_chat.lstrip("-").isdigit()
                                                                     else set()), log=self.j)

    def j(self, kind: str, /, **fields) -> dict:
        """Запись в журнал; тревожные события — ещё и в TG (не чаще ALERT_EVERY_S на вид)."""
        rec = self.journal.write(kind, **fields)
        todo = ALERTS.get(kind)
        if todo and time.time() - self._alert_at.get(kind, 0.0) >= ALERT_EVERY_S:
            self._alert_at[kind] = time.time()
            brief = ", ".join(f"{k}={v}" for k, v in fields.items() if k not in ("hashes",))[:300]
            self.tg.send(f"⚠️ {tr_time()} {kind}: {brief}\nЧто делать: {todo}")
        return rec

    def _on_head(self, h: Head) -> None:
        self.gas.on_head(h.base_fee)
        self.lane.on_head(h.n)
        self.auditor.on_head(h.n, h.base_fee)

    def _on_log(self, lg: dict) -> None:
        """Один лог — один потребитель по адресу. Аудитор снимает состояние цели ДО того, как книга применит лог."""
        a = lg.get("address", "").lower()
        if a in self.feeds.by_agg:
            r = self.feeds.on_log(lg)
            if r is not None:
                self.auditor.on_round(r)
                if r.kind == "round":
                    self.lane.on_round(r.agg, r.round_id, r.answer)     # G11: планы на answer(R+1)
        elif a == self.morpho.morpho:
            pre = self.auditor.morpho_pre(lg)
            ev = self.morpho.apply_log(lg)
            if ev and ev["ev"] == "Liquidate":
                self.auditor.on_liq("morpho", ev, pre)
        else:
            ev = self.moonwell.apply_log(lg)
            if ev and ev["ev"] == "LiquidateBorrow":
                self.auditor.on_liq("moonwell", ev, self.auditor.moonwell_pre(ev["borrower"]))

    # ── книги (фаза 2) ─────────────────────────────────────────────────────────────────────────────
    async def _markets_and_feeds(self, block: int) -> None:
        """Новые рынки → их фиды → агрегаторы → адреса подписки на логи."""
        n = await self.morpho.load_markets(block) + await self.moonwell.load_markets(block)
        new = self.feeds.want(self.morpho.feed_proxies() | self.moonwell.feed_proxies())
        if n or new or not self.feeds.by_proxy:
            await self.feeds.resolve(block)
            bad = [f.desc or f.proxy[:10] for f in self.feeds.by_proxy.values() if f.layout_ok is False]
            if bad:
                self.j("feed_layout_bad", feeds=bad)
        mw = self.moonwell.log_addresses() if self.mw_accounts else []
        self.feed.set_addresses([self.morpho.morpho, *mw, *self.feeds.aggregators()])

    async def books_start(self, light: bool = False) -> dict:
        """Тёплый старт: снимок → рынки и фиды → состояние; холодный — посев (Moonwell из файла, Morpho из индексатора).
        light (--smoke) — без посева из сети и без дочитки."""
        r = await self.read.block_number()
        if not r.ok:
            raise SystemExit(f"голова не прочитана: {r.error[:160]}")
        block = r.value - 2                             # на блок-другой позади: бесключевые узлы отстают
        snap = snapshot.load(self.snap_path)
        src, snap_block = "снимок", 0
        if snap:
            self.morpho.load(snap.get("morpho", {}))
            self.auditor.load(snap.get("audit", {}))  # разлоки: класс смотрит на 150 блоков до блока снимка
            if self.mw_accounts:
                if not snap.get("moonwell"):            # снимок писался при moonwell_off — книги Moonwell в нём нет
                    self.j("book_gap", snap_block=0, head=block, blocks=block, why="moonwell_empty_after_flag")
                self.moonwell.load(snap.get("moonwell", {}))
            snap_block = int(snap.get("block", 0))
        else:
            src = "посев"
            seed = snapshot.load(self.cfg.root / "networks" / self.cfg.chain.name / "moonwell_seed.json.gz")
            if self.mw_accounts:
                self.moonwell.load(seed or {})
            if not light:
                try:
                    self.morpho.add(await census.fetch(self.cfg.chain.id))
                except Exception as e:                  # noqa: BLE001 — индексатор недоверенный: книгу наполнят события
                    self.j("census_error", err=f"{type(e).__name__}: {e}"[:200])
        await self._markets_and_feeds(block)
        await asyncio.gather(self.morpho.tick(block), self.moonwell.tick(block))
        self.auditor.reprice()
        self.book_ok_at = time.time()
        gap = block - snap_block if snap_block else 0
        self.feed.start_from(block)                     # события после block дочитает поток (и те, что до старта WS)
        if snap_block and not light:
            if gap > self.cfg.books.backfill_max_blocks:
                self.j("book_gap", snap_block=snap_block, head=block, blocks=gap)
            else:
                done = await self.feed.backfill(snap_block + 1, block)
                self.j("backfill", frm=snap_block + 1, upto=block, done=done)
                if done != block:                       # кусок не прочитан: поток продолжит с него и покажет дыру
                    self.feed.start_from(done if done is not None else snap_block)
        return {"src": src, "block": block, "gap_blocks": gap, "morpho": self.morpho.summary(),
                "moonwell": self.moonwell.summary(), "feeds": self.feeds.summary()}

    async def books_loop(self) -> None:
        b = self.cfg.books
        t_tick = t_snap = t_feeds = t_census = time.time()
        t_dex = t_stale = 0.0
        while True:
            await asyncio.sleep(b.refresh_s)
            if self.feed.head is None:
                continue
            block, now = self.feed.head.n - 2, time.time()
            try:
                if self.morpho.new_markets or now - t_feeds >= b.feeds_resolve_s:
                    if now - t_feeds >= b.feeds_resolve_s:
                        t_feeds = now
                        self.morpho.retry_bad()
                        await self.moonwell.load_markets(block)
                        await self.feeds.resolve(block)
                    await self._markets_and_feeds(block)
                tick = now - t_tick >= b.tick_s
                keys = self.morpho.verify_batch(b.verify_per_tick if tick else 0)[:b.refresh_max]
                accs = self.moonwell.verify_batch(b.verify_per_tick // 10 if tick else 0)[:b.refresh_max // 10] \
                    if self.mw_accounts else []
                await asyncio.gather(self.morpho.refresh(keys, block), self.moonwell.refresh(accs, block))
                if tick:
                    t_tick = now
                    await asyncio.gather(self.morpho.tick(block), self.moonwell.tick(block))
                    self.auditor.reprice()
                    self.book_ok_at = time.time()
                if now - t_dex >= self.cfg.dex.refresh_s:
                    t_dex = now
                    await self.pools.load_static(block)   # повтор для пулов, не прочитанных раньше
                    await self.pools.refresh(block)
                    await self.pools.refresh_ticks(block)
                if now - t_snap >= b.snapshot_s:
                    t_snap = now                        # блок снимка — до которого логи дочитаны полностью
                    snap_block = min(self.morpho.block, *([self.moonwell.block] if self.mw_accounts else []),
                                     self.feed.cursor or block)
                    await asyncio.to_thread(snapshot.save, self.snap_path, {
                        "block": snap_block, "morpho": self.morpho.dump(), "audit": self.auditor.dump(),
                        # moonwell_off: книгу Moonwell не пишем (блок её тика ≠ блок логов) — при снятии флага
                        # seed_books начнёт с файла посева v1 и дочитает всё
                        "moonwell": self.moonwell.dump() if self.mw_accounts else {}})
                if now - t_census >= b.census_h * 3600:
                    t_census = now
                    try:
                        self.j("census", added=self.morpho.add(await census.fetch(self.cfg.chain.id)))
                    except Exception as e:              # noqa: BLE001 — индексатор недоверенный
                        self.j("census_error", err=f"{type(e).__name__}: {e}"[:200])
            except (MulticallError, rpc.RpcError) as e:    # сбой узлов — не вердикт: повтор следующим проходом
                self.book_errors += 1
                self.j("book_error", err=str(e)[:200])
            if time.time() - self.book_ok_at > b.stale_alarm_s and time.time() - t_stale > 60:
                t_stale = time.time()
                self.j("book_stale", age_s=round(time.time() - self.book_ok_at), errors=self.book_errors)

    # ── TG-команды ─────────────────────────────────────────────────────────────────────────────────
    def commands(self) -> dict:
        """{команда: (описание, функция(args) → текст, опасная)} — порядок = меню TG."""
        day = lambda: (self.feed.head.n if self.feed.head else 0) - self.clock.blocks(86400)   # noqa: E731

        def status(_a: str) -> str:
            h, ln = self.feed.head, self.lane.summary()
            return (f"⚙️ {self.cfg.tag} [{self.cfg.mode}]{'  ⏸ ' + p if (p := self.control.paused()) else ''}\n"
                    f"аптайм {(time.time() - self.t_start) / 3600:.1f} ч, голова {h.n if h else '—'}\n"
                    f"кошельков {len(self.fleet)}, стоят {ln['standing']}, легло {ln['landed']}\n"
                    f"Morpho: рынков {len(self.morpho.markets)}, позиций {len(self.morpho.pos)}, блок {self.morpho.block}\n"
                    f"Moonwell: рынков {len(self.moonwell.markets)}, заёмщиков {len(self.moonwell.accounts)}"
                    f"{'' if self.mw_accounts else ' (счета выкл до сессии 11)'}\n"
                    f"аудит: {self.auditor.summary()}\nошибок книг {self.book_errors} — /book, раунды — /rounds")

        def pause(a: str) -> str:
            mins = float(a) if a.replace(".", "", 1).isdigit() else 60.0
            self.control.pause(mins, "пауза из TG")
            self.j("pause", minutes=mins)
            return f"⏸ пауза {mins:g} мин: новых постановок нет, стоящие tx истекут сами за ≤15 с. Снять — /resume"

        def resume(_a: str) -> str:
            self.control.resume()
            self.j("resume")
            return "▶️ пауза снята" + (f" (но лежит {p})" if (p := self.control.paused()) else "")

        def book(_a: str) -> str:
            return (f"📒 Morpho {self.morpho.summary()}\nMoonwell {self.moonwell.summary()}\n"
                    f"фиды {self.feeds.summary()}\nпулы {self.pools.stats}")

        async def rounds(_a: str) -> str:
            cov = await audit_store.coverage(self.store, day())
            return f"🧾 покрытие за сутки: {cov or 'ликвидаций нет'}\n" + await audit_store.report(self.store, day())

        return {"status": ("состояние движка", status, False), "pause": ("пауза [минут, по умолчанию 60]", pause, False),
                "resume": ("снять паузу", resume, False), "book": ("книги, фиды, пулы", book, False),
                "rounds": ("аудит раундов за сутки", rounds, False)}

    # ── старт ──────────────────────────────────────────────────────────────────────────────────────
    async def preflight(self) -> dict:
        """Окружение и сеть: coincurve, chainId горячего и холодного пулов, якорь времени, кошельки."""
        out: dict = {"backend": require_coincurve(), "mode": self.cfg.mode}
        for pool in (self.hot, self.read):
            r = await pool.chain_id()
            if not r.ok or r.value != self.cfg.chain.id:
                raise SystemExit(f"пул {pool.name}: chainId {r.value if r.ok else r.error[:120]} ≠ {self.cfg.chain.id}")
        b = await self.read.get_block("latest")
        if not b.ok:
            raise SystemExit(f"последний блок не прочитан: {b.error[:160]}")
        h = parse_head(b.value, "http")
        obs = self.clock.observe(h.n, h.ms) if h.exact else None
        self.gas.on_head(h.base_fee)
        out.update(head=h.n, head_exact_ms=h.exact, clock_drift_ms=obs.drift_ms if obs else None,
                   base_gwei=round(h.base_fee / 1e9, 4))
        errs = await self.fleet.refresh(self.hot)
        out.update(wallets=self.fleet.summary(), wallet_errors=errs)
        if self.fleet.wallets:
            out["sign_p50_ms"] = round(next(iter(self.fleet.wallets.values())).signer.bench(100), 3)
        return out

    async def heartbeat_loop(self) -> None:
        last_tg = time.time()
        while True:
            await asyncio.sleep(self.cfg.ops.heartbeat_s)
            rec = self.j("heartbeat", uptime_h=round((time.time() - self.t_start) / 3600, 2),
                         head=self.feed.head.n if self.feed.head else None, feed={k: v for k, v in
                         self.feed.stats.items()}, lane=self.lane.summary(), vt_send=self.sender.stats,
                         fleet=self.fleet.summary(), lag_ms_max=self.watchdog.take_lag(),
                         rpc={"|".join(k): v for k, v in rpc.counts(reset=True).items()},
                         probe_threshold=self.probe.threshold_wei, paused=self.control.paused(),
                         morpho=self.morpho.summary(), moonwell=self.moonwell.summary(), feeds=self.feeds.summary(),
                         pools=self.pools.stats, audit=self.auditor.summary(), book_errors=self.book_errors)
            if time.time() - last_tg >= self.cfg.ops.tg_heartbeat_h * 3600:
                last_tg = time.time()
                self.tg.send(f"💓 {tr_time()} голова {rec['head']}, стоят {rec['lane']['standing']}, "
                             f"легло {rec['lane']['landed']}, пауза: {rec['paused'] or 'нет'}")

    async def refresh_loop(self) -> None:
        """Раз в минуту: балансы и nonce флота; якорь времени по HTTP-заголовку (если WS не даёт timestampMs)."""
        while True:
            await asyncio.sleep(60)
            await self.fleet.refresh(self.hot)
            b = await self.read.get_block("latest")
            if b.ok:
                h = parse_head(b.value, "http")
                if h.exact and not (self.feed.head and self.feed.head.exact):
                    obs = self.clock.observe(h.n, h.ms)
                    if obs.alarm:
                        self.j("clock_alarm", n=h.n, drift_ms=obs.drift_ms, src="http")

    async def run(self) -> None:
        pre = await self.preflight()
        self.j("start", **pre)
        self.watchdog.start_thread()
        loop = asyncio.get_running_loop()
        pulse = loop.create_task(self.watchdog.pulse(), name="pulse")     # сторож жив и во время посева книг
        self.j("books", **await self.books_start())
        tasks = [*self.feed.tasks(), pulse, loop.create_task(self.heartbeat_loop(), name="heartbeat"),
                 loop.create_task(self.refresh_loop(), name="refresh"), loop.create_task(self.tg.run(), name="tg"),
                 loop.create_task(self.books_loop(), name="books"), loop.create_task(self.bot.run(), name="tg_bot")]
        if self.cfg.probe.enabled:
            tasks.append(loop.create_task(self.probe.run(), name="vpool_probe"))
        self.tg.send(f"🟢 старт {tr_time()} режим {self.cfg.mode}, голова {pre['head']}, кошельков {len(self.fleet)}")
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
        for t in done:
            if t.exception():
                self.j("task_died", task=t.get_name(), err=repr(t.exception())[:300])
                await self.tg.send_now(f"🛑 задача {t.get_name()} упала: {t.exception()!r}"[:400])
                raise SystemExit(3)

    async def smoke(self) -> dict:
        pre = await self.preflight()
        pre["books"] = await self.books_start(light=True)
        tasks = self.feed.tasks()
        try:
            h = await self.feed.wait_head(10)
            await asyncio.sleep(2)
            pre.update(ws_head=h.n, ws_src=h.src, heads_2s=self.feed.stats["heads"], feed=self.feed.stats)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return pre

    async def close(self) -> None:
        await asyncio.gather(self.read.close(), self.hot.close(), self.logs.close(), self.sender.close(),
                             self.tg.close(), self.store.close(), return_exceptions=True)
        self.journal.close()


async def _main(args: argparse.Namespace) -> int:
    cfg = cfgmod.load(args.network, args.env, keyed=True)
    eng = Engine(cfg, echo=args.smoke)
    try:
        if args.smoke:
            res = await eng.smoke()
            print({k: v for k, v in res.items() if k != "wallets"}, flush=True)
            for w in res.get("wallets", []):
                print(w, flush=True)
            return 0
        await eng.run()
        return 0
    finally:
        await eng.close()


def main() -> None:
    ap = argparse.ArgumentParser(description="le2 — ликвидационный движок Base")
    ap.add_argument("--network", default="base")
    ap.add_argument("--env", default=None, help="путь к .env (по умолчанию le2/.env)")
    ap.add_argument("--smoke", action="store_true")
    sys.exit(asyncio.run(_main(ap.parse_args())))


if __name__ == "__main__":
    main()
