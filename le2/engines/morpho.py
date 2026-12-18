"""Движок Morpho E1 (план сессий §3, разрезка 3а 16.12): горячий процесс — книга Morpho только по рынкам с фидом Dual
(решение владельца 16.12: аудит и покрытие — у наблюдателя), их фиды (Dual и вторые множители цены для (а)), пулы
маршрутов, флот EOA, исполнитель стоящих validity tx, проба порога пула. Данные — data/morpho/ (журнал, снимок);
пауза — общие data/STOP и data/PAUSE.

M1 (сессия 6 ч.1, 17.12): AnswerUpdated агрегатора Dual → `MorphoUnlock.on_transmit` (план на разлок R), разлок →
`advance` (заранее на answer(R+1)). Есть кошельки роли m1 — планы уходят в `lane` (в shadow lane подписывает и не
шлёт). Нет (тень до решений владельца: Lite V3, капитал) — план только в журнал `m1_plan`: виртуальные полосы
`[m1] shadow_lanes_eth` (балансы; полоса занята планом на окно режима, цель с живым планом не переставляется), адрес
Lite — нулевой; аудитор наблюдателя сравнивает с победителями (`tools.shadow_report`).
Расчёт плана синхронный (роутер, ворота) — время в `m1_eval.ms`, остановки цикла ловит сторож G19; потолок —
`[m1] budget_ms` (17.12) — мягкий, на число целей: сбор целей и лучшая по премии цель считаются всегда (бронь Atlas
— по всем целям раунда), следующие — пока бюджет не вышел; обрезка — `m1_eval.cut`. Худший случай (крупный первый
рынок, тяжёлый роутер лучшей цели) не ограничен — смотреть `m1_eval.ms` в тени. Раунд старше головы на `[m1] max_blocks` (дочитка после дыры WS) не считается.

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
import dataclasses
import fcntl
import json
import math
import os
import time

from eth_utils import keccak

from bot import pushes as bot_pushes
from bot import state as bot_state
from bot.zone import Zone
from chain import rpc
from chain.feed import Head
from dex import gates
from dex.gates import GateParams
from dex.pools import T_BURN, T_MINT, Pools
from dex.router import Params as RouterParams
from engines.core import Core
from chain.gas import need_balance
from exec.bid import classes
from exec.preflight import VOWNER, Preflight
from exec.validity import ValiditySender
from exec.vpool_probe import VpoolProbe
from exec.vt_lane import VtLane
from exec.wallet_fleet import WalletFleet
from ops import config as cfgmod
from oracle.aggregators import Round
from protocols.morpho.book import Market
from strategies.morpho_unlock import ROLE as M1_ROLE, Env, MorphoUnlock

SUB = "morpho"
WETH = "0x4200000000000000000000000000000000000006"         # предразвёрнутый WETH OP Stack (Base)
USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"         # USDC Base: цена ETH в $ по пулам (бот: зона, 💰)
SHADOW_LITE = "0x" + "00" * 20                          # тень без Lite V3: calldata никуда не уходит
L1_FEE_TX_BYTES = 700                                   # размер tx Lite V3 с маршрутом — для L1 fee в Env
PREEMPT_AGE = 10                                        # вытеснение: хвост старше N блоков с закрытыми воротами (§9.5)
PREEMPT_EDGE = 2.0                                      # маржа новой цели ≥ k × маржи вытесняемой
PX_TOL = 1e-4                                           # M1-11: допуск цены оракула худшей точки к цене размера
M1_JOURNAL_MS = 50                                      # m1_eval в журнал — если есть планы или расчёт дольше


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
        self.m1_virtual = c.mode != "live" and not self.fleet.by_role(M1_ROLE)
        self.m1 = MorphoUnlock(self.morpho, self.feeds, self.pools, lite=c.m1.lite or SHADOW_LITE, p=c.m1,
                               gate=GateParams(**c.gate.model_dump()), router=RouterParams(mids=tuple(c.dex.mids)),
                               classes=classes(c.bid), wei_per=self.wei_per)
        self.m1_seen: dict[str, tuple] = {}             # тень: ключ цели → (раунд, режим, класс) последнего в журнале
        self.m1_vbusy: dict[str, tuple[int, int]] = {}  # тень: ключ цели → (блок, до которого занята, № полосы)
        self.l1_wei = 0                                 # L1 fee tx Lite V3 (раз в минуту)
        self._m1_tasks: set[asyncio.Task] = set()
        # слой 1 (аудит §9.1): каждый план M1 — симуляция в худшей точке до журнала (тень) и постановки (бой)
        self.sim = rpc.Pool(c.rpc.sim, "sim", c.rpc.timeout_s, spread=True) if c.rpc.sim else None
        self.pre = (Preflight(self.sim, self.read, c.morpho.address, "" if self.m1_virtual else c.m1.lite,
                              timeout_s=c.m1.sim_timeout_s) if self.sim else None)   # тень — Lite в симуляции
        self.m1_inflight: set[str] = set()              # ключи планов на симуляции — не строить их снова
        self.m1_free_last: set = set()
        self.m1_noop: set[str] = set()                  # полосы m1, снятые проверкой оператора Lite V3
        self.m1_rechk: set[str] = set()                 # стоящие планы на повторе симуляции (Mint/Burn)
        # слой 4 (аудит §9.5): откат → причина в карантин до разбора владельцем; второй откат за сутки → пауза
        self.quar_file = self.data / "QUARANTINE.json"
        self.quar: dict = {"pools": [], "markets": [], "reverts": []}
        self._quar_bad = False                          # QUARANTINE.json не читается — не перезаписывать (разбор)
        self._quar_mtime = None
        self._quar_load()
        self.lane.on_revert = self._m1_revert
        # бот (17.12): снимок для экранов наблюдателя, 💰 по квитанции, зона 🌡 — tx не шлют, ставки не трогают
        self.zone = Zone(self, c.tg.zone_min_usd)
        self.m1_round_at = 0.0                          # последний раунд/разлок Dual, дошедший до плана M1
        self.zone_at = time.time()                      # последний расчёт зоны бота (bot/state.py)
        self.lane.receipt_extra = lambda p, rc: bot_pushes.gain(self, p, rc)
        self.listeners.append(lambda rec: bot_pushes.engine_rec(self, rec))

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
        self.m1.head = h.n
        self.m1_again()

    def _on_log(self, lg: dict) -> None:
        a = lg.get("address", "").lower()
        if a in self.feeds.by_agg:
            r = self.feeds.on_log(lg)
            if r is not None and r.kind == "round":
                self.lane.on_round(r.agg, r.round_id, r.answer)         # G11: планы на answer(R+1)
            if r is not None:
                self.m1_on_round(r)
        elif a == self.morpho.morpho:
            self.morpho.apply_log(lg)
        elif a in self.pools.tracked:
            self.pools.apply_log(lg)
            t0 = (lg.get("topics") or [""])[0].lower()
            if (t0 == T_MINT or t0 == T_BURN) and self.lane.standing:
                self._m1_pool_event(a)

    # ── M1 ─────────────────────────────────────────────────────────────────────────────────────────
    def wei_per(self, tok: str) -> float | None:
        """wei ETH за сырую единицу токена: самый глубокий прочитанный пул (токен, WETH). None — цены нет."""
        weth, tok = WETH, tok.lower()
        if tok == weth:
            return 1.0
        ps = [p for p in self.pools.for_pair(tok, weth) if p.sqrt_p and p.liq]
        if not ps:
            return None
        p = max(ps, key=lambda x: x.liq)
        px = (p.sqrt_p / 2 ** 96) ** 2                  # token1 за token0 в сырых единицах
        return 1.0 / px if p.t0 == weth else px

    def eth_usd(self) -> float | None:
        """$ за 1 ETH по пулам WETH/USDC (бот: зона, 💰); None — пул не прочитан."""
        w = self.wei_per(USDC)
        return 1e18 / (w * 1e6) if w else None

    def m1_env(self) -> Env | None:
        h = self.feed.head
        if h is None or self.gas.base_wei <= 0:
            return None
        c = self.cfg
        if self.m1_virtual:
            for k in [k for k, (ub, _i) in self.m1_vbusy.items() if ub < h.n]:
                del self.m1_vbusy[k]
            taken = {i for _ub, i in self.m1_vbusy.values()}
            bals = sorted((int(x * 1e18) for i, x in enumerate(c.m1.shadow_lanes_eth) if i not in taken), reverse=True)
            busy: set = set(self.m1_vbusy)
        else:
            ws = [w for w in self.fleet.by_role(M1_ROLE)
                  if not w.leased_by and not w.paused and w.balance > 0 and w.nonce.chain >= 0]   # как `lease`
            vict = self._m1_victims(h.n)               # вытеснение (§9.5): их полосы — тоже кандидаты под крупные цели
            bals = sorted([w.balance for w in ws] + [st.wallet.balance for *_x, st in vict], reverse=True)
            busy = set(self.lane.standing)
        busy |= self.m1_inflight
        free, bal = len(bals), bals[0] if bals else 0
        return Env(head=h.n, ts=h.ts or self.clock.ts(h.n), base_wei=self.gas.base_wei, tip_floor_wei=self.lane.tip_floor(),
                   balance_wei=bal, l1_fee_wei=self.l1_wei, free=free, bump=c.vt.replace_bump,
                   mult=c.vt.basefee_mult, reserve_pct=c.vt.reserve_pct, busy=busy, balances=bals)

    def m1_on_round(self, r: Round) -> None:
        """AnswerUpdated Dual → план на разлок R; разлок → заранее на answer(R+1). Ошибка стратегии цикл не роняет."""
        if self.control.paused():
            return
        if not any(f.kind == "dual" for f in self.feeds.by_agg.get(r.agg, [])):
            return
        if not self.m1_virtual and not self.cfg.m1.lite:
            return                                      # бой без Lite V3 — не ставим
        h = self.feed.head
        if h is not None and r.block and h.n - r.block > self.cfg.m1.max_blocks:
            return                                      # старый раунд из дочитки — план на него не нужен
        self.m1_round_at = time.time()                  # зона бота молчит рядом с раундом (bot/state.py)
        self._m1_run(lambda env: self.m1.on_transmit(r, env) if r.kind == "round" else self.m1.advance(r.agg, env),
                     agg=r.agg, round=r.round_id, kind=r.kind)

    def m1_again(self) -> None:
        """Севшие цели (`again_q`: посадка, долей у цели ещё хватает) — поставить снова на тот же раунд (17.12: раньше
        очередь копилась, а движок её не забирал — перестановка ждала следующего раунда)."""
        if self.m1_virtual:
            free = {i for i in range(len(self.cfg.m1.shadow_lanes_eth))} - {i for _u, i in self.m1_vbusy.values()}
        else:
            free = {w.name for w in self.fleet.by_role(M1_ROLE)
                    if not w.leased_by and not w.paused and w.balance > 0 and w.nonce.chain >= 0}
        if self.m1.wait_q and free - self.m1_free_last:   # M1-2: освободилась полоса — ждавшие цели в перестановку
            for k, c in self.m1.wait_q.items():
                self.m1.again_q.setdefault(k, c)
            self.m1.wait_q.clear()
        self.m1_free_last = free
        if self.m1.again_q and not self.control.paused() and (self.m1_virtual or self.cfg.m1.lite):
            self._m1_run(self.m1.again, kind="again")

    def _m1_run(self, fn, **tag) -> None:
        t0 = time.perf_counter()
        try:
            env = self.m1_env()
            if env is None:
                return
            env.deadline = t0 + self.cfg.m1.budget_ms / 1000     # потолок расчёта в цикле (ревью 17.12)
            plans = fn(env)
        except Exception as e:                          # noqa: BLE001 — стратегия не роняет движок
            self.j("m1_error", **tag, err=f"{type(e).__name__}: {e}"[:200])
            return
        ms = round((time.perf_counter() - t0) * 1000, 1)
        if plans or ms >= M1_JOURNAL_MS or self.m1.cut:
            self.j("m1_eval", **tag, plans=len(plans), ms=ms, **({"cut": self.m1.cut} if self.m1.cut else {}))
        for pl in plans:
            if pl.key in self.m1_inflight:
                continue
            self.m1_inflight.add(pl.key)
            t = asyncio.get_running_loop().create_task(self._m1_place(pl, env))
            self._m1_tasks.add(t)
            t.add_done_callback(self._m1_done)

    async def _m1_place(self, pl, env: Env) -> None:
        """Слой 1: симуляция плана в худшей точке (`exec/preflight`); прошла и окупается — слой 3 (лимит ≥ газ
        симуляции × k) и в журнал (тень) или в исполнитель (бой). Нет узлов симуляции — бой не ставит (fail-closed)."""
        try:
            m = pl.meta
            if self.pre is None:
                self.j("m1_sim_fail", key=pl.key, why="нет узлов симуляции ([rpc] sim)")
                if self.m1_virtual:
                    self._m1_journal(pl, env)
                return
            wl = [w for w in self.fleet.by_role(M1_ROLE) if w.nonce.chain >= 0 and not w.paused]
            frm = VOWNER if self.m1_virtual else (wl[0].address if wl else "")
            if not frm:
                self.j("m1_sim_fail", key=pl.key, why="нет кошелька m1")
                return
            ok, rec = await self._m1_sim(pl.key, m, pl.preds(env.head), m["worst"], pl.data, frm, pl.tip_wei)
            if not ok:
                return
            # слой 3 (аудит §9.3): худший газ симуляции (две точки) и модели (5 точек допуска) × k
            limit = max(pl.gas_limit, math.ceil(max(rec["gas"], m["gas_exp"]) * self.cfg.m1.sim_limit_mult))
            if limit != pl.gas_limit:
                pl = dataclasses.replace(pl, gas_limit=limit, min_balance=need_balance(
                    limit, pl.tip_wei, env.base_wei, env.mult, env.l1_fee_wei, env.reserve_pct, env.bump))
            pl.meta["sim_gas"] = rec["gas"]
            if self.m1_virtual:
                self._m1_journal(pl, env)
            else:
                pl = dataclasses.replace(pl, check=self._m1_checker(pl))
                if (await self.lane.submit(pl) is None and not self.control.paused()
                        and not self._m1_free(max(1, pl.min_balance))):
                    if not await self._m1_preempt(pl) and pl.on_done is not None:
                        pl.on_done("no_lane", {})          # M1-2: цель — в очередь, встанет на освободившуюся полосу
        finally:
            self.m1_inflight.discard(pl.key)

    async def _m1_sim(self, key: str, m: dict, preds: list[dict], worst: dict | None, data: bytes, frm: str,
                      tip: int, why0: str = "") -> tuple[bool, dict]:
        """Симуляция плана (слой 1) и окупаемость по ставке после замены; запись `m1_sim` / `m1_sim_fail`."""
        if worst is None:
            self.j("m1_sim_fail", key=key, why=f"{why0}худшая точка пулов не строится")
            return False, {}
        r = await self.pre.check(preds, worst, data, frm, m["loan"], m.get("oracle", ""))
        tip_r = int(tip * self.cfg.vt.replace_bump) + 1                 # после замены — как считались ворота
        cost = r.gas * (self.gas.base_wei + tip_r) + self.l1_wei + int(self.cfg.m1.min_net_eth * 1e18)
        value = int(r.profit * m["wpl"])
        # M1-11: цена оракула на цепи в худшей точке заметно выше цены размера (> 0.01%; округление answer — не повод:
        # выстрел в этой точке уже прошёл) — страж долей посчитан по заниженной цене
        px_hi = bool(r.price_worst and m.get("price") and r.price_worst > m["price"] * (1 + PX_TOL))
        ok = r.ok and value >= cost and not px_hi
        rec = dict(node_err=r.node_err, key=key, klass=m["klass"], mode=m["mode"], round=m["round"], gas=r.gas, gas_worst=r.gas_worst,
                   gas_cur=r.gas_cur, gas_exp=m["gas_exp"], profit_eth=round(value / 1e18, 6),
                   cost_eth=round(cost / 1e18, 6), ms=r.ms, node=r.node,
                   px=round(r.price_worst / m["price"] - 1, 9) if r.price_worst and m.get("price") else None)
        if not ok:
            self.j("m1_sim_fail", **rec, why=why0 + (r.why or ("цена оракула в худшей точке выше цены размера" if px_hi
                                                           else "прибыль в худшей точке не покрывает газ по ставке")))
        else:
            self.j("m1_sim", **rec, **({"why": why0.rstrip(": ")} if why0 else {}))
        return ok, rec

    def _m1_checker(self, pl):
        """Повтор слоя 1 для стоящей tx (17.12): перед перекатом, заменой на новом раунде и на Mint/Burn пула ног.
        Пороги ворот — из условий tx (абсолютные), худшая точка — по нынешнему окну тиков пулов."""
        meta, data = pl.meta, pl.data

        async def check(preds: list[dict], frm: str, tip: int) -> bool | None:
            """True — прошла; False — план не держит (отменить); None — не проверили (узел): не отменять, повтор."""
            if self.pre is None:
                return None
            worst = gates.worst_at(*gates.preds_bounds(preds, self.pools.pools), self.pools.pools)
            ok, rec = await self._m1_sim(pl.key, meta, preds, worst, data, frm, tip, "повтор: ")
            return None if rec.get("node_err") else ok
        return check

    def _m1_pool_event(self, addr: str) -> None:
        """Mint/Burn пула (G1): стоящие планы M1 через этот пул — повтор симуляции; не прошла — отмена заменой."""
        for key, st in list(self.lane.standing.items()):
            p = st.plan
            if (p.role != M1_ROLE or p.check is None or st.dropped or addr not in p.meta.get("pools", ())
                    or key in self.m1_rechk):
                continue
            self.m1_rechk.add(key)
            t = asyncio.get_running_loop().create_task(self._m1_recheck(key, st))
            self._m1_tasks.add(t)
            t.add_done_callback(self._m1_done)

    async def _m1_recheck(self, key: str, st) -> None:
        try:
            await asyncio.sleep(0)                      # пачка логов блока — применяется целиком до проверки
            if self.lane.standing.get(key) is not st or st.dropped:
                return
            plan, ub, tip = st.plan, st.ub, st.tip
            if await plan.check(plan.preds(ub), st.wallet.address, tip) is False:
                # ревью п.6: пока шла проверка, `_rearm` мог поставить замену — отменяем только ту tx, что проверяли
                await self.lane.cancel(key, "повтор симуляции на Mint/Burn пула не прошёл", plan=plan, tip=tip)
        finally:
            self.m1_rechk.discard(key)

    # ── вытеснение (аудит §9.5, M1-3) ──────────────────────────────────────────────────────────────
    def _m1_free(self, need: int = 1) -> int:
        """Свободных полос m1 с балансом ≥ need (как `lease`; ревью п.2: мелкая свободная полоса крупный план не берёт)."""
        return sum(1 for w in self.fleet.by_role(M1_ROLE)
                   if not w.leased_by and not w.paused and w.balance >= need and w.nonce.chain >= 0)

    def _m1_victims(self, head: int) -> list:
        """Стоящие планы M1, которые можно вытеснить, по очереди: «заранее» → хвост старше PREEMPT_AGE блоков с
        закрытыми по живым пулам воротами (не войдёт в ближайший блок); b0 по transmit — никогда. (ранг, маржа, ключ, st)."""
        out = []
        for key, st in self.lane.standing.items():
            p, m = st.plan, st.plan.meta
            if p.role != M1_ROLE or st.dropped or st.landed_seen:
                continue
            if m.get("mode") == "advance":
                out.append((0, m.get("edge_wei", 0), key, st))
            elif m.get("klass") == "tail" and head - st.placed_block > PREEMPT_AGE and not self._gates_open(p.preds(st.ub)):
                out.append((1, m.get("edge_wei", 0), key, st))
        return sorted(out, key=lambda x: (x[0], x[1]))

    def _gates_open(self, preds: list[dict]) -> bool:
        """Условия √P ворот истинны по живому состоянию пулов (G1)."""
        for q in (x["params"] for x in preds if x.get("type") == "storage"):
            st = self.pools.pools.get(q["address"].lower())
            if st is None or int(q.get("mask", "0x0"), 16) != gates.SQRTP_MASK:
                continue
            v = int(q["value"], 16)
            if not (st.sqrt_p >= v if q["op"] == ">=" else st.sqrt_p <= v):
                return False
        return True

    async def _m1_preempt(self, pl) -> bool:
        h = self.feed.head
        for _rank, edge, key, _st in self._m1_victims(h.n if h else 0):
            if pl.meta.get("edge_wei", 0) >= PREEMPT_EDGE * max(edge, 1) and await self.lane.preempt(key, pl):
                return True
        return False

    # ── слой 4: предохранитель ─────────────────────────────────────────────────────────────────────
    def _quar_load(self) -> None:
        """Карантин с диска (переживает рестарт); файл удалён владельцем — карантин снят."""
        try:
            st = self.quar_file.stat()
        except OSError:                                 # удалён руками — карантин снят, счёт откатов за сутки остаётся
            self.quar = {"pools": [], "markets": [], "reverts": self.quar.get("reverts", [])}
            self._quar_mtime, self._quar_bad = None, False
        else:
            if st.st_mtime_ns != self._quar_mtime:
                try:
                    self.quar = {"pools": [], "markets": [], "reverts": [], **json.loads(self.quar_file.read_text())}
                    self._quar_mtime, self._quar_bad = st.st_mtime_ns, False
                except (OSError, ValueError):            # строже: битый файл — пауза m1 до разбора
                    self._quar_bad = True
                    self.control.pause(10 ** 7, "m1: data/morpho/QUARANTINE.json не читается")
        self.pools.banned = {a.lower() for a in self.quar["pools"]}
        self.m1.banned = {m.lower() for m in self.quar["markets"]}

    def _quar_save(self) -> None:
        self.data.mkdir(parents=True, exist_ok=True)
        tmp = self.quar_file.with_name("QUARANTINE.tmp")
        tmp.write_text(json.dumps(self.quar, ensure_ascii=False, indent=1))
        os.replace(tmp, self.quar_file)
        self._quar_mtime = self.quar_file.stat().st_mtime_ns

    def _m1_revert(self, p, rec: dict) -> None:
        """Откат выстрела M1 (причина — по квитанции, `VtLane`): газ / выход — пулы маршрута вон из маршрутов, Morpho —
        рынок не ставится; до разбора владельцем. Второй откат за 24 ч — пауза (data/PAUSE, снимает /resume)."""
        if p.role != M1_ROLE:
            return
        self._quar_load()                               # ревью 18.12: снятие из TG могло не дочитаться — не затереть его
        now, m = time.time(), p.meta
        if rec["cause"] == "morpho":
            self.quar["markets"] = sorted(set(self.quar["markets"]) | {m.get("market", "")} - {""})
        else:
            self.quar["pools"] = sorted(set(self.quar["pools"]) | set(m.get("pools", ())))
        self.quar["reverts"] = [t for t in self.quar["reverts"] if now - t < 86_400] + [now]
        if not self._quar_bad:                          # битый файл — не затирать правку владельца: пауза уже стоит
            self._quar_save()
            self._quar_load()
        else:                                           # …но причина отката — в силе сразу (отмена стоящих ниже)
            self.pools.banned = {a.lower() for a in self.quar["pools"]}
            self.m1.banned = {x.lower() for x in self.quar["markets"]}
        self.j("m1_quarantine", key=p.key, cause=rec["cause"], hash=rec.get("hash"), cost_eth=rec.get("cost_eth"),
               pools=m.get("pools") if rec["cause"] != "morpho" else None, market=m.get("market"),
               reverts_24h=len(self.quar["reverts"]))
        if len(self.quar["reverts"]) >= 2:
            self.control.pause(10 ** 7, "m1: второй откат за сутки — до разбора владельцем")
            self.j("m1_pause", reverts_24h=len(self.quar["reverts"]), last=rec.get("hash"))
        for key, st in list(self.lane.standing.items()):   # стоящие планы через ту же причину — отменить
            pm = st.plan.meta
            if st.plan.role == M1_ROLE and (set(pm.get("pools", ())) & self.pools.banned or pm.get("market") in self.m1.banned):
                t = asyncio.get_running_loop().create_task(self.lane.cancel(key, f"карантин: {rec['cause']}"))
                self._m1_tasks.add(t)                   # 2-е ревью п.5: ссылка и сбор исключения (`_m1_done`)
                t.add_done_callback(self._m1_done)

    def _m1_done(self, t: asyncio.Task) -> None:
        self._m1_tasks.discard(t)
        if not t.cancelled() and t.exception() is not None:
            e = t.exception()
            self.j("m1_error", where="m1_place (симуляция / lane.submit)", err=f"{type(e).__name__}: {e}"[:200])

    def _m1_journal(self, pl, env: Env) -> None:
        m = pl.meta
        # виртуальная аренда — как `WalletFleet.lease`: наименьшая свободная полоса ≥ min_balance (ревью 17.12)
        taken = {i for _ub, i in self.m1_vbusy.values()}
        free = [(x, i) for i, x in enumerate(self.cfg.m1.shadow_lanes_eth)
                if i not in taken and x * 1e18 >= pl.min_balance]
        if not free:
            self.j("m1_vskip", key=pl.key, why="нет виртуальной полосы под min_balance", min_eth=pl.min_balance / 1e18)
            return
        self.m1_vbusy[pl.key] = (m["block0"] + (self.cfg.m1.adv_max_blocks if m["mode"] == "advance"
                                                else self.cfg.m1.max_blocks), min(free)[1])
        sig = (m["round"], m["mode"], m["klass"])
        if self.m1_seen.get(pl.key) == sig:
            return                                      # та же цель на тот же раунд тем же классом уже в журнале
        self.m1_seen[pl.key] = sig
        if len(self.m1_seen) > 20_000:                  # память: старые ключи
            for k in list(self.m1_seen)[:10_000]:
                del self.m1_seen[k]
        self.j("m1_plan", key=pl.key, mode=m["mode"], klass=m["klass"], market=m["market"], borrower=m["borrower"],
               agg=m["agg"], round=m["round"], block0=m["block0"], head=env.head, tip_gwei=m["tip_gwei"],
               edge_eth=round(m["edge_wei"] / 1e18, 6), x=m["x"], a_move=m["a_move"], seized=str(m["seized"]),
               part=m["part"], gas_exp=m["gas_exp"], sim_gas=m.get("sim_gas"), limit=pl.gas_limit, pools=m["pools"],
               feed2=m["feed2"])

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
                "probe_threshold": self.probe.threshold_wei, "pools": self.pools.summary(self._stream_ok()),
                "m1": {**self.m1.summary(), "virtual": self.m1_virtual, "sim": self.pre.stats if self.pre else None}}

    async def _m1_operators(self, first: bool = False) -> None:
        """R8 / ревью п.7: выстрел — от любой полосы m1, оператор Lite V3 — у каждой. Нет — полоса снята (откат
        NotOperator с газом); не прочитали — на старте снята до чтения (fail-closed), повтор раз в минуту (ревью п.13)."""
        if not self.cfg.m1.lite or self.m1_virtual:
            return
        sel = keccak(b"operators(address)")[:4]
        for w in self.fleet.by_role(M1_ROLE):
            if not first and w.name not in self.m1_noop:
                continue
            r = await self.hot.eth_call(self.cfg.m1.lite, sel + bytes.fromhex(w.address[2:].rjust(64, "0")))
            if r.ok and len(r.value) >= 32 and int.from_bytes(r.value[:32], "big") == 1:
                if w.name in self.m1_noop:
                    self.m1_noop.discard(w.name)
                    w.paused = False
                    self.j("m1_operator_ok", wallet=w.name)
                continue
            if r.ok or first:
                if w.name not in self.m1_noop:
                    self.j("m1_not_operator" if r.ok else "m1_operator_unread", wallet=w.name, address=w.address)
                self.m1_noop.add(w.name)
                w.paused = True

    async def _x_minute(self) -> None:
        self._quar_load()
        await self._m1_operators()
        await self.fleet.refresh(self.hot)
        fee = await self.gas.l1_fee(L1_FEE_TX_BYTES)
        if fee is not None:
            self.l1_wei = fee

    def _x_pools(self) -> list:
        return [self.hot]

    async def _x_preflight(self, out: dict) -> None:
        self.claim_wallets()
        fee = await self.gas.l1_fee(L1_FEE_TX_BYTES)
        if fee is not None:
            self.l1_wei = fee
        errs = await self.fleet.refresh(self.hot)
        out.update(wallets=self.fleet.summary(), wallet_errors=errs)
        await self._m1_operators(first=True)
        if self.fleet.wallets:
            out["sign_p50_ms"] = round(next(iter(self.fleet.wallets.values())).signer.bench(100), 3)

    def _x_tasks(self, loop: asyncio.AbstractEventLoop) -> list:
        out = [loop.create_task(bot_state.engine_loop(self, self.data / "state.json", self.data / "RESTART"),
                                name="bot_state")]
        return out + ([loop.create_task(self.probe.run(), name="vpool_probe")] if self.cfg.probe.enabled else [])

    def _x_start_line(self) -> str:
        return (f", движок Morpho (рынки с Dual), кошельков {len(self.fleet)}, M1 "
                f"{'тень: планы в журнал' if self.m1_virtual else ('lane' if self.cfg.m1.lite else 'выкл: нет Lite V3')}")

    def _x_closables(self) -> list:
        return [self.sender, self.hot] + ([self.sim] if self.sim else [])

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
