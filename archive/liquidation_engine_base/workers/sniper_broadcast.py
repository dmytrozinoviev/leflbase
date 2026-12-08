"""
sniper_broadcast — broadcast infrastructure and fire logic.

Фаза 4 (2026-06-12, Этап 0.3 HOT_PATH_PROCESS_SPLIT): единый event loop.
Отдельный _aio_loop-тред удалён — broadcast-корутины исполняются в hot_main
loop напрямую (asyncio.create_task), без run_coroutine_threadsafe-хопа,
которому требовалось выиграть GIL в самой латентно-критичной точке.
hot_main() вызывает init_broadcast_aio() при старте: создаёт aiohttp-сессии
в своём loop'е и регистрирует его для sync-мостов (_submit_broadcast_futures).

Архитектура:
  - _aio_http_sessions: pre-warmed aiohttp сессии per URL (TCP keep-alive),
    созданы в hot_main loop через init_broadcast_aio().
  - _do_broadcast_aio: asyncio.wait first-success по всем путям (HTTP).
  - _broadcast_keepalive_aio: gather'ится в hot_main (sniper_loop.py).
  - Forensics DB-записи (Этап 0.2): очередь → daemon-тред _forensics_drain_loop;
    sqlite больше не вызывается из event loop.

Broadcast путь (le-base Phase 6 cleanup, 2026-08-11): Base не имеет аналога
Kairos Express Lane (см. docs/FLASHBLOCKS_OEV_RESEARCH_2026-08-11.md — нет
multi-builder/bundle API, единственный билдер централизован под Coinbase) и
нет единого низколатентного "primary" RPC вроде arb1-sequencer
(config.RPC_EXEC_PRIMARY сейчас пуст). Redundancy теперь — параллельный race,
первый успешный ответ побеждает, остальные доводятся до конца в фоне
(_drain_broadcast_tasks) на случай если победитель всё же не дошёл до
sequencer'а.
  Phase 6.5 (2026-08-12, orderflow-leak решение): race двухуровневый, не
  плоский по всему пулу — _BROADCAST_URLS_PRIMARY (6 confirmed-fast, без
  переиспользованных v3-ключей) стартует первым; _BROADCAST_URLS_FALLBACK
  (14 keyed/reused-key/tail) подключается только если PRIMARY не дал
  победителя за _PRIMARY_TIER_TIMEOUT_SEC. Каждый провайдер, которому
  отправлен raw tx, видит его в своём локальном pending — уже дошедшие сюда
  провайдеры расширяют поверхность утечки конкурентам без встречного выигрыша
  в скорости, если первый тир и так справляется. См. комментарий у
  _BROADCAST_URLS_PRIMARY ниже.
  УБРАНЫ:   WSS (Chainstack + Alchemy) — 85–686ms на Arbitrum, много медленнее
            HTTP-race; Gattaca/Kairos EL — Base-эквивалента нет.
"""

import asyncio
import json
import os
import time
import threading
from concurrent.futures import Future

import aiohttp
import config
import db.database as db
from core.kill_switch import KILL_EVENT


try:
    from tg import notifier as _tg_notifier
except Exception:
    _tg_notifier = None


# ── Broadcast RPC URLs (deduplicated, non-empty) ─────────────────────────────
# le-base Phase 6 cleanup (2026-08-11): нет Base-аналога arb1-sequencer
# (RPC_EXEC_PRIMARY не задан — précheck не нашёл низколатентного single-provider
# аналога), значит "redundancy" на Base = широкий параллельный race по всему
# бесплатному пулу, а не primary+fallback пара.
#
# Phase 6.5 (2026-08-11): полная ревалидация — не только eth_blockNumber, но и
# реальный eth_sendRawTransaction с заведомо невалидной (garbage RLP) tx, чтобы
# отличить "метод поддерживается, узел вернул decode error" от "узел блокирует
# запись/шлюз режет метод". Живые пробы 2026-08-11:
#     mainnet.base.org         ✅ read+write (RPC_NATIVE)
#     base.gateway.tenderly.co ✅ read+write (RPC_TENDERLY)
#     base.drpc.org            ✅ read+write (RPC_DRPC)
#     base-rpc.publicnode.com  ✅ read+write (RPC_PUBLICNODE)
#     1rpc.io/base             ✅ read+write, но самый медленный (p50 ~440-1000ms)
#     base-mainnet.public.blastapi.io ✅ read+write (RPC_BLASTAPI)
#     base.rpc.thirdweb.com    ✅ read+write, но медленный (p50 ~420-527ms)
#     base.lava.build          ⚠️ ФЛАПАЕТ на write: 1-й запрос "method is not
#       allowed on this endpoint" (-32000), 2-й — нормальный decode error.
#       Читает отлично (см. rpc_cold_pool.py), но ненадёжен именно для
#       broadcast — сознательно НЕ включён сюда (RPC_WARM теперь = Lava, но
#       broadcast использует явный список, а не RPC_WARM).
#     base.llamarpc.com        ❌ Cloudflare 521
# Phase 6.5 продолжение (2026-08-12): большинство v3 (Arbitrum) ключей оказались
# account-level, не chain-scoped — тот же ключ, /base/ URL, без новой регистрации
# (см. config.py комментарии + docs/RPC_MAP_BASE.md). Живые пробы на запись:
#     rpc.ankr.com/base/<key>       ✅ read+write (публичный URL без ключа — DEAD,
#       но тот же аккаунт-ключ, что уже используется на Arbitrum — работает)
#     lb.drpc.live/base/<key>       ✅ read+write
#     base-mainnet.g.allthatnode.com ✅ read+write, но медленный (p50 700-760ms)
#     base-mainnet.infura.io/v3/<key> ✅ read+write, но самый медленный (p50 ~1.3s)
#     api-base-mainnet-archive.n.dwellir.com/<key> (×2) ✅ read+write, медленный (~1s)
#     base-mainnet.gateway.tatum.io  ✅ read+write, но требует заголовок x-api-key
#       (TATUM_API_KEY) — единственный провайдер в этом списке с нестандартной
#       аутентификацией, см. _EXTRA_HEADERS ниже
#     open-platform.nodereal.io/base/ — тот же URL-паттерн работает (chainId
#       подтверждён), но этот конкретный ключ упёрся в месячную квоту (-32005) —
#       включён по решению пользователя (2026-08-12) несмотря на квоту
# Phase 6.5 продолжение (2026-08-12) — новые ресурсы (НЕ URL-swap, реально
# провизионированы пользователем в своих дашбордах):
#     base-mainnet.core.chainstack.com ✅ read+write, p50 172ms — один из самых
#       быстрых во всём пуле (NEW node, не переиспользованный Arbitrum-ключ)
#     shared.us-east-1.getblock.io (1st token) ❌ 402 "Out of CU"
#     QuickNode — пропущен по решению пользователя: free tier только 1-мес. триал
# Phase 6.5, третья волна (2026-08-12) — доп. ключи, все живые пробы на запись:
#     shared.us-east-1.getblock.io (2й токен) ✅ read+write, p50 ~480-490ms
#     api.zan.top/node/v1/base/mainnet/<key>  ✅ read+write, p50 ~1.0-1.1s (медленно)
#     base.blockpi.network/v1/rpc/<key>       ✅ read+write, p50 ~380-410ms
# Phase 6.5, четвёртая волна (2026-08-12) — Thirdweb keyed (реальный client ID,
# первая попытка была с буквальным плейсхолдером ${THIRDWEB_API_KEY}):
#     8453.rpc.thirdweb.com/<client-id> ✅ read+write, p50 350-364ms — быстрее
#       no-key Thirdweb (423-527ms), тот же getLogs-потолок 1000 блоков
# Alchemy НЕ добавлен: платный ключ scoped на RECEIPT/WS_ORACLE/preconf (user
# decision 2026-08-11), не на общий broadcast race.
# 2026-08-12: список НЕ переупорядочен по итогам us-east-1 ревалидации
# (RPC_MAP_BASE.md §2.5-2.6) — _do_broadcast_aio запускает все URL одновременно
# через asyncio.create_task (истинная параллельная гонка, asyncio.wait
# FIRST_COMPLETED) — позиция в списке не влияет на то, кто победит. Числа
# latency в комментариях ниже — по большей части dev-машина; актуальные
# confirmed us-east-1 числа для тех же провайдеров — rpc_cold_pool.py.
#
# Phase 6.5, orderflow-leak решение (2026-08-12, пользователь): широкий 20-
# провайдерный race расширяет поверхность утечки — каждый провайдер, которому
# отправлен подписанный raw tx, видит его в своём ЛОКАЛЬНОМ pending-состоянии
# (не глобальный P2P-гошип — на Base его нет, см.
# docs/PUBLIC_MEMPOOL_HYPOTHESIS_2026-08-11.md — но свой собственный ingest
# каждый провайдер видит). Выбран двухуровневый race вместо плоского: узкий
# PRIMARY-тир (быстрые, не-keyed, без переиспользованных v3-ключей — минимум
# 3-х сторон, видящих tx) стартует первым; широкий FALLBACK-тир (keyed/
# reused-key/tail-latency провайдеры [7]-[20]) подключается только если
# PRIMARY не дал победителя за _PRIMARY_TIER_TIMEOUT_SEC. Разбивка на тиры —
# та же группировка, что уже была в комментариях ниже ([1]-[6] "confirmed
# fast, no reused key" vs [7]-[20] "reused v3 key / keyed / slow tail").
def _paid_broadcast_urls(cfg=config) -> list[str]:
    """BR17e: платные узлы отправки (вторая волна). Явный BROADCAST_PAID_URLS, иначе — URL
    выделенного узла confirm (MORPHO_CONFIRM_RESERVED_URLS: `Имя=url,…`)."""
    raw = (getattr(cfg, "BROADCAST_PAID_URLS", "") or "").strip()
    if not raw and getattr(cfg, "BROADCAST_PAID_USE_RESERVED", False):
        raw = ",".join(
            part.split("=", 1)[1] if "=" in part.split("://", 1)[0] else part
            for part in (getattr(cfg, "MORPHO_CONFIRM_RESERVED_URLS", "") or "").split(",")
            if part.strip())
    return [u.strip() for u in raw.split(",") if u.strip().startswith("http")]


def _build_broadcast_tiers(cfg=config) -> tuple[list[str], list[str]]:
    """(PRIMARY, FALLBACK) без дублей. B2: при BROADCAST_SEQUENCER_DIRECT прямой вход
    секвенсера — первым в PRIMARY (write-only, в чтения не попадает)."""
    primary: list[str] = []
    fallback: list[str] = []
    seen: set[str] = set()
    _seq = cfg.RPC_SEQUENCER_DIRECT if getattr(cfg, "BROADCAST_SEQUENCER_DIRECT", False) else ""
    for _u, _tier in [
        (_seq,                                          "p"),  # [0] B2: mainnet-sequencer.base.org — только send
        (cfg.RPC_EXEC_PRIMARY or cfg.RPC_NATIVE,        "p"),  # [1] Base Native — 36ms confirmed
        *[(_u, "p") for _u in _paid_broadcast_urls(cfg)],      # BR17e: платный — вторая волна
        (cfg.RPC_TENDERLY,                              "p"),  # [2] Tenderly
        (cfg.RPC_DRPC,                                  "p"),  # [3] dRPC
        (cfg.RPC_PUBLICNODE,                            "p"),  # [4] publicnode — 27ms confirmed
        (cfg.RPC_BLASTAPI,                              "p"),  # [5] blastapi — 43ms confirmed
        (cfg.RPC_CHAINSTACK,                            "p"),  # [6] Chainstack (NEW node) — p50 172ms
        (cfg.RPC_ANKR,                                  "f"),  # [7] Ankr (reused v3 key)
        (cfg.RPC_DRPC_KEY,                              "f"),  # [8] dRPC (reused v3 key)
        (getattr(cfg, "RPC_DRPC_KEY_2", ""),            "f"),  # [8b] IK2 (30.10): dRPC второй ключ
        (cfg.RPC_THIRDWEB_KEYED,                        "f"),  # [9] Thirdweb keyed — p50 350-364ms
        (cfg.RPC_BLOCKPI,                               "f"),  # [10] BlockPI (keyed) — p50 382-408ms
        (cfg.RPC_ALLTHATNODE,                           "f"),  # [11] AllThatNode (reused v3 key) — slow, tail
        (cfg.RPC_THIRDWEB,                              "f"),  # [12] Thirdweb (no-key) — slow, tail, separate bucket from [9]
        (cfg.RPC_GETBLOCK,                              "f"),  # [13] GetBlock (2nd token, keyed) — slow, tail
        (cfg.RPC_INFURA,                                "f"),  # [14] Infura (reused v3 key) — slow, tail
        (getattr(cfg, "RPC_INFURA_2", ""),              "f"),  # [14b] IK2 (30.10): Infura второй ключ
        (getattr(cfg, "RPC_INFURA_3", ""),              "f"),  # [14c] IK3 (02.11): Infura третий ключ
        (cfg.RPC_DWELLIR,                               "f"),  # [15] Dwellir (reused v3 key) — slow, tail
        (cfg.RPC_DWELLIR_2,                             "f"),  # [16] Dwellir-2 (reused v3 key) — slow, tail
        (cfg.RPC_ZAN,                                   "f"),  # [17] Zan (keyed) — slow, tail
        (cfg.RPC_TATUM,                                 "f"),  # [18] Tatum (reused v3 key, needs x-api-key header)
        (cfg.RPC_NODEREAL,                              "f"),  # [19] Nodereal — quota-exhausted, included per user request
        (cfg.RPC_1RPC,                                  "f"),  # [20] 1RPC — slow, tail
    ]:
        if _u and _u not in seen:
            (primary if _tier == "p" else fallback).append(_u)
            seen.add(_u)
    return primary, fallback


_BROADCAST_URLS_PRIMARY, _BROADCAST_URLS_FALLBACK = _build_broadcast_tiers()
# Full pool — still used by init_broadcast_aio() (session pre-warm) and keepalive
# (both tiers must stay warm so the fallback tier isn't cold when it's first needed).
_BROADCAST_URLS: list[str] = _BROADCAST_URLS_PRIMARY + _BROADCAST_URLS_FALLBACK

# Per-URL header overrides — only Tatum needs this (x-api-key auth instead of
# the standard Content-Type-only header every other provider accepts).
_EXTRA_HEADERS: dict[str, dict[str, str]] = {}
if config.RPC_TATUM and getattr(config, "TATUM_API_KEY", ""):
    _EXTRA_HEADERS[config.RPC_TATUM] = {"x-api-key": config.TATUM_API_KEY}

# WSS убраны (Canary F 2026-06-03, Arbitrum-эра): p50=85–686ms, много медленнее
# HTTP-race даже на warm-соединении (rtt ~24ms).
_wss_senders: list = []

# ── Таймауты ──────────────────────────────────────────────────────────────────
# HTTP: 0.8s per request (unchanged). PRIMARY tier gets a short window to win
# outright — confirmed p50s for [1]-[6] are 27-172ms, so 250ms is generous
# headroom before conceding the tier failed and widening to FALLBACK. Total
# collect timeout starts from the PRIMARY deadline so FALLBACK — if it's ever
# launched — still gets a full HTTP timeout to complete, not a shrinking
# remainder. Happy path (PRIMARY wins) pays zero extra latency; the escalation
# cost (up to _PRIMARY_TIER_TIMEOUT_SEC) is a tail-risk trade for a narrower
# leak surface, only paid when all 6 primary providers fail/timeout together.
_HTTP_TIMEOUT_SEC              = getattr(config, "RAW_RPC_SENDER_TIMEOUT_SEC", 0.8)
_PRIMARY_TIER_TIMEOUT_SEC      = 0.25
# BR17b: сначала только секвенсер; остальной первый эшелон — если он не дал хэш за N мс
# (или ответил ошибкой). Публичные узлы всё равно пересылают в тот же секвенсер, а в пачке
# выстрелов ×7 запросов на выстрел забивали пул и GIL. 0 = как было (весь эшелон сразу).
_SEQ_FIRST_S = max(0.0, float(getattr(config, "BROADCAST_SEQ_FIRST_MS", 40.0))) / 1000.0
_BROADCAST_COLLECT_TIMEOUT_SEC = (_SEQ_FIRST_S + _PRIMARY_TIER_TIMEOUT_SEC
                                  + _HTTP_TIMEOUT_SEC + 0.05)
_WSS_SEND_TIMEOUT_SEC          = 2.0  # dead — _wss_senders пуст; нужен для _send_wss_aio ref

# ── Единый event loop (Фаза 4) ────────────────────────────────────────────────
# Ссылка на hot_main loop — устанавливается init_broadcast_aio() при старте.
# Нужна только sync-мостам, вызываемым из ЧУЖИХ тредов (_submit_broadcast_futures
# из legacy _fire_async). Корутины hot loop используют asyncio.create_task напрямую.
_hot_loop: asyncio.AbstractEventLoop | None = None

# ── aiohttp сессии (pre-warmed, созданы в hot_main loop) ─────────────────────
# Один TCPConnector на все URL: переиспользуем DNS + TCP пулы.
# keepalive_timeout=90s — большинство провайдеров закрывают idle TCP после 30-90s.
# Сессии создаются внутри hot_main loop (обязательно — aiohttp привязана к loop).
_aio_http_sessions: dict[str, aiohttp.ClientSession] = {}
_aio_connector: aiohttp.TCPConnector | None = None


# BR17a (каскад 08.10): `limit` у TCPConnector — ОБЩИЙ лимит на все хосты, не на хост.
# 32 слота на ~20 узлов: пачка из 5–8 выстрелов (×7 узлов первого эшелона + резерв) вставала
# в очередь, и запрос к секвенсеру ждал за Infura/ZAN с таймаутом 0.8 с — to_headers
# секвенсера 183–565 мс при сетевом полу 11–16 мс (замер с хоста 08.10). Секвенсер — свой
# пул и N тёплых соединений (новое TLS 18–62 мс против 11–16 тёплого).
_SHARED_CONN_LIMIT = int(getattr(config, "BROADCAST_CONN_LIMIT", 128))
_SEQ_WARM_CONNS = max(1, int(getattr(config, "BROADCAST_SEQ_WARM_CONNS", 4)))
_aio_seq_connector: aiohttp.TCPConnector | None = None


def _seq_url() -> str:
    """Прямой вход секвенсера, если он в пуле отправки (BROADCAST_SEQUENCER_DIRECT), иначе ''."""
    u = config.RPC_SEQUENCER_DIRECT if getattr(config, "BROADCAST_SEQUENCER_DIRECT", False) else ""
    return u if u and u in _BROADCAST_URLS_PRIMARY else ""


async def _init_sessions_coro() -> None:
    global _aio_connector, _aio_seq_connector
    _aio_connector = aiohttp.TCPConnector(
        limit=_SHARED_CONN_LIMIT,   # ОБЩИЙ лимит на все хосты пула (BR17a)
        keepalive_timeout=90,       # keep TCP alive 90s
        enable_cleanup_closed=True, # reap closed connections proactively
        ttl_dns_cache=300,
    )
    _seq = _seq_url()
    if _seq:
        _aio_seq_connector = aiohttp.TCPConnector(
            limit=max(16, _SEQ_WARM_CONNS * 2), keepalive_timeout=90,
            enable_cleanup_closed=True, ttl_dns_cache=300,
        )
    for url in _BROADCAST_URLS:
        _own = url == _seq and _aio_seq_connector is not None
        _aio_http_sessions[url] = aiohttp.ClientSession(
            connector=_aio_seq_connector if _own else _aio_connector,
            connector_owner=False,  # connector shared — не закрываем при закрытии сессии
            headers={"Content-Type": "application/json", **_EXTRA_HEADERS.get(url, {})},
        )
    print(f"[SNIPER_BROADCAST] aiohttp sessions initialized for {len(_aio_http_sessions)} URL(s) "
          f"(shared limit={_SHARED_CONN_LIMIT}; sequencer "
          f"{'own pool, warm=' + str(_SEQ_WARM_CONNS) if _seq else 'off'}; "
          f"seq_first={_SEQ_FIRST_S * 1000:.0f}ms)")


async def init_broadcast_aio() -> None:
    """Инициализация broadcast в hot_main loop — вызывается из hot_main() при старте.

    Регистрирует текущий loop как _hot_loop и создаёт aiohttp-сессии в нём.
    До этого вызова _submit_broadcast_futures возвращает hot_loop_not_initialized.
    """
    global _hot_loop
    _hot_loop = asyncio.get_running_loop()
    try:
        await _init_sessions_coro()
    except Exception as _init_err:
        print(f"[SNIPER_BROADCAST] aiohttp session init failed: {_init_err} — HTTP broadcast degraded")
    try:                                   # SEQ: потоки отправки в секвенсер мимо loop
        from services import seq_sender as _seq_sender
        _seq_sender.start()
    except Exception as _seq_err:
        print(f"[SEQ_DIRECT] start failed: {type(_seq_err).__name__}: {_seq_err}")


# ── Async отправка по HTTP (aiohttp) ──────────────────────────────────────────

async def _send_http_aio(session: aiohttp.ClientSession, url: str, raw_tx: bytes) -> str:
    """Отправить eth_sendRawTransaction через aiohttp. Returns tx hash string.

    split-timing: to_headers_ms измеряется через aiohttp response.headers_received.
    Сравнимо с raw_rpc_sender SEND_TIMING логом для диагностики.
    """
    payload = json.dumps({
        "jsonrpc": "2.0",
        "method":  "eth_sendRawTransaction",
        "params":  ["0x" + raw_tx.hex()],
        "id":      1,
    })
    timeout = aiohttp.ClientTimeout(total=_HTTP_TIMEOUT_SEC)
    t0 = time.perf_counter()

    async with session.post(url, data=payload.encode(), timeout=timeout) as resp:
        t_headers = time.perf_counter()
        data = await resp.json(content_type=None)
        t_body = time.perf_counter()

    to_headers_ms = (t_headers - t0) * 1000
    total_ms      = (t_body - t0) * 1000

    if total_ms > 30:
        host = url.split("/")[2][:30] if "/" in url else url[:30]
        print(
            f"[SEND_TIMING_AIO] {host} "
            f"to_headers={to_headers_ms:.0f}ms body={(total_ms - to_headers_ms):.0f}ms",
            flush=True,
        )

    if "error" in data:
        err = data["error"]
        msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
        if "already known" in str(msg).lower() and getattr(config, "BROADCAST_SEQ_THREAD", False):
            # SEQ: tx уже у узла (ушла потоком seq_sender) — это отправка, хэш тот же
            from eth_utils import keccak
            return "0x" + keccak(raw_tx).hex()
        raise ValueError(f"RPC error: {msg}")

    result = data.get("result")
    if not result:
        raise ValueError(f"RPC error: no result: {str(data)[:80]}")

    return result  # "0x..." tx hash string


async def _send_wss_aio(pool, raw_tx: bytes) -> str:
    """Обернуть sync WssRpcSenderPool.send_raw_transaction в asyncio.to_thread.

    GIL отпускается на время socket IO внутри send/recv.
    Прямое async WSS остаётся возможной оптимизацией (asyncio.open_connection).
    """
    result = await asyncio.to_thread(pool.send_raw_transaction, raw_tx, _WSS_SEND_TIMEOUT_SEC)
    return result.hex() if hasattr(result, "hex") else str(result)


# ── Основной async gather (первый успех выигрывает) ───────────────────────────

# FIX-1.10 (2026-06-10, аудит пролива 06-05): drain timeout для оставшихся путей
# после победы первого канала. Чуть больше HTTP timeout — задачи уже в полёте.
_BROADCAST_DRAIN_TIMEOUT_SEC = _HTTP_TIMEOUT_SEC + 0.2


async def _drain_broadcast_tasks(pending: dict[asyncio.Task, str], winner: str) -> None:
    """FIX-1.10: дождаться завершения оставшихся broadcast-путей после победы.

    remaining НЕ отменяются в момент первой победы — доводятся до конца в фоне.
    TX по всем каналам идентичен (один nonce → один hash) — дубликаты безопасны:
    второй канал получит "already known"/"nonce too low", это не ошибка.
    """
    if not pending:
        return
    try:
        done, still = await asyncio.wait(set(pending), timeout=_BROADCAST_DRAIN_TIMEOUT_SEC)
        results: list[str] = []
        for t in done:
            label = pending[t]
            short = label if label.startswith("wss") \
                else label.split("//")[-1].split("/")[0][:28]
            try:
                t.result()
                results.append(f"{short}:ok")
            except asyncio.CancelledError:
                results.append(f"{short}:cancelled")
            except Exception as e:
                results.append(f"{short}:{_err_text(e, 60)}")
        # BR17e: в журнал — только хост: в пути URL бывает ключ (Infura, Ankr B).
        _host = lambda u: u if u.startswith("wss") else u.split("//")[-1].split("/")[0][:28]
        for t in still:
            t.cancel()
            results.append(f"{_host(pending[t])}:drain_timeout")
        if still:
            await asyncio.gather(*still, return_exceptions=True)
        if any(":ok" not in r for r in results):
            print(f"[BROADCAST_DRAIN] winner={_host(winner)} | " + " | ".join(results), flush=True)
    except Exception:
        pass


async def _do_broadcast_aio(
    raw_tx: bytes,
) -> tuple[str | None, str | None, str | None]:
    """Запустить PRIMARY-тир параллельно; FALLBACK-тир подключается только если
    PRIMARY не дал победителя за _PRIMARY_TIER_TIMEOUT_SEC (Phase 6.5 orderflow-leak
    решение — см. комментарий у _BROADCAST_URLS_PRIMARY/_FALLBACK выше). Возвращает
    (tx_hash, winning_url, error_summary). Первый успешный результат выигрывает;
    остальные (обоих тиров) доводятся до конца в фоне через _drain_broadcast_tasks.
    """
    task_to_label: dict[asyncio.Task, str] = {}
    remaining: set[asyncio.Task] = set()

    def _launch(urls: list[str]) -> None:
        for url in urls:
            session = _aio_http_sessions.get(url)
            if session:
                t = asyncio.create_task(_send_http_aio(session, url, raw_tx))
                task_to_label[t] = url
                remaining.add(t)

    _seq = _seq_url() if _SEQ_FIRST_S > 0 else ""
    if _seq and _seq in _aio_http_sessions:
        _launch([_seq])                                    # BR17b: секвенсер — первым и один
        _rest_primary = [u for u in _BROADCAST_URLS_PRIMARY if u != _seq]
    else:
        _launch(_BROADCAST_URLS_PRIMARY)
        _rest_primary = []
    for i, wss in enumerate(_wss_senders):
        t = asyncio.create_task(_send_wss_aio(wss, raw_tx))
        task_to_label[t] = f"wss{i + 1}"
        remaining.add(t)

    if not task_to_label:
        return None, None, "no_broadcast_urls"

    tx_hash          = None
    winning_url       = None
    errors: list[str] = []
    fallback_launched = False
    loop              = asyncio.get_running_loop()
    seq_deadline      = loop.time() + (_SEQ_FIRST_S if _rest_primary else 0.0)
    primary_deadline  = seq_deadline + _PRIMARY_TIER_TIMEOUT_SEC
    deadline          = primary_deadline + _HTTP_TIMEOUT_SEC + 0.05

    while (remaining or _rest_primary) and tx_hash is None:
        if _rest_primary and (not remaining or loop.time() >= seq_deadline):
            # BR17b: секвенсер не дал хэш за окно (или уже ответил ошибкой) — весь эшелон.
            _launch(_rest_primary)
            _rest_primary = []
            if not remaining:
                break
        if _rest_primary:
            wait_target = min(seq_deadline, deadline)
        else:
            wait_target = deadline if fallback_launched else min(primary_deadline, deadline)
        wait_sec    = max(0.001, wait_target - loop.time())
        done, remaining = await asyncio.wait(
            remaining, timeout=wait_sec, return_when=asyncio.FIRST_COMPLETED
        )
        for task in done:
            label = task_to_label[task]
            try:
                result = task.result()
                if result and tx_hash is None:
                    tx_hash     = result
                    winning_url = label
                    # FIX-1.10 (Arbitrum-эра инцидент 2026-06-05): НЕ отменяем
                    # оставшиеся пути — доводим до конца в фоне
                    # (_drain_broadcast_tasks). До фикса cancel убивал ещё
                    # не завершившиеся HTTP-запросы, когда самый быстрый
                    # канал побеждал первым — часть fires не доходила до чейна.
                    if remaining:
                        _drain_map = {t: task_to_label[t] for t in remaining}
                        asyncio.create_task(_drain_broadcast_tasks(_drain_map, label))
                    remaining = set()
                    break
            except asyncio.CancelledError:
                pass
            except Exception as e:
                short = label if label.startswith("wss") \
                    else label.split("//")[-1].split("/")[0]
                errors.append(f"{short}:{_err_text(e)}")
        # BR15d (08.10 04:21): соседи победителя из того же `done` после break не разбирались —
        # ни здесь, ни в drain → asyncio «Task exception was never retrieved» + Traceback в журнале
        # (rate limit / already known), раннер шагов принял бы это за регрессию и откатил шаг.
        for task in done:
            if not task.cancelled():
                task.exception()

        if (
            tx_hash is None
            and not fallback_launched
            and not _rest_primary                          # BR17b: сперва весь первый эшелон
            and (not remaining or loop.time() >= primary_deadline)
        ):
            # PRIMARY tier window elapsed, or every PRIMARY task already failed
            # before that window closed — widen to the full pool.
            fallback_launched = True
            _launch(_BROADCAST_URLS_FALLBACK)

    # Убедимся что все завершены (cancel + await)
    for t in remaining:
        t.cancel()
    if remaining:
        await asyncio.gather(*remaining, return_exceptions=True)

    if tx_hash is None:
        _h, _res = await _seq_direct_verdict(raw_tx)
        if _h:
            # BFX: прямая отправка в секвенсер (поток seq_sender) приняла tx — это отправка;
            # ошибки рассылки по узлам остаются в partial_fail.
            tx_hash, winning_url = _h, f"seq_direct({_res})"
        elif _res:
            errors.insert(0, f"seq_direct:{_res[:60]}")

    err = "; ".join(errors[:5]) if errors else (None if tx_hash else "all_endpoints_no_hash")
    return tx_hash, winning_url, err


def _err_text(e: BaseException, n: int = 80) -> str:
    """BFX: у таймаутов (asyncio/aiohttp) str(e) пуст — в журнале было «host:;» без причины."""
    return str(e)[:n] or type(e).__name__


_SEQ_RESULT_WAIT_S = float(getattr(config, "BROADCAST_SEQ_RESULT_WAIT_SEC", 1.5))


async def _seq_direct_verdict(raw_tx: bytes) -> tuple[str | None, str | None]:
    """BFX (04.11): рассылка по узлам не дала хэш — что ответил секвенсер на прямую отправку?

    (hash, res) — секвенсер принял ("ok"/"known"); (None, res) — отказ или так и не ответил
    ("pending" после ожидания); (None, None) — эта tx в seq_sender не ставилась.
    """
    try:
        from services import seq_sender as _ss
        h = _ss._tx_hash(raw_tx)
        res = _ss.result(h)
        if res is None:
            return None, None
        t_end = time.monotonic() + max(0.0, _SEQ_RESULT_WAIT_S)
        while res == "pending" and time.monotonic() < t_end:
            await asyncio.sleep(0.02)
            res = _ss.result(h)
        return (h, res) if _ss.delivered(res) else (None, res)
    except Exception:
        return None, None


# ── Async keepalive (HTTP сессии, 10s) ───────────────────────────────────────

async def _broadcast_keepalive_aio() -> None:
    """Perpetual async task: пинговать HTTP endpoints каждые 10s.

    Держит aiohttp TCP-соединения warm.
    WSS пинги — в sync _broadcast_keepalive_loop (отдельный тред).
    """
    _ping_payload = json.dumps({
        "jsonrpc": "2.0", "method": "eth_blockNumber", "params": [], "id": 1,
    }).encode()
    _ping_timeout = aiohttp.ClientTimeout(total=1.0)

    async def _ping(url, session):
        try:
            async with session.post(url, data=_ping_payload, timeout=_ping_timeout):
                pass
        except Exception:
            pass

    _paid = set(_paid_broadcast_urls())
    _paid_every = max(10.0, float(getattr(config, "BROADCAST_PAID_KEEPALIVE_SEC", 45.0)))
    _paid_last = 0.0
    while True:
        await asyncio.sleep(10.0)
        if KILL_EVENT.is_set():
            return
        _seq = _seq_url()
        _now = time.time()
        _paid_due = _now - _paid_last >= _paid_every - 0.5
        if _paid_due:
            _paid_last = _now
        for url, session in list(_aio_http_sessions.items()):
            if url in _paid and not _paid_due:
                continue                                   # BR17e: платный — реже (кредиты)
            if url == _seq:
                # BR17a: N параллельных пингов держат N тёплых соединений — пачка выстрелов
                # не платит новое TLS-рукопожатие (18–62 мс против 11–16 мс тёплого).
                await asyncio.gather(*(_ping(url, session) for _ in range(_SEQ_WARM_CONNS)))
            else:
                await _ping(url, session)


# ── BR17c: лаг event loop ─────────────────────────────────────────────────────
# Каскад 08.10: sign p50 30 мс (CPU ~1 мс), send до 2.1 с при дедлайне ~1.1 с — похоже на
# голодание hot loop (GIL, 32 потока confirm, ручной gc). Без замера это вывод по косвенным;
# строка раз в минуту печатается всегда (метрика есть в обоих состояниях), всплеск — сразу.
_LOOP_LAG_TICK_S = 0.05
_LOOP_LAG_WARN_MS = float(getattr(config, "LOOP_LAG_WARN_MS", 100.0))
_loop_lag_stats: dict = {"max_ms": 0.0, "over": 0, "ticks": 0}


def get_loop_lag_stats() -> dict:
    return dict(_loop_lag_stats)


# ── BR18d: сторож стеков — КТО держит hot loop во время зависания ─────────────────
# Цикл отмечается каждые _LOOP_LAG_TICK_S; отдельный поток раз в 20 мс проверяет отметку.
# Молчание > LOOP_STALL_SAMPLE_MS → снимок стека потока цикла (sys._current_frames). Если
# цикл сам ждёт (select/epoll) — снимаются занятые прочие потоки: значит, GIL у них.
# По концу зависания — одна строка [LOOP_STALL] с самыми частыми стеками. samples=0 за
# длинное зависание = GIL держал C-код (полный gc, большой C-вызов): сторож не смог войти.
_STALL_SAMPLE_S = float(getattr(config, "LOOP_STALL_SAMPLE_MS", 150.0)) / 1000.0
_loop_beat = [0.0]
_loop_thread_id = [0]
_IDLE_FUNCS = frozenset({
    "select", "poll", "epoll", "wait", "sleep", "acquire", "_wait_for_tstate_lock",
    "recv", "recv_into", "readinto", "read", "accept", "_recv", "control", "_poll",
})
_PROJECT_MARK = ("/opt/le-base/", "liquidation_engine_base/")
# HL (28.10): venv лежит в /opt/le-base/venv — библиотечные кадры (eth_hash main.py, aiohttp) съедали
# глубину подписи, и наш вызывающий кадр в LOOP_STALL не попадал («main.py:__call__ < crypto.py:keccak»).
_LIB_MARK = ("/venv/", "site-packages/")


def _frame_sig(frame, depth: int = 4) -> str:
    """Короткая подпись стека: самый глубокий кадр + до `depth` кадров проекта."""
    parts: list[str] = []
    inner = None
    f = frame
    while f is not None and len(parts) < depth:
        co = f.f_code
        fn = co.co_filename
        if inner is None:
            inner = f"{fn.rsplit('/', 1)[-1]}:{co.co_name}:{f.f_lineno}"
        if (any(m in fn for m in _PROJECT_MARK) and "sniper_broadcast" not in fn
                and not any(x in fn for x in _LIB_MARK)):
            parts.append(f"{fn.rsplit('/', 1)[-1]}:{co.co_name}:{f.f_lineno}")
        f = f.f_back
    return (inner or "?") + (" < " + " < ".join(parts) if parts else "")


def _is_idle(frame) -> bool:
    return frame is not None and frame.f_code.co_name in _IDLE_FUNCS


def _cpu_marks() -> tuple[float, int, int]:
    """ST (28.10): (CPU процесса, с — все потоки), (steal, всего) в тиках /proc/stat. Провал 18:34:40 —
    loop 2.6 с и перебор svr_round 2.57 с разом: GIL у нашего потока (cpu≈время) или машину забрал
    гипервизор (steal; Lightsail large_3_0 при нуле кредитов режет CPU до 30%, 26–27.10 steal до 42%)."""
    t = os.times()
    try:
        with open("/proc/stat") as f:
            v = [int(x) for x in f.readline().split()[1:9]]
        return t.user + t.system, v[7], sum(v)
    except Exception:
        return t.user + t.system, 0, 0


def _cpu_note(m0: tuple, m1: tuple, dur_s: float) -> str:
    cpu_ms = (m1[0] - m0[0]) * 1000.0
    tot = m1[2] - m0[2]
    steal = f"{(m1[1] - m0[1]) * 100.0 / tot:.0f}%" if tot > 0 else "?"
    return f"cpu={cpu_ms:.0f}ms/{dur_s * 1000.0:.0f}ms steal={steal}"


_IDLE_WORKER = ("thread.py",)                 # пул без задачи: верх стека — _worker в queue.get (C)


def _is_idle_any(frame) -> bool:
    if frame is None:
        return True
    co = frame.f_code
    return co.co_name in _IDLE_FUNCS or (co.co_name == "_worker" and co.co_filename.endswith(_IDLE_WORKER))


def _stall_sampler_thread() -> None:
    import sys as _sys
    import threading as _th
    from collections import Counter as _C
    stall_t0 = 0.0
    loop_sigs: _C = _C()
    busy_sigs: _C = _C()
    n = 0
    m0 = None
    while not KILL_EVENT.is_set():
        time.sleep(0.02)
        now = time.monotonic()
        beat = _loop_beat[0]
        if not beat:
            continue
        silent = now - beat
        if silent >= _STALL_SAMPLE_S:
            if not stall_t0:
                stall_t0 = beat
                m0 = _cpu_marks()
            try:
                frames = _sys._current_frames()
                lf = frames.get(_loop_thread_id[0])
                n += 1
                if lf is not None and not _is_idle(lf):
                    loop_sigs[_frame_sig(lf)] += 1
                # ST: прочие занятые потоки — всегда: «loop занят» бывает и «loop ждёт GIL на вызове»
                # (18:34:40 — 96 из 97 сэмплов на одной строке dict.get), держатель тогда — среди них
                names = {t.ident: t.name for t in _th.enumerate()}
                me = _th.get_ident()
                for tid, fr in frames.items():
                    if tid in (me, _loop_thread_id[0]) or _is_idle_any(fr):
                        continue
                    busy_sigs[f"{names.get(tid, tid)}: {_frame_sig(fr, 3)}"] += 1
            except Exception:
                pass
        elif stall_t0:
            dur_ms = (beat - stall_t0) * 1000.0 + _LOOP_LAG_TICK_S * 1000.0
            top_l = "; ".join(f"{k} ({v})" for k, v in loop_sigs.most_common(2)) or "-"
            top_b = "; ".join(f"{k} ({v})" for k, v in busy_sigs.most_common(3)) or "-"
            cpu = _cpu_note(m0, _cpu_marks(), now - stall_t0) if m0 else "cpu=?"
            print(f"[LOOP_STALL] ~{dur_ms:.0f}ms samples={n} loop_busy={sum(loop_sigs.values())} {cpu} "
                  f"| loop: {top_l} | other: {top_b}")
            stall_t0, n, m0 = 0.0, 0, None
            loop_sigs.clear()
            busy_sigs.clear()


async def _loop_lag_monitor_aio() -> None:
    import threading as _th
    loop = asyncio.get_running_loop()
    _loop_thread_id[0] = _th.get_ident()
    _loop_beat[0] = time.monotonic()
    if _STALL_SAMPLE_S > 0:
        _th.Thread(target=_stall_sampler_thread, daemon=True, name="stall_sampler").start()
    win_max, win_over, win_n, win_lags = 0.0, 0, 0, []
    win_start = loop.time()
    last_warn = 0.0
    win_m0 = _cpu_marks()
    while True:
        t0 = loop.time()
        await asyncio.sleep(_LOOP_LAG_TICK_S)
        if KILL_EVENT.is_set():
            return
        now = loop.time()
        _loop_beat[0] = time.monotonic()                   # BR18d: отметка для сторожа
        lag_ms = max(0.0, (now - t0 - _LOOP_LAG_TICK_S) * 1000.0)
        win_n += 1
        win_lags.append(lag_ms)
        win_max = max(win_max, lag_ms)
        _loop_lag_stats["ticks"] += 1
        _loop_lag_stats["max_ms"] = max(_loop_lag_stats["max_ms"], lag_ms)
        if lag_ms >= _LOOP_LAG_WARN_MS:
            win_over += 1
            _loop_lag_stats["over"] += 1
            if now - last_warn >= 1.0:
                last_warn = now
                print(f"[LOOP_LAG] stall {lag_ms:.0f}ms threads={_th.active_count()}")
        if now - win_start >= 60.0:
            win_lags.sort()
            p99 = win_lags[min(len(win_lags) - 1, int(len(win_lags) * 0.99))]
            print(f"[LOOP_LAG] 60s max={win_max:.0f}ms p99={p99:.0f}ms "
                  f">={_LOOP_LAG_WARN_MS:.0f}ms:{win_over} ticks={win_n} "
                  f"threads={_th.active_count()} {_cpu_note(win_m0, (win_m1 := _cpu_marks()), now - win_start)}")
            win_max, win_over, win_n, win_lags = 0.0, 0, 0, []
            win_start, win_m0 = now, win_m1


# Keepalive task НЕ запускается на импорте (Фаза 4): единственный инстанс
# gather'ится в hot_main (sniper_loop.py). До слияния здесь стартовал второй
# инстанс на _aio_loop — двойной пинг тех же сессий с чужого loop'а.


# ── Sync интерфейс (мост thread → hot loop) ──────────────────────────────────

def _submit_broadcast_futures(
    raw_tx: bytes,
) -> "Future[tuple[str | None, str | None, str | None]]":
    """Отправить raw_tx в hot event loop из ЧУЖОГО треда. Возвращает CF Future[tuple].

    Используется только legacy-путём _fire_async (daemon thread). Корутины hot
    loop зовут _do_broadcast_aio через create_task напрямую.
    """
    if _hot_loop is None:
        f: Future = Future()
        f.set_result((None, None, "hot_loop_not_initialized"))
        return f
    return asyncio.run_coroutine_threadsafe(
        _do_broadcast_aio(raw_tx),
        _hot_loop,
    )


def _collect_broadcast_futures(
    future: "Future[tuple[str | None, str | None, str | None]]",
) -> tuple[str | None, str | None, str | None]:
    """Дождаться результата broadcast (уже в flight). Returns (tx_hash, url, error)."""
    try:
        return future.result(timeout=_BROADCAST_COLLECT_TIMEOUT_SEC + 0.5)
    except TimeoutError:
        return None, None, "broadcast_timeout"
    except Exception as e:
        return None, None, f"broadcast_error:{str(e)[:80]}"


def _pick_lane(operators: list, fire_idx: int):
    """Pick EOA for the next fire. fire_idx 0 → primary, >0 → operator round-robin."""
    if operators and fire_idx > 0:
        return operators[(fire_idx - 1) % len(operators)]
    return None


def _broadcast_keepalive_loop() -> None:
    """WSS keepalive в sync thread (10s interval).

    HTTP keepalive — async task _broadcast_keepalive_aio() в _aio_loop.
    Этот тред запускается из sniper_loop.py через threading.Thread.
    """
    while True:
        if KILL_EVENT.is_set():
            return
        try:
            for _wss in _wss_senders:
                try:
                    _wss.ping()
                except Exception:
                    pass
                try:
                    _wss.ping_tx_ws()
                except Exception:
                    pass
        except Exception:
            pass
        KILL_EVENT.wait(timeout=10.0)


# ── Forensics DB drain (Этап 0.2, 2026-06-12) ────────────────────────────────
# sqlite-записи forensics (insert/update execution_attempt) выполнялись прямо в
# корутинах hot event loop — каждая открывала НОВОЕ соединение (db.get_connection)
# и держала loop на время commit под WAL. Теперь корутины кладут замыкание в
# очередь, daemon-тред исполняет: insert → update → submit receipt (порядок внутри
# job сохранён — attempt_id из insert нужен update'у и PendingTx).
import queue as _queue_mod

_forensics_db_queue: "_queue_mod.Queue" = _queue_mod.Queue(maxsize=2000)


def _forensics_drain_loop() -> None:
    while not KILL_EVENT.is_set():
        try:
            job = _forensics_db_queue.get(timeout=5.0)
        except _queue_mod.Empty:
            continue
        try:
            job()
        except Exception as _fd_err:
            print(f"[FORENSICS_DRAIN] job error: {_fd_err}")


threading.Thread(target=_forensics_drain_loop, daemon=True, name="forensics_drain").start()


def _enqueue_forensics_job(job) -> None:
    """Положить forensics-job в drain-очередь; при переполнении исполнить inline
    (деградация к старому поведению вместо потери журнала)."""
    try:
        _forensics_db_queue.put_nowait(job)
    except _queue_mod.Full:
        print("[FORENSICS_DRAIN] queue full — executing inline")
        try:
            job()
        except Exception as _fi_err:
            print(f"[FORENSICS_DRAIN] inline job error: {_fi_err}")


# ── _fire_async: fire + forensics в background thread ────────────────────────

def _mark_fire(attempt_id, borrower: str, path: str, t_send: float) -> None:
    """BR5: выжимка лога ±30 с вокруг файра (services/fire_log). O(1), не бросает.
    Без id попытки (сбой БД) — по времени отправки, файр важнее строки."""
    try:
        import services.fire_log as _fl
        _fl.mark_fire(attempt_id if attempt_id is not None else f"noid_{int(t_send)}",
                      borrower, path, t_send)
    except Exception:
        pass


def _fire_async(
    raw_tx: bytes, borrower: str, profit: float, hf: float,
    t_send: float, t_wake: float,
    coll_symbol: str, debt_symbol: str,
    path: str, precompute_age: float, debt_price_drift: float,
    nonce: int = -1,
    oracle_price_at_send: float | None = None,
    liq_price_at_send: float | None = None,
    oracle_gate_ratio: float | None = None,
    debt_to_cover_usd: float = 0.0,
    liq_bonus: float = 0.05,
    liq_price_age_s: float = 0.0,
    trigger_reason: str = "standard",
    pre_event: bool = False,
    operator_address: str = "",
) -> None:
    """Fire broadcast + forensics logging in a background thread.

    Фаза 1: HTTP broadcast через aiohttp (_aio_loop).
    """
    # BUG-58-2: submit broadcast ПЕРЕД spawn daemon thread — HTTP стартует немедленно.
    _bcast_future = _submit_broadcast_futures(raw_tx)

    # Compute tx hash for flashblocks-feed preconf/landing analytics
    _pred_hash = None
    try:
        from web3 import Web3 as _W3
        _pred_hash = "0x" + _W3.keccak(primitive=raw_tx).hex()
        from services.flashblocks_feed import register_pending_tx as _reg_ptx
        _reg_ptx(_pred_hash, t_send)
        if pre_event:
            from cache.sniper_stats import mark_pre_event_pending as _mpe
            _mpe(_pred_hash, coll_symbol)
    except Exception:
        _pred_hash = None

    def _do():
        # Collect: broadcast уже в полёте, просто ждём итог
        tx_hash, winning_url, broadcast_error = _collect_broadcast_futures(_bcast_future)
        t_tx_done = time.time()

        if _pred_hash is not None:
            try:
                from services.flashblocks_feed import deregister_pending_tx as _dereg_fn
                _dereg_fn(_pred_hash)
            except Exception:
                pass

        attempt_id = None
        try:
            attempt_id = db.insert_execution_attempt({
                "borrower": borrower,
                "collateral_symbol": coll_symbol,
                "debt_symbol": debt_symbol,
                "detected_at": t_wake,
                "queued_at": t_wake,
                "dequeued_at": t_wake,
                "precompute_age_sec": precompute_age,
                "price_at_detection": 0,
                "hf_at_detection": hf,
                "debt_price_drift_pct": debt_price_drift,
                "path": path,
                "status": "broadcasting",
                "expected_profit": profit,
                "trigger_reason": trigger_reason,   # MP1 (27.10): путь выстрела в БД, а не только в журнале
            })
        except Exception:
            attempt_id = None
        _mark_fire(attempt_id, borrower, path, t_send)

        total_ms    = (t_tx_done - t_wake) * 1000
        send_ms     = (t_tx_done - t_send) * 1000
        tx_send_ms  = (t_send - t_wake) * 1000
        hash_str    = tx_hash[:18] if tx_hash else "FAIL"
        if winning_url and not winning_url.startswith("wss"):
            _short_rpc = winning_url.split("//")[-1].split("/")[0][:22]
        else:
            _short_rpc = winning_url or "none"
        _partial  = f" [partial_fail: {broadcast_error[:120]}]" if broadcast_error and tx_hash else ""
        _lane_tag = f" op={operator_address[:10]}" if operator_address else ""
        print(
            f"[SNIPER] FIRE {borrower[:10]}... "
            f"HF={hf:.4f} profit=${profit:.2f} "
            f"send={send_ms:.0f}ms rpc={_short_rpc} total={total_ms:.0f}ms "
            f"tx={hash_str}{_lane_tag} [{path}]{_partial}"
        )

        try:
            from services.latency_tracker import record_execution as _rec_lat
            _rec_lat(
                t_price_event=t_wake,
                t_hf_detected=t_wake,
                t_decision_done=t_wake,
                t_exec_start=t_send,
                t_tx_submitted=t_tx_done,
                borrower=borrower,
            )
        except Exception:
            pass

        try:
            if _tg_notifier:
                _tg_notifier.notify_sniper_fired(
                    borrower=borrower,
                    collateral_symbol=coll_symbol,
                    debt_symbol=debt_symbol,
                    profit_usd=profit,
                    hf=hf,
                    tx_hash=tx_hash,
                    send_ms=send_ms,
                    trigger_reason=trigger_reason,
                    broadcast_error=broadcast_error or "",
                    exec_path=path,
                )
        except Exception:
            pass

        try:
            if tx_hash:
                db.update_execution_attempt_by_id(attempt_id, {
                    "tx_hash": tx_hash,
                    "sent_at": t_tx_done,
                    "first_accept_at": t_tx_done,
                    "tx_hash_at": t_tx_done,
                    "status": "sent",
                    "first_accept_ms": send_ms,
                    "tx_send_ms": tx_send_ms,
                    "oracle_price_at_send": oracle_price_at_send,
                    "liq_price_at_send": liq_price_at_send,
                    "oracle_gate_ratio": oracle_gate_ratio,
                })
            else:
                print(
                    f"[SNIPER] broadcast_fail {borrower[:10]}... "
                    f"{coll_symbol}/{debt_symbol}: {broadcast_error}"
                )
                db.update_execution_attempt_by_id(attempt_id, {
                    "status": "broadcast_fail",
                    "loss_reason": f"broadcast_fail: {broadcast_error}"[:200],
                    "tx_send_ms": tx_send_ms,
                    "oracle_price_at_send": oracle_price_at_send,
                    "liq_price_at_send": liq_price_at_send,
                    "oracle_gate_ratio": oracle_gate_ratio,
                })
        except Exception:
            pass

        from cache.sniper_stats import record_fire_reason as _rfr
        try:
            _rfr(trigger_reason)
        except Exception:
            pass

        from services.receipt_collector import submit as _submit_receipt, PendingTx
        _submit_receipt(PendingTx(
            tx_hash=tx_hash or "",
            borrower=borrower,
            collateral_symbol=coll_symbol,
            debt_symbol=debt_symbol,
            expected_profit=profit,
            hf=hf,
            sent_at=t_send,
            raw_tx=raw_tx,
            path=path,
            attempt_id=attempt_id,
            nonce=nonce,
            winning_url=winning_url or "",
            broadcast_error=broadcast_error or "",
            tx_send_ms=tx_send_ms,
            oracle_price_at_send=oracle_price_at_send,
            liq_price_at_send=liq_price_at_send,
            oracle_gate_ratio=oracle_gate_ratio,
            debt_to_cover_usd=debt_to_cover_usd,
            liq_bonus=liq_bonus,
            liq_price_age_s=liq_price_age_s,
            trigger_reason=trigger_reason,
            operator_address=operator_address,
        ))

    def _do_guarded():
        try:
            _do()
        except Exception as _do_err:
            print(f"[SNIPER] _do error {borrower[:10]}: {_do_err}")
            from cache.execution_state import clear_execution as _ce_do
            _ce_do(borrower)

    try:
        threading.Thread(target=_do_guarded, daemon=True).start()
    except Exception as _ts_err:
        print(f"[SNIPER] _do thread start failed {borrower[:10]}: {_ts_err}")
        from cache.execution_state import clear_execution as _ce_ts
        _ce_ts(borrower)


# ── Multi-operator fire (Arbitrum-era Phase 0, 2026-06-06) — УДАЛЁН ───────────
# le-base Phase 6 cleanup (2026-08-11): единственным вызовом fire_presigned_multi_aio()
# был блок "Phase 0 multi-operator simultaneous Kairos fire" в sniper_gates.py,
# существовавший ровно для того, чтобы умножить число ordering-слотов в Kairos EL
# (KEY1..KEY4 шлют presigned TX одновременно с primary). Kairos на Base нет
# (docs/FLASHBLOCKS_OEV_RESEARCH_2026-08-11.md), вызов убран.
# Phase 6 review (2026-08-11): функция была оставлена «на будущее» и стала мёртвым
# кодом — удалена, как и весь остальной Kairos-слой этой сессии. Без Express Lane
# одновременная отправка с 5 EOA не даёт ordering-преимущества (Base — FIFO у
# единственного секвенсора), она лишь размножает одну и ту же возможность по разным
# nonce. Если Flashblocks-редизайн (подсессия 2/2) найдёт применение multi-EOA —
# восстанавливать из git, а не оживлять заглушку: `git show 3b5f07f0`.


# ── Batch liquidation fire path ───────────────────────────────────────────────

async def _fire_batch_forensics_coro(
    bcast_awaitable,
    raw_tx: bytes,
    primary_borrower: str,
    extra_borrowers: list,
    total_profit: float,
    t_send: float,
    t_wake: float,
    coll_symbol: str,
    debt_symbol: str,
    path: str,
    nonce: int,
    primary_hf: float = 0.0,
) -> None:
    """Batch forensics: clears extra-borrower claims, logs, submits receipt for primary."""
    try:
        tx_hash, winning_url, broadcast_error = await bcast_awaitable
    except Exception as _be:
        tx_hash, winning_url, broadcast_error = None, None, f"await_error:{str(_be)[:80]}"

    t_tx_done = time.time()
    n = 1 + len(extra_borrowers)

    # FIX-1.3 (2026-06-10): claims extras НЕ снимаются здесь. До фикса они
    # освобождались сразу после broadcast (~0.85s), пока batch TX ещё в полёте
    # (receipt 0.3–2s) → single-fire следующего тика стрелял в тех же заёмщиков
    # вторым nonce. Теперь lifecycle всех членов ведёт receipt_collector через
    # PendingTx.batch_borrowers (см. _finalize_batch_extras: success/revert/
    # timeout/fail → clear + 10s cooldown + HOT requeue).

    send_ms    = (t_tx_done - t_send) * 1000
    hash_str   = tx_hash[:18] if tx_hash else "FAIL"
    _short_rpc = (
        winning_url.split("//")[-1].split("/")[0][:22]
        if winning_url and not winning_url.startswith("wss")
        else (winning_url or "none")
    )
    _partial = f" [partial_fail: {broadcast_error[:80]}]" if broadcast_error and tx_hash else ""
    _names   = "+".join([primary_borrower[:8]] + [b[:8] for b in extra_borrowers[:3]])
    print(
        f"[BATCH] FIRE x{n} {coll_symbol}/{debt_symbol} "
        f"profit=${total_profit:.0f} send={send_ms:.0f}ms rpc={_short_rpc} "
        f"tx={hash_str} [{_names}...]{_partial}"
    )

    try:
        if _tg_notifier:
            _tg_notifier.notify_sniper_fired(
                borrower=primary_borrower,
                collateral_symbol=coll_symbol,
                debt_symbol=debt_symbol,
                profit_usd=total_profit,
                hf=primary_hf,
                tx_hash=tx_hash,
                send_ms=send_ms,
                trigger_reason=path,
                broadcast_error=broadcast_error or "",
                exec_path=path,
            )
    except Exception:
        pass

    tx_send_ms = (t_send - t_wake) * 1000
    if not tx_hash:
        print(f"[BATCH] broadcast_fail {coll_symbol}/{debt_symbol} x{n}: {broadcast_error}")

    # Этап 0.2: sqlite + receipt-submit — в drain-тред (см. _fire_forensics_coro).
    def _db_tail() -> None:
        attempt_id = None
        try:
            attempt_id = db.insert_execution_attempt({
                "borrower": primary_borrower,
                "collateral_symbol": coll_symbol,
                "debt_symbol": debt_symbol,
                "detected_at": t_wake, "queued_at": t_wake, "dequeued_at": t_wake,
                "precompute_age_sec": 0.0,
                "price_at_detection": 0,
                "hf_at_detection": 0.0,
                "debt_price_drift_pct": 0.0,
                "path": path, "status": "broadcasting", "expected_profit": total_profit,
            })
        except Exception:
            attempt_id = None
        _mark_fire(attempt_id, primary_borrower, path, t_send)
        try:
            if tx_hash:
                db.update_execution_attempt_by_id(attempt_id, {
                    "tx_hash": tx_hash, "sent_at": t_tx_done, "first_accept_at": t_tx_done,
                    "tx_hash_at": t_tx_done, "status": "sent",
                    "first_accept_ms": send_ms, "tx_send_ms": tx_send_ms,
                })
            else:
                db.update_execution_attempt_by_id(attempt_id, {
                    "status": "broadcast_fail",
                    "loss_reason": f"broadcast_fail: {broadcast_error}"[:200],
                    "tx_send_ms": tx_send_ms,
                })
        except Exception:
            pass

        from services.receipt_collector import submit as _submit_receipt, PendingTx
        _submit_receipt(PendingTx(
            tx_hash=tx_hash or "",
            borrower=primary_borrower,
            collateral_symbol=coll_symbol,
            debt_symbol=debt_symbol,
            expected_profit=total_profit,
            hf=0.0,
            sent_at=t_send,
            raw_tx=raw_tx,
            path=path,
            attempt_id=attempt_id,
            nonce=nonce,
            winning_url=winning_url or "",
            broadcast_error=broadcast_error or "",
            tx_send_ms=tx_send_ms,
            trigger_reason=path,
            batch_borrowers=list(extra_borrowers),   # FIX-1.3
        ))

    _enqueue_forensics_job(_db_tail)


async def _fire_batch_async_coro(
    raw_tx: bytes,
    claimed: list,          # [(borrower, pos), ...]
    total_profit: float,
    t_send: float,
    t_wake: float,
    coll_symbol: str,
    debt_symbol: str,
    nonce: int,
    oracle_confirmed: bool = False,
    primary_hf: float = 0.0,
) -> None:
    """Phase 4 async batch fire: create_task broadcast → schedule forensics → yield."""
    _bcast_task = asyncio.create_task(
        _do_broadcast_aio(raw_tx),
        name=f"batch_broadcast_{claimed[0][0][:8]}",
    )

    primary_borrower = claimed[0][0]
    extra_borrowers  = [b for b, _ in claimed[1:]]
    path = f"batch_sniper_x{len(claimed)}"

    asyncio.create_task(
        _fire_batch_forensics_coro(
            _bcast_task,
            raw_tx=raw_tx,
            primary_borrower=primary_borrower,
            extra_borrowers=extra_borrowers,
            total_profit=total_profit,
            t_send=t_send,
            t_wake=t_wake,
            coll_symbol=coll_symbol,
            debt_symbol=debt_symbol,
            path=path,
            nonce=nonce,
            primary_hf=primary_hf,
        ),
        name=f"batch_forensics_{primary_borrower[:8]}",
    )
    # Двойной yield (см. _fire_async_coro): broadcast-task + его send-подзадачи
    # стартуют HTTP-запись до возврата в candidate loop.
    await asyncio.sleep(0)
    await asyncio.sleep(0)


# ── Phase 4: async fire path ───────────────────────────────────────────────────
# _fire_async_coro() вызывается из async def _try_execute_aio() в sniper_gates.
# Ключевое отличие от _fire_async():
#   1. Broadcast — asyncio.create_task в текущем (hot_main) loop'е, без тред-хопа
#   2. Forensics запускаются как asyncio.create_task() в hot_main loop (не daemon thread)
#   3. sqlite-хвост forensics уходит в _forensics_drain_loop (Этап 0.2)


def _format_stages(st: dict, t_wake: float, t_send: float) -> str:
    """G3: «где именно ушли миллисекунды» одной строкой.

    Стадии (все — unix epoch, ставятся там, где событие реально произошло):
      t_price_event — момент, когда preconf-фид записал новую цену оракула (price_cache);
      t_wake        — пробуждение цикла ПО ЭТОМУ АКТИВУ (не «по тику», см. sniper_loop);
      t_gate        — вход в гейт для этого кандидата;
      t_confirm_*   — ончейн-подтверждение (авторитет, самая дорогая стадия);
      t_calldata    — calldata собрана на подтверждённом состоянии;
      t_sign        — транзакция подписана;
      t_send        — байты ушли в broadcast.
    Печатаем только те переходы, чьи обе метки известны — выдуманных нулей быть не должно."""
    if not st:
        return ""
    seq = [
        ("feed",     st.get("t_price_event"), st.get("t_wake") or t_wake),
        ("wake",     st.get("t_wake") or t_wake, st.get("t_gate")),
        ("gate",     st.get("t_gate"), st.get("t_confirm_start")),
        ("confirm",  st.get("t_confirm_start"), st.get("t_confirm_done")),
        ("calldata", st.get("t_confirm_done"), st.get("t_calldata")),
        ("sign",     st.get("t_calldata"), st.get("t_sign")),
        ("bcast",    st.get("t_sign"), t_send),
    ]
    parts = [f"{name}={(b - a) * 1000:.0f}" for name, a, b in seq
             if a and b and b >= a]
    # CQ (30.10): confirm = очередь пула (q) + RPC в потоке (rpc) + возврат в loop (back)
    _cs, _cq, _cr, _cd = (st.get("t_confirm_start"), st.get("t_confirm_thread"),
                          st.get("t_confirm_thread_done"), st.get("t_confirm_done"))
    if _cs and _cq and _cr and _cd and _cs <= _cq <= _cr <= _cd:
        parts = [p + f"(q{(_cq - _cs) * 1000:.0f}/rpc{(_cr - _cq) * 1000:.0f}/back{(_cd - _cr) * 1000:.0f})"
                 if p.startswith("confirm=") else p for p in parts]
    if not parts:
        return ""
    src = st.get("confirm_src") or ""
    # H2-3 (разбор 2026-09-15): ставка и её режим — в ту же строку. Без них разбор
    # порядка в блоке снова пришлось бы делать ончейн-сканом: 15.09 именно так и
    # выяснилось, что 0.05 gwei поставили нас ВПЕРЁД разлока (idx 180 против 182).
    _tip = st.get("tip_gwei")
    _mode = st.get("tip_mode") or ""
    _tip_tag = f" tip={_tip:.6f}gwei" if isinstance(_tip, (int, float)) and _tip else ""
    if _mode:
        _tip_tag += f"[{_mode}]"
    return f" ⟨{' '.join(parts)}ms{(' src=' + src) if src else ''}{_tip_tag}⟩"


async def _fire_forensics_coro(
    bcast_awaitable,
    raw_tx: bytes, borrower: str, profit: float, hf: float,
    t_send: float, t_wake: float,
    coll_symbol: str, debt_symbol: str,
    path: str, precompute_age: float, debt_price_drift: float,
    nonce: int,
    oracle_price_at_send: float | None,
    liq_price_at_send: float | None,
    oracle_gate_ratio: float | None,
    debt_to_cover_usd: float,
    liq_bonus: float,
    liq_price_age_s: float,
    trigger_reason: str,
    pre_event: bool,
    operator_address: str,
    pred_hash: str | None = None,
    stages: dict | None = None,
) -> None:
    """Async forensics coroutine — Phase 3 replacement for the _do() daemon thread.

    Runs in hot_main event loop as asyncio.create_task(). Awaits the broadcast
    task result; sqlite-хвост уходит в _forensics_drain_loop (Этап 0.2).
    """
    try:
        tx_hash, winning_url, broadcast_error = await bcast_awaitable
    except Exception as _be:
        tx_hash, winning_url, broadcast_error = None, None, f"await_error:{str(_be)[:80]}"

    t_tx_done = time.time()

    if pred_hash is not None:
        try:
            from services.flashblocks_feed import deregister_pending_tx as _dereg_fn
            _dereg_fn(pred_hash)
        except Exception:
            pass

    total_ms   = (t_tx_done - t_wake) * 1000
    send_ms    = (t_tx_done - t_send) * 1000
    tx_send_ms = (t_send - t_wake) * 1000
    hash_str   = tx_hash[:18] if tx_hash else "FAIL"
    if winning_url and not winning_url.startswith("wss"):
        _short_rpc = winning_url.split("//")[-1].split("/")[0][:22]
    else:
        _short_rpc = winning_url or "none"
    _partial  = f" [partial_fail: {broadcast_error[:120]}]" if broadcast_error and tx_hash else ""
    _lane_tag = f" op={operator_address[:10]}" if operator_address else ""
    # G3 (пролив 2026-09-02, находка №7): разбивка пути до отправки. Прежний лог знал
    # только total/send и три копии t_wake — «queue=2625ms, hf=0.0ms, decision=0.0ms»
    # означало «не измеряется», а не «мгновенно», и найти, куда ушли 2.6 с, было нечем.
    _st = stages or {}
    _stage_tag = _format_stages(_st, t_wake, t_send)
    _trig_tag = f" trig={trigger_reason}" if trigger_reason and trigger_reason != "standard" else ""
    print(
        f"[SNIPER] FIRE {borrower[:10]}... HF={hf:.4f} profit=${profit:.2f} "
        f"send={send_ms:.0f}ms rpc={_short_rpc} total={total_ms:.0f}ms "
        f"tx={hash_str}{_lane_tag}{_trig_tag} [{path}]{_stage_tag}{_partial}"
    )

    try:
        from services.latency_tracker import record_execution as _rec_lat
        # Реальные метки, когда гейт их передал; t_wake — честный фолбэк, но теперь
        # видно, что он фолбэк (стадии в _stage_tag пусты).
        _rec_lat(
            t_price_event=float(_st.get("t_price_event") or t_wake),
            t_hf_detected=float(_st.get("t_wake") or t_wake),
            t_decision_done=float(_st.get("t_confirm_done") or _st.get("t_gate") or t_wake),
            t_exec_start=t_send, t_tx_submitted=t_tx_done, borrower=borrower,
        )
    except Exception:
        pass

    try:
        if _tg_notifier:
            _tg_notifier.notify_sniper_fired(
                borrower=borrower, collateral_symbol=coll_symbol, debt_symbol=debt_symbol,
                profit_usd=profit, hf=hf, tx_hash=tx_hash, send_ms=send_ms,
                trigger_reason=trigger_reason, broadcast_error=broadcast_error or "",
                exec_path=path,
            )
    except Exception:
        pass

    if not tx_hash:
        print(f"[SNIPER] broadcast_fail {borrower[:10]}... {coll_symbol}/{debt_symbol}: {broadcast_error}")

    from cache.sniper_stats import record_fire_reason as _rfr
    try:
        _rfr(trigger_reason)
    except Exception:
        pass

    # Этап 0.2: sqlite + receipt-submit — в drain-тред (порядок insert →
    # update → submit сохранён внутри job; attempt_id резолвится там же).
    def _db_tail() -> None:
        attempt_id = None
        try:
            attempt_id = db.insert_execution_attempt({
                "borrower": borrower,
                "collateral_symbol": coll_symbol,
                "debt_symbol": debt_symbol,
                # G3: три РАЗНЫЕ метки вместо трёх копий t_wake. detected_at — момент,
                # когда цена стала нам видна (preconf-фид), queued_at — пробуждение по
                # активу, dequeued_at — конец ончейн-confirm'а, т.е. момент, с которого
                # оставалась только сборка+подпись. По этим трём разбор пролива делается
                # SQL-запросом, а не сопоставлением journald с ончейн-сканом.
                "detected_at": float(_st.get("t_price_event") or t_wake),
                "queued_at": float(_st.get("t_wake") or t_wake),
                "dequeued_at": float(_st.get("t_confirm_done") or _st.get("t_gate") or t_wake),
                "precompute_age_sec": precompute_age,
                "price_at_detection": 0,
                "hf_at_detection": hf,
                "debt_price_drift_pct": debt_price_drift,
                "path": path, "status": "broadcasting", "expected_profit": profit,
                # MP1 (27.10): до этого trigger_reason не писался — у 125 записей Morpho пусто,
                # пути (svr_unlock / svr_transmit / morpho_oracle / morpho_sweeper / mw_*) — только журнал.
                "trigger_reason": trigger_reason,
            })
        except Exception:
            attempt_id = None
        _mark_fire(attempt_id, borrower, path, t_send)
        try:
            if tx_hash:
                db.update_execution_attempt_by_id(attempt_id, {
                    "tx_hash": tx_hash, "sent_at": t_tx_done, "first_accept_at": t_tx_done,
                    "tx_hash_at": t_tx_done, "status": "sent", "first_accept_ms": send_ms,
                    "tx_send_ms": tx_send_ms, "oracle_price_at_send": oracle_price_at_send,
                    "liq_price_at_send": liq_price_at_send, "oracle_gate_ratio": oracle_gate_ratio,
                })
            else:
                db.update_execution_attempt_by_id(attempt_id, {
                    "status": "broadcast_fail",
                    "loss_reason": f"broadcast_fail: {broadcast_error}"[:200],
                    "tx_send_ms": tx_send_ms, "oracle_price_at_send": oracle_price_at_send,
                    "liq_price_at_send": liq_price_at_send, "oracle_gate_ratio": oracle_gate_ratio,
                })
        except Exception:
            pass

        from services.receipt_collector import submit as _submit_receipt, PendingTx
        _submit_receipt(PendingTx(
            tx_hash=tx_hash or "", borrower=borrower,
            collateral_symbol=coll_symbol, debt_symbol=debt_symbol,
            expected_profit=profit, hf=hf, sent_at=t_send, raw_tx=raw_tx, path=path,
            attempt_id=attempt_id, nonce=nonce, winning_url=winning_url or "",
            broadcast_error=broadcast_error or "", tx_send_ms=tx_send_ms,
            oracle_price_at_send=oracle_price_at_send, liq_price_at_send=liq_price_at_send,
            oracle_gate_ratio=oracle_gate_ratio, debt_to_cover_usd=debt_to_cover_usd,
            liq_bonus=liq_bonus, liq_price_age_s=liq_price_age_s, trigger_reason=trigger_reason,
            operator_address=operator_address,
        ))

    _enqueue_forensics_job(_db_tail)


async def _fire_async_coro(
    raw_tx: bytes, borrower: str, profit: float, hf: float,
    t_send: float, t_wake: float,
    coll_symbol: str, debt_symbol: str,
    path: str, precompute_age: float, debt_price_drift: float,
    nonce: int = -1,
    oracle_price_at_send: float | None = None,
    liq_price_at_send: float | None = None,
    oracle_gate_ratio: float | None = None,
    debt_to_cover_usd: float = 0.0,
    liq_bonus: float = 0.05,
    liq_price_age_s: float = 0.0,
    trigger_reason: str = "standard",
    pre_event: bool = False,
    operator_address: str = "",
    stages: dict | None = None,
) -> None:
    """Phase 4 async fire: create_task broadcast → schedule forensics → yield → return.

    Фаза 4 (Этап 0.3): broadcast-task создаётся в ТЕКУЩЕМ loop'е (hot_main) —
    без run_coroutine_threadsafe-хопа в чужой тред (которому нужно было выиграть
    GIL, чтобы начать отправку). await asyncio.sleep(0) после планирования отдаёт
    управление broadcast-task'у немедленно — HTTP-запись стартует ДО возврата
    в gate chain / candidate loop.
    """
    try:                                   # SEQ: в секвенсер своим потоком, не дожидаясь loop
        from services import seq_sender as _seq_sender
        _seq_sender.submit(raw_tx, f"fire {borrower[:10]}", lane=operator_address or "")
    except Exception:
        pass
    _bcast_task = asyncio.create_task(
        _do_broadcast_aio(raw_tx),
        name=f"broadcast_{borrower[:8]}",
    )

    # Register TX hash with flashblocks_feed (~1ms, sync)
    _pred_hash = None
    try:
        from web3 import Web3 as _W3
        _pred_hash = "0x" + _W3.keccak(primitive=raw_tx).hex()
        from services.flashblocks_feed import register_pending_tx as _reg_ptx
        _reg_ptx(_pred_hash, t_send)
        if pre_event:
            from cache.sniper_stats import mark_pre_event_pending as _mpe
            _mpe(_pred_hash, coll_symbol)
    except Exception:
        pass

    # Schedule forensics as background task (non-blocking to caller)
    asyncio.create_task(
        _fire_forensics_coro(
            _bcast_task,
            raw_tx, borrower, profit, hf, t_send, t_wake,
            coll_symbol, debt_symbol, path, precompute_age, debt_price_drift, nonce,
            oracle_price_at_send, liq_price_at_send, oracle_gate_ratio,
            debt_to_cover_usd, liq_bonus, liq_price_age_s, trigger_reason,
            pre_event, operator_address, _pred_hash, stages,
        ),
        name=f"forensics_{borrower[:8]}",
    )
    # Двойной yield: первый пропускает broadcast-task (он создаёт send-подзадачи
    # и суспендится на asyncio.wait), второй — сами send-задачи (session.post
    # пишет байты в сокет). Без этого HTTP-запись ждала бы следующей await-точки
    # в candidate loop вызывающего кода (sync gate chains → до десятков ms).
    await asyncio.sleep(0)
    await asyncio.sleep(0)
