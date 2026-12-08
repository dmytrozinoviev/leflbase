"""SEQ (18.10, пролив 17.10 21:35): отправка в секвенсер Base мимо event loop.

Замер с хоста le-base: TCP до mainnet-sequencer.base.org 2 мс, TLS 35–45 мс, запрос по тёплому
соединению 10–15 мс. А выстрел на разлок Atlas (`unlock FIRE +5ms`) получал хэш через 401 / 870 мс:
отправка — корутина горячего loop'а, а тот же разлок будит в этот loop реактивный путь
(`LOOP_STALL 215–535ms … _morpho_dispatch / logger.write / ssl.write`). С 13.10 `[SNIPER] FIRE send`
p50 82 мс, p90 401 мс при сетевом поле ~12 мс. Мы ложились флешблоком позже бэкранеров (21:35:
Atlas idx 841 → мы idx 1013).

Здесь — BROADCAST_SEQ_THREAD_CONNS потоков, у каждого своё постоянное HTTPS-соединение (keep-alive,
пинг раз в BROADCAST_SEQ_THREAD_PING_SEC; секвенсер отвечает на чтение «method is not allowed», но
TCP/TLS держит). submit() — queue.put из любого потока (поток кадра разлока, hot loop), отправка
не ждёт ни loop, ни рассылку по узлам: та идёт как была и получает «already known» (хэш тот же).
Один raw_tx уходит отсюда один раз (дедуп по хэшу). Строка `[SEQ_DIRECT]` — очередь, запись в сокет,
ответ, от submit.

LANE (02.11 17:47, JitoSOL 5596): залп одной полосы (nonce 219–230) расходился по 4 соединениям общей
очереди — nonce 220 пришёл в секвенсер РАНЬШЕ 219 (conn0 write 2.5 мс против conn2 27.8 мс), стоял как
«будущий» и уехал во флешблок 6, хотя 219 сел в 5-й. Теперь у каждого соединения своя очередь, полоса
(адрес отправителя, `lane=`) закреплена за одним соединением → её цепочка уходит строго FIFO (залп — одним
POST-пачкой). Без lane — в самую короткую очередь. BROADCAST_SEQ_LANE_STICKY=0 — общая очередь, как было.
"""
from __future__ import annotations

import http.client
import json
import queue
import threading
import time
import zlib
from urllib.parse import urlsplit

import config

_q: "queue.Queue" = queue.Queue()
_qs: list = []                         # LANE: очередь каждого соединения (sticky); пусто — общая _q
_started = False
_start_lock = threading.Lock()
_sent: dict[str, float] = {}           # tx hash → когда поставлен (дедуп)
_sent_lock = threading.Lock()
# BFX (04.11): исход прямой отправки по хэшу — "pending" / "ok" / "known" / "err:…" / "fail:…".
# 03:03 15 tx ушли сюда с res=ok за 15–75 мс, а рассылка по узлам в зависшем loop отвалилась по
# таймауту → движок записал broadcast_fail, хотя все 15 сели (4 взятия «потеряны» в БД).
_results: dict[str, str] = {}
_stats = {"sent": 0, "ok": 0, "known": 0, "err": 0, "reconnect": 0, "dup": 0}


def enabled() -> bool:
    return bool(getattr(config, "BROADCAST_SEQ_THREAD", False)) and bool(_url())


def _url() -> str:
    return str(getattr(config, "RPC_SEQUENCER_DIRECT", "") or "")


def _tx_hash(raw_tx: bytes) -> str:
    from eth_utils import keccak
    return "0x" + keccak(raw_tx).hex()


class _Conn:
    """Одно постоянное HTTPS-соединение (только из своего потока)."""

    def __init__(self, url: str):
        u = urlsplit(url)
        self.https = u.scheme != "http"            # http — только тестовый стенд
        self.host = u.hostname or ""
        self.port = u.port or (443 if self.https else 80)
        self.path = u.path or "/"
        self.timeout = float(getattr(config, "BROADCAST_SEQ_THREAD_TIMEOUT_SEC", 1.5))
        self.c: http.client.HTTPConnection | None = None

    def _open(self) -> http.client.HTTPConnection:
        if self.c is None:
            cls = http.client.HTTPSConnection if self.https else http.client.HTTPConnection
            self.c = cls(self.host, self.port, timeout=self.timeout)
            self.c.connect()
        return self.c

    def close(self) -> None:
        try:
            if self.c is not None:
                self.c.close()
        except Exception:
            pass
        self.c = None

    def post(self, body: bytes) -> tuple[dict, float]:
        """→ (ответ JSON, момент записи в сокет perf_counter). Обрыв keep-alive — одно переподключение."""
        for attempt in (0, 1):
            try:
                c = self._open()
                c.request("POST", self.path, body=body, headers={
                    "Content-Type": "application/json", "User-Agent": "le-base/seq",
                    "Connection": "keep-alive"})
                t_write = time.perf_counter()
                r = c.getresponse()
                data = r.read()
                return json.loads(data or b"{}"), t_write
            except (http.client.HTTPException, OSError, ValueError):
                self.close()
                if attempt:
                    raise
                _stats["reconnect"] += 1
        raise RuntimeError("unreachable")


def _worker(i: int, q: "queue.Queue") -> None:
    conn = _Conn(_url())
    ping = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []}).encode()
    every = max(2.0, float(getattr(config, "BROADCAST_SEQ_THREAD_PING_SEC", 15.0)))
    try:
        conn.post(ping)                                    # тёплое соединение с самого старта
    except Exception as e:
        print(f"[SEQ_DIRECT] conn{i} warm failed: {type(e).__name__}: {str(e)[:80]}")
    while True:
        try:
            job = q.get(timeout=every)
        except queue.Empty:
            try:
                conn.post(ping)
            except Exception:
                pass
            continue
        # SPD1 (30.10): залп разлока — до 12 tx подряд; по одной на POST они стояли в очереди к 2 соединениям
        # (72 ч: queue p50 38 / p90 161 мс у unlock против 3 мс у одиночных; 18:53 — 9-я ушла на +290 мс).
        # Что уже лежит в очереди — тем же POST пачкой JSON-RPC (секвенсор разбирает каждый элемент).
        jobs = [job]
        cap = max(1, int(getattr(config, "BROADCAST_SEQ_BATCH_MAX", 16)))
        while len(jobs) < cap:
            try:
                jobs.append(q.get_nowait())
            except queue.Empty:
                break
        t0 = time.perf_counter()
        reqs = [{"jsonrpc": "2.0", "id": k + 1, "method": "eth_sendRawTransaction",
                 "params": ["0x" + jb[0].hex()]} for k, jb in enumerate(jobs)]
        body = json.dumps(reqs[0] if len(reqs) == 1 else reqs).encode()
        results: dict = {}
        try:
            j, t_write = conn.post(body)
            t_resp = time.perf_counter()
            for item in (j if isinstance(j, list) else [j]):
                if isinstance(item, dict):
                    results[item.get("id", 1)] = item
            fail = None
        except Exception as e:
            t_write = t_resp = time.perf_counter()
            fail = f"fail:{type(e).__name__}:{str(e)[:50]}"
        if len(jobs) > 1:
            _stats["batches"] = _stats.get("batches", 0) + 1
        for k, (raw_tx, tx_hash, t_sub, tag) in enumerate(jobs):
            if fail is not None:
                res = fail
                _stats["err"] += 1
            else:
                err = (results.get(k + 1) or {"error": {"message": "no reply"}}).get("error")
                if err is None:
                    res = "ok"
                    _stats["ok"] += 1
                else:
                    msg = (err.get("message") if isinstance(err, dict) else str(err)) or ""
                    res = "known" if "already known" in msg.lower() else f"err:{msg[:60]}"
                    _stats["known" if res == "known" else "err"] += 1
            with _sent_lock:
                if tx_hash in _sent:
                    _results[tx_hash] = res
            print(f"[SEQ_DIRECT] {tag} {tx_hash[:18]} conn{i} queue={(t0 - t_sub) * 1000:.1f} "
                  f"write={(t_write - t_sub) * 1000:.1f} ack={(t_resp - t_sub) * 1000:.1f}ms res={res} "
                  f"reconn={_stats['reconnect']}" + (f" batch={len(jobs)}" if len(jobs) > 1 else ""),
                  flush=True)


def start() -> bool:
    """Поднять потоки отправки (идемпотентно). False — флаг выключен."""
    global _started, _q
    if not enabled():
        return False
    with _start_lock:
        if _started:
            return True
        n = max(1, int(getattr(config, "BROADCAST_SEQ_THREAD_CONNS", 2)))
        sticky = bool(getattr(config, "BROADCAST_SEQ_LANE_STICKY", True))
        _q = queue.Queue()
        _qs[:] = [queue.Queue() for _ in range(n)] if sticky else []
        for i in range(n):
            threading.Thread(target=_worker, args=(i, _qs[i] if sticky else _q), daemon=True,
                             name=f"seq_direct_{i}").start()
        _started = True
    print(f"[SEQ_DIRECT] started conns={n} url={urlsplit(_url()).hostname} lane_sticky={'on' if sticky else 'off'}")
    return True


def _queue_for(lane: str):
    """LANE: полоса → всегда одно и то же соединение; без полосы — самая короткая очередь."""
    qs = _qs
    if not qs:
        return _q
    if lane:
        return qs[zlib.crc32(lane.lower().encode()) % len(qs)]
    return min(qs, key=lambda q: q.qsize())


def submit(raw_tx: bytes, tag: str = "", lane: str = "") -> bool:
    """Поставить подписанную tx в секвенсер сейчас. False — выключено / уже отправляли.
    lane — адрес отправителя: tx одной полосы идут через одно соединение в порядке submit (nonce)."""
    if not raw_tx or not enabled() or not _started or config.SNIPER_DRY_RUN:
        return False
    h = _tx_hash(raw_tx)
    now = time.time()
    with _sent_lock:
        if h in _sent:
            _stats["dup"] += 1
            return False
        _sent[h] = now
        _results[h] = "pending"
        if len(_sent) > 2000:
            for k in [k for k, t in _sent.items() if now - t > 300]:
                _sent.pop(k, None)
                _results.pop(k, None)
    _stats["sent"] += 1
    _queue_for(lane).put((raw_tx, h, time.perf_counter(), tag))
    return True


def result(tx_hash: str) -> str | None:
    """BFX: исход прямой отправки tx — None (сюда не ставилась), "pending", "ok", "known", "err:…", "fail:…"."""
    with _sent_lock:
        return _results.get((tx_hash or "").lower())


def delivered(res: str | None) -> bool:
    """Секвенсер принял tx (или она у него уже была) — это отправка, а не провал."""
    return res in ("ok", "known")


def _reset_for_tests() -> None:
    global _started
    with _start_lock:
        _started = False
        _qs.clear()
    with _sent_lock:
        _sent.clear()
        _results.clear()
    for k in _stats:
        _stats[k] = 0


def stats() -> dict:
    return dict(_stats)
