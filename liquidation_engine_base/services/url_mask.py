"""Ключи провайдеров в логах (R7 RPC-ревизии 2026-09-27, docs/2026-09-27_RPC_REVISION.md).

У ключевых RPC ключ лежит в ПУТИ URL (`chainstack.com/<key>`, `infura.io/v3/<key>`,
`ankr.com/base/<key>`, `zan.top/node/v1/base/mainnet/<key>`), а web3/aiohttp/requests/
websockets кладут URL целиком в текст исключения (`url=URL('…')`, `for url: …`,
`Could not connect to: wss://…`). journald Lightsail 27.09 за 48 ч: так утекали
[ORACLE_AIO], [ORACLE_TX], [PRICE], [UNI_WS], [SVR_SCHED].

Правило: в лог — только `host_of(url)`; текст чужого исключения — через `mask_urls()`.
"""

import re

_URL_TAIL_RE = re.compile(r"((?:https?|wss?)://[^/\s'\"()<>]+)/[^\s'\"()<>]*")


def host_of(url) -> str:
    """URL → хост (без схемы, пути и порта). Пустое/нестроковое → '?'."""
    if not url or not isinstance(url, str):
        return "?"
    return url.strip().split("//")[-1].split("/")[0].split("?")[0] or "?"


def mask_urls(text) -> str:
    """Любой текст (обычно str(exception)) → все URL обрезаны до хоста: `https://host/…`."""
    return _URL_TAIL_RE.sub(r"\1/…", str(text))


_DSN_PASS_RE = re.compile(r"(://[^:/@\s]+):[^@\s]*@")


def mask_dsn(text) -> str:
    """BR2b (BR0 F10): пароль в DSN (`postgresql://user:pass@host/db`) → `user:***@`.
    `[DB] initialized at …` печатал пароль БД в journald при каждом старте."""
    return _DSN_PASS_RE.sub(r"\1:***@", str(text))
