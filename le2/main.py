"""le2 — ликвидационный движок Base. Один процесс, один цикл asyncio.

Фаза 1: ядро без стратегий — поток голов и логов, время блока, газ, флот EOA, исполнитель стоящих validity tx,
проба порога пула (выкл по умолчанию), журнал, TG, пауза, сторож, heartbeat.

    python main.py                 движок (режим из .env LE2_MODE: shadow | live)
    python main.py --smoke         проверка окружения и сети за ≈10 с, затем выход (деплой гоняет её на сервере)

Kill: файл data/STOP (пока лежит — новых постановок нет). Сторож: цикл молчит > watchdog_stall_s → exit(3).
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import time

from chain import rpc
from chain.base_time import BaseClock
from chain.feed import Feed, Head, parse_head
from chain.gas import Gas
from chain.signer import require_coincurve
from exec.validity import ValiditySender
from exec.vpool_probe import VpoolProbe
from exec.vt_lane import VtLane
from exec.wallet_fleet import WalletFleet
from ops import config as cfgmod
from ops.control import Control, Watchdog
from ops.journal import Journal
from ops.tg import TG, tr_time

# События журнала, которые уходят в TG — с тем, что делать (правило владельца: пуш без действия не нужен).
ALERTS = {
    "vt_foreign_nonce": "кошелёк снят с работы: nonce съела чужая tx. Проверить, кто слал с ключа; вернуть — рестарт",
    "vt_settle_stuck": "счётчик nonce на блоке ub не читается 10 с: проверить узлы горячего пула (heartbeat rpc)",
    "feed_bad_chain": "WS-узел отдаёт чужую цепь: убрать его из ws_heads/ws_logs в network.toml",
    "clock_alarm": "ритм блоков Base не 200 мс: хардфорк? сверить base_time с цепью до любых выстрелов",
    "vt_tick_error": "исключение в исполнителе: смотреть журнал, стоящие tx истекут сами",
    "task_died": "задача движка упала, процесс выходит: systemd перезапустит; смотреть journalctl",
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
        self.read = rpc.Pool(c.read_urls, "read", c.rpc.timeout_s, spread=True)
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
                           paused=self.control.paused)
        self.feed = Feed(chain_id=c.chain.id, ws_heads=c.rpc.ws_heads, ws_logs=c.rpc.ws_logs, read=self.read,
                         logs=self.logs, clock=self.clock, logs_limits=c.rpc.logs_limits,
                         reconcile_blocks=c.rpc.logs_reconcile_blocks, max_head_jump=c.rpc.max_head_jump, log=self.j)
        self.feed.on_head(self._on_head)
        self.probe = VpoolProbe(self.lane, self.clock, tip_gwei=c.probe.tip_gwei, max_tip_gwei=c.probe.max_tip_gwei,
                                lead_blocks=c.probe.lead_blocks, interval_s=c.probe.interval_s, journal=self.j)
        self.watchdog = Watchdog(c.ops.watchdog_stall_s, on_fire=lambda why: self.j("watchdog", why=why))
        self.t_start = time.time()

    def j(self, kind: str, **fields) -> dict:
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
                         probe_threshold=self.probe.threshold_wei, paused=self.control.paused())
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
        tasks = [*self.feed.tasks(), loop.create_task(self.watchdog.pulse(), name="pulse"),
                 loop.create_task(self.heartbeat_loop(), name="heartbeat"),
                 loop.create_task(self.refresh_loop(), name="refresh"), loop.create_task(self.tg.run(), name="tg")]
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
                             self.tg.close(), return_exceptions=True)
        self.journal.close()


async def _main(args: argparse.Namespace) -> int:
    cfg = cfgmod.load(args.network, args.env)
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
