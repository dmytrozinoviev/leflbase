"""Пул JSON-RPC без web3, asyncio + aiohttp (перенос lec core/rpc.py, 15.10–30.11.2026).

Каждый ответ — один из трёх исходов (урок 16: «сбой RPC ≠ отрицательный ответ»):
    OK   — узел ответил результатом;
    NEG  — узел ответил ошибкой ПРО ЗАПРОС (реверт, nonce too low, already known…) — вердикт, другие узлы не спрашиваем;
    FAIL — транспорт, лимит, узел не умеет метод — НЕ вердикт: сразу следующий узел (урок 17: фолбэк до вердикта).
FAIL пула = сбой всех узлов. Решающие проверки обязаны различать NEG и FAIL.

Лимит узла (429 / «rate limit» / «quota») — карантин URL на `rate_cooldown_s`, общий для всех пулов (у одного URL
бывает несколько потребителей). Счётчик «узел × пул × метод» — с первого дня (урок 18, бюджет ключей): `counts()`.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable

import aiohttp

OK, NEG, FAIL = "ok", "neg", "fail"
_HEADERS = {"Content-Type": "application/json", "User-Agent": "le2/1"}   # publicnode без User-Agent отвечает 403

_TRANSIENT_CODES = {-32001, -32005, -32011, -32029, -32601, -32603, 429}
_TRANSIENT_WORDS = ("rate limit", "too many", "limit exceeded", "timeout", "timed out", "header not found",
                    "busy", "unavailable", "capacity", "overload", "try again", "internal error",
                    "missing trie node", "not supported", "method not found", "does not exist/is not available",
                    "upstream", "backend", "no healthy", "quota", "daily", "credits",
                    "specify an address", "unknown block", "block not found", "beyond current head",
                    "addresses per request", "addresses is allowed", "block range")
# Явно про запрос — NEG даже при «транзиентном» коде (узлы кладут реверт в -32000 / -32015).
_REQUEST_WORDS = ("revert", "nonce too low", "already known", "alreadyknown", "known transaction",
                  "insufficient funds", "underpriced", "nonce too high", "intrinsic gas", "invalid sender",
                  "out of gas", "gas required exceeds", "exceeds block gas limit", "invalid opcode",
                  "validity window", "predicate")
_RATE_WORDS = ("http 429", "rate limit", "too many", "usage limit", "limit exceeded", "quota", "daily", "credits")


def classify_error(err: Any) -> str:
    """Ошибка JSON-RPC → NEG (про запрос) или FAIL (про узел)."""
    if isinstance(err, dict):
        code = err.get("code")
        text = f"{err.get('message', '')} {err.get('data', '')}".lower()
    else:
        code, text = None, str(err).lower()
    if any(w in text for w in _REQUEST_WORDS):
        return NEG
    if code in _TRANSIENT_CODES or any(w in text for w in _TRANSIENT_WORDS):
        return FAIL
    return NEG


def is_rate_limited(err: str) -> bool:
    e = (err or "").lower()
    return any(w in e for w in _RATE_WORDS)


def host(url: str) -> str:
    return url.split("//", 1)[-1].split("/", 1)[0]


@dataclass
class Res:
    status: str
    value: Any = None
    error: str = ""
    node: str = ""
    ms: float = 0.0
    tried: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status == OK

    def __bool__(self) -> bool:
        return self.status == OK

    def unwrap(self) -> Any:
        if self.status != OK:
            raise RpcError(f"{self.status} {self.node}: {self.error}")
        return self.value


class RpcError(RuntimeError):
    pass


_RATE_UNTIL: dict[str, float] = {}        # url → monotonic: до какого момента узел на карантине лимита (все пулы)
_COUNTS: Counter = Counter()              # (host, пул, метод, исход) → число вызовов
_TOTAL: dict[tuple, list] = {}            # (host, пул) → [ok, neg, fail, rate, сумма мс, макс мс] с запуска (бот /rpc)
_DAY: dict[str, Counter] = {}             # сутки UTC → узел → вызовов (квоты ключевых узлов: сброс провайдеров 00:00 UTC)
KEY_NAMES: dict[str, str] = {}            # URL ключевого узла → имя (infura-a…): два ключа одного хоста — разные строки
RATE_COOLDOWN_S = 30.0


def rate_limited(url: str, now: float | None = None) -> bool:
    return _RATE_UNTIL.get(url, 0.0) > (time.monotonic() if now is None else now)


def totals() -> dict:
    """Счётчики с запуска процесса по узлам и пулам, вызовы по суткам UTC (последние 2) — для бота."""
    return {"nodes": {f"{h}|{p}": v for (h, p), v in _TOTAL.items()},
            "day": {d: dict(c) for d, c in sorted(_DAY.items())[-2:]}}


def day_save(path) -> None:
    """Счётчики суток UTC — в файл (бот, раз в минуту): переживают рестарт (урок арб-движка 25.11: 4 рестарта —
    потолки ×4)."""
    import json
    import os
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        json.dump({d: dict(c) for d, c in sorted(_DAY.items())[-2:]}, f)
    os.replace(tmp, path)


def day_load(path) -> None:
    import json
    try:
        with open(path) as f:
            for d, c in json.load(f).items():
                _DAY.setdefault(d, Counter()).update(c)
    except (OSError, ValueError):
        pass


def counts(reset: bool = False) -> dict[tuple, int]:
    """Счётчик вызовов «узел × пул × метод × исход» с прошлого сброса (heartbeat пишет его в журнал)."""
    out = dict(_COUNTS)
    if reset:
        _COUNTS.clear()
    return out


class Node:
    def __init__(self, url: str, timeout: float = 3.0, pool: str = ""):
        self.url = url
        self.host = KEY_NAMES.get(url) or host(url)
        self.timeout = timeout
        self.pool = pool
        self._session: aiohttp.ClientSession | None = None
        self._ids = itertools.count(1)
        self.fail_until = 0.0

    def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            conn = aiohttp.TCPConnector(limit=8, ttl_dns_cache=300, keepalive_timeout=60)
            self._session = aiohttp.ClientSession(connector=conn, headers=_HEADERS)
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()

    def _count(self, method: str, status: str, ms: float = 0.0) -> None:
        _COUNTS[(self.host, self.pool, method, status)] += 1
        t = _TOTAL.setdefault((self.host, self.pool), [0, 0, 0, 0, 0.0, 0.0])
        t[{OK: 0, NEG: 1, FAIL: 2}.get(status, 3)] += 1
        t[4] += ms
        t[5] = max(t[5], ms)
        day = time.strftime("%Y-%m-%d", time.gmtime())
        if day not in _DAY:
            _DAY[day] = Counter()
            for d in sorted(_DAY)[:-3]:
                del _DAY[d]
        _DAY[day][self.host] += 1

    async def call(self, method: str, params: list, timeout: float | None = None) -> Res:
        body = {"jsonrpc": "2.0", "id": next(self._ids), "method": method, "params": params}
        t0 = time.perf_counter()
        try:
            async with self.session().post(self.url, json=body,
                                           timeout=aiohttp.ClientTimeout(total=timeout or self.timeout)) as r:
                text = await r.text()
                ms = (time.perf_counter() - t0) * 1000
                if r.status != 200:
                    limited = r.status == 429 or is_rate_limited(text)
                    if limited:
                        _RATE_UNTIL[self.url] = time.monotonic() + RATE_COOLDOWN_S
                    self._count(method, "rate" if limited else FAIL, ms)  # «rate» — только в счётчике heartbeat
                    return Res(FAIL, error=f"HTTP {r.status} {text[:120]}", node=self.host, ms=ms)
            data = json.loads(text)
        except Exception as e:                    # noqa: BLE001 — транспорт / JSON: всегда FAIL
            self._count(method, FAIL, (time.perf_counter() - t0) * 1000)
            return Res(FAIL, error=f"{type(e).__name__}: {str(e)[:120]}", node=self.host,
                       ms=(time.perf_counter() - t0) * 1000)
        if isinstance(data, dict) and "error" in data:
            st = classify_error(data["error"])
            err = json.dumps(data["error"], ensure_ascii=False)[:240]
            limited = st == FAIL and is_rate_limited(err)
            if limited:
                _RATE_UNTIL[self.url] = time.monotonic() + RATE_COOLDOWN_S
            self._count(method, "rate" if limited else st, ms)
            return Res(st, value=data["error"], error=err, node=self.host, ms=ms)
        if not isinstance(data, dict) or "result" not in data:
            self._count(method, FAIL, ms)
            return Res(FAIL, error=f"нет result: {str(data)[:120]}", node=self.host, ms=ms)
        self._count(method, OK, ms)
        return Res(OK, value=data["result"], node=self.host, ms=ms)


class Pool:
    """Узлы по порядку из конфига; сбойный уходит в конец на `cooldown_s`, но не выключается (сбойны все — пробуем все).
    spread=True — круговой порядок здоровых (фоновые пулы), иначе порядок конфига (горячие).
    reserve — запас (ключевые узлы в холодном пуле): в круг не входят, идут только за всеми здоровыми основными;
    при сбое основных — раньше сбойных основных. Квоты ключей не жгутся фоном (15.12: ≈56% холодных eth_call на ключах)."""

    def __init__(self, urls: list[str], name: str = "", timeout: float = 3.0, cooldown_s: float = 5.0,
                 spread: bool = False, reserve: list[str] | None = None):
        if not urls:
            raise ValueError(f"пул {name}: нет узлов")
        self.name = name
        self.primary = [Node(u, timeout, name) for u in urls]
        self.reserve = [Node(u, timeout, name) for u in reserve or [] if u not in urls]
        self.nodes = self.primary + self.reserve
        self.cooldown_s = cooldown_s
        self.spread = spread
        self._rr = itertools.count()

    def order(self) -> list[Node]:
        now = time.monotonic()
        nodes = self.primary
        if self.spread and len(nodes) > 1:
            k = next(self._rr) % len(nodes)
            nodes = nodes[k:] + nodes[:k]
        return sorted(nodes + self.reserve, key=lambda n: n.fail_until > now or rate_limited(n.url, now))

    async def call(self, method: str, params: list, timeout: float | None = None,
                   nodes: list[Node] | None = None) -> Res:
        tried: list[str] = []
        t0 = time.perf_counter()
        for n in nodes or self.order():
            r = await n.call(method, params, timeout)
            if r.status != FAIL:
                r.tried, r.ms = tried, (time.perf_counter() - t0) * 1000
                return r
            n.fail_until = time.monotonic() + self.cooldown_s
            tried.append(f"{n.host}: {r.error}")
        return Res(FAIL, error="; ".join(tried)[:400], node=self.name, tried=tried,
                   ms=(time.perf_counter() - t0) * 1000)

    async def call_all(self, method: str, params: list, timeout: float | None = None) -> list[Res]:
        return list(await asyncio.gather(*(n.call(method, params, timeout) for n in self.nodes)))

    async def close(self) -> None:
        await asyncio.gather(*(n.close() for n in self.nodes))

    # ── частые методы ──────────────────────────────────────────────────────────────────────────────
    async def chain_id(self) -> Res:
        return _map(await self.call("eth_chainId", []), _int)

    async def block_number(self) -> Res:
        return _map(await self.call("eth_blockNumber", []), _int)

    async def get_block(self, tag: int | str = "latest", full: bool = False) -> Res:
        r = await self.call("eth_getBlockByNumber", [_tag(tag), full])
        if r.ok and r.value is None:              # узел ещё не видел блок — не вердикт
            r.status, r.error = FAIL, "блок не найден"
        return r

    async def nonce(self, addr: str, tag: int | str = "latest") -> Res:
        return _map(await self.call("eth_getTransactionCount", [addr, _tag(tag)]), _int)

    async def balance(self, addr: str, tag: int | str = "latest") -> Res:
        return _map(await self.call("eth_getBalance", [addr, _tag(tag)]), _int)

    async def storage(self, addr: str, slot: int, tag: int | str = "latest") -> Res:
        return _map(await self.call("eth_getStorageAt", [addr, hex(slot), _tag(tag)]), _int)

    async def receipt(self, tx_hash: str) -> Res:
        """Квитанция; None у OK — tx пока не в цепи у этого узла (не вердикт «не легла»: судит счётчик nonce)."""
        return await self.call("eth_getTransactionReceipt", [tx_hash])

    async def eth_call(self, to: str, data: bytes | str, block: int | str = "latest", *, frm: str | None = None,
                       state: dict | None = None, gas: int | None = None, timeout: float | None = None) -> Res:
        """eth_call → Res с bytes. state = {addr: {"code": …, "stateDiff": {…}}}. Реверт — NEG (вердикт контракта)."""
        tx: dict[str, Any] = {"to": to, "data": data if isinstance(data, str) else "0x" + data.hex()}
        if frm:
            tx["from"] = frm
        if gas:
            tx["gas"] = hex(gas)
        params: list[Any] = [tx, _tag(block)]
        if state:
            params.append(state)
        return _map(await self.call("eth_call", params, timeout), lambda h: bytes.fromhex(h[2:]))


def _tag(b: int | str) -> str:
    return hex(b) if isinstance(b, int) else b


def _int(h: str) -> int:
    return int(h, 16)


def _map(r: Res, fn: Callable[[Any], Any]) -> Res:
    if r.status == OK:
        try:
            r.value = fn(r.value)
        except Exception as e:                    # noqa: BLE001 — кривой ответ узла = сбой, не вердикт
            r.status, r.error = FAIL, f"разбор: {type(e).__name__}: {e}"[:200]
    return r
