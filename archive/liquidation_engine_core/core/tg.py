"""Telegram: очередь + фоновая отправка, только IPv4 (S1, 15.10.2026).

Из v3 tg/notifier (575 строк уведомлений под Arbitrum) оставлены очередь и отправка; тексты сообщений — у
вызывающих (S6/S7). IPv4-сеанс — из le-base tg/tg_http.py (14.10): ~8% IPv6-connect к api.telegram.org висят до
полного таймаута, urllib3 без happy-eyeballs → резолвим и подключаемся только по AF_INET.
Не настроен (нет токена/чата) — молча no-op: движок без TG работает.
"""
from __future__ import annotations

import queue
import socket
import threading
import time
from socket import timeout as SocketTimeout

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError, NameResolutionError, NewConnectionError
from urllib3.util.timeout import _DEFAULT_TIMEOUT

API = "https://api.telegram.org"
MAX_LEN = 4000          # лимит TG 4096; длиннее — режем (отказ 400 раньше терялся молча, v3 08.10)


def _create_v4(address, timeout, source_address=None, socket_options=None) -> socket.socket:
    h, port = address
    err = None
    for af, socktype, proto, _canon, sa in socket.getaddrinfo(h, port, socket.AF_INET, socket.SOCK_STREAM):
        sock = None
        try:
            sock = socket.socket(af, socktype, proto)
            for opt in socket_options or ():
                sock.setsockopt(*opt)
            if timeout is not _DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sa)
            return sock
        except OSError as e:
            err = e
            if sock is not None:
                sock.close()
    if err is not None:
        raise err
    raise OSError("getaddrinfo returns an empty list")


class _V4HTTPSConnection(HTTPSConnection):
    def _new_conn(self) -> socket.socket:
        try:
            return _create_v4((self._dns_host, self.port), self.timeout,
                              source_address=self.source_address, socket_options=self.socket_options)
        except socket.gaierror as e:
            raise NameResolutionError(self.host, self, e) from e
        except SocketTimeout as e:
            raise ConnectTimeoutError(
                self, f"Connection to {self.host} timed out. (connect timeout={self.timeout})") from e
        except OSError as e:
            raise NewConnectionError(self, f"Failed to establish a new connection: {e}") from e


class _V4HTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _V4HTTPSConnection


class V4Adapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {**self.poolmanager.pool_classes_by_scheme,
                                                   "https": _V4HTTPSConnectionPool}


class TG:
    def __init__(self, token: str, chat: str, tag: str = "", server: str = "", force_ipv4: bool = True,
                 connect_timeout: float = 3.0, read_timeout: float = 10.0):
        self.token, self.chat = token, chat
        self.prefix = "".join(f"[{x}] " for x in (server, tag) if x)
        self.force_ipv4 = force_ipv4
        self.timeout = (connect_timeout, read_timeout)
        self._q: queue.Queue = queue.Queue(maxsize=200)
        self._local = threading.local()
        self._thread: threading.Thread | None = None
        self.sent = self.failed = self.dropped = 0

    @property
    def configured(self) -> bool:
        return bool(self.token and self.chat)

    def session(self) -> requests.Session:
        s = getattr(self._local, "s", None)
        if s is None:
            s = requests.Session()
            if self.force_ipv4:
                s.mount(API + "/", V4Adapter())
            self._local.s = s
        return s

    def start(self) -> None:
        if self._thread is None and self.configured:
            self._thread = threading.Thread(target=self._loop, daemon=True, name="tg")
            self._thread.start()

    def send(self, text: str, chat: str | None = None) -> None:
        """Неблокирующая: в очередь. Полная очередь — сообщение выбрасывается (движок не ждёт TG)."""
        if not self.configured:
            return
        try:
            self._q.put_nowait((self.prefix + text, chat or self.chat))
        except queue.Full:
            self.dropped += 1

    def send_now(self, text: str, chat: str | None = None) -> tuple[bool, str, float]:
        """Синхронно (смоук, команды): (доставлено, статус, мс)."""
        if not self.configured:
            return False, "не настроен", 0.0
        return self._post(self.prefix + text, chat or self.chat)

    def _post(self, text: str, chat: str) -> tuple[bool, str, float]:
        if len(text) > MAX_LEN:
            text = text[:MAX_LEN - 20] + "\n…(обрезано)"
        t0 = time.perf_counter()
        last = ""
        for attempt in range(3):
            try:
                r = self.session().post(f"{API}/bot{self.token}/sendMessage",
                                        json={"chat_id": chat, "text": text, "disable_web_page_preview": True},
                                        timeout=self.timeout)
                ms = (time.perf_counter() - t0) * 1000
                if r.status_code == 200:
                    self.sent += 1
                    return True, "200", ms
                last = f"{r.status_code} {r.text[:160]}"
                if 400 <= r.status_code < 500 and r.status_code != 429:
                    break                                   # 4xx повтором не лечится
            except Exception as e:                          # noqa: BLE001
                last = f"{type(e).__name__}: {str(e)[:120]}"
                self._local.s = None
            if attempt < 2:
                time.sleep(1)
        self.failed += 1
        print(f"[TG] не доставлено: {last} (len={len(text)})", flush=True)
        return False, last, (time.perf_counter() - t0) * 1000

    def _loop(self) -> None:
        while True:
            try:
                text, chat = self._q.get(timeout=5)
            except queue.Empty:
                continue
            try:
                self._post(text, chat)
            except Exception:                               # noqa: BLE001 — поток TG не имеет права умереть
                pass
