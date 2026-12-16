"""Движок Morpho E1 (план сессий §3, разрезка 3а 16.12): горячий процесс — книга Morpho только по рынкам с фидом Dual
(решение владельца 16.12: аудит и покрытие — у наблюдателя), их фиды (Dual и вторые множители цены для (а)), пулы
маршрутов, флот EOA, исполнитель стоящих validity tx, проба порога пула. Данные — data/morpho/ (журнал, снимок);
пауза — общие data/STOP и data/PAUSE. Поставщики плана (M1) подключаются к `lane` — сессия 6.

Состав книги: рынок отсекается, когда все его фиды распознаны (`Feeds.resolve`) и Dual среди них нет. Рынок держат:
фид, который реестр ещё не распознал (сбой RPC при классификации), и фид, бывший Dual хоть раз за жизнь процесса
(пустой ответ aggregator() в одной пачке — не повод выбросить рынок). Отсечённые пересматриваются на каждом resolve
(часовом): фид перевели на Dual → рынок обратно, позиции — census сразу.

Кошельки: на старте движок берёт flock на data/<процесс>/LOCK (второй экземпляр того же процесса, в т.ч. vt_probe при
запущенном le2-morpho, не стартует), пишет свои адреса в data/<процесс>/WALLETS и отказывается стартовать, если их держит
другой живой процесс (его LOCK занят) — один кошелёк = один исполнитель (nonce). Наблюдатель ключей не держит.
"""
from __future__ import annotations

import asyncio
import fcntl
import os

from chain import rpc
from chain.feed import Head
from dex.pools import Pools
from engines.core import Core
from exec.validity import ValiditySender
from exec.vpool_probe import VpoolProbe
from exec.vt_lane import VtLane
from exec.wallet_fleet import WalletFleet
from ops import config as cfgmod
from protocols.morpho.book import Market

SUB = "morpho"


class MorphoEngine(Core):
    def __init__(self, cfg: cfgmod.Config, echo: bool = False):
        super().__init__(cfg, echo, sub=SUB)
        c = cfg
        self.hot = rpc.Pool(c.hot_urls, "hot", c.rpc.timeout_s)
        self.fleet = WalletFleet(c.keys, c.fleet.wallets, c.chain.id)
        self.sender = ValiditySender(c.rpc.sequencer, c.rpc.vt_fallback, c.vt.hedge_ms, c.vt.send_timeout_s)
        self.lane = VtLane(fleet=self.fleet, sender=self.sender, clock=self.clock, gas=self.gas, pool=self.hot,
                           window_blocks=c.vt.window_blocks, basefee_mult=c.vt.basefee_mult,
                           replace_bump=c.vt.replace_bump, reserve_pct=c.vt.reserve_pct,
                           nonce_poll_blocks=c.vt.nonce_poll_blocks, journal=self.j, mode=c.mode,
                           paused=self.control.paused, tip_floor_wei=int(c.vt.tip_floor_gwei * 10**9),
                           max_fee_floor_wei=int(c.vt.max_fee_floor_gwei * 10**9),
                           live_tip_floor=lambda: self.probe.threshold_wei)
        self.probe = VpoolProbe(self.lane, self.clock, tip_gwei=c.probe.tip_gwei, max_tip_gwei=c.probe.max_tip_gwei,
                                lead_blocks=c.probe.lead_blocks, interval_s=c.probe.interval_s, journal=self.j)
        self.pools = Pools.from_file(self.read, c.chain.multicall3, c.root / "networks" / c.chain.name / "pools.json",
                                     window_ticks=c.dex.window_ticks)
        self.pools.live = True                          # G1: пулы маршрутов — по событиям потока логов
        self.pools.stream_ok = self._stream_ok
        self.feed.on_gap(lambda frm, upto: self.pools.invalidate())   # события пулов за дыру потеряны
        self.t_dex = 0.0
        self.was_dual: set[str] = set()                 # прокси, бывшие Dual: рынок с ними не отсекается
        self._lock: int | None = None

    def claim_wallets(self) -> None:
        """Один кошелёк — один процесс-исполнитель: свои адреса → data/<процесс>/WALLETS; чужие файлы — сверка."""
        mine = {w.address.lower() for w in self.fleet.wallets.values()}
        self.data.mkdir(parents=True, exist_ok=True)
        if self._lock is None:
            fd = os.open(self.data / "LOCK", os.O_RDWR | os.O_CREAT, 0o644)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                raise SystemExit(f"процесс {self.data.name} уже запущен ({self.data / 'LOCK'} занят): второй "
                                 f"исполнитель тех же кошельков запрещён — остановите le2-{self.data.name}") from None
            self._lock = fd
        for f in self.cfg.data_dir.glob("*/WALLETS"):
            if f.parent == self.data or not _held(f.parent / "LOCK"):
                continue                                # свой файл или процесс остановлен
            other = set(f.read_text().split())
            if mine & other:
                os.close(self._lock)
                self._lock = None
                raise SystemExit(f"кошельки {sorted(mine & other)} заняты процессом {f.parent.name} ({f}): "
                                 f"разведите LE2_KEY_* по процессам")
        tmp = self.data / "WALLETS.tmp"
        tmp.write_text("\n".join(sorted(mine)))
        os.replace(tmp, self.data / "WALLETS")

    def _stream_ok(self) -> bool:
        h, cur = self.feed.head, self.feed.cursor
        return h is not None and cur is not None and h.n - cur <= self.cfg.dex.live_lag_blocks

    def route_pairs(self) -> set[tuple[str, str]]:
        """Пары маршрутов рынков книги: залог → долг напрямую и через магистральные токены."""
        mids = [x.lower() for x in self.cfg.dex.mids]
        out: set[tuple[str, str]] = set()
        for m in self.morpho.markets.values():
            out.add((m.coll, m.loan))
            out |= {(m.coll, x) for x in mids if x != m.coll} | {(x, m.loan) for x in mids if x != m.loan}
        return out

    def keep(self, m: Market) -> bool:
        """Рынок остаётся в книге движка: есть фид Dual (сейчас или раньше), или не все фиды ещё распознаны."""
        for px, _e in m.feeds:
            f = self.feeds.by_proxy.get(px)
            if f is None or px in self.was_dual or (f.agg and f.kind == "other" and f.layout_ok is None):
                return True
        return False

    def _on_head(self, h: Head) -> None:
        super()._on_head(h)
        self.lane.on_head(h.n)

    def _on_log(self, lg: dict) -> None:
        a = lg.get("address", "").lower()
        if a in self.feeds.by_agg:
            r = self.feeds.on_log(lg)
            if r is not None and r.kind == "round":
                self.lane.on_round(r.agg, r.round_id, r.answer)         # G11: планы на answer(R+1)
        elif a == self.morpho.morpho:
            self.morpho.apply_log(lg)
        elif a in self.pools.tracked:
            self.pools.apply_log(lg)

    # ── крючки ядра ────────────────────────────────────────────────────────────────────────────────
    async def _x_load_markets(self, block: int, hourly: bool) -> int:
        if not self.pools.by_pair or hourly:            # токены пулов — один раз (и повтор недочитанных раз в час)
            await self.pools.load_static(block)
        return 0

    def _x_log_addresses(self) -> list[str]:
        return sorted(self.pools.tracked)

    def _x_no_backfill(self) -> set[str]:
        return set(self.pools.tracked)                  # история пулов бесполезна: буфер — 300 блоков, чтение — свежее

    async def _x_after_resolve(self) -> None:
        self.was_dual |= {px for px, f in self.feeds.by_proxy.items() if f.kind == "dual"}
        back = self.morpho.readmit(self.keep)
        n = self.morpho.restrict(self.keep)
        if n or back:
            self.j("book_restrict", dropped=n, readmitted=back, markets=len(self.morpho.markets),
                   positions=len(self.morpho.pos))
        if back:
            await self.census("readmit")
        n0 = len(self.pools.tracked)
        if len(self.pools.track(self.route_pairs())) != n0:
            self.j("pools_track", pools=len(self.pools.tracked), markets=len(self.morpho.markets))

    async def _x_loop(self, block: int, now: float) -> None:
        """Пулы читаются на блоке курсора дочитки логов: все события до него получены — «чтение + буфер» и живое
        состояние описывают одни и те же события (сверка честная). Грязные / непрочитанные — каждый проход (3 с),
        все ведомые — раз в dex.refresh_s (сверка живого с цепью)."""
        cur = self.feed.cursor
        if cur is None or not self.pools.tracked or not self._stream_ok():
            return                                      # курсор отстал: чтение на нём буфер может не покрыть
        full = now - self.t_dex >= self.cfg.dex.refresh_s
        todo = sorted(self.pools.tracked) if full else self.pools.due()
        if not todo:
            return
        if full:
            self.t_dex = now
        await self.pools.refresh(cur, todo)
        await self.pools.refresh_ticks(cur, todo)
        for d in self.pools.take_drift():
            self.j("pool_drift", **d)

    def _x_heartbeat(self) -> dict:
        return {"lane": self.lane.summary(), "vt_send": self.sender.stats, "fleet": self.fleet.summary(),
                "probe_threshold": self.probe.threshold_wei, "pools": self.pools.summary(self._stream_ok())}

    def _x_heartbeat_line(self, rec: dict) -> str:
        return f", стоят {rec['lane']['standing']}, легло {rec['lane']['landed']}"

    async def _x_minute(self) -> None:
        await self.fleet.refresh(self.hot)

    def _x_pools(self) -> list:
        return [self.hot]

    async def _x_preflight(self, out: dict) -> None:
        self.claim_wallets()
        errs = await self.fleet.refresh(self.hot)
        out.update(wallets=self.fleet.summary(), wallet_errors=errs)
        if self.fleet.wallets:
            out["sign_p50_ms"] = round(next(iter(self.fleet.wallets.values())).signer.bench(100), 3)

    def _x_tasks(self, loop: asyncio.AbstractEventLoop) -> list:
        return [loop.create_task(self.probe.run(), name="vpool_probe")] if self.cfg.probe.enabled else []

    def _x_start_line(self) -> str:
        return f", движок Morpho (рынки с Dual), кошельков {len(self.fleet)}"

    def _x_closables(self) -> list:
        return [self.sender, self.hot]

    async def close(self) -> None:
        await super().close()
        if self._lock is not None:
            os.close(self._lock)                        # flock снимается вместе с дескриптором
            self._lock = None


def _held(lock) -> bool:
    """LOCK занят живым процессом (flock; после выхода процесса ядро снимает его само)."""
    try:
        fd = os.open(lock, os.O_RDWR)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False
