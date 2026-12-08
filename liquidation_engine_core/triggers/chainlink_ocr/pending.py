"""Триггер «transmit в pending» (S3, 16.10.2026; ← research ms_g4_gnosis_send.py: Node + poll_pending, без Sender).

Блок `pending` узла = его пул (G1: 95% tx видны так заранее, transmit p50 ≈ 1.9 с до блока). Опрос каждого узла
`rpc.pending` раз в `pending_poll_s` со сдвигом (2 узла × 0.4 с → снимок каждые 0.2 с). На каждую tx — дешёвая
классификация (`transmit_agg`), разбор ABI — только transmit наших фидов. Дедуп по хешу; «увидели» — время
первого появления по КАЖДОМУ узлу (кто раньше — для S6) и номер pending, где tx увидели впервые (полнота S3).

Группа: все transmit, что лежат в снимке pending-блока pn. Новый хеш в группе pn → `on_transmits(pn, parent_ts,
[все transmit снимка], t_seen)` в отдельном потоке (опрос не ждёт eth_call). Transmit, переехавший в pn + 1
(не влез в блок), в новом pn — снова новый для группы: пересчёт на новый блок (S4 стреляет в новый блок).

Голова (номер → timestamp) — отдельный лёгкий поток раз в секунду: time блока pn = ts(pn − 1) + block_s
(timestamp pending у Nethermind = родитель + 12 с — ему не верим). Нет ts родителя в кэше → один запрос.
"""
from __future__ import annotations

import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

from core import config
from core.rpc import Node, Pool, rate_limited
from triggers.chainlink_ocr.decode import Transmit, any_agg, from_tx, transmit_agg

KEEP_S = 900                 # сколько помним хеши (дедуп и сверка полноты)


class PendingWatcher:
    def __init__(self, net: config.Net, on_transmits, log=print, poll_s: float | None = None,
                 head: Pool | None = None, timeout: float = 2.0, shadow=None):
        self.net = net
        self.on_transmits = on_transmits
        self.log = log
        self.poll_s = poll_s or net.pending_poll_s
        self.timeout = timeout
        self.nodes = [Node(u, timeout) for u in net.rpc_pending]
        self.head = head or Pool(net.rpc_read, "head", timeout=3, spread=True)
        self.feeds = set(net.feeds)
        self._lock = threading.Lock()
        self.seen: dict[str, float] = {}                         # hash → t первого появления (любой узел)
        self.seen_by: dict[str, dict[str, float]] = {}            # transmit hash → {узел: t}
        self.seen_pn: dict[str, int] = {}                         # hash → номер pending, где увидели впервые
        self.tx_of: dict[str, Transmit] = {}
        self.groups: dict[int, set[str]] = defaultdict(set)       # pn → хеши, по которым уже звали on_transmits
        self.heads: dict[int, int] = {}                           # номер → timestamp
        self.exec = ThreadPoolExecutor(max_workers=1, thread_name_prefix="detect")
        # тень (только приёмка S3): transmit ЧУЖИХ агрегаторов OCR → shadow(pn, parent_ts, tr, t_seen) в своём потоке,
        # чтобы замерить путь «увидели → список» на живом потоке transmit, не задерживая наши обнаружения
        self.shadow = shadow
        self.shadow_exec = ThreadPoolExecutor(max_workers=1, thread_name_prefix="shadow") if shadow else None
        self.shadow_seen: set[str] = set()
        self.stats = {"polls": 0, "poll_err": defaultdict(int), "transmits": 0, "groups": 0, "first": defaultdict(int),
                      "poll_ms_max": 0.0, "decode_err": 0, "shadow_undecodable": 0}
        self._t_prune = time.monotonic()

    # ── голова ──────────────────────────────────────────────────────────────────────────────────
    def parent_ts(self, pn: int) -> int | None:
        """ts блока pn − 1: кэш головы → пул чтения → узлы pending (их pending = pn, значит pn − 1 у них есть;
        узел чтения может ещё не знать свежий блок и ответить null — это не «блока нет»)."""
        ts = self.heads.get(pn - 1)
        if ts is not None:
            return ts
        r = self.head.get_block(pn - 1)
        if not (r.ok and r.value):
            for n in self.nodes:
                r = n.call("eth_getBlockByNumber", [hex(pn - 1), False], self.timeout)
                if r.ok and r.value:
                    break
        if r.ok and r.value:
            ts = self.heads[pn - 1] = int(r.value["timestamp"], 16)
        return ts

    def _head_loop(self, stop: threading.Event) -> None:
        while not stop.is_set():
            r = self.head.get_block("latest")
            if r.ok and r.value:
                self.heads[int(r.value["number"], 16)] = int(r.value["timestamp"], 16)
                if len(self.heads) > 256:
                    for k in sorted(self.heads)[:-128]:
                        self.heads.pop(k, None)
            stop.wait(1.0)

    # ── опрос ───────────────────────────────────────────────────────────────────────────────────
    def handle(self, node: str, block: dict, t: float) -> list[Transmit] | None:
        """Снимок pending одного узла → группа transmit для on_transmits (или None, если нового нет)."""
        pn = int(block["number"], 16)
        base = int(block.get("baseFeePerGas") or "0x0", 16)
        txs = block.get("transactions") or []
        cur: list[Transmit] = []
        new = False
        with self._lock:
            for i, tx in enumerate(txs):
                h = tx["hash"].lower()
                if h not in self.seen:
                    self.seen[h] = t
                    self.seen_pn[h] = pn                  # все tx: полнота pending по любому фиду (аудит S3)
                if transmit_agg(tx, self.feeds) is None:
                    if self.shadow and h not in self.shadow_seen and any_agg(tx):
                        self.shadow_seen.add(h)
                        self.shadow_exec.submit(self._shadow, pn, tx, i, base, t)
                    continue
                tr = self.tx_of.get(h)
                if tr is None or tr.idx != i:
                    try:
                        tr = from_tx(tx, i, base, self.feeds)
                    except Exception as e:              # noqa: BLE001 — кривой calldata: считаем, не падаем
                        self.stats["decode_err"] += 1
                        self.log(f"pending {node}: разбор {h}: {type(e).__name__}: {str(e)[:100]}")
                        tr = None
                    if tr is None:
                        continue
                    if h not in self.tx_of:
                        self.stats["transmits"] += 1
                    self.tx_of[h] = tr
                by = self.seen_by.setdefault(h, {})
                if node not in by:
                    by[node] = t
                    if len(by) == 1:
                        self.stats["first"][node] += 1
                cur.append(tr)
                if h not in self.groups[pn]:
                    self.groups[pn].add(h)
                    new = True
            if not new:
                return None
            for tr in cur:
                self.groups[pn].add(tr.hash)
            self.stats["groups"] += 1
        return cur

    def _shadow(self, pn: int, tx: dict, i: int, base: int, t: float) -> None:
        try:
            try:
                tr = from_tx(tx, i, base, {any_agg(tx)})
            except Exception:                           # noqa: BLE001 — чужой формат отчёта: не наш путь
                self.stats["shadow_undecodable"] += 1
                return
            ts = self.parent_ts(pn)
            if tr and ts is not None:
                self.shadow(pn, ts, tr, t)
        except Exception as e:                          # noqa: BLE001
            self.log(f"тень {pn:,}: {type(e).__name__}: {str(e)[:150]}")

    def _poll_loop(self, node: Node, stop: threading.Event, offset: float) -> None:
        stop.wait(offset)
        while not stop.is_set():
            t0 = time.monotonic()
            if rate_limited(node.url, t0):              # RL (30.11): узел на карантине 429 — не долбим, ждём
                self.stats["rate_skip"] = self.stats.get("rate_skip", 0) + 1
                stop.wait(self.poll_s)
                continue
            r = node.call("eth_getBlockByNumber", ["pending", True], self.timeout)
            t = time.time()
            self.stats["polls"] += 1
            self.stats["poll_ms_max"] = max(self.stats["poll_ms_max"], r.ms)
            if r.ok and r.value and r.value.get("number"):
                grp = self.handle(node.host, r.value, t)
                if grp:
                    pn = int(r.value["number"], 16)
                    # группа полна, когда увидели её самый поздний transmit (любым узлом)
                    t_seen = max(min(self.seen_by[x.hash].values()) for x in grp)
                    self.exec.submit(self._fire, pn, grp, t_seen)
            else:
                self.stats["poll_err"][node.host] += 1
                if self.stats["poll_err"][node.host] % 50 == 1:
                    self.log(f"pending {node.host}: {r.status} {r.error[:100]}")
            if time.monotonic() - self._t_prune > 60:
                self._prune()
            stop.wait(max(0.0, self.poll_s - (time.monotonic() - t0)))

    def _fire(self, pn: int, grp: list[Transmit], t_seen: float) -> None:
        try:
            ts = self.parent_ts(pn)
            if ts is None:
                self.log(f"pending {pn:,}: нет timestamp родителя — пропуск группы {len(grp)} transmit")
                return
            self.on_transmits(pn, ts, grp, t_seen)
        except Exception as e:                          # noqa: BLE001 — обработчик не должен убить опрос
            self.log(f"on_transmits {pn:,}: {type(e).__name__}: {str(e)[:200]}")

    def _prune(self) -> None:
        self._t_prune = time.monotonic()
        lim = time.time() - KEEP_S
        with self._lock:
            for h in [h for h, t in self.seen.items() if t < lim]:
                self.seen.pop(h, None)
                self.seen_by.pop(h, None)
                self.seen_pn.pop(h, None)
                self.tx_of.pop(h, None)
                self.shadow_seen.discard(h)
            top = max(self.groups, default=0)
            for pn in [pn for pn in self.groups if pn < top - 200]:
                self.groups.pop(pn, None)

    def start(self, stop: threading.Event) -> list[threading.Thread]:
        th = [threading.Thread(target=self._head_loop, args=(stop,), daemon=True, name="head")]
        for i, n in enumerate(self.nodes):
            th.append(threading.Thread(target=self._poll_loop, args=(n, stop, i * self.poll_s / len(self.nodes)),
                                       daemon=True, name=f"pending-{n.host}"))
        for t in th:
            t.start()
        return th
