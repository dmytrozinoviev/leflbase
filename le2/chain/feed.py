"""Единый источник событий цепи: головы (WS newHeads) и логи (WS logs + дочитка HTTP getLogs).

В v1 одно AnswerUpdated приходило из 3–4 источников с дедупом в кэше цен (гонки FIX-ROUND-NS). Здесь один поток
голов и один поток логов на весь движок; потребители подписываются колбэками.

Уроки, заложенные сюда:
  20 — Tenderly WS отдал головы чужой цепи: `eth_chainId` на КАЖДОМ WS-соединении до подписки; скачок головы больше
       `max_head_jump` не принимается без сверки `eth_blockNumber` по HTTP;
  21 — «успешный» пустой ответ getLogs: лог, пришедший по WS, но не вернувшийся в HTTP-дочитке того же диапазона,
       считается недостачей узла (`http_short`), курсор дочитки не двигается при любом сбое куска;
  22 — потолки узлов (publicnode ≤10 адресов, blastapi ≤10 блоков, nodies ≤50 блоков): кусок режется под узел, который
       его берёт (17.12; раньше — по минимуму пула, и 72 адреса уходили 8 запросами даже в узел без потолка адресов);
       первыми идут узлы, которым нужно меньше запросов; несданные куски — следующему узлу.
Отказ WS (429/403/503 на рукопожатии, отказ подписки, сессия закрылась без единого сообщения) — пауза растёт
10 → 60 → `ws_pause_s` по отказам подряд: частые повторы сами держат узел в 429 (17.12: Tenderly 631 отказ за 53 мин),
а разовый отказ единственного живого WS не выключает его надолго. Головы молчат дольше `http_heads_s` — голова по HTTP (запас на
случай, когда жив один WS-источник).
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
from chain.rpc import FAIL, Pool, Res, host, rate_limited

STEP_MAX = 1000          # шаг дочитки по блокам — самый широкий узел пула логов, но не больше (тяжёлый запрос — отказ)
LOGS_PARALLEL = 4        # одновременных getLogs одной дочитки (очередь из 10 Tenderly отдал 1/10 — 429)
PHANTOM_TRIES = 3        # лог из WS, которого HTTP-дочитка не вернула N раз подряд, — фантом (реорг / ложный узел): снять,
                         # а не держать курсор до догона в 10 шагов (ревью 17.12: с узлами без SLA вероятнее)
HEAD_MARGIN = 2          # дочитка до головы − 2: nodies/blastapi отстают на блок (17.12), пустой «успех» по блоку,
                         # которого узел ещё не видел, урок 21 ловит только для логов, пришедших по WS
_WS_REJECT = {403, 429, 503}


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


def _merge(parts: list[tuple[int, int, list[str]]]) -> list[tuple[int, int, list[str]]]:
    """Несданные куски — обратно в крупные: адреса одного диапазона вместе, смежные диапазоны одних адресов подряд."""
    by_rng: dict[tuple[int, int], set[str]] = {}
    for a, b, ad in parts:
        by_rng.setdefault((a, b), set()).update(ad)
    by_addr: dict[tuple[str, ...], list[tuple[int, int]]] = {}
    for (a, b), ad in sorted(by_rng.items()):
        by_addr.setdefault(tuple(sorted(ad)), []).append((a, b))
    out: list[tuple[int, int, list[str]]] = []
    for ad, rngs in by_addr.items():
        lo, hi = rngs[0]
        for a, b in rngs[1:]:
            if a == hi + 1:
                hi = b
            else:
                out.append((lo, hi, list(ad)))
                lo, hi = a, b
        out.append((lo, hi, list(ad)))
    return out


def log_key(lg: dict) -> tuple[str, int]:
    return lg.get("transactionHash", ""), int(lg.get("logIndex", "0x0"), 16)


class Feed:
    def __init__(self, *, chain_id: int, ws_heads: list[str], ws_logs: list[str], read: Pool, logs: Pool,
                 clock: BaseClock, logs_limits: dict[str, tuple[int, int]], reconcile_blocks: int = 5,
                 max_head_jump: int = 300, ws_pause_s: float = 300.0, http_heads_s: float = 1.0,
                 log: Callable[..., None] | None = None):
        self.chain_id = chain_id
        self.ws_heads, self.ws_logs = ws_heads, ws_logs
        self.read, self.logs = read, logs
        self.clock = clock
        self.reconcile_blocks = max(1, reconcile_blocks)
        self.max_head_jump = max_head_jump
        self.ws_pause_s, self.http_heads_s = ws_pause_s, http_heads_s
        self.limits = {h: (max(1, b), max(1, a)) for h, (b, a) in logs_limits.items()}
        caps = [self._cap(n.host) for n in logs.nodes] or [(STEP_MAX, 1000)]
        self.max_blocks = min(STEP_MAX, max(b for b, _ in caps))   # шаг дочитки и окно догона (10 шагов)
        self.max_addrs = max(a for _, a in caps)                    # для оценок (tools.seed_books)
        self._log = log or (lambda kind, **kw: None)
        self.head: Head | None = None
        self.head_event = asyncio.Event()
        self._head_cbs: list[Callable[[Head], None]] = []
        self._log_cbs: list[Callable[[dict], None]] = []
        self._gap_cbs: list[Callable[[int, int], None]] = []   # дыра в логах (frm, upto): события потеряны
        self.addresses: list[str] = []           # адреса логов (lower), меняются через set_addresses
        self._addr_ver = 0
        self._seen: dict[tuple[str, int], int] = {}   # ключ лога → блок (для дедупа и проверки полноты HTTP)
        self._src: dict[tuple[str, int], str] = {}    # ключ лога из WS → узел (виновник фантома)
        self._short: dict[tuple[str, int], int] = {}  # ключ → недостач подряд в HTTP-дочитке
        self._cursor: int | None = None           # последний блок, дочитанный HTTP полностью
        self._reconciling = False                 # одна дочитка за раз (курсор общий)
        self._ws_rejects: dict[str, int] = {}     # url → отказов WS подряд (пауза растёт)
        self.ws_state: dict[str, list] = {}       # «поток|узел» → [с какого времени, жив, обрывов] — бот /rpc
        self.stats = {"heads": 0, "dup": 0, "gap": 0, "bad_chain": 0, "bad_jump": 0, "clock_alarm": 0,
                      "logs_ws": 0, "logs_http": 0, "http_short": 0, "reconcile_fail": 0, "removed": 0, "gap_skipped": 0,
                      "http_heads": 0, "ws_pause": 0, "ws_phantom": 0, "first": {}}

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
        crossed = cur is None or h.n // self.reconcile_blocks != cur.n // self.reconcile_blocks   # головы по HTTP идут через блок
        if self.addresses and crossed and not self._reconciling:
            asyncio.get_running_loop().create_task(self.reconcile(h.n))
        return True

    async def _ws_session(self, url: str, sub: list, on_item: Callable[[dict], object], ver: int | None = None) -> bool:
        """Одно WS-соединение: chainId → подписка → поток. Возврат — переподключиться; True — узел отказал (пауза)."""
        src = host(url)
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect(url, heartbeat=20, timeout=aiohttp.ClientWSTimeout(ws_close=5)) as ws:
                await ws.send_json({"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []})
                await ws.send_json({"jsonrpc": "2.0", "id": 2, "method": "eth_subscribe", "params": sub})
                checked = False
                got = 0
                async for msg in ws:
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        break
                    data = json.loads(msg.data)
                    if data.get("id") == 1:
                        if "error" in data or not data.get("result"):   # отказ узла (лимит), не чужая цепь (drpc 17.12: 42 ложных)
                            self._log("feed_sub_error", src=src, err=str(data.get("error"))[:200])
                            return True
                        cid = int(data["result"], 16)
                        if cid != self.chain_id:
                            self.stats["bad_chain"] += 1
                            self._log("feed_bad_chain", src=src, chain=cid)
                            return True
                        checked = True
                        continue
                    if data.get("id") == 2 and "error" in data:
                        self._log("feed_sub_error", src=src, err=str(data["error"])[:200])
                        return True
                    if not checked or data.get("method") != "eth_subscription":
                        continue
                    if ver is not None and ver != self._addr_ver:
                        return False               # адреса сменились — переподписка
                    got += 1
                    res = on_item(data["params"]["result"])
                    if asyncio.iscoroutine(res):
                        await res
        return got == 0                            # закрыл, ничего не отдав (drpc 17.12) — тоже отказ

    async def _ws_loop(self, url: str, kind: str) -> None:
        backoff = 1.0
        while True:
            t0 = time.monotonic()
            reject = False
            ws = self.ws_state.setdefault(f"{kind}|{host(url)}", [time.time(), False, 0])
            ws[0], ws[1] = time.time(), True
            try:
                if kind == "heads":
                    reject = await self._ws_session(url, ["newHeads"],
                                                    lambda h, u=url: self.accept_head(parse_head(h, host(u))))
                else:
                    if not self.addresses:
                        await asyncio.sleep(1.0)
                        continue
                    ver = self._addr_ver
                    reject = await self._ws_session(url, ["logs", {"address": self.addresses}],
                                                    lambda lg, u=url: self._accept_log(lg, "ws", host(u)), ver)
            except asyncio.CancelledError:
                raise
            except Exception as e:                 # noqa: BLE001 — обрыв: переподключение
                reject = isinstance(e, aiohttp.WSServerHandshakeError) and e.status in _WS_REJECT
                self._log("feed_ws_error", src=host(url), stream=kind, err=f"{type(e).__name__}: {e}"[:160])
            ws[0], ws[1], ws[2] = time.time(), False, ws[2] + 1
            if reject and time.monotonic() - t0 > 30:
                reject = False                     # сессия жила — обычный обрыв (тихий набор адресов закрыт по простою)
            if reject:                             # узел отказал — не долбить: частые повторы держат его в 429
                k = self._ws_rejects[url] = self._ws_rejects.get(url, 0) + 1
                self.stats["ws_pause"] += 1
                backoff = 1.0
                await asyncio.sleep(min(self.ws_pause_s, 10.0 * 6 ** (k - 1)))
                continue
            self._ws_rejects.pop(url, None)
            backoff = 1.0 if time.monotonic() - t0 > 30 else min(backoff * 2, 10.0)
            await asyncio.sleep(backoff)

    async def _http_heads_loop(self) -> None:
        """Запас голов: WS молчит дольше `http_heads_s` — голова по HTTP (пока WS живы — ни одного запроса)."""
        while True:
            await asyncio.sleep(self.http_heads_s)
            if self.head is not None and time.time() - self.head.t_recv < self.http_heads_s:
                continue
            try:
                r = await self.read.get_block("latest")
                if r.ok:
                    self.stats["http_heads"] += 1
                    await self.accept_head(parse_head(r.value, "http:" + (r.node or "?")))
            except asyncio.CancelledError:
                raise
            except Exception as e:                 # noqa: BLE001 — запасной путь не роняет поток
                self._log("feed_http_head_error", err=f"{type(e).__name__}: {e}"[:160])

    # ── логи ───────────────────────────────────────────────────────────────────────────────────────
    def _accept_log(self, lg: dict, via: str, src: str = "") -> bool:
        if lg.get("removed"):
            self.stats["removed"] += 1
            k = log_key(lg)                        # реорг: лог больше не в цепи — HTTP его не вернёт, курсор не держать
            b = self._seen.pop(k, None)
            self._src.pop(k, None)
            self._short.pop(k, None)
            if b is not None:                      # уже применён потребителями — пусть перечитают (пулы: invalidate)
                self._notify_gap(b, b)
            return False
        if lg.get("address", "").lower() not in self.addresses:
            return False
        k = log_key(lg)
        if k in self._seen:
            return False
        self._seen[k] = int(lg.get("blockNumber", "0x0"), 16)
        if src:
            self._src[k] = src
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
        upto = head_n - HEAD_MARGIN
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
        res = await self._get_logs(frm, upto, list(self.addresses))
        if res is None:
            self.stats["reconcile_fail"] += 1
            return
        got = {log_key(lg) for part in res for lg in part}
        short = [k for k, b in self._seen.items() if frm <= b <= upto and k not in got]
        for k in short:
            self._short[k] = self._short.get(k, 0) + 1
        phantom = [k for k in short if self._short[k] >= PHANTOM_TRIES]
        for k in phantom:                           # N дочиток подряд (круг узлов) не вернули — лога нет в цепи
            self.stats["ws_phantom"] += 1
            self._log("feed_ws_phantom", src=self._src.get(k, ""), block=self._seen.get(k), tx=k[0], idx=k[1])
            b = self._seen.get(k)
            for d in (self._seen, self._src, self._short):
                d.pop(k, None)
            if b is not None:                      # применён потребителями — перечитать (ревью 17.12, 4-й проход)
                self._notify_gap(b, b)
        if len(short) > len(phantom):
            self.stats["http_short"] += len(short) - len(phantom)
            self._log("feed_http_short", frm=frm, upto=upto, missing=len(short) - len(phantom))
            return                                  # узел отдал неполно: курсор не двигаем, повтор на следующей
        for lg in sorted((lg for part in res for lg in part),
                         key=lambda x: (int(x["blockNumber"], 16), int(x["logIndex"], 16))):
            self._accept_log(lg, "http")
        self._cursor = upto
        self._short.clear()                         # дочитка сдана — недостач нет
        for k in [k for k, b in self._seen.items() if b < upto - 1000]:
            del self._seen[k]
            self._src.pop(k, None)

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
            batch = ranges[i:i + parallel]
            res = await self._get_logs(batch[0][0], batch[-1][1], addrs, flt)
            if res is None:
                self.stats["reconcile_fail"] += 1
                return done
            for lg in sorted((lg for part in res for lg in part),
                             key=lambda x: (int(x["blockNumber"], 16), int(x["logIndex"], 16))):
                self._accept_log(lg, "http")
            done = ranges[min(i + parallel, len(ranges)) - 1][1]
        return done

    def _notify_gap(self, frm: int, upto: int) -> None:
        for cb in self._gap_cbs:
            try:
                cb(frm, upto)
            except Exception as e:                 # noqa: BLE001 — сбой потребителя не стопорит курсор
                self._log("gap_cb_error", err=f"{type(e).__name__}: {e}"[:200])

    def _cap(self, h: str) -> tuple[int, int]:
        return self.limits.get(h, (STEP_MAX, 1000))

    def _split(self, h: str, frm: int, upto: int, addrs: list[str]) -> list[tuple[int, int, list[str]]]:
        b, a = self._cap(h)
        return [(x, min(x + b - 1, upto), addrs[k:k + a]) for x in range(frm, upto + 1, b) for k in range(0, len(addrs), a)]

    def _logs_nodes(self, blocks: int, n_addrs: int) -> list:
        """Узлы пула логов: здоровые первыми, среди них — кому нужно меньше запросов (порядок пула — круговой)."""
        now = time.monotonic()

        def key(n) -> tuple[bool, int]:
            b, a = self._cap(n.host)
            bad = getattr(n, "fail_until", 0.0) > now or rate_limited(getattr(n, "url", ""), now)
            return bad, -(-blocks // b) * -(-n_addrs // a)
        return sorted(self.logs.order(), key=key)

    async def _get_logs(self, frm: int, upto: int, addrs: list[str], flt: dict | None = None) -> list[list[dict]] | None:
        """getLogs [frm, upto] по адресам: куски под потолки узла, который их берёт; несданные — следующему узлу.
        None — какой-то кусок не сдал ни один узел (курсор не двигать)."""
        pending = [(frm, upto, addrs)]
        out: list[list[dict]] = []
        sem = asyncio.Semaphore(LOGS_PARALLEL)

        dead: set[int] = set()                     # узлы, отказавшие В ЭТОМ проходе (больные с прошлых — пробуем: «сбойны все —
                                                   # пробуем все», ревью 17.12)

        async def one(n, a: int, b: int, ad: list[str]) -> Res:
            async with sem:
                if id(n) in dead:                    # узел уже отказал в этом проходе — остаток сразу дальше
                    return Res(FAIL, error="узел отказал в этом проходе")
                r = await self.logs.call("eth_getLogs", [{"fromBlock": hex(a), "toBlock": hex(b), "address": ad,
                                                          **(flt or {})}], nodes=[n])
                if not (r.ok and isinstance(r.value, list)):
                    dead.add(id(n))
                return r
        for n in self._logs_nodes(upto - frm + 1, len(addrs)):
            parts = [p for a, b, ad in pending for p in self._split(n.host, a, b, ad)]
            res = await asyncio.gather(*(one(n, *p) for p in parts))
            failed = [p for p, r in zip(parts, res) if not (r.ok and isinstance(r.value, list))]
            out += [r.value for r in res if r.ok and isinstance(r.value, list)]
            if not failed:
                return out
            n.fail_until = max(getattr(n, "fail_until", 0.0), time.monotonic() + getattr(self.logs, "cooldown_s", 5.0))
            pending = _merge(failed)                   # и NEG (потолок узла) понижает узел; куски — склеить обратно
        return None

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
        if self.http_heads_s > 0:
            out.append(loop.create_task(self._http_heads_loop(), name="http_heads"))
        return out
