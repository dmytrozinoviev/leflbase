"""Общее ядро процесса le2 (3а п.1, 16.12): журнал и TG-тревоги, пулы RPC, время блока, газ, поток голов и логов,
сторож, heartbeat, книга Morpho с фидами (тёплый старт со снимка, тик, сверка, снимок, census), запуск задач.

Процессы (план сессий §3) — подклассы: `engines/observer.py` (все книги, аудитор, TG-команды; tx не шлёт) и
`engines/morpho.py` (горячий: книга Morpho по рынкам с Dual, пулы маршрутов, кошельки, стоящие validity tx).
Подкласс добавляет своё через крючки `_x_*` (по умолчанию — ничего). Общий у процессов только `data/STOP`.
"""
from __future__ import annotations

import asyncio
import gc
import time

from chain import rpc
from chain.base_time import BaseClock
from chain.feed import Feed, Head, parse_head
from chain.gas import Gas
from chain.multicall import MulticallError
from chain.signer import require_coincurve
from ops import config as cfgmod
from ops import snapshot
from ops.control import Control, Watchdog
from ops.journal import Journal
from ops.tg import TG, tr_time
from oracle.aggregators import Feeds
from protocols.morpho import census
from protocols.morpho.book import MorphoBook

# События журнала, которые уходят в TG — с тем, что делать (правило владельца: пуш без действия не нужен).
ALERTS = {
    "vt_revert": "выстрел откатился, газ по ставке заплачен. oog=true — газ пула выше модели (GasHop, поправка пула); "
                 "иначе ProfitTooLow/healthy — /pause до разбора квитанции (cast run <hash>)",
    "m1_quarantine": "откат M1: причина в карантине (пулы маршрута — вон из маршрутов, рынок — не ставится) до разбора. "
                     "Разобрать квитанцию (cast run <hash>); снять — удалить data/morpho/QUARANTINE.json (движок "
                     "перечитает за минуту)",
    "m1_not_operator": "кошелёк m1 не оператор Lite V3 — полоса снята (иначе откат NotOperator с газом): setOperator с "
                       "owner — полоса вернётся сама (проверка раз в минуту)",
    "m1_operator_unread": "оператор Lite V3 у кошелька m1 не прочитан на старте — полоса снята до чтения (повтор раз в "
                          "минуту, вернётся сама); если держится — проверить узлы hot",
    "m1_pause": "второй откат M1 за сутки — пауза (data/PAUSE): новых постановок нет. Разобрать оба отката; снять — /resume",
    "vt_foreign_nonce": "кошелёк снят с работы: nonce съела чужая tx. Проверить, кто слал с ключа; вернуть — рестарт",
    "vt_settle_stuck": "счётчик nonce на блоке ub не читается 10 с: проверить узлы горячего пула (heartbeat rpc)",
    "feed_bad_chain": "WS-узел отдаёт чужую цепь: убрать его из ws_heads/ws_logs в network.toml",
    "clock_alarm": "ритм блоков Base не 200 мс: хардфорк? сверить base_time с цепью до любых выстрелов",
    "vt_tick_error": "исключение в исполнителе: смотреть журнал, стоящие tx истекут сами",
    "task_died": "задача процесса упала, процесс выходит: systemd перезапустит; смотреть journalctl",
    "audit_missed": "на цепи ликвидирован заёмщик, которого не было в книге: смотреть /book (посев, дочитка, drift)",
    "book_stale": "книги не обновляются: смотреть heartbeat rpc (холодный пул) и book_error в журнале",
    "book_gap": "снимок книг старше предела дочитки: Morpho сразу досеяна из census (census_error в журнале — "
                "рестарт процесса); Moonwell (наблюдатель) — `python -m tools.seed_books`, затем рестарт le2-base",
    "feed_layout_bad": "раскладка слотов агрегатора не совпала с цепью: условные tx по этому фиду ставить нельзя",
    "feed_gap": "дыра в логах: новые заёмщики за это время могли не попасть в книгу — ждать сверку census (сутки) или "
                "рестарт процесса с удалённым его снимком (data/book.json.gz — наблюдатель, data/morpho/ — движок): "
                "старт без снимка сеет Morpho из census",
}
ALERT_EACH = {"vt_revert", "m1_quarantine", "m1_pause"}               # каждый откат — в TG (деньги; ревью 17.12), без окна 5 мин
ALERT_EVERY_S = 300.0                   # одна и та же тревога — не чаще раза в 5 мин


class Core:
    def __init__(self, cfg: cfgmod.Config, echo: bool = False, sub: str = ""):
        """sub — подкаталог данных и метка TG процесса («» — корень data/, как у наблюдателя до разрезки)."""
        self.cfg = c = cfg
        rpc.RATE_COOLDOWN_S = c.rpc.rate_cooldown_s
        self.data = c.data_dir / sub if sub else c.data_dir
        self.journal = Journal(self.data / "journal", echo=echo)
        self.tg = TG(c.tg_token, c.tg_chat, prefix="".join(f"[{x}] " for x in (c.server, c.tag, sub) if x))
        self._alert_at: dict[str, float] = {}
        self.read = rpc.Pool(c.read_urls, "read", c.rpc.timeout_s, spread=True, reserve=c.rpc_keyed)
        self.logs = rpc.Pool(c.rpc.logs, "logs", c.rpc.timeout_s, spread=True)
        self.clock = BaseClock(c.chain.denim_block, c.chain.denim_block, c.chain.denim_ms, c.chain.block_ms)
        self.gas = Gas(self.read, c.chain.gas_oracle)
        self.control = Control(c.data_dir / "STOP")     # общий для всех процессов
        self.feed = Feed(chain_id=c.chain.id, ws_heads=c.rpc.ws_heads, ws_logs=c.rpc.ws_logs, read=self.read,
                         logs=self.logs, clock=self.clock, logs_limits=c.rpc.logs_limits,
                         reconcile_blocks=c.rpc.logs_reconcile_blocks, max_head_jump=c.rpc.max_head_jump,
                         ws_pause_s=c.rpc.ws_pause_s, http_heads_s=c.rpc.http_heads_s, log=self.j)
        self.feed.on_head(self._on_head)
        self.feed.on_log(self._on_log)
        self.watchdog = Watchdog(c.ops.watchdog_stall_s, on_fire=lambda why: self.j("watchdog", why=why),
                                 on_slow=lambda ms, where: self.j("loop_lag", ms=round(ms), where=where))
        self.t_start = time.time()
        self.feeds = Feeds(self.read, c.chain.multicall3)
        self.morpho = MorphoBook(self.read, c.chain.multicall3, c.morpho.address)
        self.snap_path = self.data / "book.json.gz"
        self.book_ok_at = 0.0                           # когда книги последний раз обновились целиком
        self.book_errors = 0

    def j(self, kind: str, /, **fields) -> dict:
        """Запись в журнал; тревожные события — ещё и в TG (не чаще ALERT_EVERY_S на вид)."""
        rec = self.journal.write(kind, **fields)
        todo = ALERTS.get(kind)
        if todo and (kind in ALERT_EACH or time.time() - self._alert_at.get(kind, 0.0) >= ALERT_EVERY_S):
            self._alert_at[kind] = time.time()
            brief = ", ".join(f"{k}={v}" for k, v in fields.items() if k not in ("hashes",))[:300]
            self.tg.send(f"⚠️ {tr_time()} {kind}: {brief}\nЧто делать: {todo}")
        return rec

    # ── крючки подкласса ───────────────────────────────────────────────────────────────────────────
    def _on_head(self, h: Head) -> None:
        self.gas.on_head(h.base_fee)

    def _on_log(self, lg: dict) -> None:
        raise NotImplementedError

    def _x_snapshot_load(self, snap: dict, head: int) -> None: ...
    def _x_seed(self) -> None: ...
    async def _x_load_markets(self, block: int, hourly: bool) -> int: return 0
    def _x_proxies(self) -> set[str]: return set()
    async def _x_after_resolve(self) -> None: ...
    def _x_pools(self) -> list: return []
    def _x_log_addresses(self) -> list[str]: return []
    def _x_no_backfill(self) -> set[str]: return set()
    def _x_refresh(self, tick: bool, block: int) -> list: return []
    def _x_tick(self, block: int) -> list: return []
    def _x_after_tick(self) -> None: ...
    async def _x_loop(self, block: int, now: float) -> None: ...
    def _x_snapshot(self) -> tuple[list[int], dict]: return [], {}
    def _x_summary(self) -> dict: return {}
    def _x_heartbeat(self) -> dict: return {}
    def _x_heartbeat_line(self, rec: dict) -> str: return ""
    async def _x_minute(self) -> None: ...
    async def _x_preflight(self, out: dict) -> None: ...
    def _x_tasks(self, loop: asyncio.AbstractEventLoop) -> list: return []
    def _x_start_line(self) -> str: return ""
    def _x_closables(self) -> list: return []

    # ── книги ──────────────────────────────────────────────────────────────────────────────────────
    def _aggregators(self) -> list[str]:
        """Агрегаторы фидов, которые читают книги процесса (не все, что видел реестр: у движка книга уже)."""
        return sorted({f.agg for px in self.morpho.feed_proxies() | self._x_proxies()
                       if (f := self.feeds.by_proxy.get(px)) is not None and f.agg})

    async def _markets_and_feeds(self, block: int, force: bool = False) -> None:
        """Новые рынки → их фиды → агрегаторы → адреса подписки на логи."""
        n = await self.morpho.load_markets(block) + await self._x_load_markets(block, force)
        new = self.feeds.want(self.morpho.feed_proxies() | self._x_proxies())
        if force or n or new or not self.feeds.by_proxy:
            await self.feeds.resolve(block)
            bad = [f.desc or f.proxy[:10] for f in self.feeds.by_proxy.values() if f.layout_ok is False]
            if bad:
                self.j("feed_layout_bad", feeds=bad)
            await self._x_after_resolve()
        self.feed.set_addresses([self.morpho.morpho, *self._x_log_addresses(), *self._aggregators()])

    async def _tick(self, block: int) -> None:
        await asyncio.gather(self.morpho.tick(block), *self._x_tick(block))
        self._x_after_tick()
        self.book_ok_at = time.time()

    async def books_start(self, light: bool = False) -> dict:
        """Тёплый старт: снимок → рынки и фиды → состояние; холодный — посев (Morpho из индексатора).
        light (--smoke) — без посева из сети и без дочитки."""
        r = await self.read.block_number()
        if not r.ok:
            raise SystemExit(f"голова не прочитана: {r.error[:160]}")
        block = r.value - 2                             # на блок-другой позади: бесключевые узлы отстают
        snap = snapshot.load(self.snap_path)
        src, snap_block = "снимок", 0
        if snap:
            self.morpho.load(snap.get("morpho", {}))
            self._x_snapshot_load(snap, block)
            snap_block = int(snap.get("block", 0))
        else:
            src = "посев"
            self._x_seed()
            if not light:
                try:
                    self.morpho.add(await census.fetch(self.cfg.chain.id))
                except Exception as e:                  # noqa: BLE001 — индексатор недоверенный: книгу наполнят события
                    self.j("census_error", err=f"{type(e).__name__}: {e}"[:200])
        await self._markets_and_feeds(block)
        await self._tick(block)
        gap = block - snap_block if snap_block else 0
        self.feed.start_from(block)                     # события после block дочитает поток (и те, что до старта WS)
        if snap_block and not light:
            if gap > self.cfg.books.backfill_max_blocks:
                self.j("book_gap", snap_block=snap_block, head=block, blocks=gap)
                await self.census("book_gap")           # позиции, открытые за простой, — сразу, не через сутки
            else:
                skip = self._x_no_backfill()            # адреса, история которых не нужна (живые пулы)
                addrs = [a for a in self.feed.addresses if a not in skip]
                done = await self.feed.backfill(snap_block + 1, block, addrs) if addrs else block
                self.j("backfill", frm=snap_block + 1, upto=block, done=done)
                if done != block:                       # кусок не прочитан: поток продолжит с него и покажет дыру
                    self.feed.start_from(done if done is not None else snap_block)
        return {"src": src, "block": block, "gap_blocks": gap, "morpho": self.morpho.summary(),
                **self._x_summary(), "feeds": self.feeds.summary()}

    async def books_loop(self) -> None:
        b = self.cfg.books
        t_tick = t_snap = t_feeds = t_census = time.time()
        t_stale = 0.0
        while True:
            await asyncio.sleep(b.refresh_s)
            if self.feed.head is None:
                continue
            block, now = self.feed.head.n - 2, time.time()
            try:
                hourly = now - t_feeds >= b.feeds_resolve_s
                if self.morpho.new_markets or hourly:
                    if hourly:
                        t_feeds = now
                        self.morpho.retry_bad()
                    await self._markets_and_feeds(block, force=hourly)
                tick = now - t_tick >= b.tick_s
                keys = self.morpho.verify_batch(b.verify_per_tick if tick else 0)[:b.refresh_max]
                await asyncio.gather(self.morpho.refresh(keys, block), *self._x_refresh(tick, block))
                if tick:
                    t_tick = now
                    await self._tick(block)
                await self._x_loop(block, now)
                if now - t_snap >= b.snapshot_s:
                    t_snap = now                        # блок снимка — до которого логи дочитаны полностью
                    blocks, extra = self._x_snapshot()
                    snap_block = min(self.morpho.block, *blocks, self.feed.cursor or block)
                    await asyncio.to_thread(snapshot.save, self.snap_path,
                                            {"block": snap_block, "morpho": self.morpho.dump(), **extra})
                if now - t_census >= b.census_h * 3600:
                    t_census = now
                    await self.census("daily")
            except (MulticallError, rpc.RpcError) as e:    # сбой узлов — не вердикт: повтор следующим проходом
                self.book_errors += 1
                self.j("book_error", err=str(e)[:200])
            if time.time() - self.book_ok_at > b.stale_alarm_s and time.time() - t_stale > 60:
                t_stale = time.time()
                self.j("book_stale", age_s=round(time.time() - self.book_ok_at), errors=self.book_errors)

    async def census(self, why: str) -> int:
        """Сверка позиций Morpho с индексатором (недоверенный: ошибка — в журнал, книгу наполнят события)."""
        try:
            n = self.morpho.add(await census.fetch(self.cfg.chain.id))
        except Exception as e:                          # noqa: BLE001
            self.j("census_error", why=why, err=f"{type(e).__name__}: {e}"[:200])
            return 0
        self.j("census", why=why, added=n)
        return n

    # ── служебные циклы ────────────────────────────────────────────────────────────────────────────
    async def heartbeat_loop(self) -> None:
        last_tg = time.time()
        while True:
            await asyncio.sleep(self.cfg.ops.heartbeat_s)
            rec = self.j("heartbeat", uptime_h=round((time.time() - self.t_start) / 3600, 2),
                         head=self.feed.head.n if self.feed.head else None, feed=dict(self.feed.stats),
                         lag_ms_max=self.watchdog.take_lag(),
                         rpc={"|".join(k): v for k, v in rpc.counts(reset=True).items()},
                         paused=self.control.paused(), morpho=self.morpho.summary(), feeds=self.feeds.summary(),
                         book_errors=self.book_errors, **self._x_heartbeat())
            if time.time() - last_tg >= self.cfg.ops.tg_heartbeat_h * 3600:
                last_tg = time.time()
                self.tg.send(f"💓 {tr_time()} голова {rec['head']}{self._x_heartbeat_line(rec)}, "
                             f"пауза: {rec['paused'] or 'нет'}")

    async def refresh_loop(self) -> None:
        """Раз в минуту: крючок процесса (балансы флота); якорь времени по HTTP-заголовку (если WS не даёт timestampMs)."""
        while True:
            await asyncio.sleep(60)
            await self._x_minute()
            b = await self.read.get_block("latest")
            if b.ok:
                h = parse_head(b.value, "http")
                if h.exact and not (self.feed.head and self.feed.head.exact):
                    obs = self.clock.observe(h.n, h.ms)
                    if obs.alarm:
                        self.j("clock_alarm", n=h.n, drift_ms=obs.drift_ms, src="http")

    # ── старт ──────────────────────────────────────────────────────────────────────────────────────
    async def preflight(self) -> dict:
        """Окружение и сеть: coincurve, chainId холодного пула (и горячего — крючок), якорь времени; крючок — кошельки."""
        out: dict = {"backend": require_coincurve(), "mode": self.cfg.mode}
        for pool in (*self._x_pools(), self.read):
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
        await self._x_preflight(out)
        return out

    async def run(self) -> None:
        pre = await self.preflight()
        self.j("start", **pre)
        self.watchdog.start_thread()
        loop = asyncio.get_running_loop()
        pulse = loop.create_task(self.watchdog.pulse(), name="pulse")     # сторож жив и во время посева книг
        self.j("books", **await self.books_start())
        gc.collect()
        gc.freeze()                                     # книга после посева — в постоянное поколение: полная сборка
        #                                                 не обходит 58k позиций (17.12: остановки цикла ≈240 мс — gc?)
        tasks = [*self.feed.tasks(), pulse, loop.create_task(self.heartbeat_loop(), name="heartbeat"),
                 loop.create_task(self.refresh_loop(), name="refresh"), loop.create_task(self.tg.run(), name="tg"),
                 loop.create_task(self.books_loop(), name="books"), *self._x_tasks(loop)]
        self.tg.send(f"🟢 старт {tr_time()} режим {self.cfg.mode}, голова {pre['head']}{self._x_start_line()}")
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
        await asyncio.gather(self.read.close(), self.logs.close(), self.tg.close(),
                             *(x.close() for x in self._x_closables()), return_exceptions=True)
        self.journal.close()
