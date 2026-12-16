"""Единый источник событий цепи: головы (WS newHeads) и логи (WS logs + дочитка HTTP getLogs).

В v1 одно AnswerUpdated приходило из 3–4 источников с дедупом в кэше цен (гонки FIX-ROUND-NS). Здесь один поток
голов и один поток логов на весь движок; потребители подписываются колбэками.

Уроки, заложенные сюда:
  20 — Tenderly WS отдал головы чужой цепи: `eth_chainId` на КАЖДОМ WS-соединении до подписки; скачок головы больше
       `max_head_jump` не принимается без сверки `eth_blockNumber` по HTTP;
  21 — «успешный» пустой ответ getLogs: лог, пришедший по WS, но не вернувшийся в HTTP-дочитке того же диапазона,
       считается недостачей узла (`http_short`), курсор дочитки не двигается при любом сбое куска;
  22 — потолки узлов (publicnode ≤10 адресов, blastapi ≤10 блоков): дочитка режет запрос по самым строгим лимитам.
Реакция по RPC на Base — только N+2 (Denim), поэтому деньги делают стоящие validity tx; поток нужен для их
постановки, переката и аудита, а не для «выстрела по событию».
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Callable

import aiohttp

from chain.base_time import BaseClock
from chain.rpc import Pool, host


@dataclass(frozen=True)
class Head:
    n: int
    hash: str
    ts: int                # block.timestamp, с
    ms: int                # timestampMs (если узел его не дал — ts·1000, exact=False)
    base_fee: int
    exact: bool
    src: str
    t_recv: float          # time.time() прихода


def parse_head(h: dict, src: str) -> Head:
    ts = int(h["timestamp"], 16)
    ms_raw = h.get("timestampMs")
    return Head(n=int(h["number"], 16), hash=h.get("hash", ""), ts=ts,
                ms=int(ms_raw, 16) if ms_raw else ts * 1000, base_fee=int(h.get("baseFeePerGas") or "0x0", 16),
                exact=bool(ms_raw), src=src, t_recv=time.time())


def log_key(lg: dict) -> tuple[str, int]:
    return lg.get("transactionHash", ""), int(lg.get("logIndex", "0x0"), 16)


class Feed:
    def __init__(self, *, chain_id: int, ws_heads: list[str], ws_logs: list[str], read: Pool, logs: Pool,
                 clock: BaseClock, logs_limits: dict[str, tuple[int, int]], reconcile_blocks: int = 5,
                 max_head_jump: int = 300, log: Callable[..., None] | None = None):
        self.chain_id = chain_id
        self.ws_heads, self.ws_logs = ws_heads, ws_logs
        self.read, self.logs = read, logs
        self.clock = clock
        self.reconcile_blocks = max(1, reconcile_blocks)
        self.max_head_jump = max_head_jump
        hosts = {n.host for n in logs.nodes}
        lim = [v for h, v in logs_limits.items() if h in hosts]
        self.max_blocks = min([b for b, _ in lim], default=2000)
        self.max_addrs = min([a for _, a in lim], default=1000)
        self._log = log or (lambda kind, **kw: None)
        self.head: Head | None = None
        self.head_event = asyncio.Event()
        self._head_cbs: list[Callable[[Head], None]] = []
        self._log_cbs: list[Callable[[dict], None]] = []
        self._gap_cbs: list[Callable[[int, int], None]] = []   # дыра в логах (frm, upto): события потеряны
        self.addresses: list[str] = []           # адреса логов (lower), меняются через set_addresses
        self._addr_ver = 0
        self._seen: dict[tuple[str, int], int] = {}   # ключ лога → блок (для дедупа и проверки полноты HTTP)
        self._cursor: int | None = None           # последний блок, дочитанный HTTP полностью
        self._reconciling = False                 # одна дочитка за раз (курсор общий)
        self.stats = {"heads": 0, "dup": 0, "gap": 0, "bad_chain": 0, "bad_jump": 0, "clock_alarm": 0,
                      "logs_ws": 0, "logs_http": 0, "http_short": 0, "reconcile_fail": 0, "removed": 0, "gap_skipped": 0,
                      "first": {}}

    # ── подписка ───────────────────────────────────────────────────────────────────────────────────
    def on_head(self, cb: Callable[[Head], None]) -> None:
        self._head_cbs.append(cb)

    def on_log(self, cb: Callable[[dict], None]) -> None:
        self._log_cbs.append(cb)

    def on_gap(self, cb: Callable[[int, int], None]) -> None:
        self._gap_cbs.append(cb)

    @property
    def cursor(self) -> int | None:
        """Последний блок, логи которого дочитаны по HTTP полностью."""
        return self._cursor

    def start_from(self, block: int) -> None:
        """Дочитка продолжит с block + 1 (после посева или снимка книг: события до block уже учтены)."""
        self._cursor = block

    def set_addresses(self, addrs: list[str]) -> None:
        new = sorted({a.lower() for a in addrs})
        if new != self.addresses:
            self.addresses = new
            self._addr_ver += 1                    # WS логов переподпишутся

    # ── головы ─────────────────────────────────────────────────────────────────────────────────────
    async def accept_head(self, h: Head) -> bool:
        """Принять заголовок из любого источника. True — новая голова."""
        cur = self.head
        if cur is not None and h.n <= cur.n:
            self.stats["dup"] += 1
            return False
        if cur is not None and h.n > cur.n + self.max_head_jump:
            r = await self.read.block_number()
            if not r.ok or r.value + 5 < h.n:
                self.stats["bad_jump"] += 1
                self._log("feed_bad_jump", src=h.src, n=h.n, head=cur.n, rpc=r.value if r.ok else None)
                return False
        if cur is not None and h.n > cur.n + 1:
            self.stats["gap"] += h.n - cur.n - 1
        self.head = h
        self.stats["heads"] += 1
        first = self.stats["first"]
        first[h.src] = first.get(h.src, 0) + 1
        if h.exact:
            obs = self.clock.observe(h.n, h.ms)
            if obs.alarm:
                self.stats["clock_alarm"] += 1
                self._log("clock_alarm", n=h.n, drift_ms=obs.drift_ms)
            elif obs.anchor:
                self._log("clock_anchor", n=h.n, drift_ms=obs.drift_ms)
        for cb in self._head_cbs:
            try:
                cb(h)
            except Exception as e:                 # noqa: BLE001 — сбой потребителя не роняет поток голов
                self._log("head_cb_error", err=f"{type(e).__name__}: {e}"[:200])
        self.head_event.set()
        self.head_event.clear()
        if self.addresses and h.n % self.reconcile_blocks == 0 and not self._reconciling:
            asyncio.get_running_loop().create_task(self.reconcile(h.n))
        return True

    async def _ws_session(self, url: str, sub: list, on_item: Callable[[dict], object], ver: int | None = None) -> None:
        """Одно WS-соединение: chainId → подписка → поток. Возврат — переподключиться."""
        src = host(url)
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect(url, heartbeat=20, timeout=aiohttp.ClientWSTimeout(ws_close=5)) as ws:
                await ws.send_json({"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []})
                await ws.send_json({"jsonrpc": "2.0", "id": 2, "method": "eth_subscribe", "params": sub})
                checked = False
                async for msg in ws:
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        break
                    data = json.loads(msg.data)
                    if data.get("id") == 1:
                        cid = int(data.get("result") or "0x0", 16)
                        if cid != self.chain_id:
                            self.stats["bad_chain"] += 1
                            self._log("feed_bad_chain", src=src, chain=cid)
                            return
                        checked = True
                        continue
                    if data.get("id") == 2 and "error" in data:
                        self._log("feed_sub_error", src=src, err=str(data["error"])[:200])
                        return
                    if not checked or data.get("method") != "eth_subscription":
                        continue
                    if ver is not None and ver != self._addr_ver:
                        return                     # адреса сменились — переподписка
                    res = on_item(data["params"]["result"])
                    if asyncio.iscoroutine(res):
                        await res

    async def _ws_loop(self, url: str, kind: str) -> None:
        backoff = 1.0
        while True:
            t0 = time.monotonic()
            try:
                if kind == "heads":
                    await self._ws_session(url, ["newHeads"], lambda h, u=url: self.accept_head(parse_head(h, host(u))))
                else:
                    if not self.addresses:
                        await asyncio.sleep(1.0)
                        continue
                    ver = self._addr_ver
                    await self._ws_session(url, ["logs", {"address": self.addresses}],
                                           lambda lg: self._accept_log(lg, "ws"), ver)
            except asyncio.CancelledError:
                raise
            except Exception as e:                 # noqa: BLE001 — обрыв: переподключение
                self._log("feed_ws_error", src=host(url), stream=kind, err=f"{type(e).__name__}: {e}"[:160])
            backoff = 1.0 if time.monotonic() - t0 > 30 else min(backoff * 2, 10.0)
            await asyncio.sleep(backoff)

    # ── логи ───────────────────────────────────────────────────────────────────────────────────────
    def _accept_log(self, lg: dict, via: str) -> bool:
        if lg.get("removed"):
            self.stats["removed"] += 1
            return False
        if lg.get("address", "").lower() not in self.addresses:
            return False
        k = log_key(lg)
        if k in self._seen:
            return False
        self._seen[k] = int(lg.get("blockNumber", "0x0"), 16)
        self.stats["logs_ws" if via == "ws" else "logs_http"] += 1
        for cb in self._log_cbs:
            try:
                cb(lg)
            except Exception as e:                 # noqa: BLE001
                self._log("log_cb_error", err=f"{type(e).__name__}: {e}"[:200])
        return True

    async def reconcile(self, head_n: int) -> None:
        """Дочитка HTTP [cursor+1, head−1] по всем адресам кусками под лимиты узлов. Любой сбой — курсор стоит."""
        if self._reconciling:
            return
        self._reconciling = True
        try:
            await self._reconcile(head_n)
        finally:
            self._reconciling = False

    async def _reconcile(self, head_n: int) -> None:
        upto = head_n - 1
        frm = upto if self._cursor is None else self._cursor + 1
        if frm > upto or not self.addresses:
            return
        if frm < upto - 10 * self.max_blocks:                 # далеко отстали — всё разом не дочитать: дыра видна
            self.stats["gap_skipped"] += upto - 10 * self.max_blocks - frm
            self._log("feed_gap", frm=frm, upto=upto, skipped=upto - 10 * self.max_blocks - frm)
            for cb in self._gap_cbs:
                try:
                    cb(frm, upto - 10 * self.max_blocks)
                except Exception as e:             # noqa: BLE001 — сбой потребителя не стопорит курсор
                    self._log("gap_cb_error", err=f"{type(e).__name__}: {e}"[:200])
            frm = upto - 10 * self.max_blocks
        addrs = list(self.addresses)
        parts = [(a0, min(a0 + self.max_blocks - 1, upto), addrs[i:i + self.max_addrs])
                 for a0 in range(frm, upto + 1, self.max_blocks) for i in range(0, len(addrs), self.max_addrs)]
        res = await asyncio.gather(*(self.logs.call("eth_getLogs", [{"fromBlock": hex(a), "toBlock": hex(b),
                                                                      "address": ad}]) for a, b, ad in parts))
        if not all(r.ok and isinstance(r.value, list) for r in res):
            self.stats["reconcile_fail"] += 1
            return
        got = {log_key(lg) for r in res for lg in r.value}
        short = [k for k, b in self._seen.items() if frm <= b <= upto and k not in got]
        if short:
            self.stats["http_short"] += len(short)
            self._log("feed_http_short", frm=frm, upto=upto, missing=len(short))
            return                                  # узел отдал неполно: курсор не двигаем, повтор на следующей
        for r in res:
            for lg in sorted(r.value, key=lambda x: (int(x["blockNumber"], 16), int(x["logIndex"], 16))):
                self._accept_log(lg, "http")
        self._cursor = upto
        for k in [k for k, b in self._seen.items() if b < upto - 1000]:
            del self._seen[k]

    async def backfill(self, frm: int, upto: int, addresses: list[str] | None = None, topics: list | None = None,
                       parallel: int = 4) -> int | None:
        """Дочитка истории [frm, upto] кусками под лимиты узлов — тёплый старт от блока снимка. Логи идут тем же
        путём, что живые (дедуп, обратные вызовы). Возвращает последний полностью дочитанный блок; None — первый же
        кусок не прочитан. Любой сбой куска останавливает дочитку: дыру в истории не перешагиваем."""
        addrs = sorted({a.lower() for a in addresses}) if addresses else list(self.addresses)
        if not addrs or frm > upto:
            return upto
        flt = {"topics": topics} if topics else {}
        ranges = [(a0, min(a0 + self.max_blocks - 1, upto)) for a0 in range(frm, upto + 1, self.max_blocks)]
        done: int | None = None
        for i in range(0, len(ranges), parallel):
            part = [(a, b, addrs[k:k + self.max_addrs]) for a, b in ranges[i:i + parallel]
                    for k in range(0, len(addrs), self.max_addrs)]
            res = await asyncio.gather(*(self.logs.call("eth_getLogs", [{"fromBlock": hex(a), "toBlock": hex(b),
                                                                          "address": ad, **flt}]) for a, b, ad in part))
            if not all(r.ok and isinstance(r.value, list) for r in res):
                self.stats["reconcile_fail"] += 1
                return done
            for lg in sorted((lg for r in res for lg in r.value),
                             key=lambda x: (int(x["blockNumber"], 16), int(x["logIndex"], 16))):
                self._accept_log(lg, "http")
            done = ranges[min(i + parallel, len(ranges)) - 1][1]
        return done

    # ── запуск ─────────────────────────────────────────────────────────────────────────────────────
    async def wait_head(self, timeout: float = 10.0) -> Head:
        if self.head is None:
            await asyncio.wait_for(self.head_event.wait(), timeout)
        assert self.head is not None
        return self.head

    def tasks(self) -> list[asyncio.Task]:
        loop = asyncio.get_running_loop()
        out = [loop.create_task(self._ws_loop(u, "heads"), name=f"ws_heads:{host(u)}") for u in self.ws_heads]
        out += [loop.create_task(self._ws_loop(u, "logs"), name=f"ws_logs:{host(u)}") for u in self.ws_logs]
        return out
