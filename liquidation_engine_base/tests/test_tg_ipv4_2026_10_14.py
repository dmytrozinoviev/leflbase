"""TG-IPV4 (14.10.2026): Telegram — только IPv4 (tg/tg_http.py). Сокеты настоящие, на 127.0.0.1."""
from __future__ import annotations

import socket
import threading

import pytest

import config
from tg import tg_http


def _listener():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    threading.Thread(target=lambda: srv.accept()[0].close(), daemon=True).start()
    return srv


def test_create_v4_resolves_only_af_inet(monkeypatch):
    srv = _listener()
    seen = []
    real = socket.getaddrinfo

    def gai(host, port, family=0, *a, **kw):
        seen.append(family)
        return real("127.0.0.1", port, family, *a, **kw)

    monkeypatch.setattr(socket, "getaddrinfo", gai)
    s = tg_http._create_v4(("api.telegram.org", srv.getsockname()[1]), 2)
    assert s.family == socket.AF_INET
    assert seen == [socket.AF_INET]
    s.close()
    srv.close()


def test_create_v4_timeout_raises(monkeypatch):
    # 10.255.255.1 — немаршрутизируемый: connect висит до таймаута
    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda h, p, f=0, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.255.255.1", p))])
    with pytest.raises(OSError):
        tg_http._create_v4(("api.telegram.org", 443), 0.2)


def test_session_mounts_v4_adapter_only_for_telegram(monkeypatch):
    monkeypatch.setattr(config, "TELEGRAM_FORCE_IPV4", True)
    monkeypatch.setattr(tg_http, "_local", threading.local())
    s = tg_http.session()
    assert isinstance(s.get_adapter("https://api.telegram.org/botX/getUpdates"), tg_http._V4Adapter)
    assert not isinstance(s.get_adapter("https://mainnet.base.org/"), tg_http._V4Adapter)
    assert tg_http.session() is s                        # один сеанс на поток


def test_session_rollback_flag(monkeypatch):
    monkeypatch.setattr(config, "TELEGRAM_FORCE_IPV4", False)
    monkeypatch.setattr(tg_http, "_local", threading.local())
    assert not isinstance(tg_http.session().get_adapter("https://api.telegram.org/"), tg_http._V4Adapter)


def test_v4_pool_class_wired(monkeypatch):
    monkeypatch.setattr(config, "TELEGRAM_FORCE_IPV4", True)
    monkeypatch.setattr(tg_http, "_local", threading.local())
    ad = tg_http.session().get_adapter("https://api.telegram.org/")
    pool = ad.poolmanager.connection_from_url("https://api.telegram.org/")
    assert pool.ConnectionCls is tg_http._V4HTTPSConnection


def test_timeout_tuple(monkeypatch):
    monkeypatch.setattr(config, "TELEGRAM_CONNECT_TIMEOUT_SEC", 5.0)
    assert tg_http.timeout(35) == (5.0, 35.0)
