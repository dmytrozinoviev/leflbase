"""Пул JSON-RPC без web3 (S1, 15.10.2026).

Каждый ответ — один из трёх исходов (feedback «сбой RPC ≠ отрицательный ответ»):
    OK   — узел ответил результатом;
    NEG  — узел ответил ошибкой ПРО ЗАПРОС (реверт, nonce too low, already known…) — это вердикт, другие узлы не спрашиваем;
    FAIL — сбой транспорта / лимит / узел не умеет метод — НЕ вердикт: сразу следующий узел (фолбэк ДО вердикта).
FAIL пула = сбой всех узлов. Решающие проверки обязаны различать NEG и FAIL.

Сеанс requests — на поток и узел (requests.Session не потокобезопасен), keep-alive, без повторов urllib3.

RL (30.11.2026): лимит узла (HTTP 429 / «rate limit») — карантин URL на `RATE_COOLDOWN_S` ОБЩИЙ для всех пулов и
опросчиков pending (у одного URL их до семи: книга, detect, ref, head, live, pending…); раньше первый узел toml
получал всю нагрузку, а после 429 возвращался через 5 с — петля 429 → книга стоит → рестарт (755 за 7 суток).
`Pool(spread=True)` — круговой порядок здоровых узлов (фоновые пулы: книга, аудит, голова); горячие пулы (detect,
симуляция, отправка) — порядок toml, как было.
"""
from __future__ import annotations

import itertools
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

import requests
from requests.adapters import HTTPAdapter

OK, NEG, FAIL = "ok", "neg", "fail"
_HEADERS = {"Content-Type": "application/json", "User-Agent": "lec/1"}

# Ошибки JSON-RPC, которые говорят о состоянии УЗЛА, а не о запросе → FAIL (пробуем следующий).
_TRANSIENT_CODES = {-32001, -32005, -32029, -32601, -32603, 429}
_TRANSIENT_WORDS = ("rate limit", "too many", "limit exceeded", "timeout", "timed out", "header not found",
                    "busy", "unavailable", "capacity", "overload", "try again", "internal error",
                    "missing trie node", "not supported", "method not found", "does not exist/is not available",
                    "upstream", "backend", "no healthy", "quota",
                    "specify an address", "unknown block", "block not found",
                    "beyond current head",
                    "addresses per request", "addresses is allowed")   # RL: лимит адресов в фильтре getLogs — узел   # RL: -32602 gateway — окно getLogs за головой ЭТОГО узла, не про запрос   # publicnode: getLogs без адреса не отдаёт — ограничение узла (S3)
# Явно про запрос — NEG даже при «транзиентном» коде (Nethermind кладёт реверт в -32015 / -32000).
_REQUEST_WORDS = ("revert", "nonce too low", "already known", "alreadyknown", "known transaction",
                  "insufficient funds", "underpriced", "nonce too high", "intrinsic gas", "invalid sender",
                  "out of gas", "gas required exceeds", "exceeds block gas limit", "oldnonce", "invalid opcode",
                  "insufficientfunds")


def classify_error(err: Any) -> str:
    """JSON-RPC error → NEG (про запрос) или FAIL (про узел)."""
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


@dataclass
class Res:
    status: str
    value: Any = None
    error: str = ""
    node: str = ""
    ms: float = 0.0
    tried: list[str] = field(default_factory=list)   # «узел: ошибка» по сбоям до этого ответа

    @property
    def ok(self) -> bool:
        return self.status == OK

    def __bool__(self) -> bool:   # if res: — только OK
        return self.status == OK

    def unwrap(self) -> Any:
        if self.status != OK:
            raise RuntimeError(f"{self.status} {self.node}: {self.error}")
        return self.value


RATE_COOLDOWN_S = 30.0
_RATE_UNTIL: dict[str, float] = {}            # url → monotonic: до какого момента узел на карантине лимита (все пулы)
_RATE_WORDS = ("http 429", "rate limit", "too many", "usage limit", "limit exceeded", "quota")


def is_rate_limited(err: str) -> bool:
    e = (err or "").lower()
    return any(w in e for w in _RATE_WORDS)


def rate_limited(url: str, now: float | None = None) -> bool:
    return _RATE_UNTIL.get(url, 0.0) > (time.monotonic() if now is None else now)


def host(url: str) -> str:
    return url.split("//", 1)[-1].split("/", 1)[0]


class Node:
    def __init__(self, url: str, timeout: float = 3.0):
        self.url = url
        self.host = host(url)
        self.timeout = timeout
        self._local = threading.local()
        self._id = 0
        self._id_lock = threading.Lock()
        self.fail_until = 0.0      # после сбоя узел уходит в конец очереди на cooldown
        self.n_ok = self.n_neg = self.n_fail = 0

    def _session(self) -> requests.Session:
        s = getattr(self._local, "s", None)
        if s is None:
            s = requests.Session()
            ad = HTTPAdapter(pool_connections=1, pool_maxsize=4, max_retries=0)
            s.mount("https://", ad)
            s.mount("http://", ad)
            self._local.s = s
        return s

    def call(self, method: str, params: list, timeout: float | None = None) -> Res:
        with self._id_lock:
            self._id += 1
            rid = self._id
        body = json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}).encode()
        t0 = time.perf_counter()
        try:
            r = self._session().post(self.url, data=body, headers=_HEADERS, timeout=timeout or self.timeout)
            ms = (time.perf_counter() - t0) * 1000
            if r.status_code != 200:
                self.n_fail += 1
                if r.status_code == 429:
                    _RATE_UNTIL[self.url] = time.monotonic() + RATE_COOLDOWN_S
                return Res(FAIL, error=f"HTTP {r.status_code} {r.text[:120]}", node=self.host, ms=ms)
            data = r.json()
        except Exception as e:                    # noqa: BLE001 — транспорт / JSON: всегда FAIL
            self.n_fail += 1
            self._local.s = None                  # битое соединение — новый сеанс
            return Res(FAIL, error=f"{type(e).__name__}: {str(e)[:120]}", node=self.host,
                       ms=(time.perf_counter() - t0) * 1000)
        if isinstance(data, dict) and "error" in data:
            st = classify_error(data["error"])
            if st == NEG:
                self.n_neg += 1
            else:
                self.n_fail += 1
                if is_rate_limited(json.dumps(data["error"])):
                    _RATE_UNTIL[self.url] = time.monotonic() + RATE_COOLDOWN_S
            return Res(st, value=data["error"], error=json.dumps(data["error"])[:240], node=self.host, ms=ms)
        if not isinstance(data, dict) or "result" not in data:
            self.n_fail += 1
            return Res(FAIL, error=f"нет result: {str(data)[:120]}", node=self.host, ms=ms)
        self.n_ok += 1
        return Res(OK, value=data["result"], node=self.host, ms=ms)


_EXEC = ThreadPoolExecutor(max_workers=24, thread_name_prefix="rpc")


class Pool:
    """Узлы по порядку из toml; сбойный узел на `cooldown_s` уходит в конец, но не выключается (все сбойные — пробуем все)."""

    def __init__(self, urls: list[str], name: str = "", timeout: float = 3.0, cooldown_s: float = 5.0,
                 spread: bool = False):
        if not urls:
            raise ValueError(f"пул {name}: нет узлов")
        self.name = name
        self.nodes = [Node(u, timeout) for u in urls]
        self.cooldown_s = cooldown_s
        self.spread = spread
        self._rr = itertools.count()

    def _order(self) -> list[Node]:
        now = time.monotonic()
        nodes = self.nodes
        if self.spread and len(nodes) > 1:
            k = next(self._rr) % len(nodes)
            nodes = nodes[k:] + nodes[:k]
        # стабильная: среди здоровых — порядок toml (или круговой при spread); сбойные и на карантине лимита — в конец
        return sorted(nodes, key=lambda n: n.fail_until > now or rate_limited(n.url, now))

    def call(self, method: str, params: list, timeout: float | None = None) -> Res:
        tried: list[str] = []
        t0 = time.perf_counter()
        for n in self._order():
            r = n.call(method, params, timeout)
            if r.status != FAIL:
                r.tried = tried
                r.ms = (time.perf_counter() - t0) * 1000
                return r
            n.fail_until = time.monotonic() + self.cooldown_s
            tried.append(f"{n.host}: {r.error}")
        return Res(FAIL, error="; ".join(tried)[:400], node=self.name, tried=tried,
                   ms=(time.perf_counter() - t0) * 1000)

    def call_all(self, method: str, params: list, timeout: float | None = None) -> list[Res]:
        """Один запрос на каждый узел параллельно (nonce на старте, chainId, fan-out отправки)."""
        futs = [_EXEC.submit(n.call, method, params, timeout) for n in self.nodes]
        return [f.result() for f in futs]

    # ── частые методы ───────────────────────────────────────────────────────────────────────────
    def chain_id(self) -> Res:
        return _map(self.call("eth_chainId", []), _int)

    def block_number(self) -> Res:
        return _map(self.call("eth_blockNumber", []), _int)

    def get_block(self, tag: int | str = "latest", full: bool = False) -> Res:
        return self.call("eth_getBlockByNumber", [_tag(tag), full])

    def nonce(self, addr: str, tag: str = "pending") -> Res:
        return _map(self.call("eth_getTransactionCount", [addr, tag]), _int)

    def balance(self, addr: str, tag: str = "latest") -> Res:
        return _map(self.call("eth_getBalance", [addr, tag]), _int)

    def eth_call(self, to: str, data: bytes | str, block: int | str = "latest", *, frm: str | None = None,
                 state: dict | None = None, block_ovr: dict | None = None, gas: int | None = None,
                 timeout: float | None = None) -> Res:
        """eth_call → Res с bytes. state = {addr: {"code": "0x…", "stateDiff": {…}}}, block_ovr = {"time": "0x…"}.
        Реверт — NEG (вердикт контракта), не FAIL."""
        tx: dict[str, Any] = {"to": to, "data": data if isinstance(data, str) else "0x" + data.hex()}
        if frm:
            tx["from"] = frm
        if gas:
            tx["gas"] = hex(gas)
        params: list[Any] = [tx, _tag(block)]
        if state or block_ovr:
            params.append(state or {})
        if block_ovr:
            params.append(block_ovr)
        return _map(self.call("eth_call", params, timeout), lambda h: bytes.fromhex(h[2:]))


def _tag(b: int | str) -> str:
    return hex(b) if isinstance(b, int) else b


def _int(h: str) -> int:
    return int(h, 16)


def _map(r: Res, fn) -> Res:
    if r.status == OK:
        try:
            r.value = fn(r.value)
        except Exception as e:                    # noqa: BLE001 — кривой ответ узла = сбой, не вердикт
            r.status, r.error = FAIL, f"разбор: {type(e).__name__}: {e}"[:200]
    return r
