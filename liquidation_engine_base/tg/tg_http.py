"""
HTTP-сеанс для Telegram Bot API (TG-IPV4, 14.10.2026).

С le-base ~8% IPv6-connect к api.telegram.org висят (v4 — 0 сбоев). requests/urllib3 берёт AAAA
первым и без happy-eyeballs ждёт полный таймаут (getUpdates — 35 с), только потом пробует v4.
Здесь — сеанс, который резолвит и подключается только по AF_INET (TLS/SNI/Host — по имени),
плюс keep-alive. Только для Telegram: RPC движка этим не затрагивается.

Откат: TELEGRAM_FORCE_IPV4=0 → обычный requests.Session (AAAA как раньше).
Сеанс — один на поток (requests.Session не потокобезопасен): bot и notifier зовут session() из своих потоков.
"""
import socket
import threading
from socket import timeout as SocketTimeout

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError, NameResolutionError, NewConnectionError
from urllib3.util.timeout import _DEFAULT_TIMEOUT

import config


def _create_v4(address, timeout, source_address=None, socket_options=None) -> socket.socket:
    host, port = address
    err = None
    for af, socktype, proto, _canon, sa in socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM):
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
        # Повторяет urllib3 HTTPConnection._new_conn, но резолв только A-записей.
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


class _V4Adapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {**self.poolmanager.pool_classes_by_scheme,
                                                   "https": _V4HTTPSConnectionPool}


_local = threading.local()


def session() -> requests.Session:
    s = getattr(_local, "s", None)
    if s is None:
        s = requests.Session()
        if config.TELEGRAM_FORCE_IPV4:
            s.mount("https://api.telegram.org/", _V4Adapter())
        _local.s = s
    return s


def timeout(read: float) -> tuple[float, float]:
    """(connect, read): connect короткий — живой v4 подключается за ~80 мс."""
    return (float(config.TELEGRAM_CONNECT_TIMEOUT_SEC), float(read))
