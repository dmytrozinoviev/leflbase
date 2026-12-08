import os

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# ─────────────────────────────────────────────
# RPC (Base — le-base fork, Phase 6.5 RPC map, 2026-08-11)
# ─────────────────────────────────────────────
# Live-tested 2026-08-11 (scripts/rpc_stress_test.py, from a dev machine — NOT
# us-east-1 where the sequencer lives; latency numbers are directional, full
# revalidation happens at the server session per
# [[project-le-base-dev-order-2026-08-04]]). Everything below carries a real
# eth_blockNumber + eth_getLogs-range + Multicall3×50 + 10-concurrent result from
# that run, not a guess. Dead/broken candidates are left with empty defaults and
# a dated reason rather than removed outright — re-testing is cheap, silently
# re-adding a dead URL later is not.
#
# The ONE paid provider (user decision 2026-08-11): Alchemy, filling exactly
# three roles — RPC_RECEIPT (own-tx outcome polling, see receipt_collector.py —
# same role it held on Arbitrum after the 06-05 proliv incident), WS_ORACLE
# (push AnswerUpdated — this slot was completely empty before, pure polling),
# and the Flashblocks preconf WS fallback (RPC_FLASHBLOCKS_PRECONF_WS). Key
# lives only in .env (gitignored) — never bake a paid key into a source-file
# default, see the migrate_eth.py finding in Phase 4 for why.
# ── Мёртвые эндпоинты: карантин на уровне конфига (P2, разбор пролива 2026-08-28) ──
# `https://base.lava.build` отвечает **410 Gone** на ЛЮБОЙ метод (проверено curl'ом
# 2026-08-28 и повторно при этом фиксе). Он был и RPC_WARM-дефолтом, и RPC_LAVA, и сидел
# в четырёх пулах — за 3 часа 3 024 строки `[PRICE] … poll error: 410` плюс ложные
# TG-алерты `ws_lead stuck` (watchdog брал w3 оттуда же). Убрать одно место было мало:
# значение приезжает ещё и из серверного `.env`, который код не контролирует.
# Поэтому карантин здесь, на входе: любой RPC-URL из этого множества читается как пустой,
# и все пулы (`[u for u in (...) if u]`) отбрасывают его сами.
# Правило: НЕ удалять URL молча — датируем причину, ревалидация дешёвая (см. заголовок).
_DEAD_RPC_URLS: set[str] = {
    "https://base.lava.build",     # 410 Gone на eth_blockNumber, 2026-08-28
    "https://base.llamarpc.com",   # Cloudflare 521, 2026-08-11
}


# ── R3 (RPC-ревизия 2026-09-27): карантин ПО ХОСТУ ──────────────────────────────
# У ключевых URL ключ в пути (`rpc.ankr.com/base/<key>`) — точное совпадение по URL их
# не ловит, а значение приезжает из серверного `.env`. Тот же принцип, что с Lava:
# переживает `.env`, возврат = удалить строку. Замер `scripts/rpc_probe_prod.py` с
# Lightsail 27.09 10:30 и 11:00 UTC — 0/10 на пачке у каждого, ответ одинаковый на всё.
_DEAD_RPC_HOSTS: dict[str, str] = {
    "rpc.ankr.com":                            "401 на всё, 2026-09-27",
    "8453.rpc.thirdweb.com":                   "401 (ключ Thirdweb), 2026-09-27",
    "base.rpc.thirdweb.com":                   "429 на всё, 2026-09-27",
    "base.blockpi.network":                    "402, 2026-09-27",
    "base-mainnet.gateway.tatum.io":           "402, 2026-09-27",
    "api-base-mainnet-archive.n.dwellir.com":  "403 (оба ключа), 2026-09-27",
    "base-rpc.blockreq.com":                   "403, 2026-09-27",
    # ⚠️ квота, не мёртвый ключ: выжег наш oracle-луп (R2). Перемерить через сутки после
    # общего деплоя, вернуть, если ожил.
    "base-mainnet.g.allthatnode.com":          "429 на всё — квота выжжена, 2026-09-27",
    "open-platform.nodereal.io":               "429, квота, 2026-09-27",
    "1rpc.io":                                 "-32001 usage limit, 2026-09-27",
    # R4: Alchemy НЕ ИСПОЛЬЗУЕМ (решение пользователя 27.09; месячная квота кончилась 04.09,
    # платить не будем). Карантин по хосту выключает сразу RPC_RECEIPT, WS_ORACLE и
    # RPC_FLASHBLOCKS_PRECONF_WS, даже пока они ещё стоят в серверном `.env`.
    "base-mainnet.g.alchemy.com":              "не используем (R4), квота кончилась 2026-09-04",
}

# ── BR2b (2026-10-05, BR0 §5.1/§5.4b): карантин по хосту из `.env` ──────────────────────
# Chainstack (Base) — 403 на HTTP и WS с 28–30.09 (кончилась free-квота), но вшит в ~15 пулов:
# за 04.10→05.10 (11.5 ч) 2 605 строк ошибок (UNI_WS 1 491, MORPHO_REFRESH 791, протокольный
# пул 354, …), а балансы операторов не читались ни разу. GetBlock — 402. Список хостов через
# запятую дописывается к _DEAD_RPC_HOSTS и действует на все RPC_* (через _rpc_env) и WSS_*
# (через _ws_env). Пусто (дефолт) — как было; возврат узла — убрать хост из строки + рестарт.
_QUARANTINE_ENV_HOSTS: tuple = tuple(
    h.strip().lower() for h in os.getenv("RPC_QUARANTINE_HOSTS", "").split(",") if h.strip())
for _h in _QUARANTINE_ENV_HOSTS:
    _DEAD_RPC_HOSTS.setdefault(_h, "RPC_QUARANTINE_HOSTS (.env)")


def _rpc_host(url: str) -> str:
    return url.strip().split("//")[-1].split("/")[0].split(":")[0].lower()


def _is_dead_rpc(url: str) -> bool:
    if not url or not url.strip():
        return False
    return (url.strip().rstrip("/") in {u.rstrip("/") for u in _DEAD_RPC_URLS}
            or _rpc_host(url) in _DEAD_RPC_HOSTS)


# Что именно выключено карантином — одной строкой на старте (см. конец блока RPC ниже).
# Печатаем ИМЯ переменной и ХОСТ: у ключевых URL ключ в пути, полный URL в journald — утечка.
_QUARANTINED: list[str] = []


def _rpc_env(key: str, default: str = "") -> str:
    """os.getenv для RPC-URL с карантином мёртвых эндпоинтов (см. _DEAD_RPC_URLS).

    Карантин должен пережить и `.env`, который код не контролирует: серверный `.env`
    Virginia держит `RPC_WARM=https://base.lava.build`. Поэтому мёртвое значение из env
    не просто обнуляется — оно ОТКАТЫВАЕТСЯ к дефолту из этого файла (тоже проверенному
    на живость); пусто остаётся только если и дефолт мёртв/пуст."""
    raw = (os.getenv(key, "") or "").strip()
    if raw and _is_dead_rpc(raw):
        fallback = "" if _is_dead_rpc(default) else (default or "").strip()
        _QUARANTINED.append(f"{key}({_rpc_host(raw)}→{_rpc_host(fallback) if fallback else '∅'})")
        return fallback
    if raw:
        return raw
    default = (default or "").strip()
    if _is_dead_rpc(default):
        _QUARANTINED.append(f"{key}({_rpc_host(default)}→∅)")
        return ""
    return default


def _ws_env(key: str, default: str = "") -> str:
    """os.getenv для WSS-URL: обнуляет только хосты из RPC_QUARANTINE_HOSTS (BR2b).

    Не _rpc_env: захардкоженный карантин на WSS исторически не действовал, и без флага
    поведение обязано остаться прежним."""
    raw = (os.getenv(key, default) or "").strip()
    if raw and _rpc_host(raw) in _QUARANTINE_ENV_HOSTS:
        _QUARANTINED.append(f"{key}({_rpc_host(raw)}→∅)")
        return ""
    return raw


# 2026-08-28: дефолт снят с мёртвой Lava на Tenderly — второй (и теперь единственный)
# бескючевой провайдер с подтверждённым потолком getLogs 50k, ради которого эта роль
# и держится (p50 210ms dev / 29-40ms из us-east-1).
RPC_WARM           = _rpc_env("RPC_WARM", "https://base.gateway.tenderly.co")
RPC_EXEC_PRIMARY   = _rpc_env("RPC_EXEC_PRIMARY", "")  # still no Base equivalent to Arbitrum's arb1-sequencer — confirmed nothing fills this role, not re-guessed
WS_ORACLE          = _rpc_env("WS_ORACLE", "")          # R4 27.09: НЕ используется (был Alchemy WSS, в карантине). WS-путь — services/ws_endpoint_pool.candidates()
WS_ORACLE_FALLBACK = _ws_env("WS_ORACLE_FALLBACK", "wss://base.drpc.org")      # free, confirmed live 2026-08-11: 5/5 concurrent + eth_subscribe(logs) accepted
# ── Общий ротирующийся пул WSS (2026-09-03, services/ws_endpoint_pool) ───────────
# До этого WS_ORACLE был единственным, что видел morpho_ws_discovery (`urls = [WS_ORACLE]`,
# а ветка переключения требовала `len(urls) > 1` — мёртвая по построению), а price_feed_loop
# после каждой успешной подписки возвращался на него же. Когда Alchemy начал отвечать
# `429` НА РУКОПОЖАТИИ (замер с Virginia 03.09), это дало реконнект-шторм: morpho-воркер
# долбил мёртвый узел каждые 3 с ЧАСАМИ, сам поддерживая лимит, а основной стрим Chainlink
# терял ~3 минуты на каждом реконнекте. Порядок ниже переопределяет дефолт из
# ws_endpoint_pool.candidates(); пусто = замеренный порядок Alchemy → Chainstack (53 мс)
# → dRPC (167 мс) → ZAN (1820 мс).
WS_ORACLE_URLS     = os.getenv("WS_ORACLE_URLS", "")
# Отказ рукопожатия по лимиту/авторизации (429/401/403) ретраем не лечится — длинный
# кулдаун, тот же принцип, что _is_quota_or_auth_error в rpc_protocol_pool.
WS_LIMIT_COOLDOWN_SEC = float(os.getenv("WS_LIMIT_COOLDOWN_SEC", "300"))
WS_ERROR_COOLDOWN_SEC = float(os.getenv("WS_ERROR_COOLDOWN_SEC", "30"))

# Base's own public RPC (base.org) — cold pool PRIMARY + broadcast path + receipt + borderline.
RPC_NATIVE         = _rpc_env("RPC_NATIVE", "https://mainnet.base.org")

# ── B2 (ревью 2026-09-27 §4.7): прямой вход секвенсера в broadcast ───────────────────
# `mainnet-sequencer.base.org` принимает ТОЛЬКО eth_sendRawTransaction: чтения — 403
# `rpc method is not allowed` (проба 27.09), поэтому это НЕ RPC_EXEC_PRIMARY (тот читают
# price_worker и chainlink_aggregators). Прямой вход убирает невидимые хопы RPC-прокси до
# секвенсера и не расширяет поверхность утечки: tx видит только сам адресат. RTT с прода
# (тёплое соединение, мусорный tx) ~11 мс против ~13 мс у mainnet.base.org. Флаг ставит
# URL первым в PRIMARY-тир sniper_broadcast; keepalive-пинг получает 403, но TCP/TLS держит.
RPC_SEQUENCER_DIRECT       = _rpc_env("RPC_SEQUENCER_DIRECT", "https://mainnet-sequencer.base.org")
# VSF (10.11): validity tx — секвенсер не ответил за VT_SEND_HEDGE_MS → та же tx параллельно в запасные узлы
# (проба с прода: все три передают предикаты секвенсеру дословно). Пролив 13:30: ReadTimeout 3 с ×3 → VTS2 не ушли.
# 0 — как было (только секвенсер).
VT_SEND_HEDGE_MS: float = float(os.getenv("VT_SEND_HEDGE_MS", "300"))
VT_SEND_FALLBACK_URLS: str = os.getenv(
    "VT_SEND_FALLBACK_URLS",
    "https://mainnet-preconf.base.org,https://mainnet.base.org,https://base-rpc.publicnode.com")
BROADCAST_SEQUENCER_DIRECT: bool = \
    os.getenv("BROADCAST_SEQUENCER_DIRECT", "0").lower() in ("1", "true", "yes")
# BR17a (каскад 08.10): общий лимит соединений пула отправки (у aiohttp `limit` — на ВСЕ хосты;
# было 32 на ~20 узлов) и число тёплых соединений к секвенсеру в его собственном пуле.
BROADCAST_CONN_LIMIT: int = int(os.getenv("BROADCAST_CONN_LIMIT", "128"))
BROADCAST_SEQ_WARM_CONNS: int = int(os.getenv("BROADCAST_SEQ_WARM_CONNS", "4"))
# BR17b: сначала только секвенсер, остальной первый эшелон — если хэша нет за N мс. 0 = как было.
BROADCAST_SEQ_FIRST_MS: float = float(os.getenv("BROADCAST_SEQ_FIRST_MS", "40"))
# SEQ (18.10, пролив 17.10 21:35): выстрел — в секвенсер из своих потоков с постоянными HTTPS-соединениями
# (services/seq_sender), мимо hot loop: разлок будит туда же реактивный путь, и `send` выстрела на разлок
# был 401/870 мс при сети ~12 мс (FIRE send с 13.10: p50 82, p90 401). Рассылка по узлам идёт как была,
# «already known» в ней = отправлено (хэш tx). 0 = как было. Метрика `[SEQ_DIRECT] … write= ack=`.
BROADCAST_SEQ_THREAD: bool = os.getenv("BROADCAST_SEQ_THREAD", "1").lower() in ("1", "true", "yes")
# SPD1 (30.10): 2 → 4 соединения + пачка JSON-RPC из того, что уже в очереди (залп разлока одним POST).
BROADCAST_SEQ_THREAD_CONNS: int = int(os.getenv("BROADCAST_SEQ_THREAD_CONNS", "4"))
BROADCAST_SEQ_BATCH_MAX: int = int(os.getenv("BROADCAST_SEQ_BATCH_MAX", "16"))
# LANE (02.11): tx одной полосы — через одно соединение потока секвенсера (FIFO по nonce); 0 — общая очередь.
BROADCAST_SEQ_LANE_STICKY: bool = os.getenv("BROADCAST_SEQ_LANE_STICKY", "1").lower() in ("1", "true", "yes")
# SPD2 (30.10): интервал переключения GIL, мс (Python по умолчанию 5). Поток кадров и отправки под нагрузкой
# раунда ждут GIL: recv→seen разлока p90 41 мс, handled p90 61 мс (72 ч). 0 = не трогать.
PY_SWITCH_INTERVAL_MS: float = float(os.getenv("PY_SWITCH_INTERVAL_MS", "0"))
BROADCAST_SEQ_THREAD_PING_SEC: float = float(os.getenv("BROADCAST_SEQ_THREAD_PING_SEC", "15"))
BROADCAST_SEQ_THREAD_TIMEOUT_SEC: float = float(os.getenv("BROADCAST_SEQ_THREAD_TIMEOUT_SEC", "1.5"))
# BFX (04.11): рассылка по узлам не дала хэш — сколько ждать ответа прямой отправки (seq_sender) на ту же tx,
# прежде чем писать broadcast_fail. 03:03 15 tx: секвенсер ok за 15–75 мс, узлы — таймаут в зависшем loop.
BROADCAST_SEQ_RESULT_WAIT_SEC: float = float(os.getenv("BROADCAST_SEQ_RESULT_WAIT_SEC", "1.5"))
# BR17c: порог строки `[LOOP_LAG] stall` (лаг hot loop), мс.
LOOP_LAG_WARN_MS: float = float(os.getenv("LOOP_LAG_WARN_MS", "100"))
# BR18d: сторож стеков — молчание hot loop дольше N мс → снимок стеков, строка [LOOP_STALL]. 0 = выкл.
LOOP_STALL_SAMPLE_MS: float = float(os.getenv("LOOP_STALL_SAMPLE_MS", "150"))
# BR17d: хедж confirm — следующее звено параллельно, если текущее молчит дольше N мс. 0 = как было.
MORPHO_CONFIRM_HEDGE_MS: float = float(os.getenv("MORPHO_CONFIRM_HEDGE_MS", "60"))
# DL (deadlock 15.10): внутренние запросы хеджа — в свой пул (не в пул самих проверок) и
# предел ожидания решения, мс (нет решения → fail-closed, следующий тик).
MORPHO_CONFIRM_HEDGE_POOL_WORKERS: int = int(os.getenv("MORPHO_CONFIRM_HEDGE_POOL_WORKERS", "48"))
MORPHO_CONFIRM_HEDGE_DEADLINE_MS: float = float(os.getenv("MORPHO_CONFIRM_HEDGE_DEADLINE_MS", "3000"))
# DL: сторож пулов confirm — пустая задача не исполнилась за ALERT с → строка + TG;
# молчание EXIT с → выход процесса (systemd поднимет). EXIT=0 — только алерт.
MORPHO_CONFIRM_WATCHDOG_ALERT_SEC: float = float(os.getenv("MORPHO_CONFIRM_WATCHDOG_ALERT_SEC", "30"))
MORPHO_CONFIRM_WATCHDOG_EXIT_SEC: float = float(os.getenv("MORPHO_CONFIRM_WATCHDOG_EXIT_SEC", "120"))
MORPHO_CONFIRM_WATCHDOG_PERIOD_SEC: float = float(os.getenv("MORPHO_CONFIRM_WATCHDOG_PERIOD_SEC", "10"))
# LV (15.10): сторож живости снайпера на уровне логики (services/sniper_liveness.py): A — вход в гейт висит
# GATE_STUCK с; B — после MORPHO_WAKE нет прохода отбора кандидатов WAKE с. Алерт в TG; A дольше EXIT с → выход
# процесса (EXIT=0 — только алерты); B перезапускает только при EXIT_ON_WAKE=1. GRACE — после старта не судим.
MORPHO_LIVENESS_GATE_STUCK_SEC: float = float(os.getenv("MORPHO_LIVENESS_GATE_STUCK_SEC", "60"))
MORPHO_LIVENESS_WAKE_SEC: float = float(os.getenv("MORPHO_LIVENESS_WAKE_SEC", "60"))
MORPHO_LIVENESS_EXIT_SEC: float = float(os.getenv("MORPHO_LIVENESS_EXIT_SEC", "180"))
MORPHO_LIVENESS_EXIT_ON_WAKE: bool = os.getenv("MORPHO_LIVENESS_EXIT_ON_WAKE", "0").lower() in ("1", "true", "yes")
MORPHO_LIVENESS_GRACE_SEC: float = float(os.getenv("MORPHO_LIVENESS_GRACE_SEC", "300"))
MORPHO_LIVENESS_PERIOD_SEC: float = float(os.getenv("MORPHO_LIVENESS_PERIOD_SEC", "10"))

RPC_RECEIPT        = _rpc_env("RPC_RECEIPT", "") or _rpc_env("RPC_EXEC_PRECHECK", "")  # R4 27.09: НЕ используется (был Alchemy HTTP, в карантине). Receipt/RBF — receipt_collector._receipt_urls()
# ── 🔴 2026-09-04: У ALCHEMY ИСЧЕРПАНА МЕСЯЧНАЯ КВОТА ────────────────────────────
# Одиночный запрос с сервера (после паузы, не под нашей нагрузкой):
#     429 {"error":{"code":429,"message":"Monthly capacity limit exceeded…"}}
# То же самое на WSS — 429 на рукопожатии. Значит все ТРИ платные роли мертвы
# одновременно, и две из них ломали продакшн молча:
#   • RPC_RECEIPT был PRIMARY receipt-пути через СТАТИЧЕСКУЮ цепочку
#     `RPC_RECEIPT or RPC_NATIVE` — она выбирает NATIVE только если переменная ПУСТА,
#     а тут переменная задана и мертва → фолбэка не было вовсе;
#   • он же был вторым (и при `_CONFIRM_MAX_ENDPOINTS=2` — последним) звеном
#     авторитетной fail-CLOSED цепочки confirm'а.
# Вероятная причина расхода — newFlashblocks WS, жёгший 27–31M CU/день до отключения
# 2026-08-15 ([[feedback-flashblocks-ws-alchemy-cu-burn]]).
#
# Бенч НА РЕАЛЬНОМ payload'е confirm'а с Virginia 04.09 (12 послед. + всплеск ×8):
#     Chainstack 10ms · publicnode 16ms · blastapi 22ms · Ankr 16ms · BlockPI 30ms
#     Alchemy 0/12 (429) · dRPC 408 · GetBlock 402 · AllThatNode 429 · 1rpc лимит
# Бесплатные быстрее платного в 1.6–2.5 раза. Порядок роли receipt переопределяется
# без правки кода; пусто = замеренный порядок (Alchemy последним — квота обновится,
# ротация подхватит).
RPC_RECEIPT_URLS   = os.getenv("RPC_RECEIPT_URLS", "")
# BR15b (08.10): бюджет ожидания квитанции и смена узла на его отказе (4xx/5xx/обрыв) внутри бюджета.
# 0 = как было: один узел, любой отказ = receipt_timeout (08.10 все 4 живых выстрела так, 403 publicnode).
RECEIPT_WAIT_SEC: float = float(os.getenv("RECEIPT_WAIT_SEC", "5.0"))
RECEIPT_ROTATE_ON_ERROR: bool = os.getenv("RECEIPT_ROTATE_ON_ERROR", "0").lower() in ("1", "true", "yes")
# BR15c (08.10): выделенный узел confirm — «name=url,...». Всегда пробуется ПЕРВЫМ (не в круговой
# раскладке), бесплатные — запасными. Мимо карантина по хосту (ключ Ankr Ohio живой при карантине
# rpc.ankr.com за старый ключ le-base), точный _DEAD_RPC_URLS действует. Фоновые пулы его не видят;
# receipt-путь берёт его последним запасным. Пусто = как было. 08.10 в каскаде confirm в фоне ел
# 429 на тех же dRPC/dRPC-key/Tenderly (903 за сутки) → skip confirm_rpc на призе $10.7k.
MORPHO_CONFIRM_RESERVED_URLS: str = os.getenv("MORPHO_CONFIRM_RESERVED_URLS", "")
# BR17e (08.10): платный узел — во ВТОРУЮ волну отправки (вместе с base.org, через
# BROADCAST_SEQ_FIRST_MS после секвенсера), а не в резерв (~290 мс). Явный список URL через запятую;
# пусто и BROADCAST_PAID_USE_RESERVED=1 → URL из MORPHO_CONFIRM_RESERVED_URLS (ключ не дублируется).
# Мимо _rpc_env намеренно: хост rpc.ankr.com в жёстком карантине из-за старого ключа (401, 27.09).
BROADCAST_PAID_URLS: str = os.getenv("BROADCAST_PAID_URLS", "")
BROADCAST_PAID_USE_RESERVED: bool = \
    os.getenv("BROADCAST_PAID_USE_RESERVED", "1").lower() in ("1", "true", "yes")
BROADCAST_PAID_KEEPALIVE_SEC: float = float(os.getenv("BROADCAST_PAID_KEEPALIVE_SEC", "45"))
# BR15c (шаг 5 ревизии RPC 08.10): суточный (UTC) потолок запросов confirm к выделенному узлу — П4.
# Превышен → узел выпадает из цепочки до полуночи UTC (бесплатные как было), один TG. 0 = без потолка.
# Тишина ~1–1.3k/сутки, каскад-минута ~3.5k; 20k ≈ $0.4/сутки на Ankr PAYG.
MORPHO_CONFIRM_RESERVED_DAILY_CAP: int = int(os.getenv("MORPHO_CONFIRM_RESERVED_DAILY_CAP", "20000"))
# BR15c-cold (08.10): первый вызов Ankr после простоя ≥ 2 мин — 65–115 мс против 11 мс тёплого (≈ новая сессия);
# с паузой 1 мин — 12 мс. >0 — раз в N с, если узел не спрашивали N с, лёгкий eth_blockNumber тем же w3 (сокет confirm)
# + цепочка confirm собирается при старте, а не на первом confirm. Считается в DAILY_CAP. 45 с ≈ 1.9k/сутки ≈ $1/мес.
# 0 = выкл.
MORPHO_CONFIRM_RESERVED_KEEPALIVE_SEC: float = float(os.getenv("MORPHO_CONFIRM_RESERVED_KEEPALIVE_SEC", "0"))

WSS_EXEC: str          = _ws_env("WSS_EXEC", "")
WSS_EXEC_ALT: str      = _ws_env("WSS_QUICKNODE", "")
WSS_EXEC_FALLBACK: str = _ws_env("WSS_EXEC_FALLBACK", "")
WS_ORACLE_ALT: str     = ""

# ── Flashblocks preconf feed (Base analogue of Arbitrum's sequencer feed) ────
# Arbitrum's raw sequencer-feed WSS protocol (l2Msg binary stream) has no Base
# equivalent; `WSS_SEQUENCER_FEED` and services/sequencer_feed.py are retired
# (Phase 6 подсессия 2/2, 2026-08-11). ⚠️ The note that used to sit here — "Base/
# OP Stack has a visible mempool" — was WRONG, see
# docs/PUBLIC_MEMPOOL_HYPOTHESIS_2026-08-11.md: Base has a private sequencer-only
# mempool exactly like Arbitrum.
#
# Free path is HTTP JSON-RPC with the `pending` tag (services/flashblocks_feed.py) —
# confirmed 2026-08-11 that `wss://mainnet-preconf.base.org` still 405s on upgrade
# and dRPC's public WSS still answers "Unsupported subscription" to
# eth_subscribe(["newFlashblocks"]). Alchemy's KEYED websocket, however, DOES
# support it (live-tested 2026-08-11: subscribes, streams frames at ~150-200ms
# cadence). Its payload shape is a full block-like object (`transactions: [...]`,
# tx count growing within a Base block) — NOT a logs array, so it cannot directly
# replace the topic-filtered getLogs(pending) call the oracle/competitor signals
# in flashblocks_feed.py rely on without a tx-decode redesign (not done here —
# see the module's own warning against inventing an ABI-guess mapping). It is
# wired in as a second, push-based source for exactly the signal that shape DOES
# fit as-is: "is our own broadcast tx hash in the current preconf block" — see
# _flashblocks_ws_loop() in services/flashblocks_feed.py.
RPC_FLASHBLOCKS_PRECONF: str = os.getenv(
    "RPC_FLASHBLOCKS_PRECONF", "https://mainnet-preconf.base.org")
RPC_FLASHBLOCKS_PRECONF_WS: str = _rpc_env("RPC_FLASHBLOCKS_PRECONF_WS", "")  # R4 27.09: НЕ используется (был Alchemy newFlashblocks WSS; не включать — feedback_flashblocks_ws_alchemy_cu_burn)
FLASHBLOCKS_FEED_ENABLED: bool = os.getenv("FLASHBLOCKS_FEED_ENABLED", "1") == "1"
# One flashblock = 200ms; polling faster than that only re-reads the same state.
FLASHBLOCKS_POLL_ARMED_SEC: float = 0.2
# Idle cadence: one filtered getLogs per second while nothing is presigned to fire.
FLASHBLOCKS_POLL_IDLE_SEC:  float = 1.0

# ── G1 (пролив 2026-09-02): у preconf-фида должен быть ФОЛБЭК ────────────────────
# 02.09 `ReadTimeout` на единственном источнике случился РОВНО в секунду блока с
# transmit'ом cbXRP — препонф-цену фид напечатал только через ~2 с, когда конкуренты
# уже отработали. Фора = 0. За сутки по логу: 188 × 429, 35 × ReadTimeout.
#
# Замер 2026-09-03 (curl, эта сессия): pending-вид флешблока отдаёт НЕ ОДИН узел.
#   mainnet-preconf.base.org  blk 50833502, 66→553 tx внутри блока; getLogs(pending) ✓
#   mainnet.base.org          blk 50833503, 106→226 tx;              getLogs(pending) ✓
#   base-rpc.publicnode.com   blk 50833502→503, 655 tx;              getLogs(pending) ✓
#   base.drpc.org             blk 50833042 — отстаёт на ~460 блоков (мёртвая реплика)
#   1rpc.io/base              blk 50833041, не двигается
# То есть фолбэк существовал всё это время, просто не был написан. Порядок в списке —
# порядок предпочтения; на ошибке фид переходит к следующему В ТОМ ЖЕ ТИКЕ, а не спит.
RPC_FLASHBLOCKS_PRECONF_URLS: tuple = tuple(
    u.strip() for u in os.getenv(
        "RPC_FLASHBLOCKS_PRECONF_URLS",
        "https://mainnet-preconf.base.org,https://mainnet.base.org,"
        "https://base-rpc.publicnode.com",
    ).split(",") if u.strip() and not _is_dead_rpc(u.strip())
)
# Таймаут одного polls'а. Было 4.0 — запрос, переживший ДВА блока Base, ослеплял фид на
# всё это время и при этом всё равно возвращал мусор (см. §3.1 разбора).
FLASHBLOCKS_REQ_TIMEOUT_SEC: float = float(os.getenv("FLASHBLOCKS_REQ_TIMEOUT_SEC", "1.2"))
# BR16b (каскад 08.10): при смене pending-блока дочитать ликвидации до N предыдущих блоков
# (хвост запечатанного блока и пропущенные блоки). 0 = как было (только pending).
FLASHBLOCKS_LIQ_CATCHUP_BLOCKS: int = int(os.getenv("FLASHBLOCKS_LIQ_CATCHUP_BLOCKS", "5"))
# BR16a (каскад 08.10): Morpho-гейт не стреляет по заёмщику, чью ликвидацию лента флешблоков
# видела не позже N с назад (12 из 20 выстрелов снайпера 08.10 — в MorphoSkipped). 0 = выкл.
MORPHO_SKIP_PRECONF_LIQ_SEC: float = float(os.getenv("MORPHO_SKIP_PRECONF_LIQ_SEC", "12"))
# PLE (08.11 пролив): ликвидированная во флешблоке позиция — выход из гейта до HF/floor/маршрута; лог раз в N с
MORPHO_PRECONF_EARLY_SKIP: bool = os.getenv("MORPHO_PRECONF_EARLY_SKIP", "1").lower() in ("1", "true", "yes")
MORPHO_PRECONF_EARLY_LOG_SEC: float = float(os.getenv("MORPHO_PRECONF_EARLY_LOG_SEC", "5"))
# BR16c: та же проверка повторно перед захватом/nonce/подписью (реплей 08.10: 8 → 13 из 21).
MORPHO_PRECONF_LIQ_RECHECK: bool = os.getenv("MORPHO_PRECONF_LIQ_RECHECK", "1").lower() in ("1", "true", "yes")
# Потолок backoff'а. Было 10 с: одна ошибка в горячую секунду = пять блоков слепоты.
# Слепота дольше одного блока недопустима по построению — терять нечего, источников три.
FLASHBLOCKS_MAX_BACKOFF_SEC: float = float(os.getenv("FLASHBLOCKS_MAX_BACKOFF_SEC", "1.0"))
# Потолок на ВЕСЬ обход источников в одном полле (не на одну попытку): три узла по
# таймауту дали бы 3.6 с — хуже прежнего одиночного. Один блок Base = 2 с.
FLASHBLOCKS_POLL_BUDGET_SEC: float = float(os.getenv("FLASHBLOCKS_POLL_BUDGET_SEC", "2.0"))
# Кулдаун конкретного источника после 429/таймаута — чтобы не добивать лимитированный
# узел, но и не выкидывать его надолго (весь смысл источника в 200-мс актуальности).
FLASHBLOCKS_ENDPOINT_COOLDOWN_SEC: float = float(
    os.getenv("FLASHBLOCKS_ENDPOINT_COOLDOWN_SEC", "5.0"))
# RL (15.10): 429 — короткая пауза узла и короткий откат опроса (было 5 с / 1 с → 191–391 эпизод слепоты в час).
FLASHBLOCKS_429_COOLDOWN_SEC: float = float(os.getenv("FLASHBLOCKS_429_COOLDOWN_SEC", "0.5"))
FLASHBLOCKS_429_BACKOFF_SEC: float = float(os.getenv("FLASHBLOCKS_429_BACKOFF_SEC", "0.3"))
# Быстрая каденция, когда в вотчлисте есть позиция у границы. Без этого `_is_armed()`
# истинно только при уже присайненной/летящей tx — то есть в секунду transmit'а мы
# почти всегда в IDLE (1 с = полблока Base потеряно до того, как гонка началась).
FLASHBLOCKS_ARM_ON_NEAR_LIQ: bool = os.getenv("FLASHBLOCKS_ARM_ON_NEAR_LIQ", "1") == "1"
FLASHBLOCKS_ARM_NEAR_HF: float = float(os.getenv("FLASHBLOCKS_ARM_NEAR_HF", "1.02"))

# Cold pool — free Base RPCs, live-tested 2026-08-11 (see header). Alchemy is the
# paid fallback for RECEIPT/WS_ORACLE/preconf only (see above), not general cold.
RPC_COLD_BACKUP    = _rpc_env("RPC_COLD", "")  # deliberately NOT the Alchemy key above — user scoped Alchemy to 3 roles this session, general cold-backup stays free-only
RPC_ANKR           = _rpc_env("RPC_ANKR",      "")   # unauthenticated public URL is DEAD (-32000); the SAME key already used for Arbitrum (liquidation_engine_v3/.env) works via /base/<key> — confirmed 2026-08-12 (chainId 0x2105, p50 226ms, getLogs 10k, MC×50✓, write✓), value lives in .env only (it's an API key)
RPC_DRPC           = _rpc_env("RPC_DRPC",      "https://base.drpc.org")          # confirmed: p50 177ms, getLogs 10k, MC×50✓
RPC_DRPC_KEY       = _rpc_env("RPC_DRPC_KEY",  "")   # same v3 Arbitrum key, /base/ path — confirmed 2026-08-12 (p50 220ms, getLogs capped ~1-10k on this plan tier — no better than the free RPC_DRPC above, MC×50✓, write✓); value in .env only
WSS_DRPC_KEY       = _ws_env("WSS_DRPC_KEY",  "")
# IK2 (30.10): второй ключ dRPC — у первого 12.4k × 429 за сутки (бесплатный план, лимит в секунду, не квота).
# Отдельный слот рядом с первым во всех пулах, своё охлаждение; пусто — слот не создаётся.
RPC_DRPC_KEY_2     = _rpc_env("RPC_DRPC_KEY_2", "")
RPC_POCKET         = _rpc_env("RPC_POCKET",    "")   # no known public Base URL — left unset rather than guessed
RPC_OMNIA          = _rpc_env("RPC_OMNIA",     "")   # DEAD 2026-08-11: endpoints.omniatech.io/v1/base/mainnet/public UNREACHABLE
RPC_PUBLICNODE     = _rpc_env("RPC_PUBLICNODE","https://base-rpc.publicnode.com")  # confirmed: p50 183ms (fastest raw latency), MC×50✓; getLogs needs archive token — call-only role
RPC_1RPC           = _rpc_env("RPC_1RPC",      "https://1rpc.io/base")           # confirmed alive but slow (p50 440ms) and getLogs capped at 50 blocks — low-priority fallback only
RPC_GATEWAY_FM     = _rpc_env("RPC_GATEWAY_FM","")
RPC_LLAMARPC       = _rpc_env("RPC_LLAMARPC",  "")   # DEAD 2026-08-11: Cloudflare 521, was RPC_WARM default — moved off it above
RPC_QUICKNODE      = _rpc_env("RPC_QUICKNODE", "")   # v3's Arbitrum QuickNode endpoint is chain-specific (not account-level) — user checked 2026-08-12: free tier is trial-only (1 month), skipped by decision, not re-tested
RPC_INFURA         = _rpc_env("RPC_INFURA",    "")   # same v3 Arbitrum project key, base-mainnet.infura.io/v3/<key> — confirmed 2026-08-12 (chainId 0x2105, getLogs capped 10k, MC×50✓, write✓) but SLOW here (p50 1.3s) — worth a re-test before trusting the pool order below; value in .env only
# IK2 (30.10): второй ключ Infura — первый в 429 ~100–170/ч весь день (лимит в секунду, с прода 14/20 × 429;
# новый 19/20 ✅). Отдельный слот рядом с первым во всех пулах; пусто — слот не создаётся.
RPC_INFURA_2       = _rpc_env("RPC_INFURA_2",  "")
# IK3 (02.11): третий ключ Infura — #1 выжег суточную квоту к 07:30 UTC 01–02.11; слот за Infura-2,
# расход держит RPC_BUDGET (суточный потолок); пусто — слота нет.
RPC_INFURA_3       = _rpc_env("RPC_INFURA_3",  "")

# RPC_BUDGET (02.11): счётчик HTTP-вызовов по ключам/провайдерам (строка [RPC_BUDGET]) + суточный потолок (UTC)
# по меткам cs#1 cs#2 inf#1 inf#2 inf#3 drpc#1 drpc#2, напр. "cs#2=90000,inf#3=25000". Сверх
# (100−RESERVE)% — только eth_sendRawTransaction, на 100% — ключ закрыт до 00:00 UTC. Откат — RPC_BUDGET_ENABLED=0.
RPC_BUDGET_ENABLED: bool = os.getenv("RPC_BUDGET_ENABLED", "1") == "1"
RPC_BUDGET_DAILY: str = (os.getenv("RPC_BUDGET_DAILY", "").split() or [""])[0]   # systemd не срезает хвостовой комментарий
RPC_BUDGET_SEND_RESERVE_PCT: float = float(os.getenv("RPC_BUDGET_SEND_RESERVE_PCT", "20"))
RPC_BUDGET_REPORT_SEC: float = float(os.getenv("RPC_BUDGET_REPORT_SEC", "3600"))
RPC_BUDGET_FIRST_REPORT_SEC: float = float(os.getenv("RPC_BUDGET_FIRST_REPORT_SEC", "600"))
RPC_BUDGET_STATE_FILE: str = os.getenv("RPC_BUDGET_STATE_FILE", "data/rpc_budget_day.json")
RPC_BUDGET_MATRIX_FILE: str = os.getenv("RPC_BUDGET_MATRIX_FILE", "data/rpc_budget_matrix.jsonl")  # MAP: матрица узел×поток×метод на каждый отчёт
# KT (02.11, services/rpc_tiers.py, карта — .claude/RPC_MAP.md): в холодных пулах (protocol/cold/logs/oracle/attack)
# ключевые узлы — только запас, когда бесключевые в кулдауне; запасной ключ — по остатку суточного бюджета.
RPC_KEYS_FALLBACK_ONLY: bool = os.getenv("RPC_KEYS_FALLBACK_ONLY", "1").strip().lower() in ("1", "true", "yes")
RPC_KEYS_NOCAP_REF: float = float(os.getenv("RPC_KEYS_NOCAP_REF", "25000"))   # «потолок» для выбора у ключей без RPC_BUDGET_DAILY
RPC_KEYED_HOSTS: str = os.getenv("RPC_KEYED_HOSTS", "")          # пусто = список по умолчанию в rpc_tiers
RPC_TIER_LAST_HOSTS: str = os.getenv("RPC_TIER_LAST_HOSTS", "")  # пусто = mainnet.base.org
RPC_SLOW_KEYED_HOSTS: str = os.getenv("RPC_SLOW_KEYED_HOSTS", "")  # пусто = api.zan.top (запас — последним среди ключей)
ATTACK_HEAD_RETRY_SEC: float = float(os.getenv("ATTACK_HEAD_RETRY_SEC", "60"))  # attack-путь на ключе → раз в N с назад к бесключевому
# CID (02.11): кэш eth_chainId по URL узла (web3 ValidationMiddleware спрашивал его перед каждым eth_call). Откат — 0.
WEB3_CHAINID_CACHE: bool = os.getenv("WEB3_CHAINID_CACHE", "1") == "1"
RPC_NODEREAL       = _rpc_env("RPC_NODEREAL",  "")   # same URL PATTERN works (chainId 0x2105 confirmed) but this specific key is monthly-quota-exhausted account-wide (-32005) — included anyway per user request 2026-08-12 (in case quota resets), pools cooldown/rotate around a perpetually-erroring provider gracefully; value in .env only

RPC_LAVA           = _rpc_env("RPC_LAVA",      "")   # DEAD 2026-08-28: base.lava.build отдаёт 410 Gone на любой метод (был p50 158ms, getLogs 50k✓ — лучший потолок среди беcключевых). Оставлен пустым, а не удалён: сервис может вернуться, ревалидация дешёвая. Все пулы фильтруют пустые URL.
RPC_TENDERLY       = _rpc_env("RPC_TENDERLY",  "https://base.gateway.tenderly.co")  # confirmed: p50 210ms, getLogs 50k✓, MC×50✓ — most consistent latency of the getLogs-50k tier
RPC_THERPC         = _rpc_env("RPC_THERPC",    "")   # no known public Base URL — left unset rather than guessed
RPC_BLASTAPI       = _rpc_env("RPC_BLASTAPI",  "https://base-mainnet.public.blastapi.io")  # confirmed alive, MC×50✓; getLogs capped at 10 blocks — call-only role
RPC_BLOCKPI        = _rpc_env("RPC_BLOCKPI",   "")   # public shared URL (base.blockpi.network/v1/rpc/public) is DEAD 2026-08-11 (UNREACHABLE); a private KEYED endpoint provisioned by the user 2026-08-12 works fine (chainId 0x2105, p50 382-408ms, getLogs capped 5000 blk, MC×100✓, write✓) — value in .env only
RPC_NODIES         = _rpc_env("RPC_NODIES",    "")   # no known public Base URL — left unset rather than guessed
RPC_BLOCKREQ       = _rpc_env("RPC_BLOCKREQ",  "")   # 2026-08-15: keyed URL provisioned (3M req/mo claimed) — confirmed live but getLogs unreliable (inconsistent "historical state is not available"/timeouts above ~100 blk); eth_call/multicall ✓ — call pool only
RPC_THIRDWEB       = _rpc_env("RPC_THIRDWEB",  "https://base.rpc.thirdweb.com")  # confirmed alive, MC×50✓, but slow (p50 423ms) and getLogs capped at 1k — low-priority call-only fallback
RPC_THIRDWEB_KEYED = _rpc_env("RPC_THIRDWEB_KEYED", "")  # https://8453.rpc.thirdweb.com/<client-id> (client ID only, NOT the secret key) — confirmed 2026-08-12: chainId 0x2105, p50 350-364ms (faster than no-key RPC_THIRDWEB), getLogs capped 1000 blk (server states exact limit), MC×100✓, write✓; value in .env only
RPC_ZAN            = _rpc_env("RPC_ZAN",       "")   # confirmed 2026-08-12: chainId 0x2105, p50 ~1.0-1.1s (slow), getLogs capped 1000 blk, MC×100✓, write✓ — value in .env only
WSS_ZAN            = _ws_env("WSS_ZAN",       "")   # confirmed 2026-08-12: 5/5 concurrent + eth_subscribe accepted — not wired into WS_ORACLE_FALLBACK yet (single-URL var, same open item as Chainstack WSS)

# Free-tier провайдеры с ключом. 2026-08-12: большинство v3 (Arbitrum) ключей
# оказались account-level, не chain-scoped — тот же ключ работает на Base через
# другой сегмент URL (chain slug), без новой регистрации. Chainstack/QuickNode/
# GetBlock — исключение: у них URL == per-chain deployment/endpoint, нужен НОВЫЙ
# ресурс в том же дашборде — пользователь провизионировал Chainstack и GetBlock
# 2026-08-12 (см. ниже), QuickNode пропущен по решению (free tier — только
# 1-месячный триал, не годится для постоянного пула).
RPC_CHAINSTACK     = _rpc_env("RPC_CHAINSTACK","")   # NEW Base node (2026-08-12) — confirmed p50 172ms (one of the fastest), MC×100✓, write✓; getLogs BLOCKED on this plan ("Archive, Debug and Trace requests are not available") — cold/broadcast only, never logs pool; value in .env only
WSS_CHAINSTACK     = _ws_env("WSS_CHAINSTACK","")   # same new node, WSS — confirmed 5/5 concurrent + eth_subscribe accepted; not wired into a pool yet (WS_ORACLE_FALLBACK is a single-URL config var, not a rotating list — see RPC_MAP_BASE.md §1.5 follow-up)
# CSK (30.10): второй ключ Chainstack — у первого с 29.10 20:39 кончилась месячная квота (403 -32005).
# Первый ключ остаётся первым: на старте — eth_blockNumber по нему ДО импорта пулов; квота → все пулы
# (HTTP и WS) сразу на втором. На ходу — services/chainstack_failover (сторож + подмена URL в
# requests/aiohttp, возврат на первый, когда он снова отвечает). Значения — только в .env.
# WSS второго ключа по умолчанию — тот же путь по wss://. Откат — CHAINSTACK_FAILOVER=0.
RPC_CHAINSTACK_1   = RPC_CHAINSTACK
WSS_CHAINSTACK_1   = WSS_CHAINSTACK
RPC_CHAINSTACK_2   = _rpc_env("RPC_CHAINSTACK_2", "")
WSS_CHAINSTACK_2   = _ws_env("WSS_CHAINSTACK_2", "") or (
    "wss://" + RPC_CHAINSTACK_2.split("://", 1)[1] if RPC_CHAINSTACK_2 else "")
CHAINSTACK_FAILOVER: bool = os.getenv("CHAINSTACK_FAILOVER", "1") == "1"
CHAINSTACK_FAILOVER_PROBE_SEC: float = float(os.getenv("CHAINSTACK_FAILOVER_PROBE_SEC", "60"))
CHAINSTACK_FAILOVER_PRIMARY_RECHECK_SEC: float = float(os.getenv("CHAINSTACK_FAILOVER_PRIMARY_RECHECK_SEC", "1800"))
CHAINSTACK_FAILOVER_REPORT_SEC: float = float(os.getenv("CHAINSTACK_FAILOVER_REPORT_SEC", "3600"))
CHAINSTACK_STARTED_ON_2: bool = False
if CHAINSTACK_FAILOVER and RPC_CHAINSTACK_1 and RPC_CHAINSTACK_2 and RPC_CHAINSTACK_1 != RPC_CHAINSTACK_2:
    from services.chainstack_failover import classify as _cs_classify
    if _cs_classify(RPC_CHAINSTACK_1) == "quota" and _cs_classify(RPC_CHAINSTACK_2) == "ok":
        RPC_CHAINSTACK, CHAINSTACK_STARTED_ON_2 = RPC_CHAINSTACK_2, True
        if WSS_CHAINSTACK_2:
            WSS_CHAINSTACK = WSS_CHAINSTACK_2
# RPC_BUDGET (02.11): WS-уведомления Chainstack идут в ту же квоту RU, но HTTP-счётчик их не видит
# (UNI_WS — все Swap пулов, PRICE/ORACLE_AIO/MORPHO_WS). 0 — WS Chainstack не используем (пулы WS берут
# соседей: dRPC/Zan), ключ тратится только на HTTP под потолком RPC_BUDGET_DAILY.
CHAINSTACK_WS_ENABLED: bool = os.getenv("CHAINSTACK_WS_ENABLED", "1") == "1"
if not CHAINSTACK_WS_ENABLED:
    WSS_CHAINSTACK = ""
RPC_DWELLIR        = _rpc_env("RPC_DWELLIR",  "")    # same v3 Arbitrum key, api-base-mainnet-archive.n.dwellir.com/<key> — confirmed 2026-08-12 (chainId 0x2105, MC×50✓, write✓); getLogs test came back empty-body (inconclusive, not confirmed broken) and latency slow (p50 ~1s); value in .env only
WSS_DWELLIR        = _ws_env("WSS_DWELLIR",  "")
RPC_DWELLIR_2      = _rpc_env("RPC_DWELLIR_2","")    # second v3 key, same finding as RPC_DWELLIR above
WSS_DWELLIR_2      = _ws_env("WSS_DWELLIR_2","")
RPC_GETBLOCK       = _rpc_env("RPC_GETBLOCK",  "")   # first token (2026-08-12) was out of CU (402); user provisioned a SECOND token same day — confirmed live: chainId 0x2105, p50 ~480-490ms (slow), getLogs capped ~1000-9999 blk, MC×100✓, write✓; value in .env only
RPC_ALLTHATNODE    = _rpc_env("RPC_ALLTHATNODE","")  # same v3 Arbitrum key, base-mainnet.g.allthatnode.com/full/evm/<key> — confirmed 2026-08-12 (chainId 0x2105, getLogs 100k✓ — best free-key ceiling found, MC×50✓, write✓) but slow (p50 700-760ms); value in .env only
RPC_TATUM          = _rpc_env("RPC_TATUM",     "")   # same v3 Arbitrum gateway pattern, base-mainnet.gateway.tatum.io — confirmed 2026-08-12 (chainId 0x2105, getLogs 10k✓, write✓) but eth_call/multicall BLOCKED on free plan (same limitation already found on Arbitrum, §RPC_MAP.md "UNUSABLE") — logs/broadcast only, never cold pool
TATUM_API_KEY      = os.getenv("TATUM_API_KEY", "")   # same v3 key, sent as x-api-key header (see scripts/rpc_stress_test.py _extra_headers)

# ── R2 (RPC-ревизия 2026-09-27): фолбэки preconf-ФИДА — свои, не общие с confirm ──
# Фид шёл по RPC_FLASHBLOCKS_PRECONF_URLS = preconf → mainnet.base.org → publicnode.
# Замер с Lightsail 27.09 ровно его вызовом (getLogs pending/pending, 11 адресов, 4 топика):
#     publicnode   ReadTimeout 20/20 — фолбэк не отвечал НИ РАЗУ (preconf_ep base-rpc=0/237)
#     mainnet.base.org — делит лимит с mainnet-preconf: как только oracle-луп сел на
#                  base.org (09:40, 10:22), preconf-фид пошёл в ~60 poll error / 10 мин
#     Chainstack   20/20 p50 10 мс · blastapi 20/20 p50 18 мс
# Оба отдают НАСТОЯЩИЙ флешблок: pending = latest+1, число tx внутри блока растёт
# синхронно с mainnet-preconf (37→62→73→82), getLogs(pending) — те же логи тех же блоков.
# confirm-цепочка morpho_gate по-прежнему берёт RPC_FLASHBLOCKS_PRECONF_URLS: её звено —
# eth_call@pending, а не getLogs, и этот замер его не проверял (см. docs/2026-09-27_RPC_REVISION.md, R2).
# OLC (02.11): Chainstack в пуле oracle_logs_loop / ORACLE_TX (sniper_oracle._ORACLE_LOGS_URL_POOL). По умолчанию
# нет: луп подтверждает запечатанный блок, нёс ≈35% cs#2 (потолок RPC_BUDGET за ~2 ч). Receipt-путь
# (_ONCHAIN_READ_URL) не затронут.
ORACLE_LOGS_CHAINSTACK: bool = os.getenv("ORACLE_LOGS_CHAINSTACK", "0").strip().lower() in ("1", "true", "yes")
RPC_FLASHBLOCKS_FEED_FALLBACKS: tuple = tuple(
    u.strip() for u in (
        os.getenv("RPC_FLASHBLOCKS_FEED_FALLBACKS", "").split(",")
        if os.getenv("RPC_FLASHBLOCKS_FEED_FALLBACKS", "").strip()
        else (RPC_CHAINSTACK, RPC_BLASTAPI, "https://base.gateway.tenderly.co")   # RL2 15.10: + Tenderly (pending getLogs ✓)
    ) if u and u.strip() and not _is_dead_rpc(u.strip())
)
# RL2 (15.10): узел режет метод (preconf: eth_getLogs → 429 -32011 всегда) — исключить для метода на N с.
FLASHBLOCKS_METHOD_BLOCK_AFTER: int = int(os.getenv("FLASHBLOCKS_METHOD_BLOCK_AFTER", "3"))
FLASHBLOCKS_METHOD_BLOCK_SEC: float = float(os.getenv("FLASHBLOCKS_METHOD_BLOCK_SEC", "600"))
# PG (02.11): узлы, которым метод не слать вовсе (preconf eth_getLogs → 429 -32011 всегда; 615 × 429 за 10 мин
# при всех узлах под блоком метода). Формат «метод=host|host,…»; пусто — без исключений.
FLASHBLOCKS_METHOD_SKIP: str = os.getenv("FLASHBLOCKS_METHOD_SKIP", "eth_getLogs=mainnet-preconf.base.org")

if _QUARANTINED:
    print(f"[CONFIG] quarantined {len(_QUARANTINED)}: {', '.join(_QUARANTINED)} "
          f"— _DEAD_RPC_HOSTS/_DEAD_RPC_URLS")

RPC_COLD: str      = RPC_NATIVE

# ─────────────────────────────────────────────
# Timeboost / Kairos Express Lane — retired, no Base equivalent
# ─────────────────────────────────────────────
# le-base Phase 6 cleanup (2026-08-11): this section previously held inert
# GATTACA_*/KAIROS_* placeholders "for a future Base-native pre-confirmation
# integration" (Arbitrum fork plan "Phase 4", deferred). That research is now
# done — docs/FLASHBLOCKS_OEV_RESEARCH_2026-08-11.md confirms Base has no
# multi-builder/bundle API for a Kairos-style config swap to land on; the
# actual Base-native mechanism (Flashblocks, ~200ms sub-block preconfirmations)
# is architecturally a different integration (a WS client, not a config toggle)
# and belongs to a future dedicated session, not this placeholder. Removed
# rather than left inert. See docs/2026-08-04_ARBITRUM_DECOUPLING_AND_PATCH_PLAN.md §6.

# ─────────────────────────────────────────────
# The Graph — субграф-синк (BUG-D1 fix)
# ─────────────────────────────────────────────

THEGRAPH_API_KEY     = os.getenv("THEGRAPH_API_KEY", "")
# Aave v3 Base, official aave/protocol-subgraphs deployment (NOT Messari's — schema below
# uses users(borrowedReservesCount_gt) which is the official Aave schema, not Messari's
# Position-based one). Verified two independent ways 2026-08-05: (1) thegraph.com/explorer
# page for this ID shows "Aave V3 Base" / network "base"; (2) le-base/research/census/
# aave_base_census.py already queried it successfully pre-fork and returned 92,746 real
# active borrowers (le-base/research/data/aave_base_census.json) — same ID, live-tested.
THEGRAPH_SUBGRAPH_ID = "GQFbb95cE6d8mV989mL5figjaGaKCQB3xqYrr1bRyXqF"  # Aave v3 Base
# Интервал периодического синка — 7 дней. Движок подтягивает новых исторических заёмщиков
# которых borrow_scanner пропустил (WS disconnect, старые позиции без новых транзакций).
# FIX-2026-05-14-P2: drop subgraph sync interval 7d → 24h.
# Audit episode May 14 02:50 0xd93c3c61 (+$5.23 missed, never_scanned): borrower opened
# position outside our live scanner's view between the previous weekly sync and the
# liquidation. Daily sync closes that window to <24h while staying well under any
# realistic TheGraph rate limit.
SUBGRAPH_SYNC_INTERVAL_SEC: int = 24 * 3600   # 86400s = 1 день

# ─────────────────────────────────────────────
# Telegram Bot
# ─────────────────────────────────────────────

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID   = os.getenv("TELEGRAM_CHAT_ID", "")
SERVER_NAME        = os.getenv("SERVER_NAME", "")   # e.g. "NYC" or "OHIO" — prepended to TG messages
# TG-IPV4 (14.10.2026): с le-base ~8% IPv6-connect к api.telegram.org висят, requests ждёт полный
# таймаут (до 35 с) и только потом идёт на v4 → задержка команд. 1 = Telegram только по IPv4 (tg/tg_http.py).
TELEGRAM_FORCE_IPV4: bool = os.getenv("TELEGRAM_FORCE_IPV4", "1").lower() in ("1", "true", "yes")
TELEGRAM_CONNECT_TIMEOUT_SEC: float = float(os.getenv("TELEGRAM_CONNECT_TIMEOUT_SEC", "5"))

_raw_ids = os.getenv("TELEGRAM_ALLOWED_USER_IDS", "")
TELEGRAM_ALLOWED_USER_IDS: list[int] = [
    int(x.strip()) for x in _raw_ids.split(",") if x.strip().isdigit()
]

# ─────────────────────────────────────────────
# Wallet / Contract
# ─────────────────────────────────────────────

PRIVATE_KEY       = os.getenv("PRIVATE_KEY", "")

# Multi-operator parallel execution (Audit#81 P1-1).
# Каждый ключ создаёт отдельный execution_worker поток с независимым nonce.
# Добавить адреса через addOperator() в контракте, затем задать OPERATOR_KEY_1..3 в .env.
OPERATOR_KEYS: list[str] = [
    k for k in [
        os.getenv("OPERATOR_KEY_1", ""),
        os.getenv("OPERATOR_KEY_2", ""),
        os.getenv("OPERATOR_KEY_3", ""),
        os.getenv("OPERATOR_KEY_4", ""),
    ] if k
]
CONTRACT_ADDRESS          = os.getenv("CONTRACT_ADDRESS", "")
CHAIN_ID          = 8453  # Base

# Hourly operator ETH balance check (sniper_loop.py) fires "⛽️ Operator ETH LOW" when any
# operator wallet drops below this. Default was 0.0005 — spammed hourly because operator
# wallets are routinely topped up in small ~0.0004 ETH increments (2026-08-13). Lowered so
# the alert only fires closer to actual depletion; env-overridable without a code edit.
OPERATOR_LOW_ETH = float(os.getenv("OPERATOR_LOW_ETH", "0.0002"))
OPERATOR_LOW_TG: bool = os.getenv("OPERATOR_LOW_TG", "1").lower() in ("1", "true", "yes")   # TWO 20.11: пуш «Operator ETH LOW» (0 — выкл.)
# LB6 (06.11): адреса операторов, исключённые из пула выстрелов независимо от флагов путей (через запятую) —
# выключенная полоса (VT2, вторая VT6) с пустым балансом не должна вернуться в пул и ловить insufficient funds.
OP_POOL_EXCLUDE: tuple = tuple(a.strip().lower() for a in os.getenv("OP_POOL_EXCLUDE", "").split(",") if a.strip())

# P0-3 (ревью исполнений le-base, 2026-08-21). Порог выше отвечает на вопрос «кошелёк пуст?»,
# а под EIP-1559 нода резервирует gasLimit × maxFeePerGas ЦЕЛИКОМ, независимо от фактической
# цены включения. То есть 0.0004 ETH на операторе — это не «почти полный кошелёк», а ПОТОЛОК
# подписуемой прибыли: всё, что дороже, отклоняется по insufficient funds на всех путях
# broadcast'а, и чем ценнее шанс, тем гарантированнее отказ. За 9 суток боевого режима
# ни один алерт не сработал (0.0004 > 0.0002), пока файры были невозможны по построению.
# Второй, независимый порог: сколько прибыли кошелёк вообще способен подписать
# (cache.gas_cache.max_signable_profit_usd). $200-шанс под конкурентную ставку требует
# ≈0.022 ETH резерва при ETH ~$2 400 (пересчитано под H2-5: делитель бюджета стал
# ожидаемым расходом, поэтому тот же приз резервирует в gas_limit/GAS_TIP_EXPECTED_GAS
# раз больше. Прежняя цифра 0.0125 ETH считалась при ETH $4 000 и старом делителе).
OPERATOR_TARGET_PROFIT_USD = float(os.getenv("OPERATOR_TARGET_PROFIT_USD", "200.0"))

# B6 (ревью le-base 27.09 §4.4). Лейн Morpho-файра = pool[(fire_idx + i) % N]: первый
# кандидат тика всегда уходит с KEY_1, остальные — по кругу, независимо от баланса. При
# пополнении ОДНОГО оператора в каскаде (15.09: пять заёмщиков за 6 с) крупнейший приз
# мог достаться кошельку с 0.0013 ETH, чья ставка в гонке режется до ~0.9 gwei.
# При 1 внутри параллельной пачки кандидаты ранжируются по долгу (USD), кошельки — по
# балансу, и крупнейший приз получает самый богатый кошелёк. 0 = как было.
MORPHO_LANE_BY_BALANCE = os.getenv("MORPHO_LANE_BY_BALANCE", "0").lower() in ("1", "true", "yes")

# ─────────────────────────────────────────────
# Multi-protocol abstraction (Phase A, 2026-06-17)
# ─────────────────────────────────────────────
# Pivot to DIRECT (non-SVR) markets — see liquidator_market_analysis/arbitrum/
# STRATEGY_DECISION.md. The protocol-agnostic hot path (sniper / broadcast / wallet /
# kill-switch / RPC pools) is reused 100%; everything protocol-specific
# (discovery, HF/position model, trigger gate, calldata) lives behind ProtocolAdapter
# (core/adapters/). These defaults preserve the current single-protocol Aave behavior
# exactly — nothing changes at runtime until a second protocol is enabled here.

# Protocols the engine runs adapters for. "aave" is adapter #1 (strangler-fig wrapper
# over the existing battle-tested code).
# compound снова включён 2026-06-17 после SafetyGateFloor (core/gates/): cold-start залп
# (WETH~$1 → ложный HF≈0) теперь гасится warmup-guard + price-sanity + circuit-breaker.
SUPPORTED_PROTOCOLS: list[str] = ["morpho"]  # aave + compound disabled 2026-08-12 (user decision — revisit later), morpho-only for now

# protocol → FlashLiquidator contract address (where that protocol's dedicated
# operator wallets are addOperator()'d). Unmapped/empty falls back to CONTRACT_ADDRESS
# (the active Aave FlashLiquidator). Compound/Morpho default to the deployed
# FlashLiquidatorProtocol (0xc0f5EB…, OP=6/13/8) and can be overridden via env.
PROTOCOL_CONTRACTS: dict[str, str] = {
    "compound": os.getenv("COMPOUND_CONTRACT_ADDRESS", "") or os.getenv("PROTOCOL_CONTRACT_ADDRESS", ""),
    "morpho":   os.getenv("MORPHO_CONTRACT_ADDRESS", "") or os.getenv("PROTOCOL_CONTRACT_ADDRESS", ""),
    "fluid":    os.getenv("FLUID_CONTRACT_ADDRESS", ""),
}

# protocol → list of operator PRIVATE KEYS (dedicated wallets per protocol).
# Each protocol fires from its OWN wallets so its nonce sequence never collides with
# another protocol's (the current keys below are busy with Aave batch firing — a
# second protocol sharing them would cause stuck/replaced TX). Every wallet listed for
# a protocol must be addOperator()'d on THAT protocol's FlashLiquidator contract.
#   • aave  — reuses the existing wallets (primary PRIVATE_KEY + OPERATOR_KEY_1..4),
#             so Aave firing is unchanged.
#   • others — fresh wallets via <PROTO>_OPERATOR_KEY_N env vars (provisioned later;
#             leave empty until provided — a protocol with no wallets simply does not fire).
def _proto_keys(*env_names: str) -> list[str]:
    return [k for k in (os.getenv(n, "") for n in env_names) if k]

PROTOCOL_OPERATOR_KEYS: dict[str, list[str]] = {
    "aave":     ([PRIVATE_KEY] if PRIVATE_KEY else []) + OPERATOR_KEYS,
    "compound": _proto_keys("COMPOUND_OPERATOR_KEY_1", "COMPOUND_OPERATOR_KEY_2",
                            "COMPOUND_OPERATOR_KEY_3", "COMPOUND_OPERATOR_KEY_4"),
    "morpho":   _proto_keys("MORPHO_OPERATOR_KEY_1", "MORPHO_OPERATOR_KEY_2",
                            "MORPHO_OPERATOR_KEY_3", "MORPHO_OPERATOR_KEY_4",
                            "MORPHO_OPERATOR_KEY_5",        # KEY_5 (16.11): полоса VT2G, вне пула
                            "MORPHO_OPERATOR_KEY_6",        # KEY_6 (16.11): доп. полоса VT6 (V6_VT_EXTRA_LANES), вне пула
                            "MORPHO_OPERATOR_KEY_7",        # KEY_7 (17.11): полоса MCV (MW_CV_LANE), вне пула
                            "MORPHO_OPERATOR_KEY_8",        # KEY_8 (16.11 23:xx): MCV, закреплена за cbBTC
                            "MORPHO_OPERATOR_KEY_9",        # KEY_9 (16.11 23:xx): MCV, закреплена за USDC
                            "MORPHO_OPERATOR_KEY_10"),      # KEY_10 (20.11): своя полоса Moonwell (MOONWELL_OWN_LANES), вне пула

    "fluid":    _proto_keys("FLUID_OPERATOR_KEY_1", "FLUID_OPERATOR_KEY_2",
                            "FLUID_OPERATOR_KEY_3", "FLUID_OPERATOR_KEY_4"),
}

# ── Compound v3 (Comet) tuning (Phase B, 2026-06-17) ──────────────────────────
# Used by the Compound adapter / feeder (services/compound_positions_fetcher.py,
# workers/compound_scan_worker.py). Values carried over from the v2 Compound port.
COMPOUND_WATCHLIST_HF_THRESHOLD: float = 1.30   # add to watchlist below this hf_equiv
COMPOUND_MIN_DEBT_USD:           float = 200.0  # ignore dust borrows
COMPOUND_MIN_PROFIT_USD:         float = 3.0    # on-chain min-profit guard (base units)
COMPOUND_MULTI_LIQ_ENABLED:      bool  = True   # bundle multi-collateral via liquidateCompoundMulti
COMPOUND_MULTI_MIN_PER_ASSET_USD: float = 500.0 # only bundle collaterals worth ≥ this
COMPOUND_SCAN_INTERVAL_SEC:      float = 3.0    # (legacy flat-scan; superseded by tiered refresh)
# B7 tiered refresh cadences (mirror Aave position_refresh_worker).
COMPOUND_REFRESH_HOT_SEC:        float = 30.0   # hf < 1.02
COMPOUND_REFRESH_WARM_SEC:       float = 70.0   # 1.02 ≤ hf < 1.10
COMPOUND_REFRESH_OBS_SEC:        float = 1800.0 # 1.10 ≤ hf < 1.30
# B8 WARM wake threshold + B9 gate freshness windows.
COMPOUND_WAKE_HF:                float = 1.005  # WARM worker wakes sniper below this live hf
COMPOUND_SWEEPER_MAX_AGE_SEC:    float = 35.0   # max age of on-chain isLiquidatable for sweeper fire
COMPOUND_PRECALLDATA_MAX_AGE_SEC: float = 30.0  # reuse presigned calldata younger than this
# B9-FIX (2026-06-17, post first live revert NotLiquidatable 0xddeb79ba):
#   The Comet oracle gate fired at hf=0.9998 — 2 bps inside the boundary — using an HF
#   reconstructed from the *Aave* Chainlink aggregators, not Comet's own price feeds.
#   Three fixes (mirror Aave's Plan-14 oracle gate):
#   (1) execution-threshold margin (Aave uses HF_EXECUTION_THRESHOLD=0.9997)
COMPOUND_HF_EXECUTION_THRESHOLD: float = 0.9997  # fire only when Comet HF < this (0.03% buffer)
#   (2) compute HF from Comet's OWN price feed (Comet.getPrice(getAssetInfo().priceFeed))
COMPOUND_COMET_PRICE_MAX_AGE_SEC: float = 90.0   # comet-feed basis ratio considered fresh under this
#   (3) authoritative on-chain isLiquidatable() confirm immediately before firing
COMPOUND_ONCHAIN_CONFIRM:        bool  = True    # eth_call Comet.isLiquidatable before each fire
# Latency guards for the confirm (must NOT use the ~1s scan cold pool): hits a fast
# low-latency endpoint (arb1 CDN ~38ms from Ohio), with a tight timeout + fail-open, and
# is skipped entirely for clearly-liquidatable positions where the feed gap can't flip it.
COMPOUND_CONFIRM_TIMEOUT_MS:     float = 250.0   # cap the pre-fire eth_call; on timeout → fire (fail-open)
COMPOUND_ONCHAIN_CONFIRM_HF_FLOOR: float = 0.997 # DEPRECATED — no longer bypasses (see below)
# 2026-06-19: narrowed 0.995→0.997 (latency-soft) on the assumption the Comet-basis HF (B9-FIX #2)
# corrects the feed/precision gap below ~0.997 → only confirm in the borderline band.
# 2026-06-22 DISPROVED: 2nd live NotLiquidatable revert (0xddeb79ba, borrower 0x879B3270…) fired at
# model HF=0.9941 / profit=$683 while the real position was HF≈1.0023 / only $8.4k — an ~80bps gap
# from a STALE record (ORACLE path prices stale OBS-tier balances, refresh 1800s, with a live oracle
# → an already-healed position shows a fake-deep HF). The floor let it skip the authoritative confirm.
# Confirm now runs on EVERY fire (compound_gate: CONFIRM-ALWAYS); this floor is retained but unused.

# ── Compound borrower discovery (2026-06-17) — parity with Aave 3-layer discovery ──
# (1) Subgraph sync — daily full census import (closes coverage degradation; like Aave
#     subgraph_sync). Messari Compound V3 Arbitrum, verified live 2026-06-17 (indexing to
#     chain tip, hasIndexingErrors=false). Reuses THEGRAPH_API_KEY; off without a key.
#
# ⚠️ NOT YET FOUND for Base (Phase 5, 2026-08-05) — DISABLED rather than guessed. Messari's
# own registry (github.com/messari/subgraphs deployment/decentralized_network_deployments.csv)
# lists "compound-v3-base" → AwoxEZbiWLvv6e3QdvdMZw4WDURdGbvPfHmZRc8Dpfz9, but that ID is a
# registry bug: querying thegraph.com/explorer for it resolves to "Compound V3 Ethereum" /
# network "mainnet" (identical ID duplicated on the "compound-v3-ethereum" row in the same
# CSV) — confirmed live, not just a stale doc. Using it would silently sync Ethereum mainnet
# Compound borrowers into a Base-configured engine. A DIFFERENT, real, working Base Compound
# subgraph exists (papercliplabs, id=2hcXhs36pTBDVUmk5K2Zkr6N4UYGwaHuco2a6jyTsijo — already
# used successfully by le-base/research/census/compound_base_census.py pre-fork, 1570
# borrowers / 5 markets incl. USDS/AERO/USDbC), but it's a DIFFERENT schema than the
# Messari Position(side=BORROWER) query below expects — adopting it means rewriting the
# GraphQL query in services/compound_subgraph_sync.py, not just swapping an ID. Left for a
# dedicated follow-up (see plan doc, Phase 5.4 note).
COMPOUND_SUBGRAPH_ENABLED:        bool  = False
COMPOUND_THEGRAPH_SUBGRAPH_ID:    str   = os.getenv("COMPOUND_THEGRAPH_SUBGRAPH_ID", "")
COMPOUND_SUBGRAPH_SYNC_INTERVAL_SEC: int = 24 * 3600   # 1 day (mirrors Aave)
# (2) Deep eth_getLogs backfill — one-off full-history Withdraw scan as a backstop when the
#     subgraph is unavailable (no API key / down). Progress-saved, skipped once done.
#     🔴 2026-08-12: the previous value here (127101886) was HIGHER than the current Base head
#     (~49.9M) — impossible for a real block number, almost certainly a stale Arbitrum block
#     number left over from the fork (0.25s blocks reach far higher counts in the same time
#     span). Re-verified via eth_getCode binary search against the real Comet USDC address
#     (0xb125E6687d4313864e53df431d5425969c15Eb2F) on mainnet.base.org: real deploy block
#     11699480. The old value silently made the "full-history" backfill a no-op (start > head).
COMPOUND_DEEP_BACKFILL_ENABLED:   bool  = True   # runs only if subgraph disabled OR census small
COMPOUND_DEPLOY_BLOCK:            int   = 11699480   # verified 2026-08-12, earliest tracked Comet (native USDC)
COMPOUND_DEEP_BACKFILL_MIN_CENSUS: int  = 500    # skip backfill if census already ≥ this (subgraph seeded)
# (3) WS-push — low-latency real-time Withdraw push (like Aave borrow_scanner). Optional;
#     the 30s HTTP poller (compound_discovery) stays as the reliable baseline + eviction.
COMPOUND_WS_DISCOVERY_ENABLED:    bool  = True

# ── Compound refresh FULL PARITY with Aave (2026-06-18) ───────────────────────────
# Isolated protocol RPC pool budget — EXACT mirror of the Aave rpc_cold_pool (3 req/s,
# same provider order incl. arb1 PRIMARY). Separate pool INSTANCE (independent throttle
# state), identical configuration — not an improvised order.
# fixplan C4 (2026-08-14): сделан env-настраиваемым. Значение 3.0 — арбитрумовская
# калибровка на ОДНОГО бесплатного провайдера; здесь в ринге 20 провайдеров, но
# троттл ГЛОБАЛЬНЫЙ, а get_protocol_w3() всегда возвращает первого доступного —
# то есть весь бюджет упирается в один эндпоинт. Пока это единственный регулятор
# пропускной способности рефреша; поднимать только по замеру heartbeat'а
# [MORPHO_REFRESH] (loop=… / throttle_wait=…), а не «на глаз».
PROTOCOL_POOL_RPS:                float = float(os.getenv("PROTOCOL_POOL_RPS", "3.0"))
# ── G7 (пролив 2026-09-02, находка №8): ~470 переключений по 429 в час круглосуточно ──
# Корень оказался не в самом пуле, а в АТРИБУЦИИ ошибок: `on_protocol_429` штрафовал
# «кто сейчас активен», а не «кто ошибся», и confirm-цепочки обоих гейтов (их фетчеры
# построены на СВОИХ Web3 — preconf/Alchemy) сообщали о своих отказах сюда. Каждый
# таймаут чужого узла остужал невиновного провайдера; 19 отказов подряд стирали пул
# целиком, после чего `get_protocol_w3()` спал 30 с ВНУТРИ admission-скана.
# Три параметра ниже — про оставшуюся, честную часть нагрузки.
#
# Сколько первых ЖИВЫХ провайдеров делят траффик. Было фактически 1 («всегда самый
# быстрый»), то есть весь бюджет 3 req/s круглосуточно бил в один free-эндпоинт.
# Это COLD-пул (admission/refresh), в горячем пути он не участвует — 27 мс против
# 48 мс здесь не решают ничего, решает пропускная способность.
PROTOCOL_POOL_SPREAD_N:           int   = int(os.getenv("PROTOCOL_POOL_SPREAD_N", "4"))
# Потолок экспоненциального кулдауна провайдера (растёт с числом отказов ПОДРЯД,
# обнуляется первым успехом). Плоские 60 с давали ровный цикл «отказ → 60 с → отказ».
PROTOCOL_POOL_MAX_COOLDOWN_SEC:   int   = int(os.getenv("PROTOCOL_POOL_MAX_COOLDOWN_SEC", "600"))
# Окно, в котором отказы считаются ОДНОЙ серией. Затухание живёт именно здесь, а не в
# `mark_ok`: `mark_protocol_ok()` в этом пуле не вызывает НИКТО (в отличие от
# rpc_cold_pool), поэтому счётчик, сбрасываемый только успехом, рос бы монотонно и за
# сутки увёл бы каждого провайдера в потолочный кулдаун.
PROTOCOL_POOL_ERROR_WINDOW_SEC:   float = float(os.getenv("PROTOCOL_POOL_ERROR_WINDOW_SEC", "300"))
# Сколько ждать, если в кулдауне ВЕСЬ пул. Было 30 с — и этот сон живёт внутри
# admission-скана, то есть прямо растягивает цикл допуска (adm_lag=3067s, cycle≈49m).
PROTOCOL_POOL_ALL_COOLED_MAX_WAIT: float = float(
    os.getenv("PROTOCOL_POOL_ALL_COOLED_MAX_WAIT", "5.0"))
# (B) attack-refresh — Aave attack_window_refresh parity: event-driven high-cadence on-chain
#     refresh of near-liq positions on a DEDICATED keep-alive endpoint (un-throttled), keeps
#     onchain_hf / liq_price / colls / pre_calldata fresh ~ATTACK_REFRESH_SEC (vs HOT tier 30s).
COMPOUND_ATTACK_WINDOW:           float = 1.10   # refresh watchlist positions below this HF
COMPOUND_ATTACK_REFRESH_SEC:      float = 8.0    # sweep cadence (≈Aave ~10s liq_price freshness)
COMPOUND_ATTACK_CAP:              int   = 60     # max positions per sweep (mirrors Aave cap 60)
# (C) near-liq acceleration in the tiered scan — positions right at the line refresh faster.
COMPOUND_NEAR_HF:                 float = 1.005  # below this → accelerated tier cadence
COMPOUND_NEAR_REFRESH_SEC:        float = 5.0    # accelerated on-chain refresh for near-liq
# (D) emergency/watchdog — force a refresh of any watchlisted position whose on-chain data
#     has gone stale beyond this, regardless of tier (mirrors Aave Gate-9 emergency refresh).
COMPOUND_EMERGENCY_AGE_SEC:       float = 300.0

# ── Morpho Blue (Base) tuning (le-base fork, 2026-08-04; Phase C tuning ported from Arbitrum) ──
# Used by the Morpho adapter / feeder (services/morpho_positions_fetcher.py [S1],
# workers/morpho_gate.py + workers/morpho_scan_worker.py [S3/S4]). Values mirror the
# Compound block; the read model + calldata are ported from v2 morpho_adapter.py.
# NOTHING here changes runtime until "morpho" is added to SUPPORTED_PROTOCOLS (go-live).
#
# Base Morpho Blue core, verified live during le-base précheck (research/census/
# liveness_check.py:46) — notably the SAME address (0xBBBB…) that was hardcoded
# by mistake in the Arbitrum FlashLiquidatorProtocol.sol (dead there, code_len=0,
# fixed in SR-C by making it a constructor-supplied `immutable`). On Base this
# exact address is live and correct — redeploy with it as the constructor arg
# (no Solidity change needed), see le-base fork plan "Phase 3" (deferred).
MORPHO_BLUE_ADDRESS: str = os.getenv(
    "MORPHO_BLUE_ADDRESS", "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb")  # Base core, verified live 2026-08-04
MORPHO_WATCHLIST_HF_THRESHOLD: float = 1.20    # add to (isolated) watchlist below this hf
# ── РЕЖИМ ВЕРИФИКАЦИИ ДВИЖКА (решение пользователя 2026-08-28) ────────────────────
# За 16 суток боевого режима на Base НИ ОДНОГО исполнения. Пока движок не сделал ни одной
# реальной ликвидации, любой порог «на прибыльность» проверяет не экономику, а нашу веру в
# то, что пайплайн работает. Задача сменилась: взять ЛЮБУЮ ликвидацию и увидеть весь путь
# до receipt'а. Поэтому оба порога опущены к минимуму, при котором они всё ещё что-то
# охраняют, и оба выведены в env — поднять обратно можно без правки кода.
#
# Цифры не с потолка: в свече 28.08 из четырёх реальных ликвидаций ТРИ отсеклись именно
# этим фильтром — $19.91 (премия $2.52), $55.21 ($7.00), $106.94 ($13.56) — а
# единственная «наша» ($18 630) требовала подписать ставку под приз $2 362, чего кошельки
# с 0.0004 ETH физически не могут (потолок подписи ≈$6, cache.gas_cache.
# max_signable_profit_usd). То есть НА ТЕКУЩЕМ ГАЗЕ доступны ровно те шансы, которые
# старые пороги выбрасывали. Порог $10 ловит все три; ниже опускать смысла нет — там
# премия уже сопоставима с газом.
#
# 🔔 ВЕРНУТЬ к 200/3.0 (или выше) после первых успешных receipt'ов и пополнения
# операторов — тогда фильтр снова начнёт отбирать экономику, а не проверку.
MORPHO_MIN_DEBT_USD:           float = float(os.getenv("MORPHO_MIN_DEBT_USD", "10.0"))
# ── G6 (пролив 2026-09-02): приоритет допуска по размеру позиции ──────────────────
# Heartbeat той минуты: watchlist=3596 census=66288 adm_queue=52539 lag=3067s cycle≈49m.
# Очередь по возрасту скана (P0-2) гарантирует ПОКРЫТИЕ, но не приоритет — позиция на
# $3 398 ждёт наравне с пылью на $5. Из 44 пропусков второго пролива 31 имел причину
# `mapped_not_watchlisted`, то есть заёмщик был в скоупинг-карте и просто не успел в
# вотчлист. Доля батча уходит тем, про кого прошлый скан уже знает: долг ≥ MIN_USD и
# HF ≤ HF_MAX. Для них каденция становится ~MIN_INTERVAL вместо полного обхода.
# Дополнительных RPC не требует — оба числа скан читает и сейчас.
MORPHO_ADMISSION_SIZE_SHARE:           float = float(os.getenv("MORPHO_ADMISSION_SIZE_SHARE", "0.30"))
MORPHO_ADMISSION_SIZE_MIN_USD:         float = float(os.getenv("MORPHO_ADMISSION_SIZE_MIN_USD", "500.0"))
MORPHO_ADMISSION_SIZE_HF_MAX:          float = float(os.getenv("MORPHO_ADMISSION_SIZE_HF_MAX", "1.6"))
MORPHO_ADMISSION_SIZE_MIN_INTERVAL_SEC: float = float(
    os.getenv("MORPHO_ADMISSION_SIZE_MIN_INTERVAL_SEC", "30.0"))
# Это И мягкий гейт в morpho_gate, И жёсткий on-chain `min_profit_wei` в calldata.
# estimate_net_profit_usd уже вычитает своп-фи, слиппедж, премию флеша И ГАЗ, так что
# $0.50 = «покрыли газ и заработали полдоллара», а не «стреляем в минус».
MORPHO_MIN_PROFIT_USD:         float = float(os.getenv("MORPHO_MIN_PROFIT_USD", "0.50"))
# Tiered refresh cadences (mirror Aave/Compound position refresh).
MORPHO_REFRESH_HOT_SEC:        float = 30.0    # hf < 1.02
MORPHO_REFRESH_WARM_SEC:       float = 70.0    # 1.02 ≤ hf < 1.10
MORPHO_REFRESH_OBS_SEC:        float = 1800.0  # 1.10 ≤ hf < MORPHO_WATCHLIST_HF_THRESHOLD
# Gate thresholds + freshness windows (§4). Trigger reads the PER-MARKET oracle, not
# the shared Chainlink → freshness is measured on morpho_oracle_cache, not price_cache.
MORPHO_HF_EXECUTION_THRESHOLD: float = 0.9997  # fire only when Morpho HF < this (0.03% buffer)
MORPHO_WAKE_HF:                float = 1.005   # WARM worker wakes sniper below this live hf
# LOAN-LEG (2026-09-21): потолок HF для кандидата, поднятого тиком по его ДОЛГОВОЙ ноге.
# У Morpho оракул рынка — это отношение (коллатераль в единицах займа), поэтому рост
# loan-актива роняет HF ровно так же, как падение коллатераля: отдельного debt-side
# механизма (volatile_debts/debt_liq_price, как у Aave) рынку не нужно и его тут нет.
# Не нужен он, а вот пробуждение нужно: `morpho_watchlist` ключуется ТОЛЬКО коллатералем,
# и до этого фикса тик по WETH не поднимал ни одного кандидата на рынке cbBTC/WETH —
# ни в preconf-полосе, ни в скан-цикле. Фильтр несимметричен коллатеральной ветке
# НАМЕРЕННО: коллатеральный бакет одного актива мал, а loan-нога WETH — это ВСЕ
# WETH-займовые рынки сразу, и тащить их все в гейт на каждом transmit'е значит платить
# за это латентностью горячего пути. Фильтровать здесь можно точно: HF долговой ноги
# считается ratio-формулой (compute_live_hf_morpho), а не прокси price/liq_price.
#
# Почему 1.02, а не MORPHO_WAKE_HF=1.005: модельный HF смещён относительно оракула рынка,
# и смещение двустороннее — см. комментарий к compute_live_hf_morpho («the same bias with
# the opposite sign is DEAFNESS, and nothing would have shown it»). Тугой потолок здесь
# был бы новым источником ровно такой немоты, поэтому берём порог армед-очереди
# (MORPHO_ARMED_ONCHAIN_HF_MAX) — там он уже означает «достаточно близко, чтобы держать
# кандидата». Отбраковка в гейте всё равно дешёвая: `fire_oracle`/`fire_sweeper` дают
# False ДО единого RPC.
MORPHO_LOAN_LEG_WAKE_HF: float = float(os.getenv("MORPHO_LOAN_LEG_WAKE_HF", "1.02"))
MORPHO_SWEEPER_MAX_AGE_SEC:    float = 35.0    # max age of on-chain HF<1 for sweeper fire
MORPHO_ORACLE_PRICE_MAX_AGE_SEC: float = 90.0  # per-market oracle.price() considered fresh under this
MORPHO_PRECALLDATA_MAX_AGE_SEC: float = 30.0   # reuse presigned calldata younger than this
# On-chain confirm: no isLiquidatable() view → recompute HF<1 from position+market+oracle
# via Multicall3 immediately before firing (fail-CLOSED on error, like Compound post-06-28).
MORPHO_ONCHAIN_CONFIRM:        bool  = True
MORPHO_CONFIRM_TIMEOUT_MS:     float = 250.0   # cap the pre-fire eth_call batch
# ── F1 (пролив 30/31.08): confirm на PRECONF-состоянии ────────────────────────────
# Тот же confirm, но eth_call с block_identifier="pending" против Flashblocks-эндпоинта
# (mainnet-preconf.base.org): его `pending` — это ТЕКУЩИЙ строящийся блок, уже содержащий
# приземлившийся transmit Chainlink. Прежняя схема (`latest` на обычной ноде) выносила
# вердикт по состоянию ДО той цены, ради форы на которой существует preconf-фид, и делала
# всю фору структурно нереализуемой: за ночь 30/31.08 49 позиций на $4 903 отсеклись
# собственным гейтом с КОНСТАНТНОЙ дельтой hf_onchain − hf_model (= разница ровно в одном
# числе — цене оракула).
#   Живая проверка 2026-09-01: eth_call(Multicall3.getBlockNumber) на этом эндпоинте даёт
#   latest=N, pending=N+1 — т.е. тег действительно читает флешблок, а не latest.
# Риск: флешблок теоретически может не попасть в финальный блок (Base: «reorgs cut from
# 0.2% to effectively 0 — cut, not eliminated»). Цена ошибки — один реверт ≈ $0.06 газа;
# цена бездействия измерена и равна $4 903 за ночь.
MORPHO_CONFIRM_PRECONF: bool = os.getenv("MORPHO_CONFIRM_PRECONF", "1").lower() \
                               in ("1", "true", "yes")
# Своя, КОРОТКАЯ отсечка на preconf-звено. Замер с Virginia 2026-09-01: эндпоинт отдаёт
# 52–61 мс, когда пропускает, и ~1 950 мс либо прямой `over rate limit` (-32016), когда
# нет — и это НЕ про тег `pending` (на `latest` там ровно та же картина), а про лимит
# бесплатного публичного узла, который насыщает наш же flashblocks_feed (200 мс armed).
# Поэтому звено остаётся первым (когда пропускает — это ЧТЕНИЕ ЦЕПОЧКИ, лучший из
# возможных источников), но платить за его отказ полным бюджетом confirm'а нельзя.
MORPHO_CONFIRM_PRECONF_TIMEOUT_MS: float = float(
    os.getenv("MORPHO_CONFIRM_PRECONF_TIMEOUT_MS", "150"))
# ── F1-b: ratio-коррекция вердикта по preconf-цене ────────────────────────────────
# Второй, НЕЗАВИСИМЫЙ путь к тому же результату — на случай, когда preconf-звено выше
# не пропустили. Замеры 2026-09-01 закрыли два очевидных обходных пути:
#   • Alchemy `pending` НЕ флешблочный — он ОТСТАЁТ от `latest` (50725351 против
#     50725353), т.е. как источник преконфа бесполезен;
#   • Alchemy `latest` быстрый (p50 34 мс) и авторитетный по СУММАМ, но по цене оракула
#     отстаёт ровно на тот transmit, ради которого всё и затевалось.
# Суммы (collateral/borrow) от transmit'а не меняются — меняется ОДНО число, цена. Именно
# это и показал замер ночи: дельта hf_onchain − hf_model КОНСТАНТНА внутри рынка. Поэтому
# берём авторитетные суммы с `latest` и двигаем ончейн-HF по ОТНОШЕНИЮ preconf-цены к
# запечатанной — тот же приём ratio-anchoring, что уже валидирован в compute_live_hf_morpho
# (P1-2): обе цены из ОДНОГО источника (Chainlink USD), поэтому постоянное смещение между
# базисом движка и оракулом рынка сокращается и здесь.
# Это НЕ ослабление fail-closed: коррекция умеет только повышать вердикт False→True и
# только в узкой окрестности единицы. Цена ошибочного True — один реверт ≈$0.06 газа;
# цена ошибочного False измерена и равна $4 903 за ночь.
# 🔴 ДЕФОЛТ ВЫКЛЮЧЕН (2026-09-01, после замеров SVR — §14 разбора 2026-08-31).
# Весь USD-периметр Base сидит на SVR DualAggregator: новая цена НЕ читается ни на
# `latest`, ни на `pending`, пока Atlas не оплатит разлок или не пройдёт cutoff (10 с).
# На таком фиде ratio-коррекция повышает вердикт по цене, которой в оракуле ещё нет, —
# то есть отправляет транзакцию в гарантированный `position is healthy`. Включать ТОЛЬКО
# если в периметре появится не-SVR фид (проверять `typeAndVersion()` != DualAggregator).
MORPHO_CONFIRM_PRECONF_RATIO: bool = os.getenv("MORPHO_CONFIRM_PRECONF_RATIO", "0").lower() \
                                     in ("1", "true", "yes")
# ── BR19b (разбор 13.10): F1-b по безопасным ногам при выключенном общем флаге ─────────
# Две ноги, для которых довод выше («цены в оракуле ещё нет») неверен:
#   • разлок Atlas УЖЕ лёг во флешблок (SecondaryRoundIdUpdated в ленте) — цена в оракуле
#     рынка есть, а confirm@latest ещё читает блок до разлока; двигаем на «цена раунда /
#     применённая» и только состояние из блока СТАРШЕ разлока (без двойного счёта);
#   • не-SVR фид (OCR2: CBETH/USD) — цена применяется в блоке transmit'а.
# 13.10 00:51 cbXRP: лента видела разлок в 27.415, бэкранер взял остаток в 27.780, мы ждали
# «apply через 9 с». Откат — MORPHO_RATIO_SAFE_LEGS=0 (общий флаг не трогается).
MORPHO_RATIO_SAFE_LEGS: bool = os.getenv("MORPHO_RATIO_SAFE_LEGS", "1") == "1"
# Сколько секунд разлок из флешблока считается свежим (окно гонки за остаток).
MORPHO_UNLOCK_LANDED_SEC: float = float(os.getenv("MORPHO_UNLOCK_LANDED_SEC", "12"))
# Лента флешблоков ловит SecondaryRoundIdUpdated и будит Morpho до запечатывания блока.
FLASHBLOCKS_SVR_UNLOCK: bool = os.getenv("FLASHBLOCKS_SVR_UNLOCK", "1") == "1"
# FD (15.10): «звонок» официального push-потока флешблоков Base — селектор OCR2 transmit / Atlas metacall
# в сырой tx будит опрос pending сразу (HTTP-опрос отставал на 59–235 мс). 0 — только таймер, как было.
FLASHBLOCKS_DOORBELL: bool = os.getenv("FLASHBLOCKS_DOORBELL", "1") == "1"
FLASHBLOCKS_DOORBELL_URL: str = os.getenv("FLASHBLOCKS_DOORBELL_URL", "wss://mainnet.flashblocks.base.org/ws")
FLASHBLOCKS_DOORBELL_SELECTORS: tuple = tuple(
    x.strip() for x in os.getenv("FLASHBLOCKS_DOORBELL_SELECTORS", "0x6fadcf72,0x4317ca01,0xb1dc65a4").split(",") if x.strip())
FLASHBLOCKS_DOORBELL_RETRY_MS: float = float(os.getenv("FLASHBLOCKS_DOORBELL_RETRY_MS", "50"))
FLASHBLOCKS_DOORBELL_TTL_MS: float = float(os.getenv("FLASHBLOCKS_DOORBELL_TTL_MS", "600"))
# FT (15.10): transmit из кадра потока разбирается сразу (цена из calldata, round = последний + 1) и идёт
# в выстрел без ожидания опроса (опрос отставал на 40–513 мс — конкуренты входили флешблоком раньше).
# 0 — откат: поток только будит опрос, как было.
FLASHBLOCKS_STREAM_TRANSMIT: bool = os.getenv("FLASHBLOCKS_STREAM_TRANSMIT", "1") == "1"
# FU (15.10): разлок Atlas (metacall с адресом Dual-агрегатора) из кадра потока → on_preconf_unlock сразу:
# подписанные выстрелы раунда уходят без ожидания опроса (раунд cbXRP 02:24: $7.1k бэкранеры взяли в 1–5 tx
# за разлоком). Кого взял Atlas, из calldata не узнать — выстрел в взятую цель = MorphoSkipped (~40k газа).
# 0 — откат: разлок решает опрос (логи), как было.
FLASHBLOCKS_STREAM_UNLOCK: bool = os.getenv("FLASHBLOCKS_STREAM_UNLOCK", "1") == "1"
# ── С4a (R2 W1, 31.10): Base Denim 05.11 18:00 UTC — блок 200 мс, флешблоков нет ─────────────────
# services/denim_feed.py: WS newHeads + logs (канонические) → те же обработчики flashblocks_feed.
# auto — с подтверждения Denim цепью (С4d: шаг блока < 2 с; до этого — тень: подписки живы,
# логи считаются, не разбираются); old — поток не запускается (откат); new — сразу (смоук против Sepolia).
DENIM_MODE: str = os.getenv("DENIM_MODE", "auto").strip().lower()
DENIM_ACTIVATION_TS: int = int(os.getenv("DENIM_ACTIVATION_TS", "1793901600"))   # 2026-11-05 18:00:00 UTC
# С3 (Sepolia 29.10): publicnode из US-East первым в 99%; drpc молча теряет 97% logs — сюда не ставить.
DENIM_WS_URLS: tuple = tuple(
    u.strip() for u in os.getenv("DENIM_WS_URLS", "wss://base-rpc.publicnode.com").split(",") if u.strip())
# DS (01.11): параллельные источники — «виды=кольцо URL», через запятую; виды h (newHeads) / l (logs) / hl.
# Кольцо через «|» — запасные одной полосы (следующий после обрыва). «env:ИМЯ» — URL из переменной окружения
# (https→wss, Infura /v3/→/ws/v3/), ключи в .env не дублируются. Заголовки сводятся по номеру, логи — по
# (блок, tx, logIndex): обработчики видят событие один раз, от первого источника. Пусто — одна полоса hl по
# DENIM_WS_URLS (как было). Замер Virginia 01.11 (s04a): chainstack #2 первым 132/140, publicnode +6 мс, Infura +68,
# Ankr WS +537 — не ставить; заголовков после Denim ≈430k/сут на полосу — квотные ключи только на логи.
DENIM_WS_LANES: str = os.getenv("DENIM_WS_LANES", "").strip()
# Полоса только логов: тишина — норма (события фидов редки); переподписка на новые адреса — раз в N с,
# мёртвый сокет ловит ping websockets.
DENIM_LOGS_ONLY_IDLE_SEC: float = float(os.getenv("DENIM_LOGS_ONLY_IDLE_SEC", "10"))
# Заголовка нет дольше N с (10 блоков Denim) — опрос pending возвращается из резерва.
DENIM_STALE_SEC: float = float(os.getenv("DENIM_STALE_SEC", "2.0"))
# Сокет молчит N с — переподключение на следующий источник.
DENIM_RECV_TIMEOUT_SEC: float = float(os.getenv("DENIM_RECV_TIMEOUT_SEC", "5.0"))
# Разлок в пачке — дождаться хвоста пачки (ликвидации Atlas той же tx) ещё N мс. 0 — только то, что в сокете.
DENIM_UNLOCK_DRAIN_MS: float = float(os.getenv("DENIM_UNLOCK_DRAIN_MS", "3"))
# Дочитка чужих ликвидаций пропущенных блоков после переподключения (50 = 10 с Denim).
DENIM_CATCHUP_MAX_BLOCKS: int = int(os.getenv("DENIM_CATCHUP_MAX_BLOCKS", "50"))
# Смоук Sepolia 31.10: новая подписка logs publicnode 1–3 с без логов при живых заголовках → через N с после
# (пере)подписки сверить ликвидации первых K блоков соединения. K=0 — выкл.
DENIM_RESUB_RECHECK_BLOCKS: int = int(os.getenv("DENIM_RESUB_RECHECK_BLOCKS", "25"))
# С4d (01.11): Denim — по факту цепи (services/base_time.observe_head), не по часам: при переносе хардфорка метка
# всё равно наступит. Через N с после метки без решения цепи (нет заголовков) — пуш в TG «Denim не подтверждён».
DENIM_CONFIRM_GRACE_SEC: float = float(os.getenv("DENIM_CONFIRM_GRACE_SEC", "30"))
# С4d: тёплый старт карты агрегаторов Chainlink (services/chainlink_aggregators) — без неё ≈30 с после рестарта
# AnswerUpdated не сопоставляется с символом (опрос и поток Denim). "" — выкл.
CL_AGGR_WARM_FILE: str = os.getenv(
    "CL_AGGR_WARM_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "cl_aggregators.json"))
DENIM_RESUB_RECHECK_SEC: float = float(os.getenv("DENIM_RESUB_RECHECK_SEC", "6.0"))
# С4e (31.10): статус перехода в TG (только auto; /denim — по запросу). За N с до метки — сводка готовности
# (несколько точек после рестарта — одна пушем); через N с после включения нового пути — сводка здоровья.
DENIM_STATUS_BEFORE_SEC: tuple = tuple(
    int(x) for x in os.getenv("DENIM_STATUS_BEFORE_SEC", "3600,300").split(",") if x.strip())
DENIM_STATUS_AFTER_SEC: tuple = tuple(
    int(x) for x in os.getenv("DENIM_STATUS_AFTER_SEC", "300,3600").split(",") if x.strip())
# После включения: поток молчит N с (опрос pending в резерве) — пуш; вернулся — пуш. Пуши не чаще раза в COOLDOWN.
# DTP (06.11): пуши перехода на Denim (подтверждён цепью / до метки / сводки +5/+60 мин после каждого рестарта) —
# переход состоялся 05.11 18:00, по умолчанию выключены. Тревога «поток блоков молчит» не зависит от флага.
DENIM_TRANSITION_PUSHES: bool = os.getenv("DENIM_TRANSITION_PUSHES", "0").lower() in ("1", "true", "yes")
DENIM_STALE_ALERT_SEC: float = float(os.getenv("DENIM_STALE_ALERT_SEC", "15"))
DENIM_STALE_ALERT_COOLDOWN_SEC: float = float(os.getenv("DENIM_STALE_ALERT_COOLDOWN_SEC", "600"))
# ── H2-1 (разбор 2026-09-15): Gate 12s для Morpho ─────────────────────────────────
# У Aave-ветки гейт применённой цены есть с 2026-06-12 (`svr_price_not_applied`,
# fail-closed), у Morpho не было НИЧЕГО: авторитетом был `oracle.price()` на теге
# `pending`, а на DualAggregator'е pending-состояние одного узла расходится с тем, что
# встретит транзакция. Лог 15.09, 14:47:21-24, шесть эндпоинтов против одного:
#     preconf@pending / preconf2@pending / blastapi / publicnode / Chainstack → «здорова»
#         (hf_onchain 1.0009-1.0041, и ончейн-реплей это подтверждает)
#     preconf3@pending                                                       → «ликвидируема»
# Цепочка confirm'а возвращается по ПЕРВОМУ решённому вердикту, поэтому одного
# оптимистичного узла хватило на файр. Два независимых заслона:
#   (a) открытое, ещё не применённое apply-окно по любой ноге → не стреляем, взводим;
#   (b) вердикт «ликвидируема» от pending-эндпоинта на SVR-паре не авторитетен сам по
#       себе — требуется подтверждение с запечатанного состояния.
# Оба намеренно дублируют друг друга: (a) зависит от того, что scheduler успел увидеть
# transmit, а перечень способов сломаться неполон всегда.
MORPHO_SVR_APPLY_GATE: bool = os.getenv("MORPHO_SVR_APPLY_GATE", "1").lower() \
                              in ("1", "true", "yes")
MORPHO_PRECONF_AUTHORITATIVE_ON_SVR: bool = \
    os.getenv("MORPHO_PRECONF_AUTHORITATIVE_ON_SVR", "0").lower() in ("1", "true", "yes")
# F5: выделенная цепочка эндпоинтов ТОЛЬКО под confirm (не общая с рефрешем). Пусто →
# дефолтная цепочка в morpho_gate. Формат: "name=url,name=url" или просто "url,url".
MORPHO_CONFIRM_RPC_URLS: str = os.getenv("MORPHO_CONFIRM_RPC_URLS", "")
# ── G2 (пролив 2026-09-02): свой пул потоков под confirm ──────────────────────────
# C2 увёл блокирующий confirm в `asyncio.to_thread`, и это правильно — но исполнитель у
# `to_thread` ДЕФОЛТНЫЙ, `min(32, os.cpu_count() + 4)`. На Virginia (t3.micro, 2 vCPU)
# это 6 потоков, а MORPHO_PARALLEL_CANDIDATES = 8: каскад кандидатов сериализуется, и
# тот же executor делят все прочие to_thread горячего пути (sniper_gates:
# _fetch_applied_price, _fetch_borderline_hf, _emergency_liq_refresh). Замер пролива —
# tx_send_ms 2 625/2 659/2 886 мс против 512/681 мс 30.08 при том же коде гейта.
# Работа чисто I/O-bound (HTTP eth_call), GIL не держится → потоков нужно столько,
# сколько параллельных кандидатов, а не сколько ядер.
MORPHO_CONFIRM_POOL_WORKERS: int = int(os.getenv("MORPHO_CONFIRM_POOL_WORKERS", "16"))
# Тот же аргумент для дефолтного executor'а hot-loop'а (все остальные to_thread).
HOT_LOOP_EXECUTOR_WORKERS: int = int(os.getenv("HOT_LOOP_EXECUTOR_WORKERS", "32"))
# Circuit-breaker на preconf-звено цепочки confirm. Звено стоит ПЕРВЫМ (это лучшее из
# возможных чтений), но когда публичный узел в лимите, каждый кандидат платит за него
# MORPHO_CONFIRM_PRECONF_TIMEOUT_MS впустую — на каскаде это сотни миллисекунд чистой
# потери. N отказов подряд → звено выключается на _COOLDOWN и пробуется снова.
MORPHO_CONFIRM_PRECONF_CB_ERRORS: int = int(os.getenv("MORPHO_CONFIRM_PRECONF_CB_ERRORS", "5"))
MORPHO_CONFIRM_PRECONF_CB_COOLDOWN_SEC: float = float(
    os.getenv("MORPHO_CONFIRM_PRECONF_CB_COOLDOWN_SEC", "20.0"))
# По скольким НЕ-preconf узлам разводить каскад confirm'ов (2026-09-04).
# Бенч с Virginia на реальном payload'е: поодиночке p50 10–30 мс, но всплеск на 8
# параллельных (= MORPHO_PARALLEL_CANDIDATES) В ОДИН узел даёт max 341–443 мс — выше
# MORPHO_CONFIRM_TIMEOUT_MS=250, то есть часть кандидатов каскада отваливалась бы по
# таймауту в fail-CLOSED гейте при живом провайдере. Очередь создавали мы сами.
# 4 = голова измеренно быстрых (Chainstack/publicnode/blastapi/BlockPI); дальше идут
# более медленные и уже занятые другими пулами — их в ротацию не берём. 1 = прежнее
# поведение (всегда самый быстрый).
MORPHO_CONFIRM_SPREAD_N: int = int(os.getenv("MORPHO_CONFIRM_SPREAD_N", "4"))

# ── BR3 (2026-10-05, BR0 §5.4 F4; порт E2d / N2 / N2b Arbitrum): вердикт confirm ────────────────────
# В eth_call confirm'а всегда идёт getBlockNumber() (тот же Multicall3, без лишнего RPC); голову цепи
# сообщают SVR-планировщик (block_number раз в 0.5 с) и сами ответы confirm (services/confirm_verdict).
# MORPHO_CONFIRM_FRESH_GUARD: ответ с блоком ниже головы − TOLERANCE — не вердикт (как сбой узла: идём
#   к следующему). Голова старше HEAD_MAX_AGE_SEC (планировщик молчит) — страховка не действует. Все
#   ответы устарели и переспрос не помог — решает самый свежий из них, как было (выстрел не отнимается).
# MORPHO_CONFIRM_NEG_CONFIRM: «здорова» с HF в [1; NEG_HF_MAX) подтверждает второй узел цепочки: его
#   свежее «ликвидируема» перебивает отказ (overruled), сбой второго — отказ первого остаётся (как было).
#   Отказ на пути к выстрелу ничего не стоит по задержке: выстрела и так нет.
# MORPHO_CONFIRM_RECHECK_MS: все ответы ниже головы → один переспрос через N мс (N2b; 0 — нет).
# Флаги off — поведение прежнее; тень (would_stale / would_overrule) и строка [CONFIRM_VERDICT] — в обоих.
MORPHO_CONFIRM_FRESH_GUARD: bool = \
    os.getenv("MORPHO_CONFIRM_FRESH_GUARD", "0").lower() in ("1", "true", "yes")
MORPHO_CONFIRM_NEG_CONFIRM: bool = \
    os.getenv("MORPHO_CONFIRM_NEG_CONFIRM", "0").lower() in ("1", "true", "yes")
MORPHO_CONFIRM_RECHECK_MS: float = float(os.getenv("MORPHO_CONFIRM_RECHECK_MS", "0"))
MORPHO_CONFIRM_STALE_TOLERANCE_BLOCKS: int = int(os.getenv("MORPHO_CONFIRM_STALE_TOLERANCE_BLOCKS", "0"))
MORPHO_CONFIRM_HEAD_MAX_AGE_SEC: float = float(os.getenv("MORPHO_CONFIRM_HEAD_MAX_AGE_SEC", "3.0"))
MORPHO_CONFIRM_NEG_HF_MAX: float = float(os.getenv("MORPHO_CONFIRM_NEG_HF_MAX", "1.02"))
# F2 (пролив 30/31.08): armed-очередь вместо одноразового скипа. Если ЕДИНСТВЕННАЯ причина
# отказа — «ончейн-цена ещё старая» (модель ниже порога, ончейн HF ≥ 1, и по активу есть
# свежий preconf-пендинг), кандидат не выбрасывается, а перепроверяется ещё N секунд.
# Раньше это была ветка `return False` без следа: триггером было ценовое событие, оно
# отработало, нового пробуждения по этой же цене уже не будет, а sweeper-путь питается
# рефрешем с циклом 55–64 мин — к тому моменту позицию давно забрали.
MORPHO_ARMED_QUEUE_ENABLED: bool = os.getenv("MORPHO_ARMED_QUEUE_ENABLED", "1").lower() \
                                   in ("1", "true", "yes")
# 🔴 H2-2 (разбор 2026-09-15): TTL 6 с был КОРОЧЕ окна применения SVR (cutoff 10 с).
# Кандидат, взведённый неприземлившимся transmit'ом, гарантированно протухал за 4 с ДО
# того, как цена станет реальной. Heartbeat 15.09 показывает это прямым текстом:
# `armed=8, recheck=24, fired=0, exp=6` — взвели восемь, выстрелили ноль, шесть истекли.
# Дедлайн теперь ещё и растягивается до конца apply-окна (см. morpho_armed.arm), а этот
# TTL остаётся базовым для случаев, где окна нет.
MORPHO_ARMED_TTL_SEC:      float = float(os.getenv("MORPHO_ARMED_TTL_SEC", "34.0"))   # > cutoff 30 с (CUT30 05.11; было 14 при 10 с)
MORPHO_ARMED_RECHECK_MS:   float = float(os.getenv("MORPHO_ARMED_RECHECK_MS", "400")) # 2 флешблока
MORPHO_ARMED_MAX:          int   = int(os.getenv("MORPHO_ARMED_MAX", "64"))
# Сколько ещё держать кандидата ПОСЛЕ apply_ts: применение мы видим не мгновенно
# (getLogs-поллинг 0.5 с + подтверждение), а цена уже применена и позиция ликвидируема.
MORPHO_ARMED_APPLY_GRACE_SEC: float = float(os.getenv("MORPHO_ARMED_APPLY_GRACE_SEC", "4.0"))
# Окрестность единицы, в которой «здорова» правдоподобно объясняется НЕприземлившимся
# transmit'ом, а не здоровьем позиции. Замеренные дельты той ночи: +0.0053 (cbXRP/cbDOGE/
# cbADA) и +0.0109 (weETH/WETH) — 1.02 покрывает обе с запасом, не взводя явно здоровых.
MORPHO_ARMED_ONCHAIN_HF_MAX: float = float(os.getenv("MORPHO_ARMED_ONCHAIN_HF_MAX", "1.02"))
# F3: обход кандидатов каскада параллелен (был строго последовательный `await` по одному,
# ~300 мс confirm × N = 3 с на каскаде из 10 = полтора блока Base только на очередь).
MORPHO_PARALLEL_CANDIDATES: int = int(os.getenv("MORPHO_PARALLEL_CANDIDATES", "8"))
# BR18a (каскад 08.10): кандидаты Morpho — скользящим окном на MORPHO_PARALLEL_CANDIDATES слотов,
# а не пачками с барьером (пачка ждала самого медленного confirm). 0 = пачки, как было.
MORPHO_SLIDING_WINDOW: bool = os.getenv("MORPHO_SLIDING_WINDOW", "1").lower() in ("1", "true", "yes")
# BR18b: порядок кандидатов — сначала ликвидируемые по прокси (hf<1) по убыванию долга. 0 = как было.
MORPHO_RANK_BY_PRIZE: bool = os.getenv("MORPHO_RANK_BY_PRIZE", "1").lower() in ("1", "true", "yes")
# BR18c: кандидаты Morpho всех активов тика — одним ранжированным окном (нужен MORPHO_SLIDING_WINDOW).
MORPHO_MERGE_ASSETS: bool = os.getenv("MORPHO_MERGE_ASSETS", "1").lower() in ("1", "true", "yes")
# F4: быстрый preconf-путь для Morpho. phase1 в sniper_oracle читает ОБЩИЙ Aave-индекс и
# требует presign-кэш, который наполняет воркер, не запускаемый при AAVE_ENABLED=False —
# 303 preconf-события за ночь дали 303 × no_candidates. Своя ветка по morpho_watchlist.
MORPHO_FAST_LANE_ENABLED: bool = os.getenv("MORPHO_FAST_LANE_ENABLED", "1").lower() \
                                 in ("1", "true", "yes")
# Модельный HF Morpho считается по PRECONF-цене, когда transmit уже виден во флешблоке.
# Без этого F1 чинил бы только вторую половину связки: confirm научился судить по
# состоянию флешблока, а триггер продолжал бы считать по цене запечатанного блока — и
# кандидат до гейта просто не доходил бы. Решает по-прежнему ончейн-confirm, pending-цена
# только предлагает.
MORPHO_MODEL_USES_PRECONF_PRICE: bool = os.getenv("MORPHO_MODEL_USES_PRECONF_PRICE", "1") \
                                        .lower() in ("1", "true", "yes")
# F6: sanity-гейт на liq_price при публикации в вотчлист. liq_price = coll_price_usd / hf,
# и на пылевом коллатерале с реальным долгом hf вырождается в ~1e-17 → liq_price ~1e20,
# позиция вечно «ликвидируема» по wake-эвристике price/liq_price и прокручивает всю gate
# chain сотни раз в час (2 370 мусорных прогонов за ночь от ОДНОГО заёмщика).
# Порог по HF, а не по самому liq_price: hf < 1e-4 = коллатераль стоит <0.01% долга,
# прибыли там не может быть ни при какой цене.
MORPHO_MIN_SANE_HF: float = float(os.getenv("MORPHO_MIN_SANE_HF", "1e-4"))
# Readiness №6 (2026-08-14): предрасчёт calldata в morpho_scan_worker._publish имеет смысл
# ТОЛЬКО как путь на случай выключенного confirm'а. При MORPHO_ONCHAIN_CONFIRM=True гейт
# всегда пересобирает calldata на состоянии из confirm'а (B2), а фолбэк-ветка недостижима:
# confirm_liquidatable отдаёт state во всех случаях, когда вердикт True. При этом с B3в
# предрасчёт подорожал — скоринг всех venue-кандидатов + select_best_route + ABI-энкод на
# КАЖДУЮ из ≤400 позиций каждого цикла, на CPU-throttled инстансе это прямой вклад в
# длину цикла (16–20s вместо 5s, C4). Флаг СИММЕТРИЧЕН confirm'у, а не удаление кода:
# выключишь confirm — предрасчёт вернётся сам. Явный env-override оставлен на случай, если
# понадобится держать оба пути (например, при отладке фолбэка).
_precalldata_env = os.getenv("MORPHO_PRECALLDATA_ENABLED", "")
MORPHO_PRECALLDATA_ENABLED:    bool  = (_precalldata_env.lower() in ("1", "true", "yes")
                                        if _precalldata_env else not MORPHO_ONCHAIN_CONFIRM)

# ── Телеметрия (P1-1, ревью исполнений 2026-08-21) ────────────────────────────────
# До 21.08 morpho_gate не писал в `liq_gate_skips` ни строки, а `Morpho.Liquidate` читался
# только ради эвикшена — движок не знал ни почему он молчал, ни что забрали мимо него.
# MORPHO_GATE_LOG_HF_MAX: порог near-liq для записи скипа. У Aave это 1.008 по модельному HF,
# но модельный HF Morpho систематически смещён относительно оракула рынка (E4) — скип при
# hf_model=1.02 с ончейн-HF 0.998 это ровно та строка, ради которой таблица и заводится.
MORPHO_GATE_LOG_HF_MAX:        float = 1.05
# ── Триггер-базис (P1-2, там же) ──────────────────────────────────────────────────
# Модельный HF двигается по КУРСУ коллатераль/лоан от ончейн-якоря (HF, прочитанный
# оракулом самого рынка), а не по делению двух независимых USD-фидов. Смещение USD-базиса
# против оракула рынка (1–3% на wstETH/WETH и weETH/WETH) сокращается вместо того, чтобы
# целиком уезжать в модельный HF. Выключается env'ом — на случай отката, не потому что
# старая форма где-то точнее.
MORPHO_HF_RATIO_ANCHOR:        bool  = os.getenv("MORPHO_HF_RATIO_ANCHOR", "1").lower() \
                                       not in ("0", "false", "no")
# Свежесть цены = возраст последней ВЫБОРКИ (не последнего изменения) — Chainlink на тихом
# рынке законно повторяет значение, блокировать это значило бы терять файры; блокировать надо
# МЁРТВЫЙ источник. Chainlink-путь: HTTP-поллер при живом WS ходит раз в 300с → 900с с запасом.
# DEX-spot: собственный поллер раз в 30с по ОДНОМУ пулу → 180с (6 подряд неудачных чтений).
# 0 = гейт выключен.
MORPHO_PRICE_MAX_AGE_SEC:      float = 900.0
MORPHO_DEX_SPOT_MAX_AGE_SEC:   float = 180.0
# Писать ли чужие Morpho-ликвидации в `missed_liquidations` (конкурент, пара, repaid, премия,
# причина промаха). Пишутся ВСЕ рынки, включая невайтлистовые — иначе размер упущенного
# рынка снова придётся мерить внешним скриптом.
MORPHO_MISSED_LOG_ENABLED:     bool  = os.getenv("MORPHO_MISSED_LOG_ENABLED", "1").lower() \
                                       not in ("0", "false", "no")

# ── Morpho liquidation sizing (fixplan 2026-08-14 B2/B3а/B4) ──────────────────────
# B4: the tx deadline is baked into the calldata AT BUILD TIME, and that calldata may be
# reused for up to MORPHO_PRECALLDATA_MAX_AGE_SEC — so the shared TX_DEADLINE_SEC (30s)
# left literally zero margin (build at t, fire at t+29, inclusion at t+31 → "FLP: EXPIRED").
# Kept deliberately ≫ TTL + inclusion latency; it is an expiry backstop, not a race timer.
MORPHO_TX_DEADLINE_SEC:        int   = 120
# B2: flash = repaid × (1 + buffer). The contract's amountOutMinimum is tied to the FLASH
# amount, not to repaid, so every buffer bps is taken straight out of the incentive
# (lltv=0.945 → only 1.68% gross to work with). Covers oracle drift + Morpho's round-up
# between build and inclusion; the calldata is now rebuilt on the confirm's fresh oracle
# price, so it no longer has to absorb a 30s-old snapshot.
MORPHO_FLASH_BUFFER_BPS:       int   = 30      # +0.30% (was a flat +1%)
# B3а: cap one liquidation at this fraction of the thinnest routed pool's liquidity_usd
# (config.route_liquidity_usd). Morpho permits PARTIAL liquidation, so an oversized position
# is cut to an executable slice instead of eating the whole bonus in slippage.
# Readiness №7 (2026-08-14): 0.5% → 1.0%. Роль константы ИЗМЕНИЛАСЬ: раньше она была
# единственным регулятором размера (и потому держалась консервативной), теперь размер
# задаёт аналитический оптимум прибыли ниже, а это — потолок на ошибку самой модели.
# 1% TVL ≈ 2% price impact по constant-product, против бонуса 4.38% на lltv=0.86; на
# тонком бонусе (lltv≥0.915) первым срабатывает оптимум, а не потолок, и режет сильнее
# прежних 0.5%. Практический эффект: cbBTC/USDC $49.5k → $79k нотионала за файр, а
# wstETH/WETH $13.3k → $8.3k.
MORPHO_MAX_POOL_IMPACT_PCT:    float = 0.01
# Readiness №7 (2026-08-14): размер одного файра теперь считается как ОПТИМУМ ПРИБЫЛИ
# (analysis.dex_liquidity_model.optimal_trade_size_usd: x* = D·(√((1−fee)/(1/LIF)) − 1)),
# а не как «сколько разрешает потолок». 0.5% TVL было выбрано как безопасное, а не как
# оптимальное, и одна константа одновременно НЕДОБИРАЛА на lltv=0.86 (оптимум ≈1.07% TVL)
# и ПЕРЕБИРАЛА на lltv=0.945 (оптимум ≈0.41%). MORPHO_MAX_POOL_IMPACT_PCT остался жёстким
# потолком: оптимум выведен из constant-product приближения, которое на concentrated-
# liquidity пуле занижает impact.
# Доля от оптимума: прибыль около x* плоская (квадратичный максимум) — 0.75·x* отдаёт ≈93%
# модельной прибыли при на четверть меньшей экспозиции к ошибке модели. Это и есть цена
# страховки, посчитанная, а не угаданная.
MORPHO_SIZE_OPTIMUM_FRACTION:  float = float(os.getenv("MORPHO_SIZE_OPTIMUM_FRACTION", "0.75"))
# ── Замена транзакции (RBF), readiness №10 ────────────────────────────────────────
# Ставка считается ОДИН раз, при подписи. Перебили — раньше мы не могли ни доплатить, ни
# отменить: tx доезжала до включения проигравшей и платила за газ полным путём (на Base
# это $30–60, а не арбитрумовские $0.05). workers/morpho_rbf.py делает одну попытку:
# поднять ставку, если позиция ещё ликвидируема, либо вытеснить обречённый файр отменой
# на 21k газа. Двойного исполнения быть не может — nonce у обеих транзакций один.
#
# 🔴 ВЫКЛЮЧЕНО ПО УМОЛЧАНИЮ и включать НЕ РАНЬШЕ readiness №2: под EIP-1559 нода
# резервирует gasLimit × maxFeePerGas, а на операторах 0.0004 ETH — не хватает даже на
# первую конкурентную ставку, не то что на поднятую. Порядок: пополнить кошельки →
# первые боевые файры → посмотреть, сколько гонок реально проигрывается на включении →
# и только тогда MORPHO_RBF_ENABLED=1.
MORPHO_RBF_ENABLED:  bool  = os.getenv("MORPHO_RBF_ENABLED", "").lower() in ("1", "true", "yes")
MORPHO_RBF_DELAY_SEC: float = float(os.getenv("MORPHO_RBF_DELAY_SEC", "2.5"))   # ≈ блок Base + запас
MORPHO_RBF_BUMP_MULT: float = float(os.getenv("MORPHO_RBF_BUMP_MULT", "1.25"))  # ≥1.125 (правило замены geth)
MORPHO_RBF_CANCEL:    bool  = os.getenv("MORPHO_RBF_CANCEL", "1").lower() in ("1", "true", "yes")
# Borrower discovery — 4-layer parity with Aave/Compound (plan §3.8/§3.9).
# ⚠️ Census source is Morpho's OWN API (blue-api.morpho.org), NOT The Graph — do NOT
# reuse THEGRAPH_API_KEY. blue-api is an auxiliary seed; the AUTHORITATIVE layer is the
# on-chain Borrow-event scan (+ idToMarketParams). Graceful no-op if blue-api is down.
MORPHO_CENSUS_API_URL:         str   = os.getenv(
    "MORPHO_CENSUS_API_URL", "https://blue-api.morpho.org/graphql")
MORPHO_CENSUS_INTERVAL_SEC:    int   = 24 * 3600   # daily full census (mirrors Aave/Compound)
# Deep eth_getLogs Borrow backfill from the Morpho Blue deploy block (backstop when
# blue-api is unavailable). 🔧 Confirm the exact Arbitrum deploy block on-chain in
# S2/C5 (like Compound's verified deploy blocks); 0 = env-override required for backfill.
MORPHO_DEPLOY_BLOCK:           int   = int(os.getenv("MORPHO_DEPLOY_BLOCK", "0"))
MORPHO_WS_DISCOVERY_ENABLED:   bool  = True     # real-time Borrow WSS push (like Compound)
# attack-refresh — near-liq high-cadence keep-alive (mirror Compound §attack-refresh).
MORPHO_ATTACK_WINDOW:          float = 1.10     # refresh watchlist positions below this HF
MORPHO_ATTACK_REFRESH_SEC:     float = 8.0      # sweep cadence
MORPHO_ATTACK_CAP:             int   = 60       # max positions per sweep
# near-liq acceleration in the tiered scan.
MORPHO_NEAR_HF:                float = 1.005    # below this → accelerated tier cadence
MORPHO_NEAR_REFRESH_SEC:       float = 5.0      # accelerated on-chain refresh for near-liq
MORPHO_EMERGENCY_AGE_SEC:      float = 300.0    # force refresh if on-chain data staler than this
# ── B1 (ревью 2026-09-27 §4.1): гейт `stale` до confirm'а ─────────────────────────────
# 15.09 18:40–18:55 каскад cbXRP: 4 476 × `safety floor blocked (stale)`, 0 файров, ~$54k
# премии забрали другие — по заёмщикам из НАШЕГО вотчлиста. `stale` = запись старше
# MORPHO_EMERGENCY_AGE_SEC. Но дальше по цепочке стоит confirm, который сам перечитывает
# позицию, рынок и цену оракула и строит calldata по свежему состоянию (B2) — при включённом
# confirm'е возраст записи ничего не защищает, только отсекает кандидатов ДО авторитетной
# проверки. Флаг: старая запись не блокирует, а отдаёт решение confirm'у (fail-closed цел).
MORPHO_STALE_DEFERS_TO_CONFIRM: bool = \
    os.getenv("MORPHO_STALE_DEFERS_TO_CONFIRM", "0").lower() in ("1", "true", "yes")
# Ярус refresh считался по HF ИЗ ЗАПИСИ: позиция с hf_last=1.0429 сидела в MAINT (70 с на
# бумаге, >300 с по факту), хотя по живой цене уже была ниже 1. Флаг: HF яруса =
# min(HF записи, живой HF модели по текущей цене) — в планировщике refresh и в выборке
# attack-воркера (неттротлинговый узел, 8 с), где такой кандидат встаёт первым.
MORPHO_TIER_BY_LIVE_HF: bool = \
    os.getenv("MORPHO_TIER_BY_LIVE_HF", "0").lower() in ("1", "true", "yes")
# B7a (ревью 27.09 §4.6). Батч position() собирался ВНУТРИ рынка: скан 400 заёмщиков по
# ~100 рынкам = ~100 aggregate3 по 2–5 подвызовов плюс состояние ВСЕХ 343 рынков — на проде
# ~2.7 позиции на запрос при лимите пула 3 req/s (loop 17 с, цикл допуска ~50 мин). Флаг:
# пары (рынок, заёмщик) из всех рынков пакуются в aggregate3 по MORPHO_POS_PACK_CALLS
# подвызовов, состояние читается только у затронутых рынков. Замер 28.09: 8 узлов пула
# отдают 800 подвызовов целиком (7.3M газа, 205 КБ); 400 = 3.6M газа, ~1.5× задержки вызова на 50.
MORPHO_POS_PACK: bool = \
    os.getenv("MORPHO_POS_PACK", "0").lower() in ("1", "true", "yes")
MORPHO_POS_PACK_CALLS: int = int(os.getenv("MORPHO_POS_PACK_CALLS", "400"))
# Размеры проходов планировщика refresh (были константами 300 / 400 в morpho_scan_worker).
# С упаковкой проход стоит единицы запросов, и приём можно поднимать ступенями через env.
MORPHO_ADMISSION_BATCH: int = int(os.getenv("MORPHO_ADMISSION_BATCH", "300"))
MORPHO_REFRESH_CAP: int = int(os.getenv("MORPHO_REFRESH_CAP", "400"))
# WS (15.10): тёплый старт Morpho (services/warm_start.py) — снимки карты дискавери и watchlist в data/;
# после рестарта карта сразу, адреса прошлого watchlist сканируются из цепи по возрастанию HF. 0 — как было.
MORPHO_WARM_START: bool = os.getenv("MORPHO_WARM_START", "1").lower() in ("1", "true", "yes")
MORPHO_WARM_START_BATCH: int = int(os.getenv("MORPHO_WARM_START_BATCH", "1000"))
MORPHO_WARM_START_SAVE_SEC: float = float(os.getenv("MORPHO_WARM_START_SAVE_SEC", "300"))
MORPHO_WARM_START_WATCH_SAVE_SEC: float = float(os.getenv("MORPHO_WARM_START_WATCH_SAVE_SEC", "60"))
MORPHO_WARM_START_SCOPING_MAX_AGE_H: float = float(os.getenv("MORPHO_WARM_START_SCOPING_MAX_AGE_H", "48"))
MORPHO_WARM_START_WATCH_MAX_AGE_H: float = float(os.getenv("MORPHO_WARM_START_WATCH_MAX_AGE_H", "6"))
# Collateral gate (plan §3.5): only fire on markets whose collateral has a valid swap
# route. Empty = fetcher/gate falls back to the shared COLLATERAL_WHITELIST/profit_router
# route check; exotic RWA tails (PT/GLV/thBILL/sUSDai/RLP) with no Uniswap V3 path skip.
#
# NOTE (2026-08-05, Phase 5 continuation): kept EMPTY on purpose. This is a REPLACING
# allowlist when non-empty (has_swap_route() in core/adapters/morpho_adapter.py checks
# `if wl: return coll_sym in wl` — non-empty means ONLY these symbols pass, nothing else),
# not an additive one — populating it with just the new Morpho-specific assets would have
# silently cut off every other already-working Morpho collateral (WETH/cbETH/wstETH/weETH/
# cbBTC/…), which was tried and caught by the test suite (18 new failures) before being
# reverted. The three new Base Morpho collateral assets found via real census cross-check
# (USDe, cbXRP, SOL — see docs/2026-08-04_ARBITRUM_DECOUPLING_AND_PATCH_PLAN.md §5.6 for
# the full candidate list, verdicts, and rejected assets) are added directly to
# COLLATERAL_WHITELIST below instead, so they flow through the same (already-working)
# empty-list fallback path as everything else. The real correctness gap this session
# closed is separate: has_swap_route() now also requires a genuine UNISWAP_FEE_TIERS/
# MULTI_HOP_PATHS entry, not just whitelist membership — see that function's docstring.
MORPHO_COLLATERAL_WHITELIST:   list[str] = []
# S4 warm-start seed: optional path to the server v2 SQLite DB whose morpho census (1738
# active) is imported once into v3 protocol_borrowers so the feeder has a warm watchlist
# before blue-api/event-scan converge. Idempotent (upsert); graceful no-op if the file is
# absent (the census still fills from blue-api + on-chain discovery). Server-only — never
# ship or read a local copy of the prod DB (memory: DB authoritative only on the server).
MORPHO_V2_SEED_DB:             str   = os.getenv("MORPHO_V2_SEED_DB", "")
# Measured on a Base fork against the real contract (contracts/tests/morpho_aerodrome.test.js,
# 2026-08-14): Aerodrome leg + UniV3 tail = 627k, Aerodrome single leg = 488k, and the
# Uniswap-only 2-hop path (cbETH→WETH→USDC) = 947k — i.e. the old 800k cap was BELOW what the
# Uniswap route actually costs and would have run out of gas on exactly the markets it was
# meant to serve. On Base only gas USED is billed, so the headroom is free.
# D4 (2026-08-14): OOG-эвристика в services/receipt_collector теперь СЛЕДУЕТ за этой
# константой (90% от неё на Morpho-пути) вместо общего порога 900k — иначе штатный
# 947k-файр через UniV3 ложно классифицировался бы как swap_oog → 24h блок заёмщика.
MORPHO_GAS_LIMIT:              int   = int(os.getenv("MORPHO_GAS_LIMIT", "1400000"))

# ── B5b (2026-09-28): движок на контракте v5 (MorphoLiquidatorV5) ──────────────────
# v5 — Morpho-колбэк без flash-займа, своп прямо в пулы любой фабрики, предпроверка
# «ещё не ликвидируема → return» (контракт — B5, форк 15.09 = прибыль победителя).
# Флаг выключен = всё как было (v4, маршруты AERODROME_LEGS/UniV3, flash-премия).
# Включается ТОЛЬКО вместе с адресом: без адреса флаг ничего не делает.
MORPHO_V5_ENABLED: bool = os.getenv("MORPHO_V5_ENABLED", "0").lower() in ("1", "true", "yes")
MORPHO_V5_CONTRACT_ADDRESS: str = os.getenv("MORPHO_V5_CONTRACT_ADDRESS", "")
# Живое состояние пулов (services/v5_pool_state): период чтения и срок годности. Пул со
# старым состоянием в маршрут не попадает — сайзинг fail-closed.
MORPHO_V5_POOL_REFRESH_SEC: float = float(os.getenv("MORPHO_V5_POOL_REFRESH_SEC", "20"))
MORPHO_V5_POOL_STATE_MAX_AGE_SEC: float = float(os.getenv("MORPHO_V5_POOL_STATE_MAX_AGE_SEC", "120"))
# PR2132-B (18.10): оценка гейта Morpho на снимке (план v5, сотни мс CPU) — вне цикла событий, в пуле
# morpho_est (MORPHO_EST_POOL_WORKERS), с кэшем MORPHO_EST_CACHE_SEC на неизменную позицию; там же план на
# подтверждённом состоянии; preconf_liquidated — до оценки. Пролив 17.10 21:38: LOOP_STALL 0.3–1 с, гейт
# дошёл до целей через 1.6–6.2 с после их ликвидации. 0 = как было. `[MORPHO_GATE] est_stats` — в обоих.
MORPHO_GATE_FAST_EST: bool = os.getenv("MORPHO_GATE_FAST_EST", "1").lower() in ("1", "true", "yes")
MORPHO_EST_CACHE_SEC: float = float(os.getenv("MORPHO_EST_CACHE_SEC", "3"))
MORPHO_EST_POOL_WORKERS: int = int(os.getenv("MORPHO_EST_POOL_WORKERS", "2"))
# Разбивка (core/adapters/morpho_v5_router): кусков налива, максимум ног, пулов на пару,
# минимальный запас предельного куска над его repaid.
MORPHO_V5_SPLIT_CHUNKS: int = int(os.getenv("MORPHO_V5_SPLIT_CHUNKS", "40"))
MORPHO_V5_MAX_LEGS: int = int(os.getenv("MORPHO_V5_MAX_LEGS", "4"))
MORPHO_V5_POOLS_PER_PAIR: int = int(os.getenv("MORPHO_V5_POOLS_PER_PAIR", "3"))
# PR (ревью пролива 10.11, cbXRP 2459): к первым MORPHO_V5_POOLS_PER_PAIR пулам пары (порядок V5_POOLS) — ещё столько
# самых глубоких из остальных по ЖИВОЙ глубине (виртуальный резерв продаваемого токена). Пулы новых фабрик (NF 05.11)
# стояли в конце списка и в маршрут не попадали (WETH/cbXRP 0xf0844016). 0 — как было.
MORPHO_V5_POOLS_EXTRA_LIVE: int = int(os.getenv("MORPHO_V5_POOLS_EXTRA_LIVE", "1"))
MORPHO_V5_MIN_EDGE: float = float(os.getenv("MORPHO_V5_MIN_EDGE", "0.002"))
# Предохранители модели: за краем активного диапазона CP на виртуальных резервах не
# годится. Сдвиг цены в одном пуле — не больше; выход — не больше доли реального резерва.
MORPHO_V5_MAX_POOL_MOVE: float = float(os.getenv("MORPHO_V5_MAX_POOL_MOVE", "0.04"))
MORPHO_V5_POOL_MAX_OUT_FRAC: float = float(os.getenv("MORPHO_V5_POOL_MAX_OUT_FRAC", "0.60"))
# BR9c (2026-10-05): модель свопа по тикам вместо одной L активного диапазона (реплей BR9a,
# блок 51357175: 16 ProfitTooLow — CP обещал 1.016–1.034× нужного, факт 0.68–0.996×).
#   off    — как было, тики не читаются;
#   shadow — воркер v5_pool_state читает тики, решает старая модель, тиковая — рядом ([V5_TICK]);
#   on     — решает тиковая; пул без свежих тиков в маршрут не попадает (fail-closed).
# Окно — доля цены вокруг текущего tick (колпак сдвига 4% + дрейф); полный проход тиков — раз в
# REFRESH_SEC (liquidityNet меняется только на mint/burn), пул с ценой за полокна — точечно.
MORPHO_V5_TICK_MODEL: str = os.getenv("MORPHO_V5_TICK_MODEL", "off")
MORPHO_V5_TICK_WINDOW: float = float(os.getenv("MORPHO_V5_TICK_WINDOW", "0.06"))
MORPHO_V5_TICK_REFRESH_SEC: float = float(os.getenv("MORPHO_V5_TICK_REFRESH_SEC", "300"))
MORPHO_V5_TICK_MAX_AGE_SEC: float = float(os.getenv("MORPHO_V5_TICK_MAX_AGE_SEC", "900"))
MORPHO_V5_TICK_CALLS_PER_BATCH: int = int(os.getenv("MORPHO_V5_TICK_CALLS_PER_BATCH", "500"))
# gas_limit tx = газ плана × множитель (потолок — MORPHO_GAS_LIMIT). Резерв ноды
# gas_limit × maxFeePerGas падает вместе с ним: одна нога ~0.5M вместо 1.4M.
MORPHO_V5_GAS_LIMIT_MULT: float = float(os.getenv("MORPHO_V5_GAS_LIMIT_MULT", "1.3"))
# BR14b (07.10): цена газа ноги в маршрутизаторе v5. off — по базовой цене (как было); shadow — второй план по
# ставке гонки считается и пишется в [V5_LEG_GAS], решает прежний; on — решает план по ставке гонки.
# Ставка гонки = политика чаевых (GAS_TIP_PROFIT_PCT от оценки на газ плана, race, потолок GAS_TIP_MAX_WEI),
# дополнительно ≤ MORPHO_V5_LEG_GAS_TIP_MAX_GWEI (0 — без него). Включать вместе с капиталом полос (BR10):
# при урезке ставки под малый баланс ноги не стоят той цены, которую кошелёк не заплатит → потолок ≈ 0.95 ×
# баланс полосы / лимит газа (0.005 ETH → ~4 gwei).
MORPHO_V5_LEG_GAS_RACE: str = os.getenv("MORPHO_V5_LEG_GAS_RACE", "off").strip().lower()
MORPHO_V5_LEG_GAS_TIP_MAX_GWEI: float = float(os.getenv("MORPHO_V5_LEG_GAS_TIP_MAX_GWEI", "0"))


def morpho_v5_active() -> bool:
    """v5 включён флагом И задан адрес контракта."""
    return bool(MORPHO_V5_ENABLED and MORPHO_V5_CONTRACT_ADDRESS)

# ─────────────────────────────────────────────
# Development Mode
# ─────────────────────────────────────────────

# PAPER_MODE=True/False → execution_worker uses eth_call simulation instead of real tx.
# Set to False only after paper validation passes (liquidation detection stable,
# simulation succeeds, profit positive).
# Can be overridden via env var: PAPER_MODE=true python main.py
_PAPER_MODE_RAW = os.getenv("PAPER_MODE")
PAPER_MODE = (_PAPER_MODE_RAW or "false").lower() == "true"
PAPER_MODE_EXPLICIT: bool = _PAPER_MODE_RAW is not None

# SNIPER_DRY_RUN=true — run full pipeline (oracle gate → sign) but skip broadcast.
# Logs [DRY_RUN] FIRE with pipeline timing. Used for live testing without sending TX.
SNIPER_DRY_RUN: bool = os.getenv("SNIPER_DRY_RUN", "false").lower() == "true"

# ─────────────────────────────────────────────
# Sniper Worker
# ─────────────────────────────────────────────

# Set to False to disable entirely (worker exits immediately, zero overhead).
# Keep True so the dynamic auto-sniper can activate targets at runtime.
SNIPER_ENABLED: bool = True

# Poll interval in milliseconds per full sniper cycle.
# 200ms  = 5.0 req/s = 468K CU/hour = 337M CU/month (far exceeds budget)
# 1000ms = 1.0 req/s =  94K CU/hour =  67M CU/month
# 2000ms = 0.5 req/s =  47K CU/hour =  34M CU/month
SNIPER_POLL_MS: int = 2000

# Auto-sniper thresholds (decision_worker triggers based on profit estimate):
#   profit >= SNIPER_AUTO_PROFIT_USD  → add to dynamic sniper automatically + notify
#   profit >= SNIPER_ALERT_PROFIT_USD → ask user via Telegram YES/NO
# Both require HF < HF_ATTACK_THRESHOLD at the time of detection.
SNIPER_AUTO_PROFIT_USD:   float = 80.0
SNIPER_ALERT_PROFIT_USD:  float = 40.0

# ─────────────────────────────────────────────
# Aave v3 Base (le-base fork, 2026-08-04)
# ─────────────────────────────────────────────

# Verified live during le-base précheck (research/census/liveness_check.py:45,
# research/oev_capture/aave_base_bid_scan.py:30).
AAVE_POOL_ADDRESS  = "0xA238Dd80C259a72e81d7e4664a9801593F98d1c5"
# NOT YET VERIFIED — précheck's census/OEV scripts only needed the Pool address
# above, never the PoolDataProvider. Look up Aave's official Base address book
# before enabling the Aave adapter for real; do not fire against a guessed value.
# Verified on-chain 2026-08-05: cross-checked via PoolAddressesProvider(0xe20fCBdBfF...)
# .getPoolDataProvider() AND Pool.ADDRESSES_PROVIDER() == DataProvider.ADDRESSES_PROVIDER()
# (both resolve to the same provider) — not just address-book-sourced.
AAVE_DATA_PROVIDER = "0x0F43731EB8d45A581f4a36DD74F5f358bc90C73A"
MULTICALL_ADDRESS  = "0xcA11bde05977b3631167028862bE2a173976CA11"  # same Multicall3 deployment address on every EVM chain, incl. Base — no change needed

# ─────────────────────────────────────────────
# HF thresholds
# ─────────────────────────────────────────────

# ─────────────────────────────────────────────
# Interest-Accrual Scanner (Audit#82 Gap A)
# ─────────────────────────────────────────────
# Time-triggered HF re-fetch for DB borrowers above the watchlist threshold.
# Price-triggered detection misses positions that cross HF<1.0 through pure
# variableDebt accrual (no oracle update).  Atlas competitor exploits this niche.
#
# Observed event (block 460068736): 5 positions, HF=1.0302 in snapshot,
# liquidatable 94 blocks later through accrual alone — $1.7M profit missed.
#
# NEAR tier: HF in [HF_WATCHLIST_THRESHOLD, ACCRUAL_NEAR_HF_MAX), min debt $50k, every 60s
# FAR  tier: HF in [ACCRUAL_NEAR_HF_MAX, ACCRUAL_FAR_HF_MAX),  min debt $1M,  every 300s
#
# Both tiers push to borrowers_queue → hf_batch_worker (rate-limited cold pool).
ACCRUAL_SCAN_ENABLED:       bool  = True
ACCRUAL_NEAR_HF_MAX:        float = 1.60   # top of NEAR tier; 1.30–1.60 captures gradual accrual
ACCRUAL_FAR_HF_MAX:         float = 2.50   # extreme case (e.g. HF=2.18, debt=$10M observed)
ACCRUAL_NEAR_MIN_DEBT_USD:  float = 50_000.0   # $50k — skip noise, focus on real targets
ACCRUAL_FAR_MIN_DEBT_USD:   float = 1_000_000.0  # $1M — large positions only in far tier
ACCRUAL_NEAR_INTERVAL_SEC:  int   = 120   # BUG-11 FIX: 60→120s — 231/60s=3.85/s input превышал
                                          # breakdown capacity (9/s) вместе с WATCHDOG (3.3/s) +
                                          # WARM/COLD refresh (3.96/s) → очередь росла → 47% stale.
                                          # 120s: 1.9/s → итого ~9.2/s ≈ capacity. Accrual клиффы
                                          # происходят за минуты, 2min интервал не пропускает их.
ACCRUAL_FAR_INTERVAL_SEC:   int   = 300   # 5 min — large/far positions accrue slowly
ACCRUAL_NEAR_LIMIT:         int   = 200   # BUG-11 FIX: 400→200 — дополнительный guard для burst
ACCRUAL_FAR_LIMIT:          int   = 150   # max candidates per FAR scan

HF_WATCHLIST_THRESHOLD      = 1.40   # Raised 1.30→1.40 (2026-06-06, BUG-14): DB audit showed 482
                                     # liquidations lost as "in_db_not_watchlisted" — borrowers in DB
                                     # but HF 1.30-1.40, never in watchlist_cache. Live blind spot:
                                     # 506 borrowers. hf_batch sends HF<1.30 to breakdown; raising to
                                     # 1.40 covers the gap. +506 positions in watchlist (+15% load,
                                     # breakdown runs ONCE per position then OBSERVATION mode).
                                     # HF_DEBT_WATCHLIST_THRESHOLD already 1.40 — now symmetric.
                                     # Prior raise: 1.15→1.30 (2026-04-15, 1,257 borrowers blind spot).
HF_DEBT_WATCHLIST_THRESHOLD = 1.40   # Raised 1.30→1.40: debt-side window must stay above collateral
                                     # threshold (1.30) to catch volatile-debt positions early.
                                     # Borrowers with WETH/WBTC debt at HF=1.15-1.30 are tracked in
                                     # watchlist_by_debt_asset so hf_worker detects when debt price
                                     # rises and pushes them past liquidation threshold.
# Watchlist redesign (2026-05-27) — maintain / observe split.
# Positions with HF < HF_MAINTAIN_THRESHOLD get a fresh liq_price maintained via
# breakdown (fast tiers). Positions in [HF_MAINTAIN, HF_WATCHLIST) are OBSERVATION:
# liq_price cached (computed once), window-entry detected in-memory for free, and
# the baseline revalidated cheaply via hf_batch every OBSERVATION_REVALIDATE_SEC.
# Rationale: a position 13–27% from liquidation can't reach the fire window inside
# one refresh cycle (ETH historically has no sudden >10% drops); maintaining a fresh
# liq_price for all ~4400 watchlist positions saturated breakdown (p95 7.3h stale,
# 2026-05-27 audit). Fire precision comes from the live oracle gate, not liq_price
# cadence — so observation positions lose nothing in accuracy.
HF_MAINTAIN_THRESHOLD       = 1.10   # < this → breakdown-maintained liq_price + presign (raised 1.03→1.10 2026-06-04: cascade miss -5.5% hit positions at HF 1.058)
OBSERVATION_REVALIDATE_SEC  = 1800   # 30 min — cheap hf_batch revalidation of [1.10, 1.30) tier

HF_ATTACK_WINDOW            = 1.10   # precompute + presign range (raised 1.03→1.10 2026-06-04)
HF_ATTACK_THRESHOLD    = 1.008  # attack mode: skip DB write, gas × GAS_MULTIPLIER_ATTACK

# Минимальный запас ниже 1.0 для отправки tx.
# 0.9999 даёт буфер 0.01% — защищает от граничных not_liquidatable revert'ов когда
# liq_price вычислен с небольшой погрешностью (multi-collateral / oracle-lag staleness).
# Note (M-2 2026-05-23): G-5 trial bumped to 1.0000 (no buffer) for stricter accuracy,
# но not_liquidatable revert rate вырос → откат на 0.9999. Документ
# 2026-05-23_AAVE_PIPELINE_FULL_SCHEMA.md секция 7 устарел в этом месте.
HF_EXECUTION_THRESHOLD = 0.9997  # requires price < liq_price × 0.9997 (0.03% buffer; 2026-06-09: tightened from 0.9995 to widen quick-fire zone, reduces misses when ws_lead>0). FIX-GATE12-STALE-LIQ (2026-06-30): dynamic buffering in Gate12 for stale liq_price (>5s) prevents not_liquidatable reverts

# Oracle-confirmed bypass depth (BUG-CEX-BLOCK fix 2026-06-08).
# When Chainlink oracle is confirmed on-chain (ws_lead=0) and
# oracle_p / liq_price < this threshold, bypass the CEX (Binance) trigger gate
# in the scan_loop candidate filter. Prevents 30+ second delays when Binance
# bounces above liq_price while oracle is already confirmed below it.
# 0.999 = oracle must be 0.1%+ below liq_price to bypass — borderline positions
# (< 0.1%) still require CEX confirmation since they carry high revert risk.
# 2026-06-09: relaxed from 0.998 (0.2%) to 0.999 (0.1%) — at $1650 ETH a $0.01
# Binance tick was blocking candidates where oracle was confirmed $1.65–$3.30 below
# liq_price. Gate 11 (borderline on-chain verify) still guards the 0.1–0.2% zone.
ORACLE_CONFIRMED_BYPASS_DEPTH: float = 0.999

# Pre-build TX for positions approaching liq_price (pre-event presign window).
# Positions with HF in (HF_EXECUTION_THRESHOLD, PREDICTIVE_HF_THRESHOLD] are presigned
# so the hot path can fire without waiting for ECDSA (~8ms savings).
PREDICTIVE_HF_THRESHOLD: float  = 1.02
PREDICTIVE_TRIGGER_BUFFER: float = 0.001   # liq_price × (1 + buffer) = presign trigger price

# GATE 0 #1 (audit 2026-05-30): deep-liquidation escape hatch for TECHNICAL (not_liq)
# blacklist blocks. not_liquidatable reverts happen at the boundary (HF≈1.0: oracle race /
# cache drift). The 5-min/6h not_liq block set during that boundary "jitter" would otherwise
# silently skip the SAME position if it then crashes deep into liquidation (the most
# profitable window). When the ORACLE-CONFIRMED price puts HF safely below liq_price AND
# profit is meaningful, a not_liquidatable revert is implausible → allow one fire past the
# block. Never overrides structural (swap_oog/contract) blocks or fresh inclusion<0 evidence;
# bounded to one override per borrower per DEEP_LIQ_OVERRIDE_COOLDOWN_SEC (see execution_state).
DEEP_LIQ_OVERRIDE_RATIO        = 0.97   # oracle HF proxy (oracle_price/liq_price) must be < this (≥3% below)
DEEP_LIQ_OVERRIDE_MIN_PROFIT_USD = 50.0 # only override the block for liquidations worth at least this

# ── FIX-2.1 slow-sweeper (2026-06-10, аудит пролива 06-05) ───────────────────
# 73% рынка ($170k за окно аудита) взято конкурентами на Δ≥6 блоков ПОСЛЕ oracle
# update — у бота не было режима стрельбы по уже-ликвидируемым позициям: oracle-гейты
# (ws_lead_hard_block / oracle_price_unconfirmed / per-asset feed) блокировали их
# часами (кейс rETH: 4.5 минуты hf<1 без выстрела — у rETH нет собственного
# AnswerUpdated). Sweeper: если getUserAccountData подтвердил HF<1 (authoritative —
# ровно то, что проверяет Aave при liquidationCall) и HF<1 держится ≥2 блока —
# стреляем в обход oracle-гейтов. Экономические гейты (profit/dust/pool/Balancer/
# gate 9 stale liq_price) сохраняются.
SWEEPER_ENABLED: bool = True
SWEEPER_HF_MAX_AGE_SEC: float   = 15.0  # замер onchain_hf старше — не доверяем (attack_refresh цикл ≤10s)
SWEEPER_MIN_SUB1_AGE_SEC: float = 4.0   # HF<1 должен держаться ≥2 блока Base (2×2.0s, было 2×0.25s на Arbitrum)
# FIX-MONOTONIC-SWEEP (2026-06-15): same-asset пары (coll==debt) price-инвариантны →
# HF падает ТОЛЬКО начислением, строго монотонно, без отскоков. 2-блочный анти-фликер
# (SWEEPER_MIN_SUB1_AGE_SEC) для них избыточен и стоит ~2 блока опоздания против
# конкурента на tx_index=1. getUserAccountData = ground truth (та же проверка, что Aave),
# для монотонной позиции одного подтверждённого sub-1 достаточно → стреляем сразу.
SWEEPER_MONOTONIC_SUB1_AGE_SEC: float = 0.0  # same-asset: fire на первом confirmed sub-1

# ── Phase 3 — предиктивный arming по ставкам (FIX-PREDICTIVE-ARM, 2026-06-15) ──
# Рычаги 1+2 (seed-loop + monotonic sweeper) РЕАКТИВНЫ: ждут пока seed увидит
# onchain_hf<1, потом стреляют. Для чистого same-asset (coll==debt) HF price-
# инвариантен и падает гладко и ДЕТЕРМИНИРОВАННО только начислением, значит блок
# пересечения B вычислим заранее из ставок Aave: залог (aToken) растёт по
# currentLiquidityRate, variable-долг — по currentVariableBorrowRate. Проектор
# считает t_cross = (HF0-1)/(b - HF0·s) и за PREDICTIVE_ARM_IMMINENT_SEC до кросса
# форсирует seed-loop в fast-каданс (re-seed каждый ~блок) + пресайнит → onchain_hf<1
# ловится в блоке пересечения → monotonic sweeper стреляет в блок B, а не +1/+16с.
# Профит-гейт PREDICTIVE_ARM_MIN_PROFIT_USD: армим тільки accrual-самохеджі, чий
# профіт покриває мінімальний floor — дрібні не армим, це просто зайве навантаження.
# le-base Phase 6 cleanup (2026-08-11): раніше поріг був динамічний (KAIROS_BID_ETH ×
# eth_price) — Kairos EL на Base немає, поріг тепер завжди статичний floor нижче.
PREDICTIVE_ARM_ENABLED:        bool  = os.getenv("PREDICTIVE_ARM_ENABLED", "true").lower() == "true"
PREDICTIVE_ARM_MIN_PROFIT_USD: float = float(os.getenv("PREDICTIVE_ARM_MIN_PROFIT_USD", "3.0"))  # fallback static floor
PREDICTIVE_ARM_HF_WINDOW:      float = 1.03    # проектируем только near-boundary HF в (1.0, этого]
PREDICTIVE_RATE_REPOLL_SEC:    float = 45.0    # пере-полл getReserveData (utilization дрейф)
PREDICTIVE_ARM_HORIZON_SEC:    float = 600.0   # не армим крос дальше 10 мин (ставки уплывут)
# IMMINENT_SEC — окно взвода. Требование: оно должно вмещать НЕСКОЛЬКО пробуждений
# same_asset_seed_loop, иначе флаг imminent будет взведён и погашен между двумя его
# снами и hot-каданс не включится вообще. Инвариант, проверять при любой правке:
#   attack_window_refresh_worker._SAME_ASSET_SEED_SEC (4.0) < PREDICTIVE_ARM_IMMINENT_SEC
# le-base Phase 6 review (2026-08-11): 4.0 было арбитрумной калибровкой (16 блоков ×
# 0.25s); на Base те же 16 блоков × 2.0s → 32s, но столько лида не нужно — берём 12.0
# (6 блоков): ≥3 пробуждения seed-loop внутри окна при его каданс 4.0s.
PREDICTIVE_ARM_IMMINENT_SEC:   float = 12.0    # t_cross ближе этого → seed-loop hot-каданс + presign (6 блоков Base)
PREDICTIVE_ARM_LOOP_SEC:       float = 3.0     # каданс проектора (in-memory скан + редкий rate-poll)

# ── FIX-3.1 crash-mode bulk promotion (2026-06-10, аудит пролива 06-05) ──────
# 514 ликвидаций ($90k) на проливе 06-05 — позиции были в БД, но не в watchlist:
# admission scan шёл через borrowers_queue → hf_batch_worker (20 borrowers/aggregate3,
# общий cold-slot 2-3 req/s, конкуренция с deep scan/OBSERVATION) — дренаж ~1800/3min
# не успевал за обвалом. Crash-mode: падение актива ≥ CRASH_DROP_PCT_PER_MIN за
# скользящую минуту → admission-кандидаты этого collateral из БД проверяются
# НАПРЯМУЮ (Multicall3 по 50, мимо borrowers_queue/hf_batch) и при on-chain
# HF < HF_WATCHLIST_THRESHOLD немедленно промоутятся в watchlist + breakdown.
CRASH_PROMOTION_ENABLED: bool = True
CRASH_DROP_PCT_PER_MIN: float = 0.02   # триггер: −2% от пика последних 60s (аудит: «>2–3%/мин»)
CRASH_PROMOTION_COOL_SEC: float = 60.0 # повторный bulk-проход по активу не чаще раза в минуту
CRASH_PROMOTION_LIMIT: int = 2000      # cap кандидатов из БД за один проход (40 Multicall3-батчей)

# 2026-05-27: corr-pair borderline on-chain verification (gate 11).
# When corr_ratio_hf is in [CORR_BORDERLINE_RATIO_MIN, 1.0) — razor-thin — corr_ratio_liq
# drift (WETH heartbeat between breakdown and fire) + a same-block oracle race can flip the
# real on-chain HF to ≥1.0 → not_liquidatable revert (0xba48 weETH/WETH $36901, 2026-05-27;
# same pair as the $44k 2026-05-26 case). In this zone the sniper confirms real on-chain HF<1.0
# (getUserAccountData, reusing the gate-12 borderline machinery) BEFORE firing. Solidly-
# liquidatable corr fires (ratio_hf < this) keep the fast path unchanged. Set 0.0 to disable.
CORR_BORDERLINE_RATIO_MIN = 0.995

# FIX-2026-05-14-P1: debt-side oracle gate margin.
# Audit case study #8 (May 14 16:17, 0x55996aB2 WETH/WBTC): ratio=1.001008 PASSED the
# old gate (oracle_debt > debt_liq_price) but TX reverted not_liquidatable because
# on-chain Chainlink Oracle tx was included +186ms after our liquidation tx — Aave's
# view of the position was still the old price. 100% of not_liquidatable reverts had
# negative inclusion delta. Require 0.2% buffer above the boundary for debt-side fires.
DEBT_ORACLE_GATE_MARGIN = 1.002

# FIX-2026-05-14-P3: dynamic margin tiers based on WS-vs-onchain lead time.
# When oracle_tx_worker has just confirmed an on-chain round, WS lead is small and the
# base 1.002 buffer is enough. When the WS feed has run ahead of on-chain (the audit
# saw -863ms once), we need a wider margin to avoid firing into a state Aave doesn't
# yet see. Tiers come from the not_liquidatable revert table in the audit:
#   May 14 16:17 lead ~186ms → 1.003 would have blocked
#   May 4 10:06  lead ~ 65ms → 1.002 would have blocked
#   May 12 01:41 lead ~863ms → 1.008 blocks anything with <0.8% buffer
# When the lead signal is unavailable (oracle_tx_worker hasn't seen a round yet, e.g.
# in the first ~10s after boot), fall back to the static base.
DEBT_ORACLE_GATE_MARGIN_TIERS = (
    (100.0,  1.0015),  # WS within 100ms of on-chain — minimal lag → looser margin
    (400.0,  1.002),   # 100–400ms lead → standard
    (800.0,  1.004),   # 400–800ms lead → tighter
    (float("inf"), 1.008),  # >800ms — extreme lead, only fire on deep crossings
)

# Stage 15.2: Deep attack pre-check skip.
# When cached HF < this threshold, skip getUserAccountData() pre-check in execution_worker.
# Saves ~120ms (one RPC round-trip) with near-zero false-positive risk.
# 0.9999: fire fast for any position below liq_price; accept rare near-miss reverts
# (cheap on Arbitrum ~$0.05-0.10) rather than add latency that risks missing real liquidations.
DEEP_ATTACK_HF_THRESHOLD: float = 0.9999

# Stage 15.2: CEX price feed (Binance WebSocket).
# Publishes PRICE_UPDATE events 50-150ms before Chainlink oracle fires.
# hf_worker picks these up automatically — no changes to hot path logic.
CEX_PRICE_FEED_ENABLED: bool = True
CEX_PRICE_RATE_LIMIT_PCT: float = 0.15   # min % price change (0-100) to publish new event

# ─────────────────────────────────────────────
# Stage 17: Latency Optimizations
# ─────────────────────────────────────────────

# Pre-signed transactions: decision_worker signs txs for attack-mode borrowers
# with a nonce window (N, N+1) so execution_worker can skip ECDSA signing (~25ms saved).
# Disable only for debugging — no correctness risk (falls back to live signing on mismatch).
PRESIGN_ENABLED: bool = True

# Nonce window size: number of consecutive nonces to pre-sign per borrower.
# 2 = covers the race where another tx consumes nonce N before this borrower executes.
PRESIGN_NONCE_WINDOW: int = 2

# Base minimum effective gas price (protocol base-fee floor). Keep presign and live-sign
# paths aligned; otherwise presigned cache misses on low base gas due to gas drift.
# Verified on-chain 2026-08-05: eth_feeHistory over 300 blocks (~10 min) on mainnet.base.org
# — baseFeePerGas sat at a flat 0.005 gwei floor for 300/301 samples (one blip at
# 0.0050007). Was 0.020 gwei on Arbitrum (Audit#81 P0-2: все конкуренты на этом уровне) —
# Base's floor is lower and, unlike Arbitrum's, was directly observed rather than inferred
# from competitor behavior; re-verify if this ever proves unstable under real load.
BASE_MIN_GAS_PRICE_WEI: int = int(0.005e9)  # 0.005 gwei

# Fast-lane queue (execution_worker): non-blocking HF<1.0 queue inside execution_worker.
# Distinct from PRE_EVENT_FAST_LANE_ENABLED below, which gates sniper_loop's separate
# PRE_EVENT detection thread.
FAST_LANE_ENABLED: bool = False  # disabled — sniper_loop handles all single-position liq

# P2 #6 (2026-05-30): gate for decision_worker's opportunity_queue / bundle_queue producer.
# execution_worker is the ONLY consumer of both queues, and its main loop `continue`s before
# reading them (Audit27, FAST_LANE_ENABLED=False) → the queues are write-only. decision_worker
# was still building bundles and pushing unbundled opps into them every batch — dead CPU +
# unbounded opportunity_queue growth (OOM risk). Keep False while sniper_loop is the sole
# executor; flip to True only together with re-enabling the execution_worker queue consumer.
OPPORTUNITY_QUEUE_ENABLED: bool = False

# FIX-7 (2026-05-23): explicit gate for the sniper_loop PRE_EVENT fast lane thread
# (_run_pre_event_fast_lane). Previously this thread was hard-coded to always start
# regardless of FAST_LANE_ENABLED — that flag controls execution_worker's separate queue.
# Set to False to disable Phase 1/2/sentinel oracle-poll thread (e.g. for A/B testing
# whether main loop alone is sufficient).
PRE_EVENT_FAST_LANE_ENABLED: bool = True

# FIX-2 (2026-05-23): single execution path mode.
# True  → only sniper_loop main loop + Fast Lane Phase 1/2/sentinel.
#         Disables: PRE_EVENT_FIRE in main loop (path B), PREDICTIVE_PRE_EVENT (path C),
#         predictive_worker (path F).
# False → legacy multi-path behavior (5 parallel fire paths).
# Reason: multi-path overlap causes 2-4 fires per event on one borrower, sharing one nonce
# pool. PROLIV 2026-05-22 logs confirm 3+ parallel logs in same second. Phase 2 fast lane
# (FIX-PROLIV-2) already provides oracle-confirmed pre-event fires — paths B/C are dups
# without HTTP poll.
EXECUTION_PATHS_SIMPLIFIED: bool = True

# PRE_EVENT_FIRE fast lane (2026-06-03).
# True  → fires liquidation TX at T=0ms when the preconf feed detects an oracle update,
#         BEFORE on-chain oracle confirmation. Bypasses oracle gates (12/12b/15/16).
#         Requires: decoded oracle_pending_price + depth guard + CEX confirmation.
#         Independent of EXECUTION_PATHS_SIMPLIFIED (no multi-path duplication risk —
#         only activated from _run_pre_event_fast_lane, not the main scan_loop).
#         Timing (Arbitrum-era): T=0ms fire via Kairos EL → oracle lands T=631ms →
#         same block ordering. le-base Phase 6 cleanup (2026-08-11): Kairos EL has no
#         Base equivalent — this path is inert scaffolding pending a Base-native
#         redesign (candidate signal: Flashblocks), see core/execution_paths.py.
# False → Phase 2 only (receipt-confirmed, ~15ms after oracle landing).
PRE_EVENT_FIRE_FAST_LANE: bool = False  # 2026-06-10: disabled — predictive early-fire = 0/15 wins vs reactive 3/3 (oracle-race not_liquidatable). A/B reactive-only path.

# Depth guard for PRE_EVENT_FIRE_FAST_LANE.
# Only fire pre-event if oracle_pending_price / liq_price < this threshold.
# Used as floor guard in sniper_gates tiered logic (applies at liq_price_age ≥ 30s).
#
# 0.999 = require oracle pending price at least 0.1% below formula liq_price.
# Rationale (2026-06-04 cascade analysis):
#   attack_refresh liq_price ($1,707.2) / pending oracle ($1,705) = 0.9987 < 0.999 → fires.
#   True HF at $1,705 = 0.9988 < 1.0 → legitimately liquidatable, no revert risk.
#   Previous 0.995 required 0.5% below — cascade positions were only 0.13% below,
#   so floor blocked Phase 0 even though the fire was safe.
# Risk: marginally more reverts for positions right at liq_price formula boundary.
PRE_EVENT_FIRE_DEPTH_GUARD: float = 0.999

# Raw RPC sender: replaces web3.eth.send_raw_transaction() with direct HTTP POST,
# bypassing web3 middleware stack and JSON serialization overhead (~15-20ms saved).
RAW_RPC_SENDER_ENABLED: bool = True

# Timeout for raw RPC sender send_raw_transaction calls (seconds).
# 2000ms (prev): Alchemy seen at 556ms (Mar-18 session 59) and 979ms (Mar-18 session 60, ARB drop).
# Lowered to 1.0s: blocks main execution loop until first provider accepts. With WSS active (~50-120ms),
# timeout never reached. Falls back to HTTP only when WSS is down — 1.0s covers most Alchemy spikes
# and halves worst-case main loop blocking (was 2s → now 1s).
# Applies to both execution_worker and arb_executor.
RAW_RPC_SENDER_TIMEOUT_SEC: float = 1.0

BUNDLE_EXEC_TIMEOUT_SEC: float = 3.0

# ─────────────────────────────────────────────
# Liquidation economics
# ─────────────────────────────────────────────

CLOSE_FACTOR       = 0.5
FLASH_LOAN_FEE_RATE = 0.0009   # Aave v3: 0.09%

MIN_DEBT_USD  = 0.1        # без порога — берём все позиции включая dust (gas на Arbitrum дешёвый)
MAX_DEBT_USD  = 2_000_000  # кап debt_to_cover в profit_simulator (min(debt*0.5, MAX_DEBT_USD))
SKIP_DEBT_USD = 10_000_000  # conservative risk gate for non-corr whale positions (>$10M total debt)
# Note: with MAX_DEBT_USD=$2M all positions are technically coverable in one liquidationCall
# (compute_debt_to_cover_usd caps at $2M); SKIP_DEBT_USD is a risk gate, not a hard limit.
# Corr-pairs are exempt — their flash loan is always ≤ MAX_DEBT_USD regardless of total debt.
# Raised from 600k → 2M (2026-05-15): competitor 0xe0447142 covers $1.375M on WETH/USDT positions
# (borrower 0xed41a12ea8, $2.75M total debt) earning $66k/liq vs our $15k with 600k cap.
# WETH/USDC and WETH/USDT have deep enough liquidity to absorb $2M flash loan without slippage.

MIN_PROFIT_USD      = 0.0   # нет порога — на Arbitrum gas ~$0.05-0.20, micro-ликвидации тоже профитны
MIN_PGR             = 1.05  # profit > gas cost; Arbitrum FIFO — 1.05 достаточно

# ─────────────────────────────────────────────
# Kill switch
# ─────────────────────────────────────────────

# First live-run defaults (2026-08-14): deliberately conservative. A code-level
# failure on Base can consume dollars per included revert under a competitive tip;
# do not inherit the old coverage-mode tolerance. All three values remain
# environment-overridable after live receipts justify a wider budget.
MAX_CONSECUTIVE_REVERTS = int(os.getenv("MAX_CONSECUTIVE_REVERTS", "5"))
MAX_CONSECUTIVE_REVERTS_CASCADE_MULTIPLIER = int(
    os.getenv("MAX_CONSECUTIVE_REVERTS_CASCADE_MULTIPLIER", "1")
)
MAX_DAILY_LOSS_USD      = float(os.getenv("MAX_DAILY_LOSS_USD", "50"))
MIN_AVG_PGR             = 0.0   # было 3.0; ОТКЛЮЧЕНО — пыль тянет PGR к 1.0, иначе пауза 45 мин
# Readiness №4 (2026-08-14): ОТДЕЛЬНЫЙ потолок на race-loss (реверты not_liquidatable/
# competitor — проигранные гонки). FIX-2.5 исключил их из MAX_DAILY_LOSS_USD осознанно и
# правильно — ДЛЯ ARBITRUM, где такой реверт стоил ≈$0.05 и был ценой участия. Под C1
# ставка привязана к призу: на ликвидации за $1 400 tip ≈37 gwei, и реверт, дошедший до
# MORPHO.liquidate (флеш уже взят), сжигает 200–400k газа по той же ставке — $30–60 за
# гонку. Двадцать проигранных гонок в волатильный час = $600–1 200, при этом не срабатывал
# бы НИ ОДИН триггер: технический лосс их не видит, а consecutive-счётчик после D1 их не
# считает. Смысл FIX-2.5 сохранён (гонки не глушат бот при разумных потерях), но потолок
# теперь есть. 0/отрицательное = выключено (прежнее поведение: только лог раз в 30 мин).
MAX_DAILY_RACE_LOSS_USD = float(os.getenv("MAX_DAILY_RACE_LOSS_USD", "50"))
# HOT P1 #2: daily_loss/avg_PGR breaches now trigger a long SOFT pause (auto-resume)
# instead of a permanent KILL_EVENT. Permanent hard stop is reserved for manual /stop_engine.
KILL_SWITCH_SOFT_PAUSE_MIN = 45.0  # minutes — long enough for the rolling 24h loss window to age out
# KS-MW (23.10.2026): у Moonwell свой kill switch. 22.10 20:59 залп пыли Moonwell (14 × MoonwellSkipped(4)
# deadline passed) дал «14 consecutive reverts» → SOFT PAUSE 5 мин всего движка, Morpho тоже стоял.
# 1 = серия ревертов / технический лосс / гонки считаются по executions.path раздельно: path=protocol_moonwell
# ставит паузу только Moonwell (MW_PAUSED_UNTIL), прочие пути — только себе (EXEC_PAUSED_UNTIL); ручные
# /pause и /resume — на оба. 0 = как было (один счётчик и одна пауза на всё).
KILL_SWITCH_SPLIT_MW: bool = os.getenv("KILL_SWITCH_SPLIT_MW", "1").lower() in ("1", "true", "yes")
# Пороги Moonwell; по умолчанию — те же, что у основного движка.
MOONWELL_MAX_CONSECUTIVE_REVERTS: int = int(
    os.getenv("MOONWELL_MAX_CONSECUTIVE_REVERTS", str(MAX_CONSECUTIVE_REVERTS)))
MOONWELL_MAX_DAILY_LOSS_USD: float = float(
    os.getenv("MOONWELL_MAX_DAILY_LOSS_USD", str(MAX_DAILY_LOSS_USD)))
MOONWELL_MAX_DAILY_RACE_LOSS_USD: float = float(
    os.getenv("MOONWELL_MAX_DAILY_RACE_LOSS_USD", str(MAX_DAILY_RACE_LOSS_USD)))
# MKS (06.11): гонки Moonwell — пауза только по ЧИСТОМУ убытку за сутки (проигрыши − выигрыш взятых), как VTB у VT6:
# в пролив пара проигранных гонок не должна глушить путь, пока он же приносит. 0 — как было (валовый проигрыш).
MOONWELL_KS_NET: bool = os.getenv("MOONWELL_KS_NET", "1").lower() in ("1", "true", "yes")
# MKP (16.11, ревью пролива 14–15.11 §4.3): стоп гонок Moonwell $5 сработал дважды на пике (20:54, 21:10) — отменены
# 2 выстрела и 356 постановок MVT при дне ≈$0.85k. Порог = max(MOONWELL_MAX_DAILY_RACE_LOSS_USD, FRAC × чистый выигрыш
# всех путей за 24 ч). 0 — как было (фиксированный порог).
MOONWELL_RACE_LOSS_PROFIT_FRAC: float = float(os.getenv("MOONWELL_RACE_LOSS_PROFIT_FRAC", "0.1"))
# KS-RACE (23.10.2026): пауза по потерям выставлялась заново на каждой проверке (раз в 10 с: +45 мин и TG),
# а лосс — скользящие 24 ч → $5 проигранных гонок в крах = ~сутки простоя и алерт каждые 10 с.
# 1 = пока пауза идёт, триггеры потерь не перепроверяются; гонки считаются с конца прошлой паузы по гонкам
# («$X проиграли → перерыв → снова $X»), пауза по гонкам — KILL_SWITCH_RACE_PAUSE_MIN. 0 = как было.
KILL_SWITCH_LOSS_FIX: bool = os.getenv("KILL_SWITCH_LOSS_FIX", "1").lower() in ("1", "true", "yes")
KILL_SWITCH_RACE_PAUSE_MIN: float = float(
    os.getenv("KILL_SWITCH_RACE_PAUSE_MIN", str(KILL_SWITCH_SOFT_PAUSE_MIN)))

# ─────────────────────────────────────────────
# Gas
# ─────────────────────────────────────────────

GAS_LIMIT_LIQUIDATION  = 1_200_000  # multi-hop + flashloan может требовать 900k–1.1M gas
GAS_MULTIPLIER_NORMAL  = 1.0    # Base FIFO-подобный mempool через sequencer: gas не даёт приоритета, важна latency
GAS_MULTIPLIER_ATTACK  = 1.02   # минимальный overhead — конкуренты все у минимума (см. BASE_MIN_GAS_PRICE_WEI)
# FIX-1.8 (2026-06-10, Arbitrum): headroom над кэшированным gas price ТОЛЬКО при подписи TX
# (gas_cache.get_fire_gas_price_wei). Arbitrum Nitro списывает actual base fee —
# превышение gasPrice бесплатно. Кэш (base×1.15, poll 5s) на спайке base fee
# отставал → 23 отказа sequencer "max fee per gas less than block base fee"
# в пик дампа 06-05 14:04–14:06. На ОЦЕНКУ затрат (profit/dust) не влияет.
#
# FIX-S5c (2026-06-15, Arbitrum): пропорционального headroom (×1.30 ≈ base×1.52) мало при
# вертикальном спайке >52% за <5s — presigned TX (живёт до 25s) отлетает. Т.к. на
# Arbitrum превышение gasPrice бесплатно (платим actual base fee), задирали ПОТОЛОК
# подписи, а НЕ пере-подписывали на хот-пути.
#
# ⚠️ ВАЖНО (2026-08-05, Phase 5): "overpay бесплатен" — это Arbitrum Nitro-специфика, а
# НЕ общее свойство EIP-1559. Движок шлёт transaction type 0 (legacy, поле "gasPrice",
# см. workers/decision_worker.py) — под EIP-1559 (Base — стандартный OP-stack, БЕЗ
# Nitro-квирка) legacy-tx конвертируется в GasFeeCap=GasTipCap=gasPrice, и сумма к оплате
# = min(gasPrice, baseFee + (gasPrice-baseFee)) = gasPrice целиком, а НЕ actual base fee.
# То есть на Base headroom/floor/cap ниже — это РЕАЛЬНЫЕ деньги на каждой tx, не
# бесплатная страховка. GAS_FIRE_FLOOR_WEI ниже пересчитан пропорционально
# BASE_MIN_GAS_PRICE_WEI (та же кратность 25×/150×, что была на Arbitrum к 0.02 gwei),
# чтобы не оверпeйить в 100 раз по умолчанию, но сама модель (large floor/cap вместо
# tight proportional headroom) рассчитана на "overpay free" мир и заслуживает
# отдельного пересмотра — либо снизить headroom/floor/cap ещё сильнее под реально
# наблюдаемую (2026-08-05: eth_feeHistory 300 блоков — плоский пол 0.005 gwei, почти
# нулевая волатильность) стабильность base fee на Base, либо перейти на EIP-1559
# typed (type 2) tx, где maxFeePerGas можно снова безопасно задирать без реального
# оverpay (платится только baseFee+priorityFee). Ни то ни другое не сделано в этой
# сессии — это код-архитектурное решение, не просто константа, см. план Phase 5/6.
GAS_FIRE_HEADROOM      = 2.0
GAS_FIRE_FLOOR_WEI     = int(0.125e9)  # 0.125 gwei = 25× BASE_MIN_GAS_PRICE_WEI (пропорция с Arbitrum)
GAS_FIRE_MAX_WEI       = int(0.75e9)   # 0.75 gwei = 150× BASE_MIN_GAS_PRICE_WEI (пропорция с Arbitrum)

# ── EIP-1559 (type-2) fire fees — fixplan C1, 2026-08-14 ─────────────────────────
# Модель "gas не даёт приоритета, важна latency" (комментарий у GAS_MULTIPLIER_NORMAL
# выше) — это ПЕРЕНОС С ARBITRUM и на Base он неверен. Base = op-geth: блок/флешблок
# собирается стандартным TransactionsByPriceAndNonce, то есть ВНУТРИ окна порядок по
# priority fee. Latency решает, попали ли мы в 200ms-флешблок; при равном попадании
# выигрывает тот, кто платит больше. Legacy type-0 tx (gasPrice) на Base списывается
# ЦЕЛИКОМ (см. предупреждение выше), поэтому поднять ставку там = платить полную
# сумму на каждой tx. Type-2 снимает эту дилемму: платим baseFee + tip, а maxFeePerGas
# — только потолок, переплаты нет. Отсюда: газ-путь файра переведён на type-2, ставка
# tip привязана к ОЖИДАЕМОЙ ПРИБЫЛИ этого файра (дешёвая пыль остаётся дешёвой,
# за $10k ликвидацию мы готовы отдать заметный tip, а не $2.5 потолка legacy-модели).
GAS_TX_TYPE_2: bool    = os.getenv("GAS_TX_TYPE_2", "1") == "1"
# maxFeePerGas = baseFee×headroom + tip. Headroom щедрый намеренно: под type-2 он не
# стоит ничего (незанятая часть не списывается), но переживает вертикальный спайк
# baseFee между подписью и включением — тот самый сценарий, который на Arbitrum
# закрывали задранным floor'ом (FIX-S5c).
GAS_BASEFEE_HEADROOM:  float = 3.0
# Доля est_profit, которую мы готовы отдать в priority fee. Прибыль оценивается ДО
# tip'а (morpho_adapter.estimate_net_profit_usd считает газ по baseFee), так что этот
# процент — прямой вычет из чистой прибыли: 0.15 → на руках остаётся ≥85%.
GAS_TIP_PROFIT_PCT:    float = 0.15
# Пол: чуть выше нуля, чтобы не оказаться в самом хвосте очереди на пустом блоке.
GAS_TIP_FLOOR_WEI:     int   = int(0.002e9)   # 0.002 gwei
# Абсолютный потолок tip'а НА ЕДИНИЦУ ГАЗА — страховка от КРИВОЙ оценки прибыли
# (или кривой цены ETH), а не инструмент конкуренции.
# 🔴 Пересмотрен 2026-09-15. Прежнее значение 50 gwei ставилось как «перекрывает
# наблюдаемый диапазон конкурентов (5–50 gwei)»; замер блока 51347154 эту посылку
# опроверг: победитель отдал **158.551360 gwei** и взял idx 1 с премией $2 445.63.
# С капом 50 gwei снятие мягкого капа (GAS_TIP_RACE_UNCAPPED) не доводит дела до конца —
# на крупном призе мы упирались бы в него и структурно уступали ровно те сделки, ради
# которых всё и делается: бюджет 15% от $2 445.63 при 232k газа = ~652 gwei, то есть
# потолок резал нас в 13 раз. 300 gwei ≈ 1.9× наблюдаемого победителя.
# Реальным ограничителем на тонком операторе остаётся clamp_fee_to_balance (счётчик
# `fee_clamp` в heartbeat) — и это правильный сигнал: он показывает недофинансирование
# кошельков, а не молча срезает ставку потолком.
# BAL (07.11, решение владельца): gwei-потолки ставок — АВАРИЙНЫЕ (3000 gwei), не рабочие. Рабочий предел — доля
# приза (путь 1 / V6 / MVT — 35%, пути 4–6 и Moonwell — GAS_TIP_PROFIT_PCT) и баланс полосы: gasLimit × maxFee ≤ 95%
# (VT — V6_VT_BALANCE_USE) и проигрыш ≤ 10% (BL) — растут с капиталом сами. Было 300 / V6 25 / MW_VT 25 / одиночные 150:
# полоса V6 0.25 ETH резалась бы на 25 gwei при пределе баланса ≈94. Взятие страхуют GF/MPB (премия ≥ 1.2 × газа).
GAS_TIP_MAX_WEI:       int   = int(float(os.getenv("GAS_TIP_MAX_GWEI", "3000")) * 1e9)
# ── G5 (пролив 2026-09-02): мягкий кап tip'а ──────────────────────────────────────
# Комментарий выше («ВНУТРИ окна порядок по priority fee») — гипотеза, и первый же
# боевой замер её не подтвердил. 02.09, блок 50774917:
#     наша     0.2205 gwei → idx 1103 → revert
#     победитель 0.0029 gwei → idx  171 → success
#     Atlas    0.0057 gwei → idx 1650 (блоком раньше) → success
# Мы заплатили в 76 раз больше и встали на 900 позиций НИЖЕ. Порядок определяется
# приходом на секвенсер, а не ставкой; при этом завышенный tip через резерв
# `gasLimit × maxFeePerGas` упирает потолок сделки на тонком кошельке (та же минута:
# tx на $29.68 не подписалась). Кап 0.05 gwei — ~17× победителя и ~9× Atlas, то есть
# запас на случай, если приоритет всё же где-то играет, без разгона на порядки.
# 0 = кап выключен (поведение до фикса).
GAS_TIP_SOFT_CAP_WEI:  int   = int(float(os.getenv("GAS_TIP_SOFT_CAP_GWEI", "0.05")) * 1e9)
# ── H2-3 (разбор 2026-09-15): кап снимается в ЧЕСТНОЙ гонке ──────────────────────
# 🔴 РЕВИЗИЯ G5. Замер выше сравнивал транзакции из РАЗНЫХ батчей и поэтому видел
# только половину правила. Блок Base собирается батчами, и:
#     • в какой батч ты попал   — определяет время прихода на секвенсер (это G5 верно);
#     • место ВНУТРИ батча      — определяет tip целиком (этого G5 не увидел).
# Замер 2026-09-15, блок 51347154 (apply по cutoff, Atlas в нём не участвовал вовсе —
# ни одного SecondaryRoundIdUpdated; цена применилась по времени):
#     0x759915f8  tip 158.551360 gwei → idx    1 (1-я в батче)  премия $2 445.63
#     0xc4bfb65f  tip   0.001880 gwei → idx   57                премия   $126.17
#     0x0A3Ef826  tip   0.001500 gwei → idx   87                премия     $1.89
#     0xAF1674eF  tip   0.001000 gwei → idx 1588                премия     $1.71
# Победитель отдал ~$115 tip'а за $2 445 (4.7% приза) и взял блок с первой позиции.
# Наш кап 0.05 gwei — в 3 171 раз ниже его ставки: с ним первым не стать никогда.
# Поэтому в гонке БЕЗ зависимости от чужой транзакции кап не применяется, а ставку
# ограничивают процентный бюджет (GAS_TIP_PROFIT_PCT), GAS_TIP_MAX_WEI и баланс.
GAS_TIP_RACE_UNCAPPED: bool = os.getenv("GAS_TIP_RACE_UNCAPPED", "1").lower() \
                              in ("1", "true", "yes")
# Обратная сторона той же монеты: когда наша посылка ДЕРЖИТСЯ на чужой транзакции
# (разлок SVR внутри tx Atlas), высокий tip ставит нас ВПЕРЁД неё и убивает сделку —
# ровно это случилось 15.09 в блоке 51346909 (наши 0.05 gwei → idx 180, Atlas
# 0.009666 gwei → idx 182, реверт `position is healthy`). В таком файре ставка
# обязана быть НИЖЕ ставки той транзакции; доля — этот коэффициент.
GAS_TIP_DEPENDENT_FRACTION: float = float(os.getenv("GAS_TIP_DEPENDENT_FRACTION", "0.9"))
# ── H2-5 (2026-09-15): делитель бюджета ≠ потолок газа транзакции ────────────────
# Место в батче покупает ставка ЗА ЕДИНИЦУ ГАЗА, а платим мы `tip × gas_used`.
# До этой правки бюджет делился на MORPHO_GAS_LIMIT (1.4M) — потолок, взятый с запасом
# под OOG, а не ожидаемый расход. Наблюдения: успешные ликвидации конкурентов 681k–733k
# газа (на них же стоит DUST_FILTER_GAS_LIMIT), наш revert-путь 15.09 — ~225k. То есть
# ставку мы назначали так, будто сожжём 1.4M, а сжигали вдвое меньше: фактическая
# выплата выходила ≈7.5% приза вместо объявленных GAS_TIP_PROFIT_PCT=15%, и ровно во
# столько же раз мы недобирали позицию в батче. На призе $2 445 это 108 gwei вместо 190
# при победителе 158.55 gwei — разница между idx 1 и хвостом.
# Теперь бюджет делится на ОЖИДАЕМЫЙ расход, а gas_limit остаётся страховкой от OOG.
# ⚠️ Резерв под транзакцию (`gas_limit × maxFeePerGas`) при этом растёт в
# gas_limit/GAS_TIP_EXPECTED_GAS раз — это капитал на кошельке, а не расход; на тонком
# операторе разницу срежет clamp_fee_to_balance (счётчик `fee_clamp` в heartbeat).
# 0 = выключено (делим на gas_limit, поведение до правки).
GAS_TIP_EXPECTED_GAS: int = int(os.getenv("GAS_TIP_EXPECTED_GAS", "800000"))
# Доля баланса оператора, которую разрешено зарезервировать под ОДНУ транзакцию
# (clamp_fee_to_balance). <1.0 оставляет место следующему файру в той же секунде.
GAS_BALANCE_RESERVE_PCT: float = float(os.getenv("GAS_BALANCE_RESERVE_PCT", "0.95"))

# I-1 (2026-05-19): on-chain deadline for liquidation TX.
# calldata_encoder passes int(time.time()) + TX_DEADLINE_SEC at decision time.
# deadline=0 in contract = no check; any other value = hard expiry.
# 30s > OPPORTUNITY_TTL_SEC(10s) + execution latency — safe buffer for retries.
TX_DEADLINE_SEC: int = 30

# ─────────────────────────────────────────────
# Scanner / batching
# ─────────────────────────────────────────────

EVENT_SCAN_CHUNK        = 2000  # Max blocks per getLogs call. In steady-state aave_event_listener
                                # scans only ~120 new blocks per 30s poll — this cap only kicks in
                                # after downtime (catchup mode).
PRICE_POLL_INTERVAL     = 30    # HTTP fallback: 30s (WS primary; HTTP только backup при потере WS)

# Opportunity TTL: skip opportunities sitting in execution queue longer than this.
# After 10s, price/HF may have changed enough that the opportunity data is stale.
OPPORTUNITY_TTL_SEC = 10

# Max time an opportunity may wait in the execution queue before being dropped.
# During burst events (many HF_CROSS simultaneously), opportunities pile up serially.
# Without this, position #5 waits 5×500ms=2500ms before execution — guaranteed stale.
# 2s gives room for normal single-position flow (~800ms total) while dropping burst backlog.
# Example: Mar 18 squeeze → queue=6257ms, position executed 8.7s after detection → NOT_LIQUIDATABLE.
EXECUTION_QUEUE_MAX_WAIT_SEC: float = 2.0

# Max age of an HF_CROSS event before hf_cross_worker drops it.
# During burst (10+ simultaneous HF_CROSS), the worker serializes events.
# Events older than 1s are already stale — competitor likely executed first.
HF_CROSS_EVENT_TTL_SEC: float = 1.0

# Max age of an HF_BATCH event before decision_worker drops it.
# During rapid price moves, many batch events pile up (one per price tick).
# Processing event #20 at T+3.5s creates stale opportunities → NOT_LIQUIDATABLE reverts.
DECISION_BATCH_EVENT_TTL_SEC: float = 1.0

# FIX-2026-05-14-P1: separate TTL for LST collaterals (rETH/weETH/wstETH/cbETH/rsETH/ezETH).
# LST batches are driven by on-chain ratio updates (15s cadence) and historically sit in the
# decision queue at age=2000–4000ms (audit 2026-05-14 §4) — well past the 1s base TTL — so they
# get dropped on every refresh and we miss LST liquidations. Their ratio moves are slow, so a
# stale-by-a-few-seconds batch is still actionable. Bump TTL to 5s for LST only.
DECISION_BATCH_LST_TTL_SEC: float = 10.0
LST_COLLATERAL_SYMBOLS = ("wstETH", "rETH", "weETH", "rsETH", "cbETH", "ezETH")

# P2 #22 (2026-05-30): single source of truth for the LST composite asset ↔ Chainlink ratio
# feed mapping. Previously duplicated in 4 places (price_worker ×2, the feed decoder,
# oracle_tx_worker) — adding a 4th LST meant editing all of them, and missing one desynced
# the pre-event/confirm path (e.g. the feed marks pending but oracle_tx never confirms the
# round → gate 16 ws_lead BLOCKED forever for that LST). Edit here only.
LST_ASSET_TO_RATIO_FEED: dict[str, str] = {
    "wstETH": "wstETH_ETH",
    "rETH":   "rETH_ETH",
    "weETH":  "weETH_ETH",
}
# Reverse: ratio feed name → composite asset name.
LST_FEED_TO_ASSET: dict[str, str] = {v: k for k, v in LST_ASSET_TO_RATIO_FEED.items()}

# D12-1 fix (2026-05-29): Aave reserves the engine KNOWS about but deliberately does
# NOT route (non-liquidatable / out-of-scope). Excluded from the new-reserve detector
# (debt_burn_scanner._check_new_reserves) so they don't re-fire "manual routing needed"
# every day. ezETH: Aave "Capped" oracle (LiqThresh=0.1% → no Aave liquidations) — see
# COLLATERAL_WHITELIST note below; intentionally absent from COLLATERAL_BY_SYMBOL.
# Add EURS/MAI/USD₮0/... here to silence once an operator decides they stay out of routing.
# EURS (Stasis EUR): FROZEN, ~$6k долга / $12k залога — нишевый, сворачивается → не роутим.
# MAI (miMatic): FROZEN, ~$13 долга, LT=1% — мёртвый, не роутим.
# (проверено scripts/check_new_reserve.py 2026-05-29). USD₮0 — наоборот, интегрируем (live, $44M долга).
RESERVE_DISCOVERY_IGNORE = {"ezETH", "EURS", "MAI"}

# ─────────────────────────────────────────────
# Scoring cold start
# ─────────────────────────────────────────────

# ─────────────────────────────────────────────
# Scoring cold start
# ─────────────────────────────────────────────

MIN_SAMPLES_FOR_STATS       = 10
COLD_START_COMPETITION_SCORE = 60
COLD_START_REVERT_SCORE      = 80

# ─────────────────────────────────────────────
# Chainlink feeds (Base)
# ─────────────────────────────────────────────
# Verified on-chain 2026-08-05 via Aave's own PriceOracle.getSourceOfAsset(reserve) for
# every reserve in Pool.getReservesList() (15 reserves) — same principle as the Arbitrum
# table (read the same proxy Aave uses so oracle_price_cache matches Aave's HF check), but
# re-derived for Base's actual reserve set, which is a DIFFERENT asset list from Arbitrum
# (no ARB/LINK/GMX; adds cbETH/USDbC/ezETH/wrsETH/LBTC/EURC/syrupUSDC).
#
# IMPORTANT difference from the old Arbitrum table: on Arbitrum, wstETH/rETH/weETH were
# raw ratio feeds (wstETH/ETH etc., 18 decimals) requiring composition with WETH/USD in
# price_worker.py (hence the "_ETH" suffix keys and special-cased symbols at
# workers/price_worker.py ~836-1178). On Base, every one of these feeds — confirmed via
# decimals()/description() on each address below — is an Aave "Capped" oracle that already
# outputs a DIRECT USD price at 8 decimals (e.g. "Capped wstETH / stETH(ETH) / USD"), same
# VALUE shape as a plain Chainlink USD feed. So NONE of the Base LST/LRT symbols use the "_ETH"
# suffix — they go through price_worker.py's normal direct-read path, not the ratio-composite
# one. Do not add "_ETH" keys here without re-checking a feed's description()/decimals first.
#
# CORRECTION (2026-08-12, le-base dry-run finding): "same shape" above was only checked for
# decimals()/description() — NOT the actual read interface. Raw eth_getCode selector scan
# shows these Aave Price-Cap-Adapter contracts implement ONLY the legacy AggregatorInterface
# (latestAnswer()+decimals()) — no latestRoundData()/latestTimestamp()/latestRound() at all.
# latestRoundData() reverts unconditionally on every address in CHAINLINK_LATEST_ANSWER_ONLY
# below; they have no roundId/updatedAt concept because the adapter recomputes live on every
# call (no stored round). Confirmed for 8/12 feeds; the plain Chainlink proxies (WETH/cbBTC/
# AAVE) and true composite feeds still support latestRoundData() normally.
CHAINLINK_LATEST_ANSWER_ONLY: frozenset[str] = frozenset({
    # cbETH убран 13.10 (BR19a): его фид теперь обычный прокси CBETH/USD с latestRoundData().
    "wstETH", "weETH", "ezETH", "wrsETH", "LBTC", "EURC", "syrupUSDC",
})
#
# Stablecoins (USDC, USDbC, GHO) are intentionally NOT here, matching the Arbitrum table's
# convention — config.STABLECOINS prices them flat at $1.00 everywhere in the engine
# (grep STABLECOINS), so a real feed for them would never actually be read.
# ── P1 (разбор пролива 2026-08-28): фиды ПЕРИМЕТРА, а не фиды Aave ────────────────
# Этот словарь решает три вещи сразу: (1) что поллит HTTP/WS ценовой контур,
# (2) какие агрегаторы резолвит `oracle_tx_worker` в `feed_map` (→ set_onchain_round_seen),
# (3) за какими адресами следит preconf-вотч (services/chainlink_aggregators.resolve_
# aggregators читает ЭТОТ ЖЕ словарь). То есть символ, которого здесь нет, не имеет
# preconf-форы (~2с) в принципе.
#
# 28.08 это стоило $2 361.57: рынок cbADA/USDC ($1.84M долга) оценивается Chainlink
# **ADA / USD** `0x34cD971a…`, позиция `0xDF9aF3Cd` стала ликвидируемой РОВНО в блоке
# transmit'а, и конкурент, который видел transmit заранее, забрал её в том же блоке.
# У нас ADA/USD не было ни в одном из трёх путей — цена cbADA бралась только из
# DEX-спота (поллинг 30с), чего хватает вести позицию и не хватает выиграть момент.
#
# Адреса ниже добыты ончейн 2026-08-28 (scripts/fixes_2026-08-28/resolve_perimeter_feeds.py,
# бесплатные публичные RPC): blue-api → все 314 рынков Base → `BASE_FEED_1` оракула рынка →
# `description()` самого фида. Не из документации и не по памяти.
#
# 🔴 WETH/cbBTC/tBTC ПЕРЕПОДПИСАНЫ 2026-08-28 с адаптеров Aave на те прокси, которые
# читают САМИ рынки Morpho. Это два РАЗНЫХ инстанса фида, не одно и то же:
#     ETH/USD  Aave 0x9dA00D23 (aggregator 0xD772F6D9)  vs  Morpho 0x71041ddd (0x05c84a58)
#     BTC/USD  Aave 0x3A932b28 (aggregator 0x13723399)  vs  Morpho 0x64c91199 (0xe5ec87a3)
# — у них свои раунды и свои моменты transmit'а (замер 28.08: $2431.31 age 98s против
# $2429.69 age 140s). Пока `SUPPORTED_PROTOCOLS = ["morpho"]`, следить надо за тем фидом,
# который двигает НАШ рынок; watching Aave-адаптер = смотреть на соседний светофор.
# ⚠️ При возврате Aave в SUPPORTED_PROTOCOLS вернуть Aave-адреса (они в комментариях выше)
# или развести фиды по протоколам — HF Aave обязан считаться по оракулу Aave.
CHAINLINK_FEEDS = {
    "WETH":      "0x71041dddad3595F9CEd3DcCFBe3D1F4b0a16Bb70",  # ETH/USD — фид рынков Morpho (Aave-адаптер был 0x9dA00D23465282005DB222a441a663eE7B9dfCc8)
    # 🔴 BR19a (13.10): CBETH/USD — фид рынка cbETH/USDC 0x0ca10126… ($14.3M), обычный OCR2 (не SVR,
    # Atlas не участвует; агрегатор 0x71E021bc). Был Aave-адаптер Capped cbETH/ETH/USD 0xB6E9fbba… —
    # без aggregator() → ни preconf-вотча, ни oracle_tx: transmit'ы рынка были не видны, конкуренты
    # бэкранили их в том же блоке ($24.6k не-Atlas за 30 дн, ночь 13.10 — 0x2b68 idx 1003→1005).
    "cbETH":     "0xd7818272B9e248357d13057AAb0B417aF31E817d",  # CBETH / USD — фид рынков Morpho
    "wstETH":    "0x1AFC5010Fb182B6e62D6a3B522F09F644Fb62EfD",  # Capped wstETH/stETH(ETH)/USD → direct USD
    "weETH":     "0x0A0fFc2952B682eb36cde5Bdb03169C2c5F5305c",  # Capped weETH/eETH(ETH)/USD → direct USD
    "cbBTC":     "0x64c911996D3c6aC71f9b455B1E8E7266BcbD848F",  # BTC/USD — фид рынков Morpho, включая cbBTC/USDC ($1.34B долга) (Aave-адаптер был 0x3A932b286715abc4A86a4ACAF68A6cdD89E0d446)
    "ezETH":     "0x0B472c80cAf27B3238Ae6cF0f13a362D2522bf6d",  # Capped ezETH/ETH/USD → direct USD
    "wrsETH":    "0x87445df51b4A2E5BbD2F0F8564C5bfe65cC3dB61",  # Capped rsETH/ETH/USD → direct USD (reserve FROZEN, see COLLATERAL_WHITELIST)
    "LBTC":      "0x7a52aEb0461Ff4De29D5849A9E9885ca4E0d62D0",  # Capped LBTC/BTC/USD → direct USD
    "EURC":      "0x8438ee84b847FA4e462d906bbdf4B11341434d13",  # Capped EURC/USD — EUR-pegged, NOT $1, do not add to STABLECOINS
    "AAVE":      "0xAAEbc0287EC3BF3fe56fCA1E4bcC793b219De551",  # AAVE/USD
    "tBTC":      "0x64c911996D3c6aC71f9b455B1E8E7266BcbD848F",  # same BTC/USD feed as cbBTC
    "syrupUSDC": "0x5e9eCce4aCBBc8172A40f7b8A7c086A4bb5CDeac",  # Capped SyrupUSDC/USDC/USD — yield-bearing, NOT flat $1
    # ── периметр P2 (cbADA/cbDOGE/cbXRP/SOL), подписан 2026-08-28 ────────────────────
    # Обычные Chainlink-прокси: latestRoundData() работает (проверено), поэтому НЕ в
    # CHAINLINK_LATEST_ANSWER_ONLY. Цена этих символов до сегодня бралась ТОЛЬКО из
    # DEX_SPOT_PRICE_FEEDS — теперь Chainlink основной, DEX-спот фолбэк (см. там же).
    "cbADA":     "0x34cD971a092d5411bD69C10a5F0A7EEF72C69041",  # ADA / USD  — рынок cbADA/USDC 0xd7520ad1… ($1.84M), тот самый промах 28.08
    "cbDOGE":    "0x8422f3d3CAFf15Ca682939310d6A5e619AE08e57",  # DOGE / USD — рынок cbDOGE/USDC 0x73527ddd… ($2.21M)
    "cbXRP":     "0x9f0C1dD78C4CBdF5b9cf923a549A201EdC676D34",  # XRP / USD  — рынок cbXRP/USDC 0xd4a903dc… ($42.8M)
    "SOL":       "0x975043adBb80fc32276CbF9Bbcfd4A601a12462D",  # SOL / USD  — рынок SOL/USDC 0x7dc02ff6… ($4.50M)
    # НЕ добавлены, проверено ончейн 2026-08-28 — у их рынков НЕТ Chainlink BASE_FEED_1
    # (idToMarketParams→oracle→BASE_FEED_1 ревертит 'no data', т.е. оракул не
    # MorphoChainlinkOracleV2-совместимый):
    #   • KTA   — рынок KTA/USDC 0x6b526941… ($2.7k), оракул 0x550eFC70…
    #   • USDe  — рынок USDe/USDC 0x54cf9be5… ($298M), оракул 0xF4b17C79… (exchange-rate,
    #             не USD-фид; USDe и так пег-актив, DEX-спота достаточно)
    # Для них DEX_SPOT_PRICE_FEEDS остаётся ЕДИНСТВЕННЫМ источником — preconf-форы у них
    # не будет, пока не разберём формат их оракулов отдельно.
}

# ─────────────────────────────────────────────
# Collateral whitelist (Base token addresses)
# address → {symbol, liq_threshold, liq_bonus, decimals}
# ─────────────────────────────────────────────
# Rebuilt from scratch 2026-08-05 (Phase 5) directly from Aave v3 Base on-chain state — NOT
# a port of the Arbitrum table (the two chains have almost no reserve overlap: Base has no
# ARB/LINK/GMX/rsETH/DAI/USDT/USDC.e reserves at all; adds cbETH/USDbC/ezETH/wrsETH/LBTC/
# EURC/syrupUSDC that don't exist on Arbitrum's Aave market). Source: Pool.getReservesList()
# → AAVE_DATA_PROVIDER.getReserveConfigurationData(asset) per reserve (15/15 covered, no
# manual guessing). liq_bonus = liquidationBonus/10000 - 1 (e.g. 10500 → 5%).
COLLATERAL_WHITELIST = {
    "0x4200000000000000000000000000000000000006": {
        "symbol": "WETH", "liq_threshold": 0.83, "liq_bonus": 0.05, "decimals": 18,
    },
    "0x2Ae3F1Ec7F1F5012CFEab0185bfc7aa3cf0DEc22": {
        "symbol": "cbETH", "liq_threshold": 0.79, "liq_bonus": 0.075, "decimals": 18,
    },
    "0xd9aAEc86B65D86f6A7B5B1b0c42FFA531710b6CA": {
        "symbol": "USDbC", "liq_threshold": 0.78, "liq_bonus": 0.05, "decimals": 6,  # LTV=0: legacy-collateral only, matches USDC.e-style Arbitrum pattern
    },
    "0xc1CBa3fCea344f92D9239c08C0568f6F2F0ee452": {
        "symbol": "wstETH", "liq_threshold": 0.79, "liq_bonus": 0.06, "decimals": 18,
    },
    "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913": {
        "symbol": "USDC", "liq_threshold": 0.78, "liq_bonus": 0.05, "decimals": 6,
    },
    "0x04C0599Ae5A44757c0af6F9eC3b93da8976c150A": {
        "symbol": "weETH", "liq_threshold": 0.77, "liq_bonus": 0.075, "decimals": 18,
    },
    "0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf": {
        "symbol": "cbBTC", "liq_threshold": 0.78, "liq_bonus": 0.075, "decimals": 8,
    },
    # ezETH: Aave "Capped" oracle, LT=0.001 (10bps) → effectively every ezETH position with
    # any debt is instantly liquidatable, mirrors the exact rsETH/ezETH pattern already
    # documented on Arbitrum (deliberate Aave risk-parameter, not a data error).
    "0x2416092f143378750bb29b79eD961ab195CcEea5": {
        "symbol": "ezETH", "liq_threshold": 0.001, "liq_bonus": 0.075, "decimals": 18,
    },
    # GHO: Aave's native stablecoin, usageAsCollateralEnabled=false — borrow-only, cannot be
    # seized as collateral (kept here at 0/0 for address-lookup completeness, same convention
    # as GMX/cbETH zero-entries on the old Arbitrum table). Priced via STABLECOINS ($1 flat),
    # not CHAINLINK_FEEDS.
    "0x6Bb7a212910682DCFdbd5BCBb3e28FB4E8da10Ee": {
        "symbol": "GHO", "liq_threshold": 0.0, "liq_bonus": 0.0, "decimals": 18,
    },
    # wrsETH: reserve is FROZEN on-chain (isFrozen=true — no new supply/borrow), LT=0.001
    # (10bps) same Capped-oracle pattern as ezETH. Kept for scanner coverage of any
    # legacy/pre-freeze position, mirrors the rsETH ZOMBIE entry from the Arbitrum table.
    "0xEDfa23602D0EC14714057867A78d01e94176BEA0": {
        "symbol": "wrsETH", "liq_threshold": 0.001, "liq_bonus": 0.075, "decimals": 18,
    },
    "0xecAc9C5F704e954931349Da37F60E39f515c11c1": {
        "symbol": "LBTC", "liq_threshold": 0.73, "liq_bonus": 0.085, "decimals": 8,
    },
    "0x60a3E35Cc302bFA44Cb288Bc5a4F316Fdb1adb42": {
        "symbol": "EURC", "liq_threshold": 0.78, "liq_bonus": 0.05, "decimals": 6,  # EUR-pegged, NOT $1 — priced via CHAINLINK_FEEDS, not STABLECOINS
    },
    "0x63706e401c06ac8513145b7687A14804d17f814b": {
        "symbol": "AAVE", "liq_threshold": 0.65, "liq_bonus": 0.10, "decimals": 18,
    },
    "0x236aa50979D5f3De3Bd1Eeb40E81137F22ab794b": {
        "symbol": "tBTC", "liq_threshold": 0.78, "liq_bonus": 0.075, "decimals": 18,
    },
    # syrupUSDC (Maple Finance): usageAsCollateralEnabled=false, not borrowable — currently
    # inert on Aave Base lending-wise. Kept for address-lookup completeness only.
    "0x660975730059246A68521a3e2FBD4740173100f5": {
        "symbol": "syrupUSDC", "liq_threshold": 0.0, "liq_bonus": 0.0, "decimals": 6,
    },
    # USDT/DAI: NOT Aave v3 Base reserves (absent from Pool.getReservesList()), but real,
    # verified Base tokens (symbol()/decimals() checked on-chain 2026-08-05) that can appear
    # as Morpho Blue loan/collateral assets — Morpho markets are permissionless and aren't
    # limited to Aave's whitelist. Kept at 0/0 (not real Aave liquidation params) purely so
    # services/morpho_positions_fetcher.py's address→symbol map (built from this dict +
    # DEBT_TOKENS) can resolve them — same convention as the GHO/syrupUSDC placeholders above
    # and the GMX/cbETH placeholders on the old Arbitrum table.
    "0xfde4C96c8593536E31F229EA8f37b2ADa2699bb2": {
        "symbol": "USDT", "liq_threshold": 0.0, "liq_bonus": 0.0, "decimals": 6,
    },
    "0x50c5725949A6F0c72E6C4a641F24049A917DB0Cb": {
        "symbol": "DAI", "liq_threshold": 0.0, "liq_bonus": 0.0, "decimals": 18,
    },
    # ── Morpho-only collateral (2026-08-05, Phase 5 continuation) ────────────────────
    # None of these are Aave v3 Base reserves — added so Morpho's address→symbol
    # resolution (services/morpho_positions_fetcher.py) works AND so they flow through
    # the has_swap_route() empty-MORPHO_COLLATERAL_WHITELIST fallback (core/adapters/
    # morpho_adapter.py) like every other Morpho collateral. 0/0 liq_threshold/bonus is
    # correct and intentional: Morpho reads LLTV + liquidation incentive per-market
    # on-chain (idToMarketParams, see services/morpho_positions_fetcher.py
    # _bonus_from_lltv()), these Aave-shaped fields are never read for Morpho positions.
    # Selected from real census data (le-base/research/data/morpho_base_census.json,
    # 179 live markets, $2.62B debt) + verified Uniswap V3 liquidity (Factory.getPool()
    # via `cast` + dexpaprika depth cross-check) — full candidate list, verdicts, and why
    # the rest (RSS/HERMES fake-oracle wash-debt markets, mGLO/USR/cbADA/cbDOGE — no or
    # near-zero Uniswap V3 liquidity, real activity is on Aerodrome which isn't an
    # integrated swap venue yet, plan §6.1) were excluded is in
    # docs/2026-08-04_ARBITRUM_DECOUPLING_AND_PATCH_PLAN.md §5.6.
    "0x5d3a1Ff2b6BAb83b63cd9AD0787074081a52ef34": {
        "symbol": "USDe", "liq_threshold": 0.0, "liq_bonus": 0.0, "decimals": 18,  # Ethena USDe — real Morpho market ~$300M collateral, verified on-chain
    },
    "0xcb585250f852C6c6bf90434AB21A00f02833a4af": {
        "symbol": "cbXRP", "liq_threshold": 0.0, "liq_bonus": 0.0, "decimals": 6,  # Coinbase Wrapped XRP
    },
    "0x311935Cd80B76769bF2ecC9D8Ab7635b2139cf82": {
        "symbol": "SOL", "liq_threshold": 0.0, "liq_bonus": 0.0, "decimals": 9,  # bridged Solana on Base
    },
    # ── P2 расширение периметра (2026-08-21, ревью исполнений) ──────────────────────
    # За 9.6 суток мимо кассы ушло $1 667 премии ТОЛЬКО потому, что коллатераль вне этого
    # списка (35 событий). Причина исключения в августе — «реальная ликвидность на
    # Aerodrome, которая не интегрированный venue» — отпала 14.08 вместе с контрактом v4.
    # Всё ниже проверено ончейн 2026-08-21 (свободный публичный RPC, НЕ Alchemy): адрес
    # взят из idToMarketParams самого рынка Morpho, symbol()/decimals() прочитаны с
    # контракта токена, пул подтверждён factory.getPool() у той самой фабрики, которую
    # возвращает factory() нашего Aerodrome-роутера.
    "0xcbADA732173e39521CDBE8bf59a6Dc85A9fc7b8c": {
        "symbol": "cbADA", "liq_threshold": 0.0, "liq_bonus": 0.0, "decimals": 6,  # Coinbase Wrapped ADA — $2.44M долга в двух рынках Morpho
    },
    "0xcbD06E5A2B0C65597161de254AA074E489dEb510": {
        "symbol": "cbDOGE", "liq_threshold": 0.0, "liq_bonus": 0.0, "decimals": 8,  # Coinbase Wrapped DOGE — $2.11M долга
    },
    "0xc0634090F2Fe6c6d75e61Be2b949464aBB498973": {
        "symbol": "KTA", "liq_threshold": 0.0, "liq_bonus": 0.0, "decimals": 18,  # Keeta — рынок мелкий ($3.3k), но 3 ликвидации/$514 премии за 9.6 суток
    },
    # НЕ ДОБАВЛЕНЫ, намеренно (проверено 2026-08-21):
    #   • stkWELL (0xe66E3A37…, $137k коллатераля, $240 премии) — суммарная DEX-ликвидность
    #     по ВСЕМ venue $8: Uniswap V2 $5, Uniswap V4 $3, SlipStream $0. Это стейкинг-обёртка
    #     WELL: продать её атомарно внутри флеш-займа нельзя, а разстейк с кулдауном в одну
    #     транзакцию не укладывается. Whitelist без маршрута = файр, который реверти́тся.
    #   • mBASIS (0x1C2757c1…, $19k) — RWA Midas, ни одного пула, выход только через redeem.
    # Оба останутся в missed_liquidations с filter_reason='collateral_not_whitelisted' —
    # это правильная запись: деньги видно, взять нечем.
}

# symbol → address (reverse lookup)
COLLATERAL_BY_SYMBOL = {
    info["symbol"]: addr
    for addr, info in COLLATERAL_WHITELIST.items()
}

# ─────────────────────────────────────────────
# Deep-scan asset-aware HF thresholds (2026-05-29 — RPC free-pool drain fix)
# ─────────────────────────────────────────────
# The 2h deep scan re-queues DB borrowers into hf_batch to catch HF drift. Re-scanning
# the deeply-safe ETH/BTC over-collateralized base (HF≥2.0) every 2h is wasted RPC and
# its 500-request burst pushes arb1 CDN over its rate limit → 429 cascade onto the free
# pool (1rpc/publicnode/Pocket). Filter by HF, asset-aware:
#   - LOW-VOL collateral (ETH/BTC + ETH-tracking LSTs): can't crash hard in a 2h window,
#     and LST depeg is caught real-time via attack_window_refresh LST ratios → narrow band.
#   - HIGH-VOL alts (anything NOT in the low-vol set below — AAVE/EURC/GHO/syrupUSDC on
#     Base): can drop 30%+ fast (or, for stables/EURC, just aren't "low vol" in the
#     ETH/BTC-tracking sense this filter targets) → keep a wide safety net so a borrower
#     drifting from above-watchlist into liquidatable is still discovered.
# Unclassified collateral (last_coll_symbol NULL, not yet populated by hf_batch) falls back
# to the flat DEEP_SCAN_HF_DEFAULT. Never-scanned rows (last_hf<=0) are always included so
# the scan can discover them and populate their symbol.
DEEP_SCAN_HF_LOW_VOL  = 1.4
DEEP_SCAN_HF_HIGH_VOL = 2.0
DEEP_SCAN_HF_DEFAULT  = 1.5   # unclassified collateral (NULL symbol) — step-1 flat floor
# Rebuilt 2026-08-05 (Phase 5) for Base's real collateral set (see COLLATERAL_WHITELIST) —
# ETH/BTC-tracking assets only. A symbol missing from this set just falls into the WIDER
# high-vol band above, not a narrower one — safe-by-default, not a coverage risk, but still
# worth keeping accurate for RPC efficiency.
DEEP_SCAN_LOW_VOL_COLLATERAL = {
    "WETH", "cbETH", "wstETH", "weETH", "cbBTC", "tBTC", "ezETH", "wrsETH", "LBTC",
}

# ── FIX-COVERAGE-RESURRECT (2026-08-02) ──────────────────────────────────────
# Two blind spots measured on-chain against the live DB (see the 08-01 18:00 audit):
#
#   B) is_active=0 borrowers are NEVER re-checked. mark_borrower_inactive() is a
#      one-way door: get_deep_scan_borrowers() filters is_active=1, so once a
#      borrower repays we stop looking at them forever. They re-borrow and become
#      invisible. Measured: of 1370 rows deactivated since 2026-06-15, 58 hold live
#      debt right now — $1.18M, five of them at HF 1.00–1.05. This is how
#      0x35016dF0 was lost on 07-31 (recorded debt=0 on 06-19, re-borrowed,
#      liquidated by Atlas for $33.31 while we weren't looking).
#
#   C) The asset-aware deep scan trusts a STALE last_hf. A row frozen at last_hf=1.6
#      is excluded from the WETH band (<1.4) even if the real on-chain HF drifted to
#      1.25 weeks ago. Measured: 20 active-but-unscanned rows below 1.40, $143k.
#
# Fix B: rotate a capped slice of inactive borrowers through a cheap Multicall3
# probe. AaveHFFetcher.fetch_batch already drops zero-debt accounts, so only genuine
# resurrections are enqueued to hf_batch → upsert_borrower flips is_active=1 and they
# rejoin the normal tiering. Dead rows are only stamped, never re-activated (no churn).
# Fix C: a staleness escape in get_deep_scan_borrowers — any active row unscanned for
# longer than DEEP_SCAN_MAX_STALE_DAYS is included regardless of its stale HF band.
RESURRECT_SCAN_ENABLED      = True
RESURRECT_SCAN_INTERVAL_SEC = 3600    # rotate one slice per hour
RESURRECT_SCAN_BATCH        = 4000    # rows per slice; ~161k inactive → full sweep ~40h
RESURRECT_PROBE_CHUNK       = 20      # addresses per aggregate3 (matches hf_batch BUG-89 cap)
# Debt floor for re-activation. AaveHFFetcher.fetch_batch only drops accounts with
# totalDebtBase EXACTLY 0, so a borrower holding one wei counts as "live" and would take
# the full path: hf_batch → upsert(is_active=1) → watchlist if HF<1.40 → breakdown demand.
# Measured after the first two live sweeps (2026-08-02): 2056 of 2615 re-activated rows
# held < $1 of debt — $125 across all of them — and half the sweep's watchlist admissions
# were dust. Those rows are exactly what the C2 dust-eviction marked inactive to stop the
# evict→re-queue→evict loop, so re-admitting them re-opened that loop one layer up and
# starved breakdown (watchlist 3395→4035, liq_price p95 age 633s→1343s vs a 120s budget,
# while HOT stayed healthy on its separate pool). Aligned with the untracked-pair floor in
# position_breakdown_worker: below this a liquidation is not worth breakdown capacity.
# NOTE: intentionally stricter than MIN_DEBT_USD=0.1 (the engine takes live dust it is
# already tracking); this floor governs only whether a row we previously judged dead is
# worth resurrecting.
RESURRECT_MIN_DEBT_USD      = 100.0
DEEP_SCAN_MAX_STALE_DAYS    = 3.0     # active row unscanned this long → force into deep scan

# ─────────────────────────────────────────────
# Debt tokens (Base)
# ─────────────────────────────────────────────
# Rebuilt 2026-08-05 (Phase 5) from real on-chain borrowingEnabled flags (Aave v3 Base,
# getReserveConfigurationData) — NOT a port of Arbitrum's list. Base's Aave market
# currently has only 5 borrowable reserves (vs. Arbitrum's 12) — the rest of
# COLLATERAL_WHITELIST is collateral-only (borrowingEnabled=false). No USDT/DAI/WBTC-
# native/FRAX/LUSD reserves exist on Aave v3 Base at all (see COLLATERAL_WHITELIST).
DEBT_TOKENS = {
    "0x4200000000000000000000000000000000000006": {"symbol": "WETH",  "decimals": 18},
    "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913": {"symbol": "USDC",  "decimals": 6},
    "0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf": {"symbol": "cbBTC", "decimals": 8},
    # GHO: Aave's native stablecoin (minted by Aave, $1 peg, no oracle risk) — same role as
    # on Arbitrum, borrowable, not usable as collateral.
    "0x6Bb7a212910682DCFdbd5BCBb3e28FB4E8da10Ee": {"symbol": "GHO",   "decimals": 18},
    # EURC: EUR-pegged, NOT $1 — priced via CHAINLINK_FEEDS, not the STABLECOINS $1 shortcut.
    "0x60a3E35Cc302bFA44Cb288Bc5a4F316Fdb1adb42": {"symbol": "EURC",  "decimals": 6},
}

# Prices flat at $1.00 everywhere in the engine (grep STABLECOINS). NOTE (correction,
# 2026-08-05): this set is consumed by Aave AND Morpho/Compound adapters — Morpho markets
# are permissionless (any ERC20 pair), so it isn't limited to Aave Base's reserve list.
# USDT/DAI aren't Aave v3 Base reserves (see COLLATERAL_WHITELIST/DEBT_TOKENS) but ARE real,
# verified $1-pegged tokens on Base (symbol()/decimals() checked on-chain) that can appear
# as Morpho loan/collateral assets, so they're kept here. EURC is deliberately excluded
# (real EUR peg, not $1 — priced via its own CHAINLINK_FEEDS entry instead).
STABLECOINS = {"USDC", "USDbC", "GHO", "USDT", "DAI"}

# ── Резервы Aave v3 Base = то, что можно взять во флеш-заём (readiness №8) ────────
# Флеш для ликвидации берётся POOL.flashLoanSimple(this, loanToken, …) — то есть
# loan-токен рынка ОБЯЗАН быть резервом Aave Base. Гейт Morpho-пути раньше проверял
# «токен известен движку» (COLLATERAL_WHITELIST ∪ DEBT_TOKENS ∪ STABLECOINS), а эти
# множества шире резервов НАМЕРЕННО: Morpho пермиссионлесс, и туда добавлены USDT/DAI/
# USDe/cbXRP/SOL, которых Aave на Base не листит. Сегодня это безопасно только потому,
# что весь объём Base Morpho занят в USDC — но рынок с loan=USDT может появиться в любой
# день, и это был бы revert на flashLoanSimple со сожжённым газом.
#
# Снято ON-CHAIN 2026-08-14: Pool.getReservesList() = 15 резервов, у ВСЕХ бит 63
# (FLASHLOAN_ENABLED) = 1, active=1, paused=0 (wrsETH заморожен — freeze не запрещает
# флеш). Список статичный намеренно: добавление резерва в Aave — редкое управляемое
# событие, а неверное «широкое» множество здесь = сожжённый газ на каждом файре.
AAVE_BASE_FLASH_RESERVES = {
    "0x4200000000000000000000000000000000000006": "WETH",
    "0x2Ae3F1Ec7F1F5012CFEab0185bfc7aa3cf0DEc22": "cbETH",
    "0xd9aAEc86B65D86f6A7B5B1b0c42FFA531710b6CA": "USDbC",
    "0xc1CBa3fCea344f92D9239c08C0568f6F2F0ee452": "wstETH",
    "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913": "USDC",
    "0x04C0599Ae5A44757c0af6F9eC3b93da8976c150A": "weETH",
    "0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf": "cbBTC",
    "0x2416092f143378750bb29b79eD961ab195CcEea5": "ezETH",
    "0x6Bb7a212910682DCFdbd5BCBb3e28FB4E8da10Ee": "GHO",
    "0xEDfa23602D0EC14714057867A78d01e94176BEA0": "wrsETH",
    "0xecAc9C5F704e954931349Da37F60E39f515c11c1": "LBTC",
    "0x60a3E35Cc302bFA44Cb288Bc5a4F316Fdb1adb42": "EURC",
    "0x63706e401c06ac8513145b7687A14804d17f814b": "AAVE",
    "0x236aa50979D5f3De3Bd1Eeb40E81137F22ab794b": "tBTC",
    "0x660975730059246A68521a3e2FBD4740173100f5": "syrupUSDC",
}
FLASH_RESERVE_SYMBOLS = set(AAVE_BASE_FLASH_RESERVES.values())
_FLASH_RESERVES_LOWER = {a.lower() for a in AAVE_BASE_FLASH_RESERVES}


def is_flash_loanable(token: str) -> bool:
    """Можно ли взять этот токен во флеш-заём у Aave v3 Base. Принимает и символ, и адрес
    (адрес авторитетнее: символы Morpho-рынков резолвятся по нашей же карте адресов)."""
    if not token:
        return False
    if isinstance(token, str) and token.startswith("0x") and len(token) == 42:
        return token.lower() in _FLASH_RESERVES_LOWER
    return token in FLASH_RESERVE_SYMBOLS

# Max age of the underlying ON-CHAIN breakdown for which the stable-debt touch
# (hf_worker) may keep liq_price_updated_at fresh without an RPC. liq_price for
# stable-debt is *approximately* oracle-independent, but it still drifts via interest
# accrual / repays / collateral changes — over hours it goes stale-high → false-positive
# not_liquidatable fires (proliv 2026-05-28, all 11 reverts were X/USDC). Beyond this
# age the touch stops → gate 9 STALE_BLOCK fires → attack_refresh/breakdown re-fetches.
STABLE_DEBT_TOUCH_MAX_AGE_SEC = 300.0

# Token addresses reused in multi-hop routing (Base)
WETH_ADDRESS = "0x4200000000000000000000000000000000000006"
# Base has no canonical "WBTC" reserve — cbBTC (Coinbase's wrapped BTC) is the BTC
# representation actually listed on Aave/Compound Base (see COLLATERAL_WHITELIST /
# compound_positions_fetcher.py); reused here under the old constant name to avoid
# touching every WBTC_ADDRESS call site for what is purely a naming holdover.
WBTC_ADDRESS = "0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf"  # cbBTC
USDC_ADDRESS = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"  # P1-4: intermediate for GHO debt paths
# USDT: not an Aave v3 Base reserve (absent from COLLATERAL_WHITELIST/DEBT_TOKENS — Aave
# Base doesn't list it), but exists as a real Base token — verified on-chain 2026-08-05
# (symbol()="USDT", decimals()=6) — kept only as a swap-routing waypoint below.
USDT_ADDRESS = "0xfde4C96c8593536E31F229EA8f37b2ADa2699bb2"  # FIX-5.1: intermediate for USDC/USDC round-trip

# ─────────────────────────────────────────────
# Uniswap V3 fee tiers — single-hop only
# (collateral_symbol, debt_symbol) → fee
# Pairs with thin direct liquidity use MULTI_HOP_PATHS below.
# ─────────────────────────────────────────────
# Rebuilt from scratch 2026-08-05 (Phase 5 continuation) — NOT a port of the Arbitrum
# table (symbol overlap is small: Base has no ARB/LINK/GMX/rsETH/WBTC-as-symbol reserves;
# even shared symbols like WETH/wstETH/cbETH/AAVE/tBTC have different real pool addresses
# and fee tiers on Base). Every entry below is `Factory.getPool()`-verified on-chain
# (`cast`, address `0x33128a8fC17869897dcE68Ed026d694621f6FDfD`, checked across all 4
# standard fee tiers 100/500/3000/10000) AND liquidity-depth-cross-checked via dexpaprika
# (`getTokenPools`, sorted by `liquidity_usd`) — the fee tier picked is the one with the
# deepest REAL Uniswap V3 liquidity found, not a guess. $ figures below are dexpaprika
# liquidity_usd at verification time (2026-08-05), included so a future session can tell
# a stale/drained pool from a fresh check without re-querying everything.
#
# Scope: only (collateral, USDC) and (collateral, WETH) pairs were verified — those two
# cover 99.9%+ of real loan-side volume by census debt_usd (le-base/research/data/
# morpho_base_census.json: USDC+WETH = $2.609B of $2.617B total). GHO/EURC-as-debt-target
# pairs and exhaustive cbBTC-as-debt-target coverage were NOT verified (out of scope for
# this session) — a missing pair fails through to the phantom-3000 fallback in
# get_swap_path_info() same as before; Morpho's has_swap_route() now blocks on a missing
# entry (see core/adapters/morpho_adapter.py), Aave's profit_simulator.py does not (no
# equivalent gate exists there — a real gap, not fixed this session, see plan §5.6).
UNISWAP_FEE_TIERS = {
    ("WETH",   "USDC"):  500,     # Base's flagship WETH/USDC pool (0xd0b53D92...), standard 0.05% tier, very deep
    ("WETH",   "cbBTC"): 3000,    # $11.2M liquidity (0x8c7080564...) — beats fee=500's $4.96M
    ("cbETH",  "WETH"):  500,     # $34.9k (0x10648BA41...) — thin but best of 4 tiers; cbETH/USDC direct is <$5.6k on every tier, see MULTI_HOP_PATHS
    ("USDbC",  "USDC"):  100,     # $12.9k (0x06959273E...) — thin; USDbC is legacy-collateral-only (LTV=0) anyway
    ("USDbC",  "WETH"):  500,     # $48.2k (0x4C36388bE...)
    ("wstETH", "WETH"):  100,     # $97.3k (0x20E068D76...), deepest of 4 tiers checked
    ("weETH",  "WETH"):  100,     # $28.0k (0xB1419a7f9...) — only real Uniswap V3 pool found (Aerodrome has $644k, not an integrated swap venue — plan §6.1)
    ("cbBTC",  "USDC"):  500,     # $8.37M (0xfBB6Eed8e...), deep
    ("ezETH",  "WETH"):  500,     # $5.1k (0x58603091b...) — thin; matches Aave LT=0.001 near-dead-reserve status (COLLATERAL_WHITELIST)
    ("wrsETH", "WETH"):  3000,    # $4.1k (0x16e25fAcB...) — thin; matches Aave FROZEN reserve status (COLLATERAL_WHITELIST)
    ("EURC",   "USDC"):  100,     # $75.5k (0x7279c08A3...)
    ("AAVE",   "WETH"):  3000,    # $193.5k (0x2e86514CF...), deepest Uniswap V3 pool found (Aerodrome has $899k, not integrated)
    ("AAVE",   "USDC"):  3000,    # $22.4k (0xC562998555...)

    # LBTC deliberately has NO entry: cast confirmed pools exist on 3 fee tiers (USDC/WETH/
    # cbBTC) but every one has near-zero-to-zero real liquidity per dexpaprika (LBTC's only
    # meaningful pool anywhere is LBTC/cbBTC on Aerodrome, $3.49M — not an integrated venue).
    # A missing entry here correctly fails Morpho's has_swap_route() gate; on the Aave path
    # (no equivalent gate) it would hit the phantom-3000 fallback same as any other gap.
    # tBTC→USDC/WETH direct: also has no entry, thin (<$5k both tiers) — routed via cbBTC
    # multi-hop instead (tBTC/cbBTC $24.6k is the deepest tBTC route found), see
    # MULTI_HOP_PATHS below.

    # ── Base Morpho-only collateral (2026-08-05) — verified via Factory.getPool() (`cast`)
    # + dexpaprika liquidity cross-check, real numbers not guesses. See
    # MORPHO_COLLATERAL_WHITELIST comment for methodology and excluded candidates.
    ("USDe",  "USDC"): 500,    # pool 0xedAf6Ca4...F05, ~$1.0M liquidity (deepest of 3 fee tiers checked)
    ("cbXRP", "USDC"): 10000,  # pool 0x3733cbB1...FB95, ~$41.3k liquidity — thin; real depth ($700k+) is on Aerodrome, not yet an integrated swap venue (plan §6.1)
    ("SOL",   "USDC"): 3000,   # pool 0x1cCA8388...946B, ~$75.6k liquidity — thin; deeper venues (PancakeSwap/Aerodrome, $500k+) not yet integrated (plan §6.1)

    # ── P2 (2026-08-21) — verified on-chain via UniswapV3Factory(0x33128a8f…).getPool()
    ("KTA",   "WETH"): 10000,  # pool 0x8d421B0D…fC89, $75.4k — deepest ROUTABLE KTA pool. KTA's $4.27M pool is on Aerodrome's v2 AMM, a router our contract does not have.
}

# le-base dry-run finding (2026-08-12): USDe/cbXRP/SOL are Morpho-only collateral (§5.7) —
# not Aave reserves, so they have no CHAINLINK_FEEDS entry at all (liq_price=$0.00 in the
# watchlist). Priced instead from the live spot of the SAME pools already verified above for
# swap routing (Factory.getPool() against the (symbol, "USDC") entries in UNISWAP_FEE_TIERS —
# no new address, just a second on-chain read of it). USDC treated as $1 (matches
# config.STABLECOINS elsewhere). token0/token1 verified via pool.token0()/token1() 2026-08-12;
# sanity cross-checked against CoinGecko same day (USDe $0.9997 vs pool $0.9997, SOL $76.27 vs
# $76.24, XRP $1.015 vs cbXRP-pool $1.0153 — all within noise despite the "thin" liquidity
# label). RISK, not fully mitigated: this is single-block spot price, not a TWAP — a thin pool
# (cbXRP/SOL especially) is manipulable within one block. Acceptable for now because these are
# long-tail Morpho assets (§5.7 tail, not yet in production priority), not because the risk is
# solved; revisit with a TWAP (observe()) read before scaling size on these three.
#
# P2 (2026-08-21): `quote_symbol` added. The three original feeds are USDC-quoted (the worker
# used to assume that); the three new ones are not — cbADA/cbDOGE/KTA have no USDC pool worth
# reading (cbADA/USDC holds $950 against $163k in cbADA/cbBTC), so the price comes off the
# deep pool and is converted through the engine's own USD price for the quote token. If that
# quote price isn't warm, the worker publishes nothing rather than a half-known number.
# token0/token1, decimals, tickSpacing and factory of every pool below were read on-chain
# 2026-08-21 (free public RPC) and each computed price was cross-checked against dexpaprika's
# independent USD price: cbADA $0.2137 vs $0.2130, cbDOGE $0.0833 vs $0.0830, KTA $0.0788 vs
# $0.0797 — all within the spread of a thin pool.
DEX_SPOT_PRICE_FEEDS: dict[str, dict] = {
    "USDe":  {"pool": "0xedAf6Ca46FB852D4AB0A2e9449d267cf03213F05", "asset_is_token0": True,  "asset_decimals": 18, "quote_decimals": 6},
    "cbXRP": {"pool": "0x3733cbB1402C788900A0A152e61c9aA31888FB95", "asset_is_token0": False, "asset_decimals": 6,  "quote_decimals": 6},
    "SOL":   {"pool": "0x1cCA8388E671e83010843a1A0535B04F2D7E946B", "asset_is_token0": True,  "asset_decimals": 9,  "quote_decimals": 6},
    # Aerodrome SlipStream pools are Uniswap-V3-shaped — slot0()/liquidity() read identically.
    "cbADA":  {"pool": "0x8782d97C8b25B4d17dBFbaa03f25dC18e51e909D", "asset_is_token0": True,  "asset_decimals": 6,  "quote_decimals": 8,  "quote_symbol": "cbBTC"},  # cbADA/cbBTC ts=100, $163k
    "cbDOGE": {"pool": "0xfb338cb462c9e44cAE9f442fEb09e8E904fFed47", "asset_is_token0": False, "asset_decimals": 8,  "quote_decimals": 18, "quote_symbol": "WETH"},   # WETH/cbDOGE ts=2000, $65k
    "KTA":    {"pool": "0x8d421B0D641193D67Dd1aa024DAb17fcdE0BfC89", "asset_is_token0": False, "asset_decimals": 18, "quote_decimals": 18, "quote_symbol": "WETH"},   # WETH/KTA UniV3 fee=10000, $75k
}

# ─────────────────────────────────────────────
# Multi-hop swap paths
# (collateral_symbol, debt_symbol) → (intermediate_address, fee_in, fee_out)
# Used when direct pool liquidity is thin. Routed through WETH.
# ─────────────────────────────────────────────

# Rebuilt from scratch 2026-08-05 (Phase 5 continuation) alongside UNISWAP_FEE_TIERS above
# — same verification method (Factory.getPool() via `cast` + dexpaprika liquidity depth),
# same scope limit (USDC/WETH/cbBTC debt targets only, not GHO/EURC-as-debt). The old
# Arbitrum table's ARB/LINK/GMX/FRAX/LUSD/rETH/rsETH/WBTC-as-symbol entries are all dead
# on Base (none of those symbols exist here) — dropped rather than carried over.
MULTI_HOP_PATHS = {
    # cbETH: correlated-with-WETH LST — direct cbETH/USDC pool exists but is dust (<$5.6k
    # on every fee tier checked) vs. the $34.9k cbETH/WETH pool — route through WETH.
    ("cbETH",  "USDC"): (WETH_ADDRESS, 500, 500),
    # weETH: direct weETH/USDC pool (fee=100) has near-zero real liquidity (not even in
    # dexpaprika's top pools) — route via the $28.0k weETH/WETH pool instead.
    ("weETH",  "USDC"): (WETH_ADDRESS, 100, 500),
    # wstETH: direct wstETH/USDC pool is real but tiny ($980, pool 0x45837e65...) — route
    # via the much deeper wstETH/WETH pool ($97.3k) instead.
    ("wstETH", "USDC"): (WETH_ADDRESS, 100, 500),
    # tBTC: no usable direct pool to USDC or WETH (both <$5k liquidity) — route via cbBTC,
    # whose tBTC/cbBTC pool (fee=100, $24.6k) is the deepest tBTC route found on Base.
    # WBTC_ADDRESS = cbBTC on Base (see comment at its definition above).
    ("tBTC",   "USDC"): (WBTC_ADDRESS, 100, 500),
    # ezETH/wrsETH: LT=0.001/FROZEN reserves (see COLLATERAL_WHITELIST) — any real position
    # is trivially liquidatable, but swap depth is thin everywhere. Best available route is
    # still via WETH (their only real pool, $5.1k/$4.1k respectively).
    ("ezETH",  "USDC"): (WETH_ADDRESS, 500, 500),
    ("wrsETH", "USDC"): (WETH_ADDRESS, 3000, 500),
    # KTA (P2, 2026-08-21): no KTA/USDC pool of any size on Uniswap V3 — the only routable
    # Uniswap leg is KTA/WETH (fee=10000, $75.4k), so the USDC target goes through WETH.
    ("KTA",    "USDC"): (WETH_ADDRESS, 10000, 500),

    # FIX-5.1 (аудит пролива 06-05): same-asset пары (coll == debt) — round-trip
    # своп через промежуточный токен. Контракт v19 свопает безусловно (нет ветки
    # «пустой path»), а UniV3-пула token/token не существует → путь coll→X→coll:
    # первый хоп продаёт в X, второй откупает обратно; цена раунд-трипа ≈ 2×fee
    # (импакт первого хопа почти полностью отыгрывается вторым). Рынок $7.5k/144h
    # (WETH/WETH $5.5k, USDT/USDT $1.4k, USDC/USDC $0.7k), бонус ~5% ≫ 0.02–0.1%.
    ("WETH",  "WETH"):   (USDC_ADDRESS, 500,   500),  # WETH→USDC(0.05%)→WETH(0.05%)
    ("USDT",  "USDT"):   (USDC_ADDRESS, 100,   100),  # USDT→USDC(0.01%)→USDT(0.01%)
    ("USDC",  "USDC"):   (USDT_ADDRESS, 100,   100),  # USDC→USDT(0.01%)→USDC(0.01%)
    # 2026-06-15 (стейбл-залог): round-trip для USDC.e/USDC.e и DAI/DAI через USDC.
    ("USDC.e", "USDC.e"): (USDC_ADDRESS, 100,  100),  # USDC.e→USDC(0.01%)→USDC.e(0.01%)
    ("DAI",    "DAI"):    (USDC_ADDRESS, 100,  100),  # DAI→USDC(0.01%)→DAI(0.01%)
}

# ─────────────────────────────────────────────
# Route depth (Uniswap V3 liquidity_usd) — B3а, 2026-08-14
# ─────────────────────────────────────────────
# Per-POOL depth for exactly the pools UNISWAP_FEE_TIERS routes through, so the Morpho
# calldata builder can cap a liquidation to a size the route can actually absorb (Morpho
# allows PARTIAL liquidation — a big position is cut into an executable slice instead of
# being skipped or reverting on amountOutMinimum, fixplan B3).
#
# Source: dexpaprika `liquidity_usd` — the same figures already recorded inline in
# UNISWAP_FEE_TIERS/MULTI_HOP_PATHS above (verified 2026-08-05), re-checked 2026-08-14 for
# the two pools that carry real Morpho size: WETH/USDC 0xd0b53D92… = $9.98M (the config
# comment said only "very deep" — it is NOT the $111M pool 0x6c561b44…, that is a different
# fee tier we do not route through) and WETH/cbBTC 0x8c708056… = $10.5M vs $11.2M in August
# (drift <7% in 9 days → the 08-05 numbers are still usable for the rest).
# ⚠️ STATIC seed, not live: analysis/dex_liquidity_model.get_pool_tvl() is the live path but
# only covers Aave-whitelist pairs (Morpho-only USDe/cbXRP/SOL are absent) and its TVL math
# is token0-order-sensitive (see dex_liquidity_worker is_primary note) — a wrong-high live
# number would UNCAP the size, so the cap deliberately stands on verified static numbers.
UNISWAP_POOL_LIQUIDITY_USD: dict[tuple[str, str], float] = {
    ("WETH",   "USDC"):  9_900_000.0,   # 0xd0b53D92… fee=500, re-verified 2026-08-14
    ("WETH",   "cbBTC"): 10_500_000.0,  # 0x8c708056… fee=3000, re-verified 2026-08-14
    ("cbBTC",  "USDC"):  8_370_000.0,   # 0xfBB6Eed8e… fee=500
    ("USDe",   "USDC"):  1_000_000.0,   # 0xedAf6Ca4…F05 fee=500
    ("AAVE",   "WETH"):    193_500.0,   # 0x2e86514CF… fee=3000
    ("wstETH", "WETH"):     97_300.0,   # 0x20E068D76… fee=100
    ("SOL",    "USDC"):     75_600.0,   # 0x1cCA8388… fee=3000
    ("EURC",   "USDC"):     75_500.0,   # 0x7279c08A3… fee=100
    ("USDbC",  "WETH"):     48_200.0,   # 0x4C36388bE… fee=500
    ("cbXRP",  "USDC"):     41_300.0,   # 0x3733cbB1…FB95 fee=10000
    ("cbETH",  "WETH"):     34_900.0,   # 0x10648BA41… fee=500
    ("weETH",  "WETH"):     28_000.0,   # 0xB1419a7f9… fee=100
    ("tBTC",   "cbBTC"):    24_600.0,   # fee=100 (multi-hop leg)
    ("AAVE",   "USDC"):     22_400.0,   # 0xC562998555… fee=3000
    ("USDbC",  "USDC"):     12_900.0,   # 0x06959273E… fee=100
    ("KTA",    "WETH"):     75_400.0,   # 0x8d421B0D… fee=10000, verified 2026-08-21 (P2)
    ("ezETH",  "WETH"):      5_100.0,   # 0x58603091b… fee=500
    ("wrsETH", "WETH"):      4_100.0,   # 0x16e25fAcB… fee=3000
}

# Depth assumed for a routed pair with no entry above. Deliberately small: an uncatalogued
# pool is one nobody measured, so it is sized as thin rather than trusted.
UNKNOWN_POOL_LIQUIDITY_USD: float = 10_000.0

# ─────────────────────────────────────────────
# Price sanity bounds for the Morpho-only collateral (P2, 2026-08-21)
# ─────────────────────────────────────────────
# core/gates/price_sanity._DEFAULT_BOUNDS covers the Aave-shaped set; a symbol with no entry
# is only required to be > 0. That is enough to catch a cold zero, but NOT a decimals or
# token-order mistake in a DEX-spot feed — which would land 100× off and still be "> 0", and
# these six symbols are ALL priced from a single pool read (no Chainlink feed exists for them
# on Base). Bounds are wide enough that no real market move can trip them: they exist to
# catch a wrong number, not a moving one. USD references at authoring time (2026-08-21):
# USDe $1.00, cbXRP $1.02, SOL $76, cbADA $0.213, cbDOGE $0.083, KTA $0.080.
PRICE_SANITY_BOUNDS: dict[str, tuple[float, float]] = {
    "USDe":   (0.5,    2.0),
    "cbXRP":  (0.05,   100.0),
    "SOL":    (5.0,    5_000.0),
    "cbADA":  (0.01,   50.0),
    "cbDOGE": (0.005,  10.0),
    "KTA":    (0.002,  100.0),
}

# ─────────────────────────────────────────────
# Aerodrome SlipStream legs for the Morpho path — B3в, 2026-08-14
# ─────────────────────────────────────────────
# FlashLiquidatorProtocol v4 (OP=11) sells the seized collateral on Aerodrome and, when the
# leg does not already land in the loan token, finishes on Uniswap V3. This table is the
# FIRST leg: (collateral, aeroTokenOut) → (tickSpacing, pool_tvl_usd, pool_address).
#
# SlipStream pools are keyed by int24 tickSpacing, NOT by a uint24 fee tier. Every entry
# was resolved through Factory(0x5e7BB104d84c7CB9B682AaC2F3d509f5F406809A).getPool(a, b,
# tickSpacing) — the factory the router 0xbe6d8f0d… returns from factory(), checked
# on-chain the same day — and its TVL read from the pool's own token balances (2026-08-14).
# Pools from OTHER Aerodrome deployments (dexpaprika lists an "Aerodrome SlipStream 3")
# are deliberately absent: our router cannot route through them.
#
# Why this exists: on Base, Uniswap V3 only wins for WETH/cbBTC against USDC. Everywhere
# else Aerodrome is 6–100× deeper, and LBTC has NO usable Uniswap V3 pool at all — it was
# simply unliquidatable before v4. Measured, side by side:
#     cbETH/WETH   $3.91M  vs  $34.9k     LBTC/cbBTC  $3.39M  vs  (none)
#     wstETH/WETH  $2.66M  vs  $97.3k     tBTC/cbBTC  $202k   vs  $24.6k
#     weETH/WETH   $573k   vs  $28.0k     AAVE/WETH   $1.29M  vs  $193.5k
#     WETH/USDC    $11.4M  vs  $10.0M     cbBTC/USDC  $8.97M  vs  $8.46M
# fee_ppm is the pool's live fee() in Uniswap units (1e6 = 100%), read on-chain the same
# day. SlipStream fees are set per pool by Aerodrome's fee manager and CAN change — they are
# used only to price the profit estimate, never to select a pool (that is tickSpacing), so a
# drift makes the estimate stale, not the route wrong.
AERODROME_LEGS: dict[tuple[str, str], dict] = {
    ("cbETH",  "WETH"):  {"tick_spacing": 1,   "fee_ppm":   65, "liquidity_usd":  3_911_982.0, "pool": "0x47cA96Ea59C13F72745928887f84C9F52C3D7348"},
    ("wstETH", "WETH"):  {"tick_spacing": 1,   "fee_ppm":   90, "liquidity_usd":  2_657_667.0, "pool": "0x861A2922bE165a5Bd41b1E482B49216b465e1B5F"},
    ("weETH",  "WETH"):  {"tick_spacing": 1,   "fee_ppm":   85, "liquidity_usd":    572_715.0, "pool": "0xbD3cd0D9d429b41F0a2e1C026552Bd598294d5E0"},
    ("AAVE",   "WETH"):  {"tick_spacing": 200, "fee_ppm": 3000, "liquidity_usd":  1_286_978.0, "pool": "0x4a79B0168296c0eF7b8F314973B82aD406a29f1B"},
    ("LBTC",   "cbBTC"): {"tick_spacing": 1,   "fee_ppm":  200, "liquidity_usd":  3_394_697.0, "pool": "0xA44D3Bb767d953711EA4Bce8C0F01f4d7D299aF6"},
    ("tBTC",   "cbBTC"): {"tick_spacing": 1,   "fee_ppm":  100, "liquidity_usd":    202_487.0, "pool": "0x138aceE5573fA09e7F215965ff60898cc33c6330"},
    ("WETH",   "USDC"):  {"tick_spacing": 100, "fee_ppm":  319, "liquidity_usd": 11_371_459.0, "pool": "0xb2cc224c1c9feE385f8ad6a55b4d94E92359DC59"},
    ("cbBTC",  "USDC"):  {"tick_spacing": 100, "fee_ppm":  108, "liquidity_usd":  8_971_189.0, "pool": "0x4e962BB3889Bf030368F56810A9c96B83CB3E778"},
    ("cbBTC",  "WETH"):  {"tick_spacing": 100, "fee_ppm": 2500, "liquidity_usd": 14_370_820.0, "pool": "0x70aCDF2Ad0bf2402C957154f944c19Ef4e1cbAE1"},
    # ── P2 (2026-08-21): коллатераль, которая раньше была вне периметра ───────────────
    # Все пять проверены ончейн в один прогон: token0/token1/fee/tickSpacing/liquidity с
    # самого пула, плюс factory.getPool(t0,t1,tickSpacing) вернул ровно этот адрес, и
    # factory совпала с той, что отдаёт factory() нашего роутера 0xbe6d8f0d… (пул из чужого
    # деплоя SlipStream наш роутер не проведёт — см. заголовок таблицы).
    ("cbADA",  "cbBTC"): {"tick_spacing": 100,  "fee_ppm": 2500,  "liquidity_usd":    163_049.0, "pool": "0x8782d97C8b25B4d17dBFbaa03f25dC18e51e909D"},
    ("cbADA",  "WETH"):  {"tick_spacing": 200,  "fee_ppm": 2500,  "liquidity_usd":     94_987.0, "pool": "0xb862F23ba38c8C65e256782B31E8C08C9aefd612"},
    ("cbDOGE", "WETH"):  {"tick_spacing": 2000, "fee_ppm": 10000, "liquidity_usd":     65_432.0, "pool": "0xfb338cb462c9e44cAE9f442fEb09e8E904fFed47"},
    ("cbDOGE", "cbBTC"): {"tick_spacing": 100,  "fee_ppm": 2500,  "liquidity_usd":     11_157.0, "pool": "0x363d1607b8DA83d6B6EA76D017CeEcf1316BB08A"},
    ("KTA",    "WETH"):  {"tick_spacing": 200,  "fee_ppm": 2508,  "liquidity_usd":     63_758.0, "pool": "0x46D710c35BdfB800a18A820712310048Ef8B5256"},
    # KTA также торгуется на Aerodrome v2 AMM пулом на $4.27M — В ЧЕТЫРЕ РАЗА глубже всего,
    # что здесь есть. Не добавлен: это другой роутер (не SlipStream), контракт v4 его не
    # знает. Это не оценка ликвидности, а граница наших venue.
    # stkWELL/mBASIS: пулов нет ни на одном venue — см. COLLATERAL_WHITELIST.
    # ezETH/WETH ts=1 exists (0xDC7EAd70…) but holds $5.4k — same near-dead status as its
    # Uniswap pool ($5.1k, LT=0.001 reserve). Kept out so the venue picker doesn't move
    # size onto it for a 6% depth edge that is noise at this scale.
    # cbXRP/USDC ts=200 exists (0x587A2bbE…) with $39 — dead, Uniswap's $40.5k wins.
    # SOL/USDC: only a ts=10 pool with zero liquidity → Uniswap V3 stays the only route.
    # USDe/USDC: Aerodrome $1.001M vs Uniswap $1.000M — a tie, no reason to switch venue.
}

# Mid tokens the Aerodrome leg may land in, in preference order. The leg output must either
# BE the loan token (no tail) or have a verified Uniswap V3 route to it.
_AERO_MID_CANDIDATES = ("WETH", "cbBTC", "USDC")


def swap_route_candidates(collateral_symbol: str, loan_symbol: str) -> list[dict]:
    """Every executable collateral→loan route, as {venue, out_symbol, tick_spacing,
    needs_tail, fee_rate, liquidity_usd}.

    Both venues are one atomic swap inside the same flash loan, so the caller picks between
    them purely on money — see MorphoAdapter.plan_liquidation, which scores each candidate by
    the profit it can actually clear (depth caps the size, fees and slippage eat the
    incentive). Depth alone is the wrong criterion: cbBTC→USDC through the $14.4M cbBTC/WETH
    pool looks deeper than the $8.97M direct one, but its 0.25% fee is 23× the direct pool's.
    """
    out: list[dict] = []
    if has_verified_swap_route(collateral_symbol, loan_symbol):
        out.append({
            "venue": "uniswap", "out_symbol": loan_symbol, "tick_spacing": 0,
            "needs_tail": False,
            "fee_rate": get_swap_path_info(collateral_symbol, loan_symbol)["fee_rate"],
            "liquidity_usd": route_liquidity_usd(collateral_symbol, loan_symbol),
        })
    for out_sym in _AERO_MID_CANDIDATES:
        leg = AERODROME_LEGS.get((collateral_symbol, out_sym))
        if leg is None:
            continue
        fee_rate = leg["fee_ppm"] / 1_000_000
        if out_sym == loan_symbol:
            liq, needs_tail = leg["liquidity_usd"], False
        else:
            if not has_verified_swap_route(out_sym, loan_symbol):
                continue
            liq = min(leg["liquidity_usd"], route_liquidity_usd(out_sym, loan_symbol))
            needs_tail = True
            fee_rate += get_swap_path_info(out_sym, loan_symbol)["fee_rate"]
        out.append({
            "venue": "aerodrome", "out_symbol": out_sym, "tick_spacing": leg["tick_spacing"],
            "needs_tail": needs_tail, "fee_rate": fee_rate, "liquidity_usd": liq,
            "pool": leg["pool"],
        })
    return out


def has_any_swap_route(collateral_symbol: str, loan_symbol: str) -> bool:
    """True iff at least one venue can atomically sell this collateral into the loan token."""
    return bool(swap_route_candidates(collateral_symbol, loan_symbol))


# Aerodrome SlipStream SwapRouter (Base). Constructor arg of FlashLiquidatorProtocol v4;
# factory() verified on-chain 2026-08-14 to be the same factory AERODROME_LEGS resolves
# its pools through — a router/factory mismatch would make every pool above unroutable.
AERODROME_ROUTER_ADDRESS: str = "0xbe6d8f0d05cc4be24d5167a3ef062215be6d18a5"


# MW-FIX R4 (15.10.2026): токены пулов v5 вне периметра Morpho (V5_POOLS_MOONWELL) — только адрес для
# v5_pool_state (balanceOf) и ног; в whitelist/долги Morpho не входят.
V5_EXTRA_TOKENS: dict = {
    "AERO":    "0x940181a94a35a4569e4529a3cdfb74e38fd98631",
    "VVV":     "0xacfe6019ed1a7dc6f7b508c02d1b04ec88cc21bf",
    "MORPHO":  "0xbaa5cc21fd487b8fcc2f632f3f4e8d37262a0842",
    "VIRTUAL": "0x0b3e328455c4059eeb9e3f84b5543f74e24e7e1b",
    "MAMO":    "0x7300b37dfdfab110d83290a29dfb31b1740219fe",
    "rETH":    "0xb6fe221fe9eef5aba221c348ba20a1bf5e73624c",
    "WELL":    "0xa88594d404727625a9437c3f886c7643872296ae",   # NR (30.10): V5_POOLS_MOONWELL_THIN
}


def token_address(symbol: str) -> str | None:
    """symbol → token address across the collateral whitelist and the debt-token table."""
    if symbol in COLLATERAL_BY_SYMBOL:
        return COLLATERAL_BY_SYMBOL[symbol]
    for addr, info in DEBT_TOKENS.items():
        if info["symbol"] == symbol:
            return addr
    return V5_EXTRA_TOKENS.get(symbol)


def _symbol_for_address(addr: str) -> str | None:
    """Reverse token-address → symbol lookup over the config tables (multi-hop legs)."""
    if not addr:
        return None
    key = str(addr).lower()
    for table in (COLLATERAL_WHITELIST, DEBT_TOKENS):
        for a, info in table.items():
            if a.lower() == key:
                return info["symbol"]
    return {WETH_ADDRESS.lower(): "WETH", USDC_ADDRESS.lower(): "USDC",
            USDT_ADDRESS.lower(): "USDT", WBTC_ADDRESS.lower(): "cbBTC"}.get(key)


def route_liquidity_usd(collateral_symbol: str, debt_symbol: str) -> float:
    """Depth (USD) of the THINNEST pool on the configured collateral→debt route.

    A multi-hop route is only as deep as its narrowest leg, so the min is what limits an
    executable liquidation. Same-asset (X→X) round-trips are measured on their first leg.
    Pairs with no catalogued pool get UNKNOWN_POOL_LIQUIDITY_USD (thin, fail-small).
    """
    def _leg(a: str, b: str) -> float:
        return float(UNISWAP_POOL_LIQUIDITY_USD.get((a, b))
                     or UNISWAP_POOL_LIQUIDITY_USD.get((b, a))
                     or UNKNOWN_POOL_LIQUIDITY_USD)

    pair = (collateral_symbol, debt_symbol)
    if pair in TRIPLE_HOP_PATHS:
        int1, _f1, int2, _f2, _f3 = TRIPLE_HOP_PATHS[pair]
        s1, s2 = _symbol_for_address(int1), _symbol_for_address(int2)
        if not (s1 and s2):
            return UNKNOWN_POOL_LIQUIDITY_USD
        return min(_leg(collateral_symbol, s1), _leg(s1, s2), _leg(s2, debt_symbol))
    if pair in MULTI_HOP_PATHS:
        intermediate, _f1, _f2 = MULTI_HOP_PATHS[pair]
        mid = _symbol_for_address(intermediate)
        if not mid:
            return UNKNOWN_POOL_LIQUIDITY_USD
        if collateral_symbol == debt_symbol:     # same-asset round-trip: one leg, taken twice
            return _leg(collateral_symbol, mid)
        return min(_leg(collateral_symbol, mid), _leg(mid, debt_symbol))
    return _leg(collateral_symbol, debt_symbol)

# FIX-5.1: same-asset ликвидации (WETH/WETH, USDT/USDT, USDC/USDC).
# HF такой пары НЕ зависит от цены (обе ноги — один актив) → все ценовые
# триггеры/прокси (liq_price, oracle-гейты) невалидны. Позиции живут в watchlist
# с liq_price = oracle_price/hf (снэпшот для индексов/Gate 9), а стреляют ТОЛЬКО
# по подтверждённому on-chain HF<1 — sweeper-путём FIX-2.1 (same_asset_needs_onchain
# гейт в _try_execute_aio). Ликвидируемость возникает медленно (рост долга процентами)
# — ровно профиль slow-sweeper (73% рынка берётся на Δ≥6 блоков).
SAME_ASSET_PAIRS_ENABLED: bool = True
SAME_ASSET_SYMBOLS: set = {"WETH", "USDT", "USDC", "USDC.e", "DAI"}  # +USDC.e/DAI 2026-06-15 (стейбл-залог): same-asset стейбл фаерим только sweeper-путём, без битого X→X swap
# Промежуточный токен round-trip свопа (для depth-чека первой ноги в profit_simulator).
SAME_ASSET_INTERMEDIATE_SYMBOL: dict = {"WETH": "USDC", "USDT": "USDC", "USDC": "USDT", "USDC.e": "USDC", "DAI": "USDC"}


def is_same_asset_pair(collateral_symbol: str, debt_symbol: str) -> bool:
    """True для поддерживаемой same-asset пары (coll == debt из SAME_ASSET_SYMBOLS)."""
    return (
        SAME_ASSET_PAIRS_ENABLED
        and collateral_symbol == debt_symbol
        and collateral_symbol in SAME_ASSET_SYMBOLS
    )

# ─────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────

def _pair_class(collateral_symbol: str, debt_symbol: str) -> str:
    """Classify a liquidation pair for slippage/gas estimation."""
    correlated = {
        # Forward: LST collateral / base-asset debt
        ("wstETH", "WETH"), ("rETH", "WETH"), ("weETH", "WETH"),
        ("tBTC", "WBTC"),
        # Reverse: base collateral / LST debt (2026-06-03: were classified "volatile" → profit underestimated)
        ("WETH", "wstETH"), ("WETH", "rETH"), ("WETH", "weETH"),
        ("WBTC", "tBTC"),
    }
    if (collateral_symbol, debt_symbol) in correlated:
        return "correlated"
    major = {
        ("WETH", "USDC"), ("WETH", "USDC.e"), ("WETH", "USDT"),
        ("WBTC", "USDC"), ("WBTC", "USDC.e"), ("WBTC", "USDT"),
        ("WBTC", "WETH"),
        ("WETH", "WBTC"),  # $54M/day pool; symmetric with WBTC/WETH (2026-06-03: was "volatile")
    }
    if (collateral_symbol, debt_symbol) in major:
        return "major"
    if (collateral_symbol, debt_symbol) in MULTI_HOP_PATHS:
        return "multihop"
    return "volatile"


# Phase 6A: per-pair slippage based on pool liquidity class.
# Old model: global 0.2%/0.5%/1.0% — overestimated correlated pairs by 10-50×,
# underestimating profit and filtering out viable liquidations.
_SLIPPAGE_TIERS: dict[str, list[tuple[float, float]]] = {
    # (amount_threshold, slippage_rate) — last entry is fallback (no threshold)
    "correlated": [(10_000, 0.0002), (50_000, 0.0005), (float("inf"), 0.001)],
    "major":      [(500, 0.001), (5_000, 0.002), (20_000, 0.004), (float("inf"), 0.008)],
    "volatile":   [(500, 0.003), (2_000, 0.005), (float("inf"), 0.01)],
    "multihop":   [(500, 0.004), (2_000, 0.006), (float("inf"), 0.012)],
}


def estimate_slippage_rate(
    amount_usd: float,
    collateral_symbol: str | None = None,
    debt_symbol: str | None = None,
) -> float:
    """Per-pair slippage estimate. Falls back to old global model if symbols not given."""
    if collateral_symbol and debt_symbol:
        cls = _pair_class(collateral_symbol, debt_symbol)
        for threshold, rate in _SLIPPAGE_TIERS[cls]:
            if amount_usd < threshold:
                return rate
    # Legacy fallback
    if amount_usd < 500:
        return 0.002
    if amount_usd < 2000:
        return 0.005
    return 0.01


# Phase 6B: per-pair gas estimate for profit calculation.
# GAS_LIMIT_LIQUIDATION (1.2M) is the TX gas cap — it stays unchanged.
# This is the EXPECTED gas_used for accurate profit estimation.
# Based on production data: avg=389k, min=270k, max=625k.
_GAS_ESTIMATE_BY_CLASS: dict[str, int] = {
    "correlated": 350_000,   # simple swap, low routing
    "major":      400_000,   # single-hop, deep pools
    "volatile":   450_000,   # single-hop, thinner pools
    "multihop":   550_000,   # two swaps, higher base cost
}


def estimate_gas_used(
    collateral_symbol: str | None = None,
    debt_symbol: str | None = None,
) -> int:
    """Expected gas_used for profit simulation. NOT the tx gas limit."""
    if collateral_symbol and debt_symbol:
        cls = _pair_class(collateral_symbol, debt_symbol)
        return _GAS_ESTIMATE_BY_CLASS[cls]
    return 450_000  # conservative default


def get_swap_path_info(collateral_symbol: str, debt_symbol: str) -> dict:
    """
    Returns swap routing info for a collateral → debt pair.

    Priority: TRIPLE_HOP_PATHS > MULTI_HOP_PATHS > UNISWAP_FEE_TIERS > fallback.

    Returns:
        triplehop    — bool: True for 3-hop paths (adds intermediate2/fee3 keys)
        multihop     — bool: True for 2-hop or 3-hop paths
        fee_rate     — float: total effective fee across all legs
        intermediate  — str | None: first intermediate token address
        intermediate2 — str | None: second intermediate token (triple-hop only)
        fee1          — int: fee for first leg
        fee2          — int | None: fee for second leg
        fee3          — int | None: fee for third leg (triple-hop only)
    """
    if (collateral_symbol, debt_symbol) in TRIPLE_HOP_PATHS:
        int1, fee1, int2, fee2, fee3 = TRIPLE_HOP_PATHS[(collateral_symbol, debt_symbol)]
        return {
            "triplehop":     True,
            "multihop":      True,
            "fee_rate":      (fee1 + fee2 + fee3) / 1_000_000,
            "intermediate":  int1,
            "intermediate2": int2,
            "fee1":          fee1,
            "fee2":          fee2,
            "fee3":          fee3,
        }

    if (collateral_symbol, debt_symbol) in MULTI_HOP_PATHS:
        intermediate, fee1, fee2 = MULTI_HOP_PATHS[(collateral_symbol, debt_symbol)]
        return {
            "triplehop":     False,
            "multihop":      True,
            "fee_rate":      (fee1 + fee2) / 1_000_000,
            "intermediate":  intermediate,
            "intermediate2": None,
            "fee1":          fee1,
            "fee2":          fee2,
            "fee3":          None,
        }

    fee = UNISWAP_FEE_TIERS.get((collateral_symbol, debt_symbol))
    if fee is None:
        fee = UNISWAP_FEE_TIERS.get((debt_symbol, collateral_symbol))
    if fee is None:
        fee = 3000  # default fallback

    return {
        "triplehop":     False,
        "multihop":      False,
        "fee_rate":      fee / 1_000_000,
        "intermediate":  None,
        "intermediate2": None,
        "fee1":          fee,
        "fee2":          None,
        "fee3":          None,
    }


def get_fee_tier(collateral_symbol: str, debt_symbol: str) -> int:
    """Legacy single-hop fee lookup. Use get_swap_path_info() for new code."""
    return get_swap_path_info(collateral_symbol, debt_symbol)["fee1"]


def has_verified_swap_route(collateral_symbol: str, debt_symbol: str) -> bool:
    """True iff get_swap_path_info() for this pair returns a REAL route, not the
    fee=3000 PHANTOM fallback it silently returns for any pair missing from
    TRIPLE_HOP_PATHS/MULTI_HOP_PATHS/UNISWAP_FEE_TIERS. Same-asset pairs need no swap
    leg and are always real.

    Callers that treat get_swap_path_info()'s output as a tradeable route (rather than
    just a fee estimate) must check this first — otherwise a pair with no catalogued
    liquidity (e.g. Base LBTC, whose only real venue is Aerodrome, not Uniswap V3) gets
    priced through a pool that may not exist, instead of being skipped
    (Phase 5 §5.7 finding; mirrors core/adapters/morpho_adapter.py has_swap_route())."""
    if collateral_symbol == debt_symbol:
        return True
    return (
        (collateral_symbol, debt_symbol) in TRIPLE_HOP_PATHS
        or (collateral_symbol, debt_symbol) in MULTI_HOP_PATHS
        or (collateral_symbol, debt_symbol) in UNISWAP_FEE_TIERS
        or (debt_symbol, collateral_symbol) in UNISWAP_FEE_TIERS
    )


def is_stablecoin(symbol: str) -> bool:
    return symbol in STABLECOINS


# ─────────────────────────────────────────────
# Stage 5 — Flashloan MEV Expansion Layer
# ─────────────────────────────────────────────

# Aave event listener — Layer 1 refresh (poll Aave events to catch position changes)
EVENT_LISTENER_POLL_SEC: int = 30


# Oracle-DEX gap detector — minimum gap (fraction) to register as significant
ORACLE_GAP_ALERT_PCT: float = 0.005   # 0.5%: flag for monitoring

# DEX liquidity worker — how often to refresh Uniswap V3 pool spot prices.
# Pool TVL changes at LP-operation speed (minutes scale) — 120s is safe for Gate 2.
# Multicall3 batch (2026-06-03): all slot0 + balanceOf in ≤2 aggregate3 calls → poll body <1s.
DEX_LIQUIDITY_POLL_SEC: int = 60

# Watchlist health — max position age before watchdog forces refresh
WATCHLIST_MAX_AGE_SEC: int = 900       # 15 minutes

# Watchlist watchdog check interval
WATCHDOG_CHECK_SEC: int = 120


# ─────────────────────────────────────────────
# Stage 6A — RPC Latency Monitor
# ─────────────────────────────────────────────

# Seconds between proactive eth_blockNumber latency probes
RPC_MONITOR_INTERVAL: int = 30

# Timeout for each probe (seconds)
RPC_TIMEOUT_SEC: float = 2.0

# Penalty added to score per error (makes degraded RPCs sort last)
RPC_ERROR_PENALTY: float = 500.0

# Penalty applied to latency_ms on timeout/connection-error
RPC_TIMEOUT_PENALTY: float = 1000.0

# RPC is marked unhealthy when score exceeds this threshold
RPC_DEGRADED_THRESHOLD: float = 800.0

# ─────────────────────────────────────────────
# Stage 9 — HF Cross Liquidation Engine
# ─────────────────────────────────────────────

# Enable HF crossing detection (prev_hf >= 1 → hf < 1)
HF_CROSS_ENABLED: bool = True

# Minimum seconds between HF_CROSS events per borrower (de-dup)
HF_CROSS_COOLDOWN: int = 5

# Score bonus applied to opportunities detected via HF_CROSS path
HF_CROSS_SCORE_BONUS: int = 15

# ─────────────────────────────────────────────
# Stage 13 — Production Hardening
# ─────────────────────────────────────────────


# Max age (seconds) before a cache entry is considered stale
CACHE_MAX_AGE_SEC: int = 60

# Worker heartbeat timeout — worker is flagged unhealthy after this many seconds of silence
WORKER_HEARTBEAT_TIMEOUT_SEC: float = 120.0


# v12: Use liquidateBalancer() (0% flash fee) for these debt assets.
# WETH is always available in Balancer on Arbitrum — covers all corr-pairs.
# Saves 0.09% × debt_to_cover per liquidation (e.g. $540 per $600k).
# Balancer V2 Vault — same deterministic address on Base, confirmed on-chain 2026-08-05
# (code present + getProtocolFeesCollector() call succeeds). NOT deterministic like
# Multicall3 in general, but happens to match here — verified, not assumed.
BALANCER_VAULT_ADDRESS: str = "0xBA12222222228d8Ba445958a75a0704d566BF2C8"
BALANCER_LIQ_ENABLED: bool = False  # v12 liquidateBalancer — disabled: BAL#528 (no relayer auth)
BALANCER_LIQ_DEBT_ASSETS: frozenset[str] = frozenset({"WETH"})

# v15: liquidateBalancerDebt — NEW Balancer 0% fee liquidation (debt token FL).
# Different from v12 — does NOT use Aave relayer → no BAL#528 issue.
# Saves 0.09% per liquidation (e.g. $540 on a $600k position).
# All debt tokens supported that have Balancer liquidity on Arbitrum.
# ⚠ TODO (Phase 5.4, not yet done): this whitelist + "USDC.e"/"WBTC" symbols are carried
# over verbatim from the Arbitrum fork and are UNVERIFIED on Base — Base doesn't have
# USDC.e, and its canonical BTC asset is cbBTC, not WBTC (see COLLATERAL_ADDRESSES in
# services/compound_positions_fetcher.py). Balancer Vault per-asset depth on Base has not
# been checked; the wstETH/GHO incidents documented below (BAL#311/BAL#528 from
# insufficient Vault balance on Arbitrum) are exactly the failure mode a stale whitelist
# reproduces on a different chain — re-derive from real Base Balancer Vault balances
# against the actual Aave/Compound/Morpho debt-token whitelist before relying on this.
BALANCER_LIQ_DEBT_V2_ENABLED:       bool       = True
BALANCER_LIQ_DEBT_V2_ASSETS:        frozenset[str] = frozenset({
    "WETH", "USDC", "USDC.e", "USDT", "DAI", "WBTC",
    # wstETH REMOVED (2026-05-18, B-1 CRITICAL): Balancer Vault holds only 12.54 wstETH ($32K).
    # Any wstETH-debt position > $32K → always revert BAL#311 (insufficient flash loan).
    # wstETH debt now uses Aave FL via liquidate() (0.09% fee). Functionally correct.
    # GHO REMOVED (P2-6, Audit#81): Balancer reverts BAL#528 — insufficient GHO in Balancer pool.
    # GHO uses Aave V3 FL via liquidate() (0.09% fee).
})
# Safety margin applied to Balancer Vault balance before deciding if depth is sufficient.
# Used by both profit_simulator (precompute) and sniper_gates BAL gate (fire-time re-check)
# — single source of truth so both checks use the same threshold.
BALANCER_DEPTH_SAFETY_MARGIN:       float = 0.90

# ─────────────────────────────────────────────
# Batch Liquidations (Phase 1 — hot path, no presign)
# liquidateManyBalancer() bundles N positions into 1 TX.
# All batch members must share the same debt_asset (Balancer FL constraint).
# ─────────────────────────────────────────────
BATCH_ENABLED:                bool  = True
BATCH_MIN_SIZE:               int   = 2       # minimum positions to form a batch
BATCH_MAX_SIZE:               int   = 5       # maximum positions per batch TX
BATCH_GAS_LIMIT:              int   = 4_000_000  # gas cap: 5 × ~500k + 100k base; raised 2.5M→4M (weETH/WETH large-amount tick crossings)
BATCH_ORACLE_DEPTH_THRESHOLD: float = 0.980   # unconfirmed batch: all must be < 2% below liq_price

# 3-hop swap paths: (coll, debt) → (intermediate1, fee1, intermediate2, fee2, fee3)
# Used when the optimal route requires two intermediate hops (e.g. LST → WETH → stable → debt).
# Encoded as: coll→fee1→int1→fee2→int2→fee3→debt (89 bytes for UniswapV3 exactInput).
# Contract does not need changes — SwapRouter02.exactInput() handles arbitrary-length paths.
# Empty as of 2026-08-05 (Phase 5 continuation) — the only prior entry (wstETH→LUSD) was
# Arbitrum-only (LUSD doesn't exist on Base at all). No 3-hop route has been identified as
# necessary for Base's current whitelist (every collateral above resolves in <=2 hops).
# Populate when real data shows a 2-hop route is too thin for a specific pair.
TRIPLE_HOP_PATHS: dict[tuple[str, str], tuple] = {}

# Debt symbols where the Uniswap V3 swap path OOGs due to fragmented tick structure.
# Root cause (2026-05-23, BUG-SWAP-OOG): LUSD/USDC pool on Arbitrum has hundreds of
# fragmented ticks → ~450k gas at $997 swap, pushing total TX past 1.2M limit.
# FIX-2026-06-26: LUSD re-enabled via TRIPLE_HOP_PATHS for micro positions.
# Amount-based gate: skip only when debt_to_cover_usd > SWAP_OOG_LUSD_MAX_DEBT_USD.
# Pairs not in TRIPLE_HOP_PATHS remain blocked unconditionally by this set.
SWAP_OOG_SKIP_DEBT_SYMBOLS: frozenset[str] = frozenset()
SWAP_OOG_LUSD_MAX_DEBT_USD: float = 500.0  # LUSD OOG threshold: skip above $500 debt

# Alt fee tiers for swap sell leg — used by profit_simulator when primary pool is shallow.
# Primary pools defined in UNISWAP_FEE_TIERS; these are fallback fee tiers for the sell leg
# when the primary pool is drained during a cascade.
# Rebuilt 2026-08-05 (Phase 5 continuation) — only pairs with a verified real second
# Uniswap V3 pool at the alt fee tier are kept; Arbitrum-only symbols (WBTC-as-symbol,
# ARB) and unverified alt tiers were dropped rather than guessed.
BACKRUN_ALT_SELL_FEE: dict[tuple[str, str], int] = {
    ("WETH",   "USDC"): 3000,  # primary fee=500 (deep, $10M+ range); verified fee=3000 pool (0x6c561B44...) also exists as cascade-drain fallback
    ("wstETH", "WETH"): 500,   # primary fee=100 ($97.3k); verified fee=500 pool ($11.6k) as fallback
}

# ─────────────────────────────────────────────
# Strategy 9 — Aave Utilization Monitor
# ─────────────────────────────────────────────

# Poll Aave Data Provider every N seconds to check reserve utilization.
# Prevents burning gas on Panic(0x11) by proactively blocking before TX.
# Enables early unblock when utilization recovers (instead of full 6h wait).
UTILIZATION_MONITOR_ENABLED:           bool  = True
UTILIZATION_POLL_SEC:                  int   = 5       # poll interval (2026-05-04: 30s→5s, ловим transient util spikes на тонких reserves типа weETH; см. docs/Фиксы последовательно/После исполнений/2026-05-04_REVERT_pool_no_liquidity_weETH_staleness_analysis.md)
UTILIZATION_WARN_THRESHOLD:            float = 0.95    # > 95%  → TG warning
UTILIZATION_PROACTIVE_BLOCK_THRESHOLD: float = 0.995   # ≥ 99.5% → block without TX (fallback only when AVAILABILITY_GATE_ENABLED=False)
UTILIZATION_UNBLOCK_THRESHOLD:         float = 0.90    # < 90% sustained → early unblock

# 2026-05-04 — size-aware availableLiquidity gate (replaces binary util threshold)
# Когда True: util_monitor НЕ ставит proactive 6h block по threshold; вместо этого пишет
# availableLiquidity (raw underlying балансы aToken) в availability_cache, и sniper
# проверяет per-fire что availableLiquidity ≥ expected_withdraw × safety_margin.
# Reactive 6h block после реального pool_no_liquidity revert (receipt_collector) сохраняется как safety net.
AVAILABILITY_GATE_ENABLED:             bool  = True
AVAILABILITY_SAFETY_MARGIN:            float = 1.10    # avail must be ≥ expected_withdraw × 1.10
AVAILABILITY_MAX_AGE_SEC:              float = 30.0    # cache stale → fall back to binary gate
# GATE1 audit 2026-05-30 #7: warn when availability_cache age creeps toward MAX_AGE under RPC
# stress (util_monitor Multicall stretching). Below MAX_AGE so size-aware gate still active.
AVAILABILITY_AGE_ALERT_SEC:            float = 20.0
# GATE1 audit 2026-05-30 #2: TTL for in-flight soft reservations (cascade double-spend guard).
# Must be ≥ UTILIZATION_POLL_SEC (5s) so util_monitor re-polls the post-fire balance before the
# reservation lapses; kept modest so a reverted fire over-holds for only a few seconds.
AVAILABILITY_RESERVATION_TTL_SEC:      float = 8.0

# 2026-05-04 — thin-reserve protection.
# weETH/tBTC/rETH имеют тонкие reserves где util может скакать 0% → 100% → 0% за один блок.
# Между poll-ами (5s) и фактическим execution-ом транзиент полностью пропускается.
# Для этих ассетов используем агрессивный margin × THIN_RESERVE_SAFETY_MARGIN, чтобы avail
# должен быть кратно больше expected_withdraw — это даёт запас на транзиентный спайк.
# GATE1 audit 2026-05-30 #5: +rsETH/cbETH — тонкие/полу-делистнутые залоги (rsETH LT=0.1%,
# cbETH LT=0%). Если когда-либо ликвидируются, их shallow-резерв требует ×10 margin, не ×1.10.
THIN_RESERVE_SYMBOLS:                  set   = {"weETH", "tBTC", "rETH", "rsETH", "cbETH"}
THIN_RESERVE_SAFETY_MARGIN:            float = 10.0    # для weETH/tBTC/rETH: avail ≥ expected × 10

# GATE2 #4 (2026-05-31): держим три РАЗНЫХ по смыслу набора рядом, чтобы они не разъезжались
# при добавлении нового LST. Это НЕ один набор — у каждого своя семантика:
#   • THIN_RESERVE_SYMBOLS (выше) — жёсткий availability-margin в GATE 1 + thin флэт-доля в
#       legacy-ветке GATE 2 (для plain не-corr тонких пулов).
#   • LST_AERODROME_FLUID_SYMBOLS (ниже) — LST с Aerodrome+Fluid venue-роутингом (Phase 7,
#       2026-08-12: переименовано из LST_CAMELOT_FLUID_SYMBOLS — Camelot никогда не был
#       задеплоен на Base, заменён на Aerodrome SlipStream); profit_simulator И GATE 2
#       (через fire_swap_capacity_usd) читают для них ЖИВУЮ Aerodrome+Fluid ёмкость.
#   • _pair_class() correlated-set (см. def _pair_class) — пары с ×20 depth-множителем.
# weETH присутствует во всех трёх; wstETH/ezETH — только LST_AF; rETH/tBTC — LST/corr через
# _pair_class; rsETH/cbETH — только THIN (delisted, идут legacy-веткой). При новом LST —
# обновить все применимые наборы здесь.
LST_AERODROME_FLUID_SYMBOLS:           set   = {"weETH", "wstETH", "ezETH"}

# Phase 7 (2026-08-12): Aerodrome SlipStream pool tick spacing per (collateral, WETH) pair.
# SlipStream identifies pools by int24 tickSpacing, NOT uint24 fee like Uniswap V3 —
# see docs/2026-08-04_ARBITRUM_DECOUPLING_AND_PATCH_PLAN.md §5 finding 5. Verified
# on-chain via Factory(0x5e7BB104d84c7CB9B682AaC2F3d509f5F406809A, paired with
# SwapRouter 0xbe6d8f0d05cc4be24d5167a3ef062215be6d18a5).getPool() + liquidity() > 0,
# 2026-08-12. All entries here are the collateral/WETH leg used by
# liquidateAerodrome/liquidateSplit — the WETH→debt tail still goes through
# UNISWAP_FEE_TIERS.
#
# §7-R P1 (2026-08-12): the lookup in workers/decision_worker.py is ALWAYS keyed
# (collateral_symbol, "WETH") and only ever called for collateral_symbol in
# LST_AERODROME_FLUID_SYMBOLS (weETH/wstETH/ezETH today). The 4 entries below marked
# "pending venue support" are NEVER read by that lookup — cbETH/AAVE aren't in
# LST_AERODROME_FLUID_SYMBOLS, and LBTC/tBTC's real pools are keyed against cbBTC, not
# WETH (no code path builds a (symbol, "WETH") key for them). They're kept here as
# verified on-chain data for whichever future session adds non-WETH-out Aerodrome
# routing (see §7-R Session B item 7 in the patch plan) — the lookup itself is
# fail-closed (returns None → falls through to plain UniV3, does NOT default to
# tickSpacing=1), so a stale/unreachable entry here cannot silently mis-route.
AERODROME_TICK_SPACING: dict[tuple[str, str], int] = {
    ("wstETH", "WETH"): 1,     # pool 0x861A2922bE165a5Bd41b1E482B49216b465e1B5F, $2.87M liq
    ("weETH",  "WETH"): 1,     # pool 0xbD3cd0D9d429b41F0a2e1C026552Bd598294d5E0, $599k liq
    ("ezETH",  "WETH"): 1,     # pool 0xDC7EAd706795eDa3FEDa08Ad519d9452BAdF2C0d, dust liquidity (LT=0.001, near-dead reserve, matches UNISWAP_FEE_TIERS note)
    # ── pending venue support (§7-R P1): verified on-chain, but unreachable until a
    # future session adds non-WETH-out Aerodrome routing (contract only supports
    # collateral→WETH today) ──
    ("cbETH",  "WETH"): 1,     # pool 0x47cA96Ea59C13F72745928887f84C9F52C3D7348, $4.46M liq — cbETH not in LST_AERODROME_FLUID_SYMBOLS
    ("LBTC",   "cbBTC"): 1,    # pool 0xA44D3Bb767d953711EA4Bce8C0F01f4d7D299aF6 — LBTC's ONLY working swap route (zero UniV3 liquidity, see §5.7/§5.8); keyed to cbBTC, current lookup only ever queries "WETH"
    ("tBTC",   "cbBTC"): 1,    # pool 0x138aceE5573fA09e7F215965ff60898cc33c6330, deep vs UniV3's $24.3k — same cbBTC-keying issue as LBTC
    ("AAVE",   "WETH"): 200,   # pool 0x4a79B0168296c0eF7b8F314973B82aD406a29f1B, $953.7k liq — AAVE not in LST_AERODROME_FLUID_SYMBOLS
}

# FIX-2026-05-14-P3: fire-time pool liquidity pre-check (GATE 2 POOL_PRE_FIRE).
# `simulate_profit` filters by `pool_too_shallow` at decision time; this gate repeats the
# check immediately before fire (0x1A557354 was a $43k weETH/WETH flash that reverted
# Panic(0x11) 3× over May 4-5).
# Fraction = expected_swap_usd / pool_tvl. Lower fraction = stricter gate.
#
# GATE2 P0-фикс (2026-05-31): эти доли применяются ТОЛЬКО к plain deep парам (WETH/USDC,
# WBTC/USDC), где get_pool_tvl действительно live (is_primary=True). Для LST/correlated
# пар get_pool_tvl НАВСЕГДА статичен (is_primary=False), а плоская доля была в ~20-40×
# строже decision-time → блокировала легит LST-ликвидации. Теперь LST/corr идут через
# profit_simulator.fire_swap_capacity_usd() (живая Camelot+Fluid ёмкость / correlated-aware
# UniV3), НЕ через эти доли. См. gates/2026-05-31_AUDIT_GATE2_POOL_PRE_FIRE.md.
POOL_PRE_FIRE_FRACTION_THIN:           float = 0.05    # plain thin non-corr pools (legacy path)
POOL_PRE_FIRE_FRACTION_DEFAULT:        float = 0.15    # WETH/WBTC/etc. — deep pools tolerate larger swaps

# 2026-05-04 — minimum hold time for reactive (post-revert) blocks.
# Без этого util_monitor сразу после revert видит util=0% (transient прошёл) и снимает блок,
# создавая бесконечный цикл try→revert→clear→try→revert. MIN_HOLD не позволяет early-unblock
# первые N секунд после реактивного set-а. После — стандартная hysteresis 120s.
REACTIVE_BLOCK_MIN_HOLD_SEC:           float = 1800.0  # 30 мин

# 2026-05-04 — dust filter (gas-aware economic gate)
# Без этого фильтра отключение бинарного proactive blocking приведёт к стрельбе в dust
# ликвидации ($0.06 bonus при ~$0.015 gas → net loss).
# 2026-06-15: ВЫКЛЮЧЕН на время COVERAGE-режима (задача — проверить что пайплайн
# отрабатывает на ВСЕХ ликвидациях, включая пыль; заработок сейчас не цель). Снимает
# Gate 5/6/7 skip `dust_unprofitable` (profit < gas×3). Парно снижен mp_wei floor в
# position_breakdown_worker (0.5→0.0), иначе calldata требовала бы ≥$0.5 → on-chain
# revert. Структурный пол profit≥0 (MIN_PROFIT_USD) сохраняется — FL нельзя погасить
# в минус. ⚠️ ВЕРНУТЬ True для profit-режима. Риск: gas-bleed + чаще kill-switch
# (MAX_DAILY_LOSS_USD / MAX_CONSECUTIVE_REVERTS).
DUST_FILTER_ENABLED:                   bool  = False
DUST_FILTER_GAS_LIMIT:                 int   = 700_000  # средняя ликвидация tx (наблюдённая у конкурента 681k–733k)
DUST_FILTER_PROFIT_GAS_RATIO:          float = 3.0      # profit ≥ gas_cost × 3.0 → fire
DUST_FILTER_FALLBACK_ETH_USD:          float = 2400.0   # если WETH oracle отсутствует — для оценки gas USD

# ─────────────────────────────────────────────
# Stage 14 — Aave State Transition Engine
# ─────────────────────────────────────────────

# Poll interval for aave_state_listener (seconds)
# Can run at same cadence as aave_event_listener or faster for more reactive detection
AAVE_STATE_POLL_SEC: int = 30

# HF velocity thresholds (ΔHF/second)
# Negative = HF declining (approaching liquidation)
HF_VELOCITY_IMMINENT: float = -0.01    # < -0.01 → imminent liquidation
HF_VELOCITY_WARNING:  float = -0.005   # < -0.005 → warning

# Max HF readings stored per borrower for velocity computation
HF_HISTORY_MAXLEN: int = 20


# ─────────────────────────────────────────────
# Stage 18A — Chainlink SVR / Atlas Monitoring
# ─────────────────────────────────────────────

# Optional Atlas relay API URL (FastLane Protocol).
# Set in .env as ATLAS_API_URL=https://... to enable pre-confirmation bundle signals.
# Leave empty to run in on-chain heuristic-only mode (no API dependency).
ATLAS_API_URL: str = os.getenv("ATLAS_API_URL", "")

# Gas multiplier boost applied in decision_worker when SVR activity is "high"
# for a given asset (i.e., searchers are actively bundling oracle+liq on that asset).
SVR_GAS_BOOST: float = 1.5

# ── FIX-ATLAS-MISS (2026-07-26): детект Atlas/SVR-захвата ────────────────────
# Atlas (Chainlink SVR) разлочивает раунд (SecondaryRoundIdUpdated) и ликвидирует
# в ОДНОЙ транзакции — applied-цена до этой tx позицию не ликвидирует, окна для нас
# не существует. Такие «промахи» не упущенная прибыль (протокол рекаптурит ~99%
# бонуса, солверу ~3%) и обязаны исключаться из miss-метрик. См. .claude/ATLAS.md
# и разбор ARB/LINK 0x027DD3b7 2026-07-26 (блок 487967404).
ATLAS_ENTRYPOINT: str = "0x8ad1ae9d97c79aa68a0a151e83ff3942f68f86c1"   # metacall-вход (Arbitrum)
# 🔴 G4 (пролив 2026-09-02): на Base EntryPoint ДРУГОЙ, и его в коде не было вообще —
# `is_atlas_capture` сравнивала с арбитрумовским адресом и всегда возвращала False.
# Итог: 50 ликвидаций из 81 за 2 сентября ($31 457.88 = 98.6% всей премии дня) прошли
# через Atlas и легли в `missed_liquidations` как «конкуренты», а `is_atlas` остался 0.
# Base EntryPoint подтверждён ончейн 2026-09-01: name()="Atlas ETH", symbol()="atlETH"
# (см. .claude/ATLAS.md, раздел «Atlas НА BASE»). Селектор metacall тот же.
ATLAS_ENTRYPOINT_BASE: str = "0x583dcfef0d240dc80753f0f0b26513fee27d9b77"
# Детект идёт по МНОЖЕСТВУ: EntryPoint'ы обеих сетей плюс всё, что придёт из env.
# Проверять оба дешевле, чем ветвиться по CHAIN_ID, и безопаснее при форке кода.
ATLAS_ENTRYPOINTS: frozenset = frozenset(
    a.lower() for a in (
        ATLAS_ENTRYPOINT, ATLAS_ENTRYPOINT_BASE,
        *(x.strip() for x in os.getenv("ATLAS_ENTRYPOINTS_EXTRA", "").split(",")),
    ) if a and a.strip().startswith("0x")
)
ATLAS_METACALL_SELECTOR: str = "0x4317ca01"
# Известные ликвидаторы Atlas-сегмента (event.liquidator). Solver-контракт +
# vanity-боты, чью инфра-сигнатуру EntryPoint не ловит (ATLAS_SEED_ACTORS дашборда).
ATLAS_LIQUIDATORS: frozenset = frozenset({
    "0xd12810b19b596347a3afac206d3ca65d08594b3f",   # solver (proxy → 0xddef73a332…)
    "0x8888888881f14c72d1aee10be0011a261fec8886",   # vanity-бот со своим контрактом
})
# BR5 (2026-10-04, порт E1 Arbitrum): три исхода `is_atlas` — 1 / 0 / NULL («не проверено»).
# Без флага сбой `get_transaction` в `morpho_discovery._tx_router_info` пишет 0 («открытый
# промах») и кэширует сбой по хешу — повтора нет. С флагом: NULL + доразметка в треде
# дискавери через ATLAS_RECHECK_DELAYS_SEC; исчерпаны повторы — строка остаётся NULL.
ATLAS_TRI_STATE: bool = \
    os.getenv("ATLAS_TRI_STATE", "0").lower() in ("1", "true", "yes")
ATLAS_RECHECK_DELAYS_SEC: tuple = tuple(
    float(x) for x in os.getenv("ATLAS_RECHECK_DELAYS_SEC", "60,300,900").split(",") if x.strip())

# BR5 (2026-10-04, порт E1 Arbitrum): выжимка лога ±FIRE_LOG_WINDOW_SEC вокруг каждого файра
# и каждого подписанного выстрела по времени (B4b) → `logs/fires/<дата>_<id>.log`. Логи le-base
# не ротируются, но целиком переживают только до переезда/чистки — а разбор файра нужен неделями.
FIRE_LOG_EXTRACT: bool = \
    os.getenv("FIRE_LOG_EXTRACT", "0").lower() in ("1", "true", "yes")
FIRE_LOG_WINDOW_SEC: float = float(os.getenv("FIRE_LOG_WINDOW_SEC", "30"))
FIRE_LOG_RING_LINES: int = int(os.getenv("FIRE_LOG_RING_LINES", "60000"))

# BR2b (2026-10-05, BR0 §5.9 F9, порт N8 Arbitrum): клиенты web3 горячих путей (confirm Morpho, RBF,
# receipt/ресинк nonce, SVR-планировщик, sniper_oracle, oracle_tx, балансы операторов) —
# через services/web3_factory. true — без внутренних повторов web3 (5× ≥ 1.9 с на 403/429/таймауте):
# отказ узла сразу, дальше ротация вызывающего. false — как было. Строка [WEB3_RETRY] — в обоих.
WEB3_NO_RETRY: bool = \
    os.getenv("WEB3_NO_RETRY", "0").lower() in ("1", "true", "yes")

# BR2b (2026-10-05, BR0 §5.1 F1): балансы операторов в часовой проверке sniper_loop читал один узел
# (_ONCHAIN_READ_URL = Chainstack) одним try на все кошельки — 403 ронял весь блок (108 подряд с 30.09),
# кэш балансов (ставка, LANE_BY_BALANCE, алерт LOW) застыл. true — каждый кошелёк отдельно, ротация по
# OPERATORS_BALANCE_URLS (пусто = publicnode, blastapi, dRPC, Tenderly, warm), частичный успех,
# строка `[OPERATORS] balance check partial` с хостами отказов. false — как было.
OPERATORS_BALANCE_POOL: bool = \
    os.getenv("OPERATORS_BALANCE_POOL", "0").lower() in ("1", "true", "yes")
OPERATORS_BALANCE_URLS: str = os.getenv("OPERATORS_BALANCE_URLS", "")

# ── BR4 (2026-10-05, BR0 §5.2 F2, §5.9 F11; порт H2/G1/J3 Arbitrum): полосы и nonce ─────────────────
# NONCE_SAFE_RESYNC: (1) откат nonce при ошибке подписи/отмене (`reset_nonce_for`) — последний слот вниз,
#   иначе в пул свободных (выдаётся следующим первым); безусловный reset(n) при n+1 соседа в полёте
#   (каскад 8 кандидатов на 4 полосы) давал дубль; (2) ресинк после broadcast_fail/timeout — `pending`
#   максимумом по 2 узлам и ВВЕРХ тоже (было: один узел и только вниз — F2, nonce 14 подписан дважды);
#   (3) [NONCE_SYNC] раз в NONCE_SYNC_SEC чинит расхождение с цепью: вверх сразу, вниз — после простоя
#   полосы NONCE_SYNC_IDLE_SEC. false — как было; строка [NONCE_SYNC] печатается в обоих состояниях.
NONCE_SAFE_RESYNC: bool = \
    os.getenv("NONCE_SAFE_RESYNC", "0").lower() in ("1", "true", "yes")
NONCE_SYNC_SEC: float = float(os.getenv("NONCE_SYNC_SEC", "300"))
NONCE_SYNC_IDLE_SEC: float = float(os.getenv("NONCE_SYNC_IDLE_SEC", "180"))
# LANE_BALANCE_FIT (G1): кошелёк с ИЗВЕСТНЫМ (не старше LANE_BALANCE_MAX_AGE_SEC) балансом ниже
#   OPERATOR_LOW_ETH не получает выстрелов (выбор полос sniper_loop и svr_shot); неизвестный — годен;
#   негодны все — как было. Алерт «Operator ETH LOW» с суммой — уже есть (часовой [OPERATORS]).
LANE_BALANCE_FIT: bool = \
    os.getenv("LANE_BALANCE_FIT", "0").lower() in ("1", "true", "yes")
LANE_BALANCE_MAX_AGE_SEC: float = float(os.getenv("LANE_BALANCE_MAX_AGE_SEC", "7200"))
# LANE_COMMIT (LC, пролив 29.10 20:42): бюджет выстрела = баланс полосы минус gasLimit × maxFee её подписанных
#   и не севших tx (operator_pool.free_balance_wei; SVR/Moonwell/реактивный Morpho). Неоплатную tx SVR не
#   подписывает (skip lane_funds) — 29.10 такая встала в пул узла и держала nonce 0x3F41272b 54 с (cbETH $3 518
#   за ней). Обязательство снимается квитанцией, откатом nonce или через LANE_COMMIT_TTL_SEC. 0 — как было.
LANE_COMMIT: bool = os.getenv("LANE_COMMIT", "1").lower() in ("1", "true", "yes")
LANE_COMMIT_TTL_SEC: float = float(os.getenv("LANE_COMMIT_TTL_SEC", "60"))
# LOOP_YIELD (LY, пролив 29.10): отбор кандидатов Morpho — в потоке, гейт уступает loop после каждого кандидата
#   (sniper_loop). Пролив: loop стоял до 9.4 с, ack sequencer p90 193 мс. 0 — как было.
LOOP_YIELD: bool = os.getenv("LOOP_YIELD", "1").lower() in ("1", "true", "yes")
# KILL_STREAK_FIX (J3): серия ревертов kill switch — без `LIMIT 20`, `competitor` сбрасывает серию.
KILL_STREAK_FIX: bool = \
    os.getenv("KILL_STREAK_FIX", "0").lower() in ("1", "true", "yes")

# ─────────────────────────────────────────────
# Stage 19 — Orderflow Strategy Layer
# ─────────────────────────────────────────────

# Oracle TX Worker: polls Chainlink AnswerUpdated events → computes predicted HF
# for all watchlist positions inline → queues at-risk borrowers immediately.
ORACLE_TX_ENABLED: bool = True

# Stage 20 — Uniswap V3 WebSocket worker
UNISWAP_WS_ENABLED: bool = True
UNISWAP_WS_MIN_PRICE_DELTA: float = 0.001  # 0.1% min price change to publish DEX_PRICE_UPDATE

# Seconds between oracle event polls.
# 2026-05-26: 2 → 0.5. HTTP-only set_onchain_round_seen architectural fix.
# 2026-06-01: 0.5 → 0.25. sentinel-persist (sniper_loop) покрывает near-liq case
# (15ms polling), но oracle_tx_worker остаётся fallback для assets без forwarder
# coverage и для sentinel_timeout случаев. 0.25s = worst-case 250ms вместо 500ms.
# Стоимость: ~240 req/min на arb1 CDN (logs_pool HIGH), ≤4% slot budget — приемлемо.
ORACLE_TX_SCAN_SEC: float = 0.25
# HL-OL (28.10): oracle_logs_loop — в своём потоке/loop'е, не в hot loop (его TLS стоял там ~250 мс). 0 — как было.
ORACLE_LOGS_OWN_THREAD: bool = os.getenv("ORACLE_LOGS_OWN_THREAD", "1").lower() in ("1", "true", "yes")
# LH (02.11, services/local_head.py): голова для oracle_logs_loop/ORACLE_TX из потока newHeads (denim_feed) вместо
# eth_blockNumber на 4 Гц; голова старше MAX_AGE → RPC как раньше. RESCAN_WINDOW — сколько после нового блока
# oracle_logs_loop ещё переспрашивает getLogs (реплика узла могла не проиндексировать блок).
ORACLE_LOCAL_HEAD: bool = os.getenv("ORACLE_LOCAL_HEAD", "1").strip().lower() in ("1", "true", "yes")
ORACLE_LOCAL_HEAD_MAX_AGE_SEC: float = float(os.getenv("ORACLE_LOCAL_HEAD_MAX_AGE_SEC", "3.0"))
ORACLE_LOGS_RESCAN_WINDOW_SEC: float = float(os.getenv("ORACLE_LOGS_RESCAN_WINDOW_SEC", "0.8"))
# OM (02.11): один getLogs AnswerUpdated за оба поллера — oracle_logs_loop отдаёт логи ORACLE_TX (очередь);
# луп молчит дольше STALE → ORACLE_TX опрашивает сам. Откат: ORACLE_MERGE_POLLERS=0.
ORACLE_MERGE_POLLERS: bool = os.getenv("ORACLE_MERGE_POLLERS", "1").strip().lower() in ("1", "true", "yes")
ORACLE_MERGE_STALE_SEC: float = float(os.getenv("ORACLE_MERGE_STALE_SEC", "5.0"))
# OLR (13.11, полное ревью): потолок диапазона getLogs по узлу «подстрока хоста:блоков». blastapi (голова пула) отдаёт
# getLogs только на ≤10 блоков (11 → HTTP 400 -32600; проба с прода 13.11). Мерили 27.09 при блоке 2 с (20 с запаса),
# с блоком 0.2 с это 2 с: любая пауза → 400 → ротация → publicnode 403 (≤10 адресов), прочие 429 → назад на blastapi с
# тем же диапазоном → снова 400 (13.11 11:00–11:45: 421 круг blastapi→blastapi, «весь пул отказал» до 56× подряд).
# Теперь окно запроса режется под узел, отставание догоняется кусками. Пусто — без потолков (как было).
ORACLE_LOGS_RANGE_CAPS: dict = {
    k.strip().lower(): int(v) for k, v in (
        p.split(":", 1) for p in os.getenv("ORACLE_LOGS_RANGE_CAPS", "blastapi.io:10").split(",") if ":" in p)
    if k.strip() and int(v) > 0}

# FIX-PROLIV-DIAG-1 (2026-05-23): HARD BLOCK на ws_lead > X ms в SNIPER_GATE.
# Старый PASS_RISKY требовал И is_oracle_pending=True (сигнал preconf-фида),
# что в проливе ломалось когда feed disconnect'ил (silence 47s+) →
# is_oracle_pending=False → PASS_RISKY проходил → fire на протухший cache → revert.
# Hard block независимо от feed-сигнала: если WS oracle ушёл вперёд on-chain
# observation больше чем на 1000ms — стрелять нельзя, либо oracle на ходу,
# либо наш HTTP poll отстаёт, либо WSS даёт фантомные updates.
WS_LEAD_HARD_BLOCK_MS: float = 1000.0

# AUDIT-SVR-APPLY (2026-06-12, форензика ревёртов weETH/WETH 0x4B98 06-11):
# Часть фидов Aave Arbitrum — Chainlink DualAggregator (SVR): AnswerUpdated на
# агрегаторе НЕ означает, что AaveOracle уже читает новую цену — применение
# запаздывает на 2-31s+ (замер: WETH round 161542 — event block 472492530,
# применение только с 472492653, лаг 123 блока ≈31s). Проверка typeAndVersion()
# по всем CHAINLINK_FEEDS (2026-06-12): Dual — WETH/WBTC/LINK/ARB/AAVE;
# обычные OCR2 — ratio-фиды LST, tBTC, GMX. Для Dual-активов fire требует
# ПРИМЕНЁННУЮ цену (AaveOracle.getAssetPrice) — gate svr_price_not_applied
# в sniper_gates (FIX-SVR-APPLY).
# le-base (Base): этот блок — форензика с Arbitrum, унаследована как есть. На Base
# CHAINLINK_FEEDS не содержит WBTC/LINK/ARB вообще — для этих трёх символов множество
# ниже недостижимо (membership-проверка просто никогда не совпадёт), реально активны
# только WETH/AAVE. Оставлено нетронутым на случай появления WBTC/LINK/ARB фидов на Base.
# 🔴 ПЕРЕСОБРАН ПОД BASE 2026-09-01. Раньше здесь стоял арбитрумовский набор
# {WETH, WBTC, LINK, ARB, AAVE}, из которого на Base существуют только WETH и AAVE —
# и svr_apply_scheduler подписывался на ОДИН агрегатор. При этом замер `typeAndVersion()`
# по всем CHAINLINK_FEEDS показал: **каждый фид периметра, который вообще стримит
# AnswerUpdated, — DualAggregator 1.0.0**. Именно на них Atlas и забрал 43 из 70
# ликвидаций ночи 30/31.08 (94% премии), разлочивая цену внутри своей же metacall.
# Набор — заявка; svr_apply_scheduler._bootstrap ВСЁ РАВНО проверяет typeAndVersion()
# ончейн и молча выкидывает не-Dual, поэтому лишний символ здесь безвреден, а
# недостающий — это невидимый нам разлок.
DUAL_AGGREGATOR_ASSETS: frozenset = frozenset({
    "WETH", "AAVE", "SOL", "tBTC", "cbBTC", "cbXRP", "cbADA", "cbDOGE",
    # арбитрумовские — на Base таких фидов нет, membership просто не совпадёт
    "WBTC", "LINK", "ARB",
})
# Cutoff, если его не удалось прочитать из CutoffTimeSet. На Arbitrum было 30 с, на Base
# ЗАМЕРЕНО 10 с: transmit в блоке 50717969 (ts 1788225285), цена применилась в 50717975
# (ts 1788225297) — первый блок с ts > event_ts + 10. Блок с ts ровно +10 ещё не применил,
# что и есть строгое `recordedTimestamp + cutoffTime < block.ts`. Дефолт 30 с промахивался
# бы мимо момента применения на 20 с — то есть мимо всей гонки.
# CutoffTimeSet на этих агрегаторах не эмитился ни разу (0 логов за 9000 блоков).
# 🔴 CUT30 (05.11.2026): ≈04.11 19–20 UTC Chainlink поднял cutoff Dual на Base до 30 с — по цепи apply = T+16
# (WETH 04.11 17:01 T+6 → 05.11 T+16; cbHYPE r2473 53551408 → 53551424; cbZEC без разлока T+6 → T+16).
# CutoffTimeSet движок не увидел (рестарт 06:47 прочитал 10 с). На проде с 15:40 — .env, здесь — дефолт кода.
SVR_DEFAULT_CUTOFF_SEC: float = float(os.getenv("SVR_DEFAULT_CUTOFF_SEC", "30.0"))
# Будить Morpho на разлоке/cutoff. Разлок — единственный момент, когда новая цена
# становится читаемой для всех, кто не платит Atlas; для нас это ЕДИНСТВЕННЫЙ честный
# триггер на SVR-рынках. Доступный сегмент той ночи — $305 из $5 120, и его забирают
# девять ботов, заходящих в тот же блок сразу за разлоком Atlas.
SVR_MORPHO_WAKE: bool = os.getenv("SVR_MORPHO_WAKE", "1").lower() in ("1", "true", "yes")

# ── B4a (ревью le-base 27.09 §4.2): выстрел по времени — ТЕНЬ ────────────────────
# На AnswerUpdated Dual-фида: apply-блок N* = первый блок с ts > ts(transmit) + cutoff,
# HF всех Morpho-позиций фида по цене раунда (topics[1]), лог `[SVR_SHOT] would fire`.
# Отправки НЕТ. После N* — сверка: сменился ли oracle.price() рынка ровно в N*, и кто
# ликвидировал в N*/N*+1 (idx, пересечение с нашим списком). 0 = модуль молчит.
SVR_SHOT_SHADOW: bool = os.getenv("SVR_SHOT_SHADOW", "0").lower() in ("1", "true", "yes")
SVR_SHOT_VERIFY: bool = os.getenv("SVR_SHOT_VERIFY", "1").lower() in ("1", "true", "yes")
# Сверка запускается через столько секунд после ts(N*) — блок N*+1 уже запечатан.
SVR_SHOT_VERIFY_DELAY_SEC: float = float(os.getenv("SVR_SHOT_VERIFY_DELAY_SEC", "5.0"))
# Сколько кандидатов раунда печатать построчно (остальные — в сводке).
SVR_SHOT_LOG_MAX: int = int(os.getenv("SVR_SHOT_LOG_MAX", "10"))
# Порог «выстрелили бы»: HF по цене раунда ниже этого.
SVR_SHOT_HF_MAX: float = float(os.getenv("SVR_SHOT_HF_MAX", "1.0"))
# PF (08.11 пролив): перебор раунда — позиции, у которых и HF якоря, и оценка «якорь × отношение цен» > порога,
# без полного расчёта (cbBTC 5.9k позиций: 0.6 с → 4–6.8 с в пролив, план VT6 после разлока). 0 — выкл.
# Сверка полным перебором раз в N раундов при пустой очереди: `[SVR_SHOT] prefilter check … miss=` (должно быть 0).
# OFS (09.11 WETH 12691): фиды оракула рынка неизвестны (нет в кэше/снимке) → рынок не в цели раунда (fail-closed),
# дочитываются фоном. 0 — как было (неизвестный оракул считался читающим фид раунда → ложные цели LST/WETH).
SVR_SHOT_UNKNOWN_FEEDS_SKIP: bool = os.getenv("SVR_SHOT_UNKNOWN_FEEDS_SKIP", "1").lower() in ("1", "true", "yes")
SVR_SHOT_PREFILTER_HF: float = float(os.getenv("SVR_SHOT_PREFILTER_HF", "1.10"))
SVR_SHOT_PREFILTER_CHECK_EVERY: int = int(os.getenv("SVR_SHOT_PREFILTER_CHECK_EVERY", "20"))
# MSV (08.11, `.claude/MORPHO_STANDING_R1_PLAN.md`): стоящая пачка Morpho на R+1. shadow — `[MSV] shadow` на раундах
# MSV_ASSETS (лестница по ценам до раунда: HF ∈ [1, 1+MSV_REACH], ≤ MSV_LADDER_MAX, куски MSV_CHUNK); off — нет.
MSV_MODE: str = os.getenv("MSV_MODE", "shadow")
MSV_ASSETS: str = os.getenv("MSV_ASSETS", "cbBTC")
MSV_REACH: float = float(os.getenv("MSV_REACH", "0.02"))
MSV_LADDER_MAX: int = int(os.getenv("MSV_LADDER_MAX", "64"))
MSV_CHUNK: int = int(os.getenv("MSV_CHUNK", "8"))
# F17 (BR0 §5.12, 07.10): подтверждение цели перед подписью — тем же порогом SVR_SHOT_HF_MAX, а не полосой
# реактивного гейта MORPHO_HF_EXECUTION_THRESHOLD (0.9997): HF раунда — по точной цене раунда оракула рынка.
# 0 = как было; `[SVR_SHOT] hf_band would_keep|kept` и stats.hf_band — в обоих состояниях.
SVR_SHOT_HF_EXACT: bool = os.getenv("SVR_SHOT_HF_EXACT", "0").lower() in ("1", "true", "yes")
# Время блока Base детерминировано: ts(n) = genesis + 2·n (проверено: 51347148 →
# 1789483643, 50717969 → 1788225285). N* и его ts считаются без RPC.
BASE_GENESIS_TS: int = int(os.getenv("BASE_GENESIS_TS", "1686789347"))
BASE_BLOCK_TIME_SEC: int = int(os.getenv("BASE_BLOCK_TIME_SEC", "2"))
# С4b (31.10): после Denim (DENIM_ACTIVATION_TS) блок 200 мс по timestampMs, block.timestamp — секунды.
# Номер первого блока Denim — первый n с genesis + 2·n ≥ метки; его timestampMs — «родитель + 2 с»
# (Sepolia 21.10: 48418656 → ровно метка); после подтверждения цепью — якорь из заголовков (base_time.observe_head).
BASE_DENIM_BLOCK_MS: int = int(os.getenv("BASE_DENIM_BLOCK_MS", "200"))

# ── B4b (ревью le-base 27.09 §4.2): выстрел по времени — БОЕВОЙ ──────────────────
# Тот же раунд, что видит тень B4a, но для топ-кандидатов: свежее чтение позиции,
# oracle.price() × (цена раунда / применённая цена фида), план и calldata v5, подпись
# ЗАРАНЕЕ — и отправка в момент ts(N*) + SVR_SHOT_SEND_OFFSET_SEC. Работает только на v5
# (morpho_v5_active): ранняя посадка там = MorphoSkipped за ~94k газа, а не реверт.
# 0 = как было: тень (если SVR_SHOT_SHADOW) и реактивный путь H2.
SVR_SHOT_LIVE: bool = os.getenv("SVR_SHOT_LIVE", "0").lower() in ("1", "true", "yes")
# Момент отправки относительно ts(N*). Замер потока флешблоков 28.09 (20 блоков):
# батч 0 блока N приходит в ts(N)−1.96 с, последний батч — в ts(N)−0.44 с. Значит,
# «после последнего батча N*−1, до первого батча N*» = [ts(N*)−2.44, ts(N*)−1.96];
# −2.3 — с запасом ~50 мс на путь до секвенсера. Калибровать по `[SVR_SHOT] landed`.
SVR_SHOT_SEND_OFFSET_SEC: float = float(os.getenv("SVR_SHOT_SEND_OFFSET_SEC", "-2.3"))
# С4b: то же после Denim (N* ≥ первого блока Denim). Флешблоков нет: блок N* собирается между печатью N*−1
# (≈ t(N*)−0.23 с: С3 — блок приходит в US-East за 22–35 мс до timestampMs) и своей (≈ t(N*)−0.03).
# DN (04.11): дефолт −0.30 — замер E1/E4 на Sepolia (s03 §10–11): блок с меткой T принимает tx в [T−0.435; T−0.235],
# −0.30 — 100% в цель (запас ≈40 мс до позднего края, ≈80 до раннего); оценка −0.15 ошибалась на 200 мс.
# Калибровать по `landed` после 05.11.
SVR_SHOT_SEND_OFFSET_DENIM_SEC: float = float(os.getenv("SVR_SHOT_SEND_OFFSET_DENIM_SEC", "-0.30"))
# Сколько кандидатов раунда (по убыванию приза) готовить к выстрелу.
SVR_SHOT_LIVE_MAX: int = int(os.getenv("SVR_SHOT_LIVE_MAX", "3"))
# BR9d (05.10): совместная продажа выстрелов одного N*. Реплей BR9a: в раундах каскада 15.09 —
# 12, 20 и 36 целей cbXRP/USDC в одном N*, а потолок 3 и независимые планы (каждый на одном и том
# же состоянии пулов, хотя все продают один залог в одни пулы). 1 = confirm целей параллельно,
# план — по очереди на пулах ПОСЛЕ предыдущих выстрелов раунда (morpho_v5_router.consume_legs),
# полоса — по свободному остатку (резерв gasLimit × maxFee её выстрелов раунда), чаевые не выше
# предыдущего выстрела (порядок в блоке = порядок продажи в модели); потолок SVR_SHOT_JOINT_MAX.
# 0 = как было (SVR_SHOT_LIVE_MAX, независимые планы). `[SVR_SHOT] joint` — в обоих состояниях.
SVR_SHOT_JOINT: bool = os.getenv("SVR_SHOT_JOINT", "0").lower() in ("1", "true", "yes")
SVR_SHOT_JOINT_MAX: int = int(os.getenv("SVR_SHOT_JOINT_MAX", "12"))
# V6 (30.10): пачка MorphoBatchLiquidatorV6 по отрезанным целям раунда (за top SVR_SHOT_JOINT_MAX) —
# хвост после разлока Atlas (workers/v6_batch). Адрес — 0x27c5fA31… (деплой 30.10). V6_LANE — выделенная
# полоса (из pool_operators исключена, пока V6_BATCH_ENABLED). Стоящие — tx на каждый кадр до разлока
# со ставкой ниже metacall и maxPrice-порогом контракта; потолок V6_DAILY_CAP_USD/сут по балансу полосы.
MORPHO_V6_CONTRACT_ADDRESS: str = os.getenv("MORPHO_V6_CONTRACT_ADDRESS", "")
V6_BATCH_ENABLED: bool = os.getenv("V6_BATCH_ENABLED", "0").lower() in ("1", "true", "yes")
V6_STANDING_ENABLED: bool = os.getenv("V6_STANDING_ENABLED", "0").lower() in ("1", "true", "yes")
V6_LANE: str = os.getenv("V6_LANE", "").strip()
V6_STANDING_TIP_GWEI: float = float(os.getenv("V6_STANDING_TIP_GWEI", "0.01"))
V6_RACE_TIP_GWEI: float = float(os.getenv("V6_RACE_TIP_GWEI", "0.15"))
V6_POST_UNLOCK_SHOTS: int = int(os.getenv("V6_POST_UNLOCK_SHOTS", "3"))
V6_DAILY_CAP_USD: float = float(os.getenv("V6_DAILY_CAP_USD", "1.0"))
V6_MAX_CANDIDATES: int = int(os.getenv("V6_MAX_CANDIDATES", "60"))
# VS (02.11): сколько верхних мест раунда V6 НЕ берёт. −1 — как было (top SVR_SHOT_JOINT_MAX отдан v5).
# 0 — весь раунд: что Atlas взял в metacall, контракт отсеет на цепи (MorphoSkipped/BatchSkipped), а
# реактивный путь 1 (места 8–19) кладёт tx в k+2 (SP1) — стоять заранее можно только пачкой.
V6_SKIP_TOP: int = int(os.getenv("V6_SKIP_TOP", "-1"))
# Место наших tx относительно metacall Atlas в блоке разлока — TG не чаще раза в N секунд.
V6_PLACE_TG_EVERY_SEC: float = float(os.getenv("V6_PLACE_TG_EVERY_SEC", "600"))
V6_GATE_BPS: int = int(os.getenv("V6_GATE_BPS", "5"))
V6_MIN_EACH_USD: float = float(os.getenv("V6_MIN_EACH_USD", "0.05"))
V6_MIN_GROSS_USD: float = float(os.getenv("V6_MIN_GROSS_USD", "0.3"))
V6_MIN_PROFIT_USD: float = float(os.getenv("V6_MIN_PROFIT_USD", "0.05"))
V6_GAS_BASE: int = int(os.getenv("V6_GAS_BASE", "500000"))
V6_GAS_PER_ITEM: int = int(os.getenv("V6_GAS_PER_ITEM", "60000"))
V6_GAS_CAP: int = int(os.getenv("V6_GAS_CAP", "8000000"))
# GLS (09.11): лимит газа пачки V6 = формула × масштаб. Взятые пачки (11 шт., 30.10–08.11) тратили 0.32–0.62 лимита
# формулы; узел держит баланс полосы под весь лимит → ×0.8 даёт ставку ×1.25 на том же балансе, запас к худшему ≥22%.
# Доли «ожидаемый расход» (TIP/SPEND/PAYBACK_GAS_FRAC) пересчитываются (v6_batch.gas_frac). 1.0 — как было.
V6_GAS_LIMIT_SCALE: float = float(os.getenv("V6_GAS_LIMIT_SCALE", "0.8"))
# GLS2 (10.11, форк cbXRP 2398): масштаб V6_GAS_LIMIT_SCALE — только на базу и цели; газ ног роутера — ×V6_GAS_LEGS_MULT.
# Роутер недооценивает газ крупного свапа (пересечения тиков): минимум исполнения на форке — 1 нога 1.30M (×0.8 = 1.17M,
# нехватка газа), 2 ноги 1.86M (формула 1.905M), 4 ноги 2.07M (формула 2.164M; ×0.8 = 1.73M — status 0, сожжено 1.57M).
# Лимит = 0.8 × (база + n × цель) + 1.3 × ноги → запас ×1.12–1.22. Ожидаемый расход — от формулы (v6_batch.eff_gas).
V6_GAS_LEGS_MULT: float = float(os.getenv("V6_GAS_LEGS_MULT", "1.3"))
# GL3 (14.11): газ ног в лимите — без базы роутера V5_GAS_BASE 200k (база шла дважды: V6_GAS_BASE + 1.3 × (200k + ноги)).
V6_LEGS_NO_ROUTER_BASE: bool = os.getenv("V6_LEGS_NO_ROUTER_BASE", "1").lower() in ("1", "true", "yes")
# RRT (14.11): ноги пачки — по цене ставки гонки (доля реальной оценки плана на его газ), а не по газу 0: роутер дробил
# продажу на 4–8 свопов (0.8–1.9M газа), победители вне Atlas — 1–2 свопа. Форк cbBTC 16195: V7 одной ногой 333–712k.
V6_ROUTE_RACE: bool = os.getenv("V6_ROUTE_RACE", "1").lower() in ("1", "true", "yes")
V6_ROUTE_RACE_PCT: float = float(os.getenv("V6_ROUTE_RACE_PCT", "0.35"))
V6_ROUTE_RACE_MIN_GWEI: float = float(os.getenv("V6_ROUTE_RACE_MIN_GWEI", "2"))
V6_ROUTE_RACE_MAX_GWEI: float = float(os.getenv("V6_ROUTE_RACE_MAX_GWEI", "1000"))
V6_ROUTE_RACE_MIN_COVER: float = float(os.getenv("V6_ROUTE_RACE_MIN_COVER", "0.98"))
# SNAP (14.11): условная ставка чуть ниже круглого числа → шаг + 0.01 gwei (cbBTC 16222: 19.82 против 20.00).
# RE (14.11): ценность tx для ставки/окупаемости — min(приз по оракулу, оценка маршрута); форк 16195: $704 против $300–570.
V6_TIP_ON_ROUTE_EDGE: bool = os.getenv("V6_TIP_ON_ROUTE_EDGE", "1").lower() in ("1", "true", "yes")
V6_VT_TIP_SNAP_PCT: float = float(os.getenv("V6_VT_TIP_SNAP_PCT", "0.05"))
V6_VT_TIP_SNAP_MIN_GWEI: float = float(os.getenv("V6_VT_TIP_SNAP_MIN_GWEI", "1.0"))
# CAP7 (10.11, форк cbXRP 2398): контракт V7 (MorphoBatchLiquidatorV7) — batch(…, maxSeized): потолок изъятого
# залога пачки = сколько роутер продаёт выше oracle/LIF; цель на границе — частично. V6 брал цели ЦЕЛИКОМ: 154k cbXRP
# при глубине ≈11.5k → ProfitTooLow, откат за наш газ. 1 — адрес MORPHO_V6_CONTRACT_ADDRESS это V7 (новая сигнатура).
# 0 (V6) — потолка в контракте нет: план отбирает цели, чей ожидаемый залог влезает в ёмкость роутера (без частичных).
MORPHO_V6_CONTRACT_CAPPED: bool = os.getenv("MORPHO_V6_CONTRACT_CAPPED", "0").lower() in ("1", "true", "yes")
# LITE (17.11, исследование liquidator_market_analysis/base/gas_light_2026-11-17): MorphoLiteLiquidator — tx с ОДНОЙ
# целью (n=1, без потолка maxSeized, хопы V3) идут на него, а не на V7: liquidate с колбэком onMorphoLiquidate без
# флеш-займа, профит owner'у в той же tx (как V7 → SWEEP разносит по полосам). Форк (cbXRP 2822 / JitoSOL 14.11 / cbBTC 16195):
# 271k/384k/272k газа против 335k/451k/331k у V7 (−19%), профит тот же. Полосы — те же (операторы V7), nonce-цепочки те же.
# Ставка/окупаемость/потолок трат лайт-tx — от модели расхода V6_LITE_GAS_BASE + газ ног роутера (не доля лимита).
MORPHO_LITE_CONTRACT_ADDRESS: str = os.getenv("MORPHO_LITE_CONTRACT_ADDRESS", "")
V6_LITE_ENABLED: bool = os.getenv("V6_LITE_ENABLED", "0").lower() in ("1", "true", "yes")
V6_LITE_GAS_BASE: int = int(os.getenv("V6_LITE_GAS_BASE", "185000"))       # всё, кроме свопов (форк 2822: 280k − своп 93k + tx 21k − возврат слота залога)
V6_LITE_GAS_LIMIT_MULT: float = float(os.getenv("V6_LITE_GAS_LIMIT_MULT", "1.35"))   # лимит = ожидаемый × MULT
V6_LITE_MAX_HOPS: int = int(os.getenv("V6_LITE_MAX_HOPS", "4"))            # хопов во всех ногах вместе
V6_LITE_STOP_FILE: str = os.getenv("V6_LITE_STOP_FILE", "data/v6_lite_stop.json")   # /lite_stop — одиночные снова на V7
# LG2 (21.11, форк cbBTC 19326/19329): лайт-одиночка 1 нога × 2 хопа (cbBTC→WETH→USDC) тратит 306–336k газа, а модель
# роутера (база ног + хопы) давала лимит ≈0.9M против 435–474k у победителей той же схемы (0x80D79dcf, 0xe8711b02, 850 gwei,
# idx 3–8); пулы замера — Uniswap V3 (≈60–75k хоп). Ожидаемый газ лайта = V6_LITE_GAS_BASE + PER_HOP × хопов Uniswap +
# модель роутера для прочих площадок (SlipStream 200k — замера лайта нет). 0 — как было (газ ног роутера).
V6_LITE_GAS_PER_HOP: int = int(os.getenv("V6_LITE_GAS_PER_HOP", "80000"))
# Потолок = ёмкость роутера × V6_SEIZED_CAP_FRAC. Роутер продаёт ≥ V6_SEIZED_CAP_FULL ожидаемого — потолка нет (0).
V6_SEIZED_CAP_FRAC: float = float(os.getenv("V6_SEIZED_CAP_FRAC", "1.0"))
V6_SEIZED_CAP_FULL: float = float(os.getenv("V6_SEIZED_CAP_FULL", "0.98"))
V6_DEADLINE_AFTER_NSTAR_SEC: float = float(os.getenv("V6_DEADLINE_AFTER_NSTAR_SEC", "4"))
V6_SPRAY_AFTER_NSTAR_SEC: float = float(os.getenv("V6_SPRAY_AFTER_NSTAR_SEC", "1"))
V6_SUMMARY_DELAY_SEC: float = float(os.getenv("V6_SUMMARY_DELAY_SEC", "8"))
# VT6 (05.11, проба VT 23/23): пачка V6 раунда — validity tx (services/validity_tx) с условием «разлок Atlas этого
# раунда» (latestSecondaryRoundId агрегатора Dual ≥ R): секвенсер ставит её в ТОТ ЖЕ блок сразу за metacall, без
# реакции на поток (после Denim реакция = N+2). Нет разлока до N*+V6_VT_AFTER_NSTAR_BLOCKS — tx истекает, на цепь не
# попадает, nonce полосы откатывается. Вместо «стоящих» и гонок после разлока (их nonce встал бы за условной tx).
# Одна условная пачка на полосе за раз: второй раунд, пока первая ждёт, — skip vt_busy. Только после Denim.
V6_VT_ENABLED: bool = os.getenv("V6_VT_ENABLED", "0").lower() in ("1", "true", "yes")
# VTV (06.11): ставка VT6 = V6_VT_TIP_PCT × ценность пачки / лимит газа, в [V6_VT_TIP_FLOOR_GWEI, V6_VT_TIP_GWEI];
# дальше режет баланс полосы. V6_VT_TIP_GWEI — ПОТОЛОК (был фикс).
# VTA (06.11 cbXRP 2299): ценность = остатки Atlas, не весь раунд ($134 из $22k) → доля 2% → 35%: конкуренты за
# metacall платят 40–50% взятого (0xa27e $12 газа за $26, 0xabb0 $29 за $67); ставка на ЛИМИТ газа — фактический
# расход ниже (12 целей: 1.36M при лимите 4.24M), так что реальная доля < 35%.
V6_VT_TIP_GWEI: float = float(os.getenv("V6_VT_TIP_GWEI", "3000"))
V6_VT_TIP_PCT: float = float(os.getenv("V6_VT_TIP_PCT", "0.35"))
# VTA: в условную пачку — только цели с призом < V6_VT_LEFTOVER_MAX_USD (Atlas берёт верх раунда, остатки по 10
# блокам 05–06.11 всегда мельче и < $30), крупнейшие первыми, не больше V6_VT_MAX_ITEMS — лимит газа пачки падает
# с 3.6–5M до ~1–1.7M, тот же баланс полосы держит ставку ×2–3. 0 — весь раунд (как до VTA).
# Сумма призов этих целей < V6_VT_MIN_LEFTOVER_USD — пачку не ставим (Atlas заберёт всё, пустая посадка = газ).
# VTA2 (06.11 cbXRP 2300, блок 53774050): граница Atlas плавает $0.8…$93 (берёт 1…33 верхних) — вне Atlas ушли цели
# $70.8/$68.3/$38.2 (всего $318), а порог $30 их отрезал → 100. Лишние цели Atlas пачка отсеет на цепи (газ проверки).
V6_VT_LEFTOVER_MAX_USD: float = float(os.getenv("V6_VT_LEFTOVER_MAX_USD", "100"))
V6_VT_MAX_ITEMS: int = int(os.getenv("V6_VT_MAX_ITEMS", "16"))
V6_VT_MIN_LEFTOVER_USD: float = float(os.getenv("V6_VT_MIN_LEFTOVER_USD", "2"))
V6_VT_TIP_FLOOR_GWEI: float = float(os.getenv("V6_VT_TIP_FLOOR_GWEI", "1.0"))
V6_VT_TIP_MIN_GWEI: float = float(os.getenv("V6_VT_TIP_MIN_GWEI", "0.1"))
V6_VT_AFTER_NSTAR_BLOCKS: int = int(os.getenv("V6_VT_AFTER_NSTAR_BLOCKS", "10"))
# 05.11: окно условной tx у секвенсера mainnet — 15 с (75 блоков; basehub писал 60) → продление каждые ~13 с
VT_MAX_LIFETIME_BLOCKS: int = int(os.getenv("VT_MAX_LIFETIME_BLOCKS", "65"))
VT_REPLACE_BUMP: float = float(os.getenv("VT_REPLACE_BUMP", "1.2"))   # замена тем же nonce — tip выше (иначе underpriced)
# VTF (06.11): maxFee условной tx = base × VT_BASEFEE_MULT + tip (было 2×): tx ждёт до 15 с, допустимой становится в
# пролив, когда base растёт; платим фактический base — множитель влияет только на проверку баланса полосы.
VT_BASEFEE_MULT: float = float(os.getenv("VT_BASEFEE_MULT", "4.0"))
# VTR (06.11): продление ДО истечения — замена тем же nonce (ставка ×VT_REPLACE_BUMP) за VT_RENEW_LEAD_BLOCKS до ub,
# без слепого окна «истекла → переставили» (≥2 блока + повторы каждые ~13 с). Ставка ограничена
# VT_RENEW_MAX_MULT × исходной: выше — ждём истечения и ставим заново по исходной (одно окно раз в несколько циклов).
VT_RENEW_LEAD_BLOCKS: int = int(os.getenv("VT_RENEW_LEAD_BLOCKS", "5"))
VT_RENEW_MAX_MULT: float = float(os.getenv("VT_RENEW_MAX_MULT", "3.0"))
# VTL (06.11): доп. полосы VT6 (через запятую): одна условная пачка на полосу — без них второй одновременный раунд
# (пролив: cbBTC + WETH + …) получал skip vt_busy. Каждая — оператор Morpho и V6, из пула выстрелов исключается.
# VTM2 (08.11 пролив): цели ≥ V6_VT_LEFTOVER_MAX_USD вне VTS2 — своими условными tx цепочки VT6 (крупнейшие, до
# V6_VT_MID_MAX_ITEMS, кусками по V6_VT_MID_CHUNK), ставка — V6_VT_MID_TIP_PCT их приза; взятые Atlas контракт
# пропускает (GF: пустая ≈90k газа). cbXRP 2355: $7.2k за metacall 60–98 gwei; cbBTC 14506: $21.9k ушли в N+2. 0 — выкл.
V6_VT_MID_MAX_ITEMS: int = int(os.getenv("V6_VT_MID_MAX_ITEMS", "16"))
V6_VT_MID_CHUNK: int = int(os.getenv("V6_VT_MID_CHUNK", "8"))
V6_VT_MID_TIP_PCT: float = float(os.getenv("V6_VT_MID_TIP_PCT", "0.10"))
# потолок ставки средних: в 9 из 12 раундов пролива 08.11 средние взял Atlas → пустая посадка (≈90–150k газа) по этой
# ставке; за metacall конкуренты 60–98 gwei (cbXRP), N+2 — любая ставка наша (мы в блоке разлока)
V6_VT_MID_TIP_GWEI: float = float(os.getenv("V6_VT_MID_TIP_GWEI", "100"))
# VTN (08.11 WETH 12517): раунд без разлока → в N* крупные цели раунда пачками (без фильтра остатков Atlas). 0 — выкл.
V6_VT_NSTAR_MAX_ITEMS: int = int(os.getenv("V6_VT_NSTAR_MAX_ITEMS", "16"))
V6_VT_NSTAR_CHUNK: int = int(os.getenv("V6_VT_NSTAR_CHUNK", "8"))
# VTR2 (08.11): после разлока Atlas через N с продление условной пачки стоп — полоса свободна после окна ub (≤13 с),
# а не N*+10 (≈30 с). 0 — как было.
V6_VT_RELEASE_AFTER_UNLOCK_SEC: float = float(os.getenv("V6_VT_RELEASE_AFTER_UNLOCK_SEC", "1.0"))
# VTW3 (08.11): VTS2 с полосы, что держит < V6_VT_MIN_TIP_FRAC от «хочу», не ставим (полосу не занимает). 0 — как было.
V6_VTS2_WEAK_SKIP: bool = os.getenv("V6_VTS2_WEAK_SKIP", "1").lower() in ("1", "true", "yes")
V6_VT_EXTRA_LANES: tuple = tuple(a.strip().lower() for a in os.getenv("V6_VT_EXTRA_LANES", "").split(",") if a.strip())
# VTP (06.11): раунд с призом (сумма призов кандидатов плана) ниже порога полосу условной пачкой не занимает — прежняя
# гонка после разлока. 05.11 23:02 полосу держал cbADA $3, а tBTC 14035 ≈$20k получил vt_busy (не-Atlas ≈$190 ушли).
V6_VT_MIN_PRIZE_USD: float = float(os.getenv("V6_VT_MIN_PRIZE_USD", "25"))
# NFX (09.11): пачка VTN (крупные цели в N* без разлока) — не меньше этого приза (08:00 WETH 12691 ушла цель $0).
V6_VT_NSTAR_MIN_USD: float = float(os.getenv("V6_VT_NSTAR_MIN_USD", "25"))
# VTQ (08.11): главная полоса V6 — под раунды с призом ≥ V6_VT_MAIN_RESERVE_USD; мельче — сначала запасные, главная —
# если запасная не держит (баланс/слабая ставка). 0 — как было (главная всегда первая).
V6_VT_MAIN_RESERVE_USD: float = float(os.getenv("V6_VT_MAIN_RESERVE_USD", "5000"))
# VTC2 (08.11): полоса VT6 свободна, как только счётчик цепи прошёл nonce пачки (легла/снята), а не по окну ub;
# все полосы заняты, а держатель отработал (разлок/park) — его невзятые nonce снимаются пустой tx (≤ $V6_VT_CANCEL_MAX_USD).
V6_VT_FINISH_POLL: bool = os.getenv("V6_VT_FINISH_POLL", "1").lower() in ("1", "true", "yes")
V6_VT_FINISH_POLL_SEC: float = float(os.getenv("V6_VT_FINISH_POLL_SEC", "0.3"))
V6_VT_CANCEL_ON_DEMAND: bool = os.getenv("V6_VT_CANCEL_ON_DEMAND", "1").lower() in ("1", "true", "yes")
V6_VT_CANCEL_MAX_USD: float = float(os.getenv("V6_VT_CANCEL_MAX_USD", "5"))
V6_VT_CANCEL_BUMP: float = float(os.getenv("V6_VT_CANCEL_BUMP", "1.25"))
V6_VT_CANCEL_WAIT_SEC: float = float(os.getenv("V6_VT_CANCEL_WAIT_SEC", "2.5"))
# VTCA (09.11 ревью): потолок ВСЕЙ отмены = max(V6_VT_CANCEL_MAX_USD, доля приза раунда, ради которого снимаем);
# проверка до первой отправки (было — на каждую tx по очереди: частичная отмена, деньги потрачены, полоса занята)
V6_VT_CANCEL_PRIZE_PCT: float = float(os.getenv("V6_VT_CANCEL_PRIZE_PCT", "0.005"))
# VTH (09.11 cbXRP 2398): VTS2 — ГОЛОВОЙ цепочки VT6 (ложное условие держит все следующие nonce); 0 — последней, как было
V6_VTS2_HEAD: bool = os.getenv("V6_VTS2_HEAD", "1").lower() in ("1", "true", "yes")
# LEFT (13.11, ревью ночи 12→13.11): Atlas берёт ≤ V6_ATLAS_CAP ликвидаций за metacall (ровно 30 в 21 из 31 крупного
# раунда 06–13.11; цель крупнее минимального долга Atlas вне его — только на чужих рынках). Остальное разбирают боты за
# ним: $7.8k за 7 сут, ≈90% — в блоках +2…+5 по медиане 0.1 gwei; мы $0 — цепочка VT6 мертва за ложной головой VTS2.
# Цели ранга > CAP по призу — своей цепочкой на ОТДЕЛЬНОЙ полосе V6_VT_LEFT_LANE (голова VTS2 главной полосы их не
# держит), куски по V6_VT_LEFT_CHUNK, крупнейшие первыми, у каждой tx страж на самой мелкой своей цели. Повтор
# (scripts/left_replay_sim.py): полоса 0.10 ETH ≈ +$2.4–2.6k нетто за 7 сут. Пустая полоса / CAP 0 — выкл.
V6_ATLAS_CAP: int = int(os.getenv("V6_ATLAS_CAP", "0"))
V6_VT_LEFT_LANE: str = os.getenv("V6_VT_LEFT_LANE", "").strip().lower()
V6_VT_LEFT_CHUNK: int = int(os.getenv("V6_VT_LEFT_CHUNK", "8"))
V6_VT_LEFT_MAX_ITEMS: int = int(os.getenv("V6_VT_LEFT_MAX_ITEMS", "40"))
V6_VT_LEFT_MIN_USD: float = float(os.getenv("V6_VT_LEFT_MIN_USD", "5"))
V6_VT_LEFT_TIP_PCT: float = float(os.getenv("V6_VT_LEFT_TIP_PCT", "0.35"))
V6_VT_LEFT_TIP_GAS_FRAC: float = float(os.getenv("V6_VT_LEFT_TIP_GAS_FRAC", "0.5"))
V6_VT_LEFT_TIP_GWEI: float = float(os.getenv("V6_VT_LEFT_TIP_GWEI", "3000"))
# LS1 (16.11, ревью пролива 14–15.11 §6 п. 8–10): остатки cbBTC 22:09:14 ($6.7k, верхний кусок 8×$4.3k на лимит 1.08M)
# победители брали одиночками по 500–650 gwei на ≈260k газа, мы — кусками по 8 при расходе 0.49–0.69 лимита.
# Верхние цели (приз ≥ SINGLE_MIN_USD, не больше SINGLE_MAX) — одиночными tx цепочки LEFT. 0 — как было (куски).
# LS1G (16.11, решение владельца «не терять деньги на неуспехах»): одиночка — СО стражем на своей цели (взяли раньше нас →
# tx не включается, 0 газа). Цена — упущенное: ложный страж держит следующие nonce цепочки до истечения окна. Без стража
# (SINGLE_GUARD=0) пустая посадка ≈110k газа × ставка — до ≈$600 при потолке 3 000 gwei.
V6_VT_LEFT_SINGLE_MAX: int = int(os.getenv("V6_VT_LEFT_SINGLE_MAX", "3"))
V6_VT_LEFT_SINGLE_MIN_USD: float = float(os.getenv("V6_VT_LEFT_SINGLE_MIN_USD", "300"))
V6_VT_LEFT_SINGLE_GUARD: bool = os.getenv("V6_VT_LEFT_SINGLE_GUARD", "1").lower() in ("1", "true", "yes")
# LS1: лимит газа tx LEFT = BASE + n × PER_ITEM + V6_GAS_LEGS_MULT × ноги (без V6_GAS_LIMIT_SCALE). Посадки 10–15.11
# (6 с ликвидациями): расход 346k/2 цели, 446k/1, 560k/7, 586k/6, 900k/8 — 0.73–0.74 нового лимита (общий: 0.49–0.69).
# Узел держит баланс под лимит × maxFee — тугой лимит поднимает потолок ставки. Ставка/окупаемость — по прежней формуле.
# BASE ≤ 0 — общая формула (как было).
V6_VT_LEFT_GAS_BASE: int = int(os.getenv("V6_VT_LEFT_GAS_BASE", "300000"))
V6_VT_LEFT_GAS_PER_ITEM: int = int(os.getenv("V6_VT_LEFT_GAS_PER_ITEM", "50000"))
# LS1: доля приза на ставку для крупных tx LEFT (приз ≥ BIG_USD); победители остатков платили 41–62% премии.
V6_VT_LEFT_TIP_PCT_BIG: float = float(os.getenv("V6_VT_LEFT_TIP_PCT_BIG", "0.5"))
V6_VT_LEFT_BIG_USD: float = float(os.getenv("V6_VT_LEFT_BIG_USD", "500"))
# LS1: полоса — раунду с большей премией. 22:09 cbXRP ($876) потратил 0.157 из 0.20 ETH за 14 с до cbBTC ($6.7k).
# Раунд LEFT с призом < RESERVE_USD тратит (Σ ожидаемый газ × ставка по цепочке) не больше
# max(SMALL_FRAC, приз / RESERVE_USD) × V6_VT_BALANCE_USE баланса; лишние tx — с меньшей ставкой или вон. 0 — выкл.
V6_VT_LEFT_RESERVE_USD: float = float(os.getenv("V6_VT_LEFT_RESERVE_USD", "3000"))
V6_VT_LEFT_SMALL_FRAC: float = float(os.getenv("V6_VT_LEFT_SMALL_FRAC", "0.4"))
# ALB (21.11, форк cbBTC 19326): metacall Atlas (idx 2) продаёт ВЕСЬ изъятый залог в те же пулы до нас (113.7 cbBTC в
# 19326, 70.9 в 19311, 65.7 в 19329), а бюджет ёмкости LEFT начинался с нуля → оценка маршрута (ставка, окупаемость)
# по пулам ДО продажи Atlas: tx 8 целей «$18.6k» на 247 gwei легла за metacall и откатилась ProfitTooLow (−0.221 ETH),
# на форке в +2 та же tx дала бы $55. 1 — до плана LEFT бронировать в бюджете ёмкости залог целей ранга ≤ V6_ATLAS_CAP
# (их продаст Atlas); роутер не продаёт даже его — маршрут закрыт, tx LEFT на нём не строятся. 0 — как было.
V6_VT_LEFT_BOOK_ATLAS: bool = os.getenv("V6_VT_LEFT_BOOK_ATLAS", "1").lower() in ("1", "true", "yes")
# SP3 (21.11, рынок по цепи): малые порции. Одиночки LEFT — одной ногой роутера (малый залог, лайт с тугим лимитом);
# кусок LEFT — не больше CHUNK_MAX_PRIZE_USD суммарной премии (≈1 cbBTC залога на $2.5k): пачка 8 целей ≈7.8 cbBTC за
# metacall откатилась ProfitTooLow, 0x5ac9E032 16 целей idx 8 — −$447; одиночки 0.4–1.8 cbBTC на тех же местах — в плюсе.
V6_VT_LEFT_SINGLE_MAX_LEGS: int = int(os.getenv("V6_VT_LEFT_SINGLE_MAX_LEGS", "1"))       # 0 — как было (MORPHO_V5_MAX_LEGS)
V6_VT_LEFT_CHUNK_MAX_PRIZE_USD: float = float(os.getenv("V6_VT_LEFT_CHUNK_MAX_PRIZE_USD", "0"))   # 0 — как было
# SP3: места (RANK_FROM, V6_ATLAS_CAP] по призу — тоже LEFT: Atlas берёт меньше CAP, когда упирается (ночь 21.11: 8 и 17
# целей, места 9–30 — $113k по оракулу ушли чужим). Хвостом цепочки (Atlas взял → страж ложен, держит только себя),
# мелкие первыми; из «средних» главной полосы исключаются. 0 — как было (только ранг > CAP).
V6_VT_LEFT_RANK_FROM: int = int(os.getenv("V6_VT_LEFT_RANK_FROM", "0"))
# LS450 (21.11, рынок по цепи 20.11 14:00–21.11 05:00): победители за metacall ставят tip = баланс EOA ÷ лимит
# (0xe8711b02 0.52 ETH × 464k → 1 129 gwei, мы 0.40 × 1.457M → 248, idx 23). Одиночка LEFT — лимит газа не выше CAP:
# только лайт, чей ожидаемый расход × MARGIN ≤ CAP (2 хопа Uniswap ≈345k → лимит 450k, факт форка 306–336k); иначе
# (V7, хоп SlipStream, 3+ хопа) tx не ставим — с лимитом под CAP она упала бы по газу за полную ставку. 0 — выкл.
# Пачки LEFT отключаются .env V6_VT_LEFT_CHUNK=1 (каждая цель — одиночкой).
V6_VT_LEFT_SINGLE_GAS_CAP: int = int(os.getenv("V6_VT_LEFT_SINGLE_GAS_CAP", "0"))
V6_VT_LEFT_SINGLE_GAS_MARGIN: float = float(os.getenv("V6_VT_LEFT_SINGLE_GAS_MARGIN", "1.15"))
# LPR (21.11, tBTC 19292): полоса LEFT занята мелким раундом (cbXRP $107 за 2 с до раунда с $47k вне Atlas) — снять
# держателя пустыми tx по правилам главной полосы (V6_VT_PREEMPT_RATIO, V6_VT_CANCEL_MAX_USD/PRIZE_PCT). 0 — как было.
V6_VT_LEFT_PREEMPT: bool = os.getenv("V6_VT_LEFT_PREEMPT", "0").lower() in ("1", "true", "yes")
# L1T (21.11, решение владельца «одна одиночка на раунд»): полоса LEFT одна, ложный страж головы держит все следующие
# nonce — ставить не больше N tx на раунд, лучшие по выходу маршрута после продажи Atlas (ALB). 0 — вся цепочка.
V6_VT_LEFT_MAX_TXS: int = int(os.getenv("V6_VT_LEFT_MAX_TXS", "0"))
# VTM (09.11): пуш «пропуск раунда», если вне Atlas взяли ≥ $N (по книге), а мы — ничего. 0 — выкл.
V6_MISS_TG_MIN_USD: float = float(os.getenv("V6_MISS_TG_MIN_USD", "500"))
# P4M (17.11): замер цены стража P4 — пуш, когда страж (взят Atlas) не пустил цепочку, а её цели вне Atlas ≥ этой суммы.
V6_P4M_TG_MIN_USD: float = float(os.getenv("V6_P4M_TG_MIN_USD", "50"))
# VTQ2 (08.11): раунд ≥ V6_VT_MAIN_RESERVE_USD снимает держателя < порога сразу (не ждёт его разлока/park); 0 — нет.
V6_VT_PREEMPT_SMALL: bool = os.getenv("V6_VT_PREEMPT_SMALL", "1").lower() in ("1", "true", "yes")
# VTP3 (08.11): разлока нет за V6_VT_UNLOCK_WAIT_SEC после постановки, до N* > lead + V6_VT_PARK_MIN_BLOCKS — полоса
# отдаётся (park), к N* пачка ставится заново на свободную полосу. 0 — как было (держит до N*+10).
V6_VT_UNLOCK_WAIT_SEC: float = float(os.getenv("V6_VT_UNLOCK_WAIT_SEC", "5"))
V6_VT_PARK_MIN_BLOCKS: int = int(os.getenv("V6_VT_PARK_MIN_BLOCKS", "30"))
# VTF2 (08.11): весь газ взятой условной tx (base + tip) ≤ V6_VT_SPEND_PCT приза пачки на ожидаемый газ
# (лимит × V6_VT_SPEND_GAS_FRAC). 0 — без потолка.
V6_VT_SPEND_PCT: float = float(os.getenv("V6_VT_SPEND_PCT", "0.5"))
V6_VT_SPEND_GAS_FRAC: float = float(os.getenv("V6_VT_SPEND_GAS_FRAC", "0.6"))
# VTW4 (09.11 ревью): «слабая полоса» — ставка < min(V6_VT_MIN_TIP_FRAC × «хочу», V6_VT_WEAK_ABS_GWEI). «Хочу» считается
# на ожидаемый газ (0.25–0.6 лимита), а баланс держит весь лимит: 2385 VTS2 «хочу» 1733 gwei при 106 на полосе 0.2 ETH
# (за metacall конкуренты 7–98 gwei, cbBTC 225–282) — полоса 0.2 ETH была «слабой». 0 — как было (только доля).
# VTG2 (09.11): средние и хвост VT6 — с условием на долг крупнейшей своей цели: взята Atlas → tx не включается (0 газа)
V6_VT_GUARD_PRED: bool = os.getenv("V6_VT_GUARD_PRED", "1").lower() in ("1", "true", "yes")
V6_VTS2_MAX_LEGS: int = int(os.getenv("V6_VTS2_MAX_LEGS", "2"))     # VSL2 20.11: потолок ног плана VTS2 (0 — общий MORPHO_V5_MAX_LEGS)
V6_GAS_BASE_SINGLE: int = int(os.getenv("V6_GAS_BASE_SINGLE", "360000"))   # VSL2: база лимита V7 на 1 цель (0 — V6_GAS_BASE)
V6_VT_LEFT_GUARD_TOP: bool = os.getenv("V6_VT_LEFT_GUARD_TOP", "1").lower() in ("1", "true", "yes")   # LGT 20.11: страж LEFT и на крупнейшей цели
# VTW5 (09.11): первое окно условной пачки VT6 (блоков, 0.2 с) — разлок ложился через 6–15 блоков после постановки;
# 65 блоков держали главную полосу ~13 с. Без разлока — park (VTP3) и заново к N*. 0 — как было (окно секвенсера).
# WS2 (09.11): тёплый старт Morpho ждёт карту scoping до N с (было жёстко 60 — при медленном RPC скан снимка уходил
# при пустой карте → watchlist=0 и добор ≈30 мин после рестарта)
MORPHO_WARM_START_WAIT_SEC: float = float(os.getenv("MORPHO_WARM_START_WAIT_SEC", "300"))
V6_VT_FIRST_WINDOW_BLOCKS: int = int(os.getenv("V6_VT_FIRST_WINDOW_BLOCKS", "25"))
V6_VT_WEAK_ABS_GWEI: float = float(os.getenv("V6_VT_WEAK_ABS_GWEI", "60"))
# ── Ревью 10.11 (docs/fixes/2026-11-10_FULL_REVIEW_POUR_READINESS.md) ──
# P1 (Н1/Н7, WETH 12517): в N* (заход direct и переход unlock→nstar) вся цепочка — только условия по блоку [N*, N*+10],
# без стражей долга и условия VTS2 (Atlas в N* нет; страж, взятый чужим раньше нас, держал все nonce за собой); VTS2 —
# участник цепочки (не заменяется), бюджет каждой пачки VTN = баланс × use на свой лимит (узел проверяет каждую tx
# отдельно, проба 06.11). 0 — как было (стражи, замена VTS2, «свободно после цепочки»).
V6_VT_NSTAR_NO_GUARD: bool = os.getenv("V6_VT_NSTAR_NO_GUARD", "1").lower() in ("1", "true", "yes")
# P2 (Н2): ёмкость роутера — ОБЩАЯ на цепочку раунда по паре залог/долг: 2-я и следующие tx продают в пулы, сдвинутые
# предыдущими (ноги — приращение плана роутера), остатка нет — пачка не строится. 0 — каждая пачка от нетронутых пулов.
V6_VT_CHAIN_ROUTE_CAP: bool = os.getenv("V6_VT_CHAIN_ROUTE_CAP", "1").lower() in ("1", "true", "yes")
# P3 (Н4): очередь полосы — раунд с vt_busy ждёт освобождения полосы (до N* − lead), без разлока — заход в N* с повтором
# каждые 0.2 с до N*+2; крупный снимает держателя (и в режиме N*), если приз ≥ V6_VT_PREEMPT_RATIO × приза держателя.
V6_VT_WAIT_QUEUE: bool = os.getenv("V6_VT_WAIT_QUEUE", "1").lower() in ("1", "true", "yes")
V6_VT_PREEMPT_RATIO: float = float(os.getenv("V6_VT_PREEMPT_RATIO", "5"))
# P3.6: ложная голова после разлока (счётчик цепи стоит) и есть ожидающий раунд — цепочка снимается сразу, не по окну ub
V6_VT_FAST_CANCEL: bool = os.getenv("V6_VT_FAST_CANCEL", "1").lower() in ("1", "true", "yes")
# P4 (Н3, cbXRP 2355: вне Atlas $8.2k, наша цепочка мертва — страж головы на цели №2, её взял Atlas): в обычном раунде на
# ГЛУБОКОМ рынке (ёмкость роутера не урезала ни VTS2, ни средние) — один страж на всю цепочку, у головы, на САМОЙ МЕЛКОЙ
# цели средних; у остальных tx стражей нет (пачки, чьи цели взял Atlas, выходят по minGross ≈90k газа). Средние — до
# V6_VT_P4_MID_MAX_ITEMS, ставка — V6_VT_P4_MID_TIP_PCT приза. Чистый убыток таких раундов за сутки UTC ≥
# V6_VT_P4_DAILY_LOSS_USD — до 00:00 как было (стражи). Тонкий рынок / провал Atlas по цепи — как было. 0 — выкл.
V6_VT_P4: bool = os.getenv("V6_VT_P4", "1").lower() in ("1", "true", "yes")
V6_VT_P4_MID_MAX_ITEMS: int = int(os.getenv("V6_VT_P4_MID_MAX_ITEMS", "24"))
V6_VT_P4_MID_TIP_PCT: float = float(os.getenv("V6_VT_P4_MID_TIP_PCT", "0.20"))
V6_VT_P4_DAILY_LOSS_USD: float = float(os.getenv("V6_VT_P4_DAILY_LOSS_USD", "150"))
# SS (ревью пролива 10.11, cbXRP 2459 — Atlas взял 1 из 30, 29 целей $8.4k ушли 19 ботам одиночками по 5–255 gwei,
# мы одной VTS2 $764: маршрут «закрыт цепочкой», остальные пачки не строились): безубыточные одиночки ЗА VTS2.
# Досылаются после ушедшей цепочки (голова не ждёт), последними nonce; у каждой условия секвенсера (проверка — на
# состоянии прямо перед её исполнением): провал Atlas (условие VTS2), долг своей цели цел, цена КАЖДОГО пула маршрута
# не хуже порога. Порог — моделью роутера (тики, ФИКСИРОВАННЫЕ ноги tx последовательно): магистральные пулы сдвинуты на
# V6_VT_SAFE_MID_MOVE, пулы залога — на наибольший x ≤ V6_VT_SAFE_MAX_MOVE, при котором выход ≥ (долг + газ ×
# V6_VT_SAFE_GAS_MULT + V6_VT_SAFE_MIN_NET_USD) × (1 + V6_VT_SAFE_MODEL_BUF). Ложно → tx не включается ($0). N* — пустой tx.
# Форк cbXRP 2459 (scripts/fork_2459): половина запаса поровну на хопы — 0 «истинно и минус», но и все плюсы отсеяны.
# Свой путь `v6_vt_safe` и свой суточный стоп (основной стоп VT6 не трогают). 0 — выкл.
V6_VT_SAFE_SINGLES: bool = os.getenv("V6_VT_SAFE_SINGLES", "0").lower() in ("1", "true", "yes")
V6_VT_SAFE_MAX: int = int(os.getenv("V6_VT_SAFE_MAX", "4"))
V6_VT_SAFE_MIN_USD: float = float(os.getenv("V6_VT_SAFE_MIN_USD", "60"))
# SS2: ставка = V6_VT_SAFE_PROFIT_PCT модельного профита / ожидаемый газ (лимит × V6_VT_SAFE_TIP_GAS_FRAC; форк 2459:
# 774–959k из ≈1.5–1.9M), потолок V6_VT_SAFE_TIP_GWEI. Минус не делает: условие включения уже содержит газ по этой
# ставке на ПОЛНЫЙ лимит. Допуск цены пулов залога < V6_VT_SAFE_MIN_MOVE — ставка ½, ¼.
# SS3 (форк 2459, места по ставке): ставка — наибольшая, при которой допуск цены пулов залога ≥ V6_VT_SAFE_MIN_MOVE
# (продажа Atlas в блоке разлока сдвинула главный пул cbXRP на 3.2%), не выше доли профита и потолка; газ в пороге —
# V6_VT_SAFE_FLOOR_GAS_FRAC лимита (расход 0.51–0.63 лимита).
V6_VT_SAFE_PROFIT_PCT: float = float(os.getenv("V6_VT_SAFE_PROFIT_PCT", "0.6"))
V6_VT_SAFE_TIP_GAS_FRAC: float = float(os.getenv("V6_VT_SAFE_TIP_GAS_FRAC", "0.55"))
V6_VT_SAFE_MIN_MOVE: float = float(os.getenv("V6_VT_SAFE_MIN_MOVE", "0.04"))
V6_VT_SAFE_FLOOR_GAS_FRAC: float = float(os.getenv("V6_VT_SAFE_FLOOR_GAS_FRAC", "0.8"))
V6_VT_SAFE_TIP_GWEI: float = float(os.getenv("V6_VT_SAFE_TIP_GWEI", "150"))
V6_VT_SAFE_TIP_MAX_GWEI: float = float(os.getenv("V6_VT_SAFE_TIP_MAX_GWEI", "180"))   # потолок при продлении заменой
V6_VT_SAFE_GAS_MULT: float = float(os.getenv("V6_VT_SAFE_GAS_MULT", "1.0"))
V6_VT_SAFE_MIN_NET_USD: float = float(os.getenv("V6_VT_SAFE_MIN_NET_USD", "1.0"))
V6_VT_SAFE_MODEL_BUF: float = float(os.getenv("V6_VT_SAFE_MODEL_BUF", "0.01"))
V6_VT_SAFE_MID_MOVE: float = float(os.getenv("V6_VT_SAFE_MID_MOVE", "0.003"))
V6_VT_SAFE_MAX_MOVE: float = float(os.getenv("V6_VT_SAFE_MAX_MOVE", "0.15"))
V6_VT_SAFE_MAX_POOLS: int = int(os.getenv("V6_VT_SAFE_MAX_POOLS", "4"))
V6_VT_SAFE_DAILY_LOSS_USD: float = float(os.getenv("V6_VT_SAFE_DAILY_LOSS_USD", "30"))
# CB (10.11, экстраполяция пролива 08.11): узел проверяет баланс каждой условной tx при ПРИЁМЕ, а при ИСПОЛНЕНИИ в блоке
# каждой следующей tx нужен лимит × maxFee от баланса ПОСЛЕ трат предыдущих (взятая пачка ≈1M газа × 100 gwei ≈ 0.1 ETH):
# на 0.18 ETH в N* ложатся 1–2 тяжёлые tx. В N* (заход direct, добор VTN): порядок — по выигрываемой ценности на расход
# (цель «проиграна», если одиночка-конкурент поставит больше: V6_VT_CB_RIVAL_PCT приза на V6_VT_CB_RIVAL_GAS газа; WETH 12517:
# верх по 2222 gwei, средние — пачка 8.2 gwei), ставка каждой tx — от остатка баланса после ожидаемых трат предыдущих
# (лимит × V6_VT_CB_SPEND_FRAC; без выигрышных целей — пустой выход ≈V6_VT_CB_EMPTY_GAS). 0 — как было.
V6_VT_CHAIN_BUDGET: bool = os.getenv("V6_VT_CHAIN_BUDGET", "1").lower() in ("1", "true", "yes")
V6_VT_CB_SPEND_FRAC: float = float(os.getenv("V6_VT_CB_SPEND_FRAC", "0.9"))
V6_VT_CB_EMPTY_GAS: int = int(os.getenv("V6_VT_CB_EMPTY_GAS", "100000"))
V6_VT_CB_RIVAL_PCT: float = float(os.getenv("V6_VT_CB_RIVAL_PCT", "0.05"))
V6_VT_CB_RIVAL_GAS: int = int(os.getenv("V6_VT_CB_RIVAL_GAS", "400000"))
# SNC (09.11): застрявший nonce полосы пула (KEY_1 314: 9 ч мертва) — снятие пустой tx себе (services/lane_unstick.py)
LANE_UNSTICK_ENABLED: bool = os.getenv("LANE_UNSTICK_ENABLED", "1").lower() in ("1", "true", "yes")
LANE_UNSTICK_HITS: int = int(os.getenv("LANE_UNSTICK_HITS", "2"))
LANE_UNSTICK_MIN_SEC: float = float(os.getenv("LANE_UNSTICK_MIN_SEC", "60"))
LANE_UNSTICK_COOLDOWN_SEC: float = float(os.getenv("LANE_UNSTICK_COOLDOWN_SEC", "120"))
LANE_UNSTICK_STEPS_GWEI: str = os.getenv("LANE_UNSTICK_STEPS_GWEI", "1,3,8,20,50")
LANE_UNSTICK_MAX_USD: float = float(os.getenv("LANE_UNSTICK_MAX_USD", "1.0"))
# VT6-N*: разлока Atlas нет за V6_VT_NSTAR_LEAD_BLOCKS до N* → пачка заменяется условием block ≥ N* (цена по cutoff),
# ставка — SVR_DENIM_TAIL_TIP_PCT призов раунда на газ (путь 1 без разлока, тот же блок N*, без риска опоздания)
V6_VT_NSTAR: bool = os.getenv("V6_VT_NSTAR", "1").lower() in ("1", "true", "yes")
V6_VT_NSTAR_LEAD_BLOCKS: int = int(os.getenv("V6_VT_NSTAR_LEAD_BLOCKS", "10"))
V6_VT_BALANCE_USE: float = float(os.getenv("V6_VT_BALANCE_USE", "0.9"))
# VTE (06.11, cbXRP 2300): пачку VT6 поставили на 25 мс ПОЗЖЕ metacall Atlas (разлок через 2.0–2.9 с после transmit,
# наша постановка 0.5–2.9 с) → условие уже истинно → обычная tx → N+2 вхолостую ($2.90). Горячий путь без RPC:
# полосы регистрирует фоновый v6_lanes на старте; балансы полос — кэш (обновление раз в V6_BAL_REFRESH_SEC и сразу
# после своей tx); hotVars агрегаторов Dual — кэш раз в V6_HOT_REFRESH_SEC (сверка с раундом ±V6_HOT_ROUND_SLACK).
V6_LANE_KEEPER_SEC: float = float(os.getenv("V6_LANE_KEEPER_SEC", "2.0"))
V6_BAL_REFRESH_SEC: float = float(os.getenv("V6_BAL_REFRESH_SEC", "60"))
V6_BAL_CACHE_MAX_AGE_SEC: float = float(os.getenv("V6_BAL_CACHE_MAX_AGE_SEC", "180"))
V6_HOT_REFRESH_SEC: float = float(os.getenv("V6_HOT_REFRESH_SEC", "300"))
V6_HOT_ROUND_SLACK: int = int(os.getenv("V6_HOT_ROUND_SLACK", "50"))
# HVR (07.11): упавшее чтение hotVars (старт 07:53 — publicnode не ответил, кэш 0 на 5 мин) — повтор только упавших.
V6_HOT_RETRY_SEC: float = float(os.getenv("V6_HOT_RETRY_SEC", "15"))
# PSW2 (06.11): профит owner → полосы сразу после взятия с профитом (services/owner_sweep_trigger → отдельный процесс
# scripts/owner_profit_sweep.py .env --go); cron остаётся подстраховкой. Лог — SWEEP_LOG (деф. ~/probes/sweep/cron.log).
# VTC (06.11): VT6 цепочкой на одной полосе — остатки Atlas с призом ≥ V6_VT_SINGLE_MIN_USD (до V6_VT_SINGLE_MAX штук,
# крупнейшие) — отдельными условными tx со ставкой от СВОЕГО приза (доля V6_VT_SINGLE_TIP_PCT / лимит газа tx,
# потолок V6_VT_SINGLE_TIP_GWEI), остальное — хвостовая пачка последним nonce. Проба VTC 06.11: секвенсер проверяет
# баланс КАЖДОЙ условной tx отдельно (цепочка 3 × 60% баланса принята), цепочка ложится в один блок подряд.
# cbXRP 2301: одиночные конкуренты 16–85 gwei забрали $2.15k остатков, наша пачка 7.74 gwei — $69. 0 — выкл.
# VTB (06.11): VT6 не под V6_DAILY_CAP_USD (убыль баланса — для «стоящих»): в пролив прибыльные посадки тратят много
# газа. Стоп VT6 — только по чистому убытку за сутки UTC: газ − профит ≥ V6_VT_DAILY_NET_LOSS_USD (0 — без стопа).
V6_VT_DAILY_NET_LOSS_USD: float = float(os.getenv("V6_VT_DAILY_NET_LOSS_USD", "60"))
# DSF (16.11, решение владельца «минимум потерь»): стоп проверялся только на старте цепочки — стоящие в пуле цепочки
# уводили убыток за порог. Теперь факт дня + худший случай цепочек в пуле (все невзятые tx легли пустыми по
# V6_VT_EMPTY_WORST_GAS × (base + tip × VT_REPLACE_BUMP)) ≤ порога; новая цепочка урезается до остатка.
V6_VT_EMPTY_WORST_GAS: int = int(os.getenv("V6_VT_EMPTY_WORST_GAS", "130000"))
V6_VT_SINGLE_MIN_USD: float = float(os.getenv("V6_VT_SINGLE_MIN_USD", "30"))
V6_VT_SINGLE_MAX: int = int(os.getenv("V6_VT_SINGLE_MAX", "4"))
V6_VT_SINGLE_TIP_PCT: float = float(os.getenv("V6_VT_SINGLE_TIP_PCT", "0.35"))
V6_VT_SINGLE_TIP_GWEI: float = float(os.getenv("V6_VT_SINGLE_TIP_GWEI", "3000"))
# VTG (06.11 tBTC 14234, блок 53935707): ставка VT6 считалась как доля приза на ЛИМИТ газа (одиночная tx 2.02M =
# база 500k + ноги свапа tBTC) → «хочу» 5.74 gwei при балансе 0.106 ETH; конкуренты за metacall ставят 6–20.6 и
# забрали все остатки. Ставка теперь от ОЖИДАЕМОГО расхода = лимит × V6_VT_TIP_GAS_FRAC (cbXRP 2301: 1.45M из
# 3.06M ≈ 0.47); баланс полосы по-прежнему проверяется по лимиту (так считает секвенсер).
V6_VT_TIP_GAS_FRAC: float = float(os.getenv("V6_VT_TIP_GAS_FRAC", "0.5"))
# VTG: полоса, баланс которой держит ставку головы цепочки < V6_VT_MIN_TIP_FRAC × «хочу», раунд не берёт —
# tBTC 14235 на KEY_3 (0.0046 ETH): tip 2.0 при «хочу» 5.99, 3 пустые посадки, продление — insufficient funds.
V6_VT_MIN_TIP_FRAC: float = float(os.getenv("V6_VT_MIN_TIP_FRAC", "0.5"))
# VTS (06.11 разбор 14234 по цепи): одиночные конкурентов со свапом тратят 230–415k газа (лимит нашей одиночной
# tBTC 2.02M) и ставят 20.6 gwei ≈ 23% приза; при доле 0.5 лимита наша ставка 12–16 gwei проигрывала $68/$64/$54.
# Доля ожидаемого расхода для одиночных — отдельно (хвост-пачка остаётся на V6_VT_TIP_GAS_FRAC).
V6_VT_SINGLE_TIP_GAS_FRAC: float = float(os.getenv("V6_VT_SINGLE_TIP_GAS_FRAC", "0.25"))
# VTP (07.11, cbXRP 2322): tx VT6 ставится, только если приз её целей ≥ V6_VT_PAYBACK_MULT × ожидаемого газа ВЗЯТОЙ
# tx (лимит × V6_VT_PAYBACK_GAS_FRAC × (base + своя ставка) × ETH). Взятая пачка платит ≈1M газа за продажу залога
# (cbXRP: 1 ликвидация 1.11M, 3 — 1.45M, 6 — 1.86M); пыль 2322 ($24 при ≈$19 газа) взяла 1 цель: +$3.07 − $17.32.
# Бэктест 27 tx 05–07.11: M=1.5/2.0 отсекают только пыль 2322 и 2328 (+$15.65), M=3 — уже прибыльную пыль 2323 (+$41).
# 0 — выкл.
V6_VT_PAYBACK_MULT: float = float(os.getenv("V6_VT_PAYBACK_MULT", "2.0"))
V6_VT_PAYBACK_GAS_FRAC: float = float(os.getenv("V6_VT_PAYBACK_GAS_FRAC", "0.5"))
# GF (07.11): то же условие — НА ЦЕПИ. При подписи каждой пачки V6 (гонка, VT6, замена) minGross контракта поднимается
# до MULT × газа взятой tx при её ставке (лимит × V6_VT_PAYBACK_GAS_FRAC × (base + tip) × ETH). Контракт считает премию
# целей в блоке исполнения до флеш-займа: цели уже забрал Atlas/чужой → BatchSkipped(min_gross) ≈90k газа, а не
# продажа залога за ≈1M+ (2322: взята 1 цель $3.07 за $17.36 газа). 1.2 — запас на комиссию/проскальзывание свапа
# (премия считается по оракулу). 0 — выкл. (minGross = V6_MIN_GROSS_USD, как было).
V6_MIN_GROSS_GAS_MULT: float = float(os.getenv("V6_MIN_GROSS_GAS_MULT", "1.2"))
# VTS2 (07.11, ALS + проба 85ffcd2a): провалы Atlas — пачка V6 на топ-K целей раунда ПОСЛЕДНЕЙ tx цепочки VT6 с
# условием validity tx на долг цели №RANK в Morpho (borrowShares ≥ SHARE_FRAC от плана). Atlas взял верх (обычный
# раунд) — условие ложно, tx не включается, газа 0; провал (cbXRP 2325: Atlas взял 1 позицию, за metacall ушло $8.4k
# по 60–193 gwei) — tx ложится сразу за metacall. Ставка — доля призов целей №RANK..K, потолок — баланс полосы
# (лимит × maxFee ≤ баланса). Бэктест после Denim: при балансе 0.10–0.15 $0, 0.20 → +$3.0–3.7k, 0.40 → +$5.4–6.0k
# (только 2325). Не продлевается заменой (ставку не поднять) — после истечения ставится заново.
V6_VTS2_ENABLED: bool = os.getenv("V6_VTS2_ENABLED", "0").lower() in ("1", "true", "yes")
V6_VTS2_TOP_K: int = int(os.getenv("V6_VTS2_TOP_K", "5"))
V6_VTS2_RANK: int = int(os.getenv("V6_VTS2_RANK", "2"))
V6_VTS2_MIN_USD: float = float(os.getenv("V6_VTS2_MIN_USD", "500"))
V6_VTS2_TIP_PCT: float = float(os.getenv("V6_VTS2_TIP_PCT", "0.35"))
V6_VTS2_TIP_GWEI: float = float(os.getenv("V6_VTS2_TIP_GWEI", "3000"))
V6_VTS2_SHARE_FRAC: float = float(os.getenv("V6_VTS2_SHARE_FRAC", "0.5"))
# VTD (06.11, сутки по цепи 05.11 15:40 → 06.11 15:40, 19 раундов Atlas): пыль вне Atlas $1–10 (≈73 поз., ≈$395) берут
# пачками по 0.4–6 gwei (0xde14, 0x87cb, 0xe4ce); в общем хвосте по 25–35 gwei каждая взятая стоит ≈$7 газа — минус.
# Цели с призом [V6_VT_DUST_MIN_USD, V6_VT_DUST_MAX_USD) — ОТДЕЛЬНОЙ пачкой со своей ставкой V6_VT_DUST_TIP_GWEI (выше
# сборщиков пыли, макс. 6.0), до V6_VT_DUST_MAX_ITEMS; хвост — только цели ≥ V6_VT_DUST_MAX_USD. Цепочка по убыванию
# ставки → пыль последним nonce. Модель суток: хвост +$799, пыль +$107 (против +$737 без пыли). 0 в MAX_USD — выкл.
V6_VT_DUST_MAX_USD: float = float(os.getenv("V6_VT_DUST_MAX_USD", "10"))
V6_VT_DUST_MIN_USD: float = float(os.getenv("V6_VT_DUST_MIN_USD", "1"))
V6_VT_DUST_MAX_ITEMS: int = int(os.getenv("V6_VT_DUST_MAX_ITEMS", "40"))
V6_VT_DUST_TIP_GWEI: float = float(os.getenv("V6_VT_DUST_TIP_GWEI", "7"))
# VDC (20.11, cbLTC 2972 $17 без разлока): ставка пыли — не выше V6_VT_DUST_TIP_PCT приза пачки на её ожидаемый газ
# (фикс 7 gwei × ≈1.2M газа ≈ $25 > приза $17 — взятая мелкая пачка в минус). 0 — как было (только фикс).
V6_VT_DUST_TIP_PCT: float = float(os.getenv("V6_VT_DUST_TIP_PCT", "0"))
SWEEP_ON_PROFIT: bool = os.getenv("SWEEP_ON_PROFIT", "1").lower() in ("1", "true", "yes")
SWEEP_KICK_DELAY_SEC: float = float(os.getenv("SWEEP_KICK_DELAY_SEC", "3"))
SWEEP_TIMEOUT_SEC: float = float(os.getenv("SWEEP_TIMEOUT_SEC", "300"))
SWEEP_LOG: str = os.getenv("SWEEP_LOG", "")
# VT2 (05.11): путь 2 (transmit OCR2 — SVR_TRANSMIT_ASSETS) — стоящая validity tx: пачка V6 прогретых позиций одного
# рынка с условием «answer(R+1) пересёк порог ликвидации» → тот же блок, что transmit (workers/vt2_transmit).
# VT2_LANE — отдельная полоса (из пула выстрелов исключена, пока VT2_ENABLED): её nonce держит стоящая tx.
VT2_ENABLED: bool = os.getenv("VT2_ENABLED", "0").lower() in ("1", "true", "yes")
VT2_LANE: str = os.getenv("VT2_LANE", "").strip()
VT2_TIP_GWEI: float = float(os.getenv("VT2_TIP_GWEI", "3000"))     # VTV: потолок; ставка — от ценности цели
VT2_TIP_PCT: float = float(os.getenv("VT2_TIP_PCT", "0.02"))
VT2_TIP_FLOOR_GWEI: float = float(os.getenv("VT2_TIP_FLOOR_GWEI", "1.0"))
VT2_TIP_MIN_GWEI: float = float(os.getenv("VT2_TIP_MIN_GWEI", "0.1"))
VT2_LIFETIME_BLOCKS: int = int(os.getenv("VT2_LIFETIME_BLOCKS", "65"))
VT2_REACH: float = float(os.getenv("VT2_REACH", "0.03"))
VT2_MIN_PRIZE_USD: float = float(os.getenv("VT2_MIN_PRIZE_USD", "1.0"))
VT2_PRICE_MARGIN_BPS: float = float(os.getenv("VT2_PRICE_MARGIN_BPS", "10"))
VT2_MAX_CANDIDATES: int = int(os.getenv("VT2_MAX_CANDIDATES", "30"))
VT2_TICK_SEC: float = float(os.getenv("VT2_TICK_SEC", "2.0"))
VT2_SCAN_SEC: float = float(os.getenv("VT2_SCAN_SEC", "10.0"))   # скан без цели — не чаще (CPU)
VT2_MOONWELL: bool = os.getenv("VT2_MOONWELL", "1").lower() in ("1", "true", "yes")   # источник Moonwell (liquidatePaid)
# VT2R (06.11): продление стоящей tx пути 2 до истечения — за VT2_RENEW_LEAD_BLOCKS (> шага цикла VT2_TICK_SEC);
# прогрев позиций пути 2 при VT2 — до HF < VT2_WARM_HF (VT2_REACH 3% цены не видел позиций за SVR_TRANSMIT_WARM_HF 1.02).
# MVT (06.11.2026, workers/mw_vt.py): Moonwell путь 2 через validity tx — цепочка условных liquidatePaid на своей
# полосе MW_VT_LANE (вне пула выстрелов; капитал — с V6, решение владельца 06.11), включая WETH/cbBTC/cbXRP на быстром
# прокси (FP). Цели — позиции, уходящие в shortfall при падении цены залога в пределах MW_VT_REACH; nonce по убыванию
# порога; ставка MW_VT_TIP_PCT × оценка / ожидаемый газ в [пол, потолок], дальше баланс; стоп суток — по чистому
# убытку MW_VT_DAILY_NET_LOSS_USD. Откат — MW_VT_ENABLED=0.
MW_VT_ENABLED: bool = os.getenv("MW_VT_ENABLED", "0").lower() in ("1", "true", "yes")
MW_VT_LANE: str = os.getenv("MW_VT_LANE", "").strip()
MW_VT_REACH: float = float(os.getenv("MW_VT_REACH", "0.05"))
MW_VT_PRICE_MARGIN_BPS: float = float(os.getenv("MW_VT_PRICE_MARGIN_BPS", "10"))
MW_VT_MIN_USD: float = float(os.getenv("MW_VT_MIN_USD", "1.0"))
MW_VT_MAX_TXS: int = int(os.getenv("MW_VT_MAX_TXS", "6"))
MW_VT_TIP_PCT: float = float(os.getenv("MW_VT_TIP_PCT", "0.35"))
MW_VT_TIP_FLOOR_GWEI: float = float(os.getenv("MW_VT_TIP_FLOOR_GWEI", "0.2"))
MW_VT_TIP_GWEI: float = float(os.getenv("MW_VT_TIP_GWEI", "3000"))
MW_VT_TIP_MIN_GWEI: float = float(os.getenv("MW_VT_TIP_MIN_GWEI", "0.05"))
MW_VT_RENEW_LEAD_BLOCKS: int = int(os.getenv("MW_VT_RENEW_LEAD_BLOCKS", "15"))
# MVT2 (06.11): продление по таймеру выкл. — у полосы нет запаса на ×1.2 каждые 13 с; истечение → сразу заново.
MW_VT_RENEW: bool = os.getenv("MW_VT_RENEW", "0").lower() in ("1", "true", "yes")
MW_VT_RENEW_MAX_MULT: float = float(os.getenv("MW_VT_RENEW_MAX_MULT", "3.0"))
MW_VT_SCAN_SEC: float = float(os.getenv("MW_VT_SCAN_SEC", "5.0"))
MW_VT_TICK_SEC: float = float(os.getenv("MW_VT_TICK_SEC", "2.0"))  # CUT 18.11: было 1.0; < MW_VT_RENEW_LEAD_BLOCKS (15 бл. ≈3 с) — продление успевает; раунд будит сразу (on_round_agg)
MW_VT_DAILY_NET_LOSS_USD: float = float(os.getenv("MW_VT_DAILY_NET_LOSS_USD", "20"))
# MV2L (20.11): вторая полоса MVT. Разбор недели краха 09–16.11: одна полоса держала цепочку на ОДНОМ агрегаторе
# (почти всегда cbXRP) — в 13 из 24 платных разлоков ≥$20 (VVV $873/$105, WETH, AERO) нашей tx не было.
# MW_VT_LANE_ASSETS — символы залога основной полосы MW_VT_LANE (пусто — все); MW_VT_LANE2 — полоса на ВСЁ ОСТАЛЬНОЕ
# (без MW_VT_LANE_ASSETS работает только основная). Скан агрегаторов общий (MW_VT_SCAN_CACHE_SEC).
MW_VT_LANE_ASSETS: tuple = tuple(x.strip() for x in os.getenv("MW_VT_LANE_ASSETS", "").split(",") if x.strip())
MW_VT_LANE2: str = os.getenv("MW_VT_LANE2", "").strip()
MW_VT_SCAN_CACHE_SEC: float = float(os.getenv("MW_VT_SCAN_CACHE_SEC", "2.5"))
MW_VT_ALL_LANES: tuple = tuple(a for a in (MW_VT_LANE.lower(), MW_VT_LANE2.lower() if MW_VT_LANE_ASSETS else "") if a)
# MVG (20.11): страж позиции у каждой условной tx MVT — principal долга цели в mToken займа == прочитанному при
# постановке (как MCV): цель взяли раньше нас / погасили / дозаняли → tx не включается, газ 0. Было: только цена и
# срок — при чаевых 30+ gwei проигранная гонка стоила бы газа пустого прохода. 0 — выкл.
MW_VT_GUARD: bool = os.getenv("MW_VT_GUARD", "1").lower() in ("1", "true", "yes")
# узлы чтения стража (через запятую; publicnode — всегда запасным последним): не грузить publicnode (≈7/с, предел ≈4 Гц)
MW_VT_GUARD_RPC: str = os.getenv("MW_VT_GUARD_RPC", "https://mainnet.base.org").strip()
VT2_RENEW_LEAD_BLOCKS: int = int(os.getenv("VT2_RENEW_LEAD_BLOCKS", "15"))
# MCV (17.11.2026, workers/mw_cash_vt.py): Moonwell — стоящие validity tx на пополнение «сухого» рынка залога.
# Повод 16.11 21:51 VIRTUAL: Mint в сухой mVIRTUAL → бот 0x20f63594 взял 8 позиций в N+1, наш cash push — N+3.
# Цепочка условных liquidate на своей полосе MW_CV_LANE (KEY_7, вне пулов): кэш рынка ≥ redeem × MW_CV_CASH_MULT,
# страж principal долга (=), block ≤ ub → ложится в блок Mint сразу за ним. Ставка MW_CV_TIP_PCT × оценка / газ,
# [пол 0.5 gwei — ниже пул секвенсера вытесняет; потолок], дальше баланс. Откат — MW_CV_ENABLED=0.
MW_CV_ENABLED: bool = os.getenv("MW_CV_ENABLED", "0").lower() in ("1", "true", "yes")
MW_CV_LANE: str = os.getenv("MW_CV_LANE", "").strip()
MW_CV_MIN_USD: float = float(os.getenv("MW_CV_MIN_USD", "3.0"))
MW_CV_MAX_TXS: int = int(os.getenv("MW_CV_MAX_TXS", "6"))
MW_CV_CASH_MULT: float = float(os.getenv("MW_CV_CASH_MULT", "1.0"))
MW_CV_TIP_PCT: float = float(os.getenv("MW_CV_TIP_PCT", "0.1"))
MW_CV_TIP_FLOOR_GWEI: float = float(os.getenv("MW_CV_TIP_FLOOR_GWEI", "0.5"))
MW_CV_TIP_MIN_GWEI: float = float(os.getenv("MW_CV_TIP_MIN_GWEI", "0.45"))
MW_CV_TIP_CAP_GWEI: float = float(os.getenv("MW_CV_TIP_CAP_GWEI", "50"))
MW_CV_SCAN_SEC: float = float(os.getenv("MW_CV_SCAN_SEC", "3.0"))
MW_CV_TICK_SEC: float = float(os.getenv("MW_CV_TICK_SEC", "1.0"))
MW_CV_STATUS_SEC: float = float(os.getenv("MW_CV_STATUS_SEC", "600"))
MW_CV_DAILY_NET_LOSS_USD: float = float(os.getenv("MW_CV_DAILY_NET_LOSS_USD", "10"))
# MCV3: перекат без дыры — подготовка за PREP_LEAD до истечения, отправка в блок ub+1 (+DELAY), повтор каждые STEP до
# RETRY после истечения (секвенсер держит старую tx того же nonce до её ub). MW_CV_ROLL=0 — как было (истекла → заново).
MW_CV_ROLL: bool = os.getenv("MW_CV_ROLL", "1").lower() in ("1", "true", "yes")
MW_CV_PREP_LEAD_SEC: float = float(os.getenv("MW_CV_PREP_LEAD_SEC", "2.5"))
MW_CV_ROLL_DELAY_SEC: float = float(os.getenv("MW_CV_ROLL_DELAY_SEC", "0.0"))
MW_CV_ROLL_RETRY_SEC: float = float(os.getenv("MW_CV_ROLL_RETRY_SEC", "2.0"))
MW_CV_ROLL_STEP_SEC: float = float(os.getenv("MW_CV_ROLL_STEP_SEC", "0.1"))
MW_CV_LOG_ROLLS: bool = os.getenv("MW_CV_LOG_ROLLS", "0").lower() in ("1", "true", "yes")
# MCV4 (16.11): полосы по рынкам — «адрес:СИМВОЛ[|СИМВОЛ],…» (закреплённые; MW_CV_LANE — плавающая, кроме них);
# поток на полосу, скан книги общий (кэш MW_CV_SCAN_CACHE_SEC). Профит посадки → кредит полосы в SWEEP_CREDITS_FILE
# (scripts/owner_profit_sweep.py гасит кредиты ПЕРВЫМИ — выигрыш возвращается на ту полосу, что его взяла).
MW_CV_PINNED: str = os.getenv("MW_CV_PINNED", "").strip()
MW_CV_SCAN_CACHE_SEC: float = float(os.getenv("MW_CV_SCAN_CACHE_SEC", "1.0"))
# MCN (20.11): кэш отрицательного исхода скана MCV (нет плана / < MW_CV_MIN_USD) по отпечатку квот, TTL; 0 — выкл.
MW_CV_NEG_TTL_SEC: float = float(os.getenv("MW_CV_NEG_TTL_SEC", "60"))
# Итог сканера старше — «сканер встал», целей нет (не меньше 2×MW_CV_SCAN_SEC+2).
MW_CV_SCAN_MAX_AGE_SEC: float = float(os.getenv("MW_CV_SCAN_MAX_AGE_SEC", "10"))
MW_CV_PROFIT_BACK: bool = os.getenv("MW_CV_PROFIT_BACK", "1").lower() in ("1", "true", "yes")
SWEEP_CREDITS_FILE: str = os.getenv("SWEEP_CREDITS_FILE", "").strip()
MW_CV_ALL_LANES: tuple = tuple(a for a in ([MW_CV_LANE.lower()] + [p.split(":", 1)[0].strip().lower()
                                                                  for p in MW_CV_PINNED.split(",") if ":" in p]) if a)
VT2_WARM_HF: float = float(os.getenv("VT2_WARM_HF", "1.03"))
# ── VT2G (16.11): гонка transmit cbETH/AERO — одна цель на стоящую tx, проигрыш бесплатный ──────────────────────
# Разбор 16.11 (40 крупнейших событий вне Atlas): победители — стоящие validity tx в ТОМ ЖЕ флешблоке, что transmit,
# порядок по чаевым (медиана 870 gwei, 58–66% бонуса), проигравшие в блок не попадают. Проба VTG-P 16.11
# (`scripts/vt_guard_probe.py`): условная tx, которую обошли в том же блоке, не включается ($0) 2/2, контроль 2/2.
# Условия tx (все через AND, ложно — tx не включается, газ 0):
#   answer(R+1) пересёк порог HF=1 цели с запасом VT2G_PRICE_MARGIN_BPS · block ≤ ub
#   страж цели: borrowShares ≥ текущих (взял конкурент/погасил — нет), collateral ≤ текущего (довнёс — нет)
#   SS: цена каждого пула маршрута не хуже порога, при котором выход ≥ долг + газ по ЭТОЙ ставке + $1 (+буфер модели)
# Ставка — VT2G_PROFIT_PCT модельного профита / ожидаемый газ, не выше допуска пулов VT2G_MIN_MOVE и баланса полосы.
# Пустая посадка (ревёрт/skip) — VT2G стоп до ручного снятия (data/vt2g_stop.json) + TG. Moonwell в VT2G не берём
# (у liquidatePaid нет стража). Замены тем же nonce нет (ставка выросла бы ×1.2): раунд прошёл без пересечения —
# tx истекает (короткое окно) и встаёт заново.
VT2G_ENABLED: bool = os.getenv("VT2G_ENABLED", "0").lower() in ("1", "true", "yes")
VT2G_MIN_PRIZE_USD: float = float(os.getenv("VT2G_MIN_PRIZE_USD", "30"))
VT2G_PROFIT_PCT: float = float(os.getenv("VT2G_PROFIT_PCT", "0.6"))
VT2G_TIP_FLOOR_GWEI: float = float(os.getenv("VT2G_TIP_FLOOR_GWEI", "0.5"))   # ниже ~0.4 пул секвенсера вытесняет
VT2G_TIP_MIN_GWEI: float = float(os.getenv("VT2G_TIP_MIN_GWEI", "0.5"))
VT2G_TIP_CAP_GWEI: float = float(os.getenv("VT2G_TIP_CAP_GWEI", "3000"))
VT2G_MIN_MOVE: float = float(os.getenv("VT2G_MIN_MOVE", "0.01"))
VT2G_PRICE_MARGIN_BPS: float = float(os.getenv("VT2G_PRICE_MARGIN_BPS", "20"))
VT2G_LIFETIME_BLOCKS: int = int(os.getenv("VT2G_LIFETIME_BLOCKS", "30"))
VT2G_TRY: int = int(os.getenv("VT2G_TRY", "4"))            # сколько крупнейших целей пробовать за скан
VT2G_STOP_FILE: str = os.getenv("VT2G_STOP_FILE", "data/vt2g_stop.json")
# VGE (17.11, проба VT2G-GAS 600 замеров `scripts/vt2g_gas_probe.py`): лимит формулы (база + 1.3 × газ ног роутера)
# у AERO с запасом ×1.29–1.48, а у cbETH через Pancake ($27–29k) МЕНЬШЕ нужного 3/300 (est 1.56–2.07M против
# 1.50–1.80M) → OOG = посадка с ревёртом за полную ставку. Газ по маршрутам 0.41–2.6M — константой не описать.
# Лимит = eth_estimateGas × VT2G_GAS_EST_MULT при сборке: от полосы на контракт, оракул рынка подменён (stateOverride)
# ценой порога; перед этим eth_simulateV1 обязан показать Liquidate Morpho и не BatchSkipped. Нет подтверждения
# (ревёрт / skip / сбой узлов) — цель пропускается (не ставим вслепую). Узлы — бесключевые (холодный путь).
VT2G_GAS_EST: bool = os.getenv("VT2G_GAS_EST", "1").lower() in ("1", "true", "yes")
VT2G_GAS_EST_MULT: float = float(os.getenv("VT2G_GAS_EST_MULT", "1.2"))
VT2G_GAS_EST_RPCS: str = os.getenv("VT2G_GAS_EST_RPCS", "https://mainnet.base.org,https://base-rpc.publicnode.com,"
                                                        "https://base.drpc.org,https://base-mainnet.public.blastapi.io")
VT2G_GAS_EST_TIMEOUT: float = float(os.getenv("VT2G_GAS_EST_TIMEOUT", "4"))
VT2G_GAS_EST_NEG_TTL: float = float(os.getenv("VT2G_GAS_EST_NEG_TTL", "60"))   # цель без подтверждения — пауза, сек
# Запасной страж (только при VT2G_GAS_EST=0, лимит по формуле): маршрут через эти площадки не ставим (Pancake —
# недобор газа формулы на крупном свопе, см. выше).
VT2G_AVOID_VENUES: str = os.getenv("VT2G_AVOID_VENUES", "pancake")
# Колпаки роутера v5 (сдвиг ≤ MORPHO_V5_MAX_POOL_MOVE, ≤ MORPHO_V5_POOL_MAX_OUT_FRAC резерва) в совместной
# продаже: shot — у каждого выстрела свои, от пулов после предыдущих; round — накопительно на раунд.
SVR_SHOT_JOINT_CAPS: str = os.getenv("SVR_SHOT_JOINT_CAPS", "shot").strip().lower()
# Не готовить, если до момента отправки осталось меньше (чтение + план + подпись).
SVR_SHOT_MIN_PREP_SEC: float = float(os.getenv("SVR_SHOT_MIN_PREP_SEC", "0.3"))
# PR2132-A (18.10): подготовка раунда не ждёт узлы. Пролив 17.10 21:32/21:38: раунды cbXRP 23/32 цели
# готовились ~5 с (latestRoundData → refresh_once пулов v5 → confirm — последовательно; узлы в 429/
# таймаутах 3–8 с), Atlas разлочил через 3.0–3.7 с → подписано 0. 1 = фид (все SVR-узлы сразу, таймаут
# SVR_SHOT_FEED_TIMEOUT_SEC) и пулы — параллельно с confirm; пулы читаются, только если снимок воркера
# старше SVR_SHOT_POOLS_FRESH_SEC, подпись ждёт их ≤ SVR_SHOT_POOLS_WAIT_MS от начала подготовки, дальше —
# на снимке воркера; прогрев оракулов — в своём пуле. 0 = как было. `[SVR_SHOT] prep_steps` — в обоих.
SVR_SHOT_FAST_PREP: bool = os.getenv("SVR_SHOT_FAST_PREP", "1").lower() in ("1", "true", "yes")
SVR_SHOT_FEED_TIMEOUT_SEC: float = float(os.getenv("SVR_SHOT_FEED_TIMEOUT_SEC", "1.5"))
SVR_SHOT_POOLS_FRESH_SEC: float = float(os.getenv("SVR_SHOT_POOLS_FRESH_SEC", "5"))
SVR_SHOT_POOLS_WAIT_MS: float = float(os.getenv("SVR_SHOT_POOLS_WAIT_MS", "1000"))
# Проснулись позже момента отправки больше чем на это — выстрел отменяется, кандидата
# ведёт реактивный путь (N* уже строится, первый батч упущен).
SVR_SHOT_LATE_SEC: float = float(os.getenv("SVR_SHOT_LATE_SEC", "0.4"))
# Окно поиска CutoffTimeSet при холодном старте. Было 9M блоков — такой запрос бесплатная
# нода просто отклоняет; на Base это событие не эмитилось ни разу, так что дефолт выше и
# есть правда, а изменения ловит живой обработчик в getLogs-цикле.
SVR_CUTOFF_LOOKBACK_BLOCKS: int = int(os.getenv("SVR_CUTOFF_LOOKBACK_BLOCKS", "200000"))
AAVE_ORACLE_ADDRESS = "0xb56c2F0B653B2e0b10C9b928C8580Ac5Df02C7C7"
# FIX-SVR-LST-COMPOSITE (2026-06-12): on-chain ПОДТВЕРЖДЕНО — AaveOracle.getAssetPrice
# для LST-композитов (weETH/wstETH/rETH = rate × WETH/USD) флипается в ТОМ ЖЕ
# apply-блоке, что и WETH (наследует SVR-задержку 30s базового WETH-фида). Поэтому
# пары LST-коллатерал / стейбл-долг (weETH/USDC, wstETH/USDC, rETH/USDT — НЕ corr,
# идут мимо ratio-ветки) тоже SVR-задержаны для Aave. Gate 12s обязан их покрывать.
# (corr-пары LST/WETH — ratio-нейтральны, WETH сокращается, SVR не влияет.)
SVR_AFFECTED_ASSETS: frozenset = DUAL_AGGREGATOR_ASSETS | frozenset({"weETH", "wstETH", "rETH"})
# Predictive apply-fire: стреляем присайном в apply-блок (см. svr_apply_scheduler).
SVR_APPLY_SCHEDULER_ENABLED: bool = True
# ── BR7 (BR0 §5.7, F7): применение цены — по фиду и номеру блока, не по AaveOracle ──
# AAVE_ORACLE_ADDRESS выше — адрес AaveOracle АРБИТРУМА: на Base по нему кода нет (0 байт),
# getAssetPrice всегда пуст → `applied_fired 0` из 2 232 раундов, warm-полл и тесное окно
# ходили в пустой адрес (~2 req/s). И будильник Morpho по cutoff звонил в ts(transmit)+cutoff
# = ts(N*)−2 с (замер 05.10: p50 −2.00 с, 34 раунда): блока N* ещё нет, а confirm с 05.10
# читает `latest` — новую цену там видно с ts(N*)+0.3 с (BR2a-1, 100%).
# 1 = «применено» — когда прокси фида (latestRoundData, его и читают оракулы Morpho) отдаёт
#     раунд ≥ нашего; окно H2-1, будильник Morpho и дедлайн ARMED — ts(N*)+LAG, а не
#     ts(N*)−2; newHeads проверяет по номеру блока ≥ N*; чтения AaveOracle (warm, LST) выкл.
# 0 = как было.
SVR_APPLIED_BY_FEED: bool = os.getenv("SVR_APPLIED_BY_FEED", "0").lower() in ("1", "true", "yes")
# ── BR8 (BR0 §5.8, F8): модельный HF Morpho — по фидам, которые читает ОРАКУЛ РЫНКА ──
# Фантом 0x10c53e75 wstETH/WETH (974 отказа confirm за 4.5 сут, остался и на `latest`): оракул
# рынка 0xaE10cbdA читает ОДИН фид — «wstETH-ETH Exchange Rate» (обновление раз в ~20 ч), ETH/USD
# в нём нет. Модель же двигала якорный HF отношением USD-цен движка wstETH/WETH, а wstETH —
# композит ratio × oracle(WETH), отстающий от WETH (5 путей записи, preconf) → «курс» гуляет на
# 0.1%, позиция на HF 1.0002 «падает» до 0.9990. Тот же класс — weETH/WETH (0xcE629400).
# 1 = множитель якоря — только по фидам оракула (svr_shot.oracle_feeds): все фиды известны
#     движку → Π (p/p_якоря)^знак; курс-оракул LST/WETH без USD-фидов движка → HF = якорь скана;
#     иначе (фиды не распознаны, не V2, ещё не прочитаны) — как было.
# 0 = как было; тень `[MORPHO_HF_BASIS]` раз в 60 с — в обоих состояниях.
MORPHO_HF_ORACLE_BASIS: bool = os.getenv("MORPHO_HF_ORACLE_BASIS", "0").lower() in ("1", "true", "yes")
# BR12 (BR0 §5.10, F13): якорь модели HF Morpho, пока раунд Dual-актива передан, но не применён
# в оракуле рынка — цена из applied-store (scheduler, по фиду), а не из кэша transmit. Без этого
# скан в окне cutoff «съедал» движение раунда, и следующий раунд не видел цель (0xB2D08067).
# 0 = как было; тень `[MORPHO_ANCHOR]` раз в 60 с и `anchor_alt=+N/-M` в `[SVR_SHOT] round` — в обоих.
MORPHO_ANCHOR_APPLIED: bool = os.getenv("MORPHO_ANCHOR_APPLIED", "0").lower() in ("1", "true", "yes")
# OAK (10.11): якорь модели HF Morpho — oracle.price() рынка из того же чтения скана, что hf_anchor (рынки с
# известными фидами); cbBTC 15024: книга 1.0000 при 1.0010 на цепи → пустая пачка V6 $18.56. Отклонение якоря
# движка от оракула > MAX_DEV → как было. 0 — как было; `oak=… skew≥5bps=… max=…` в `[MORPHO_HF_BASIS]` — в обоих.
MORPHO_ANCHOR_ORACLE: bool = os.getenv("MORPHO_ANCHOR_ORACLE", "1").lower() in ("1", "true", "yes")
MORPHO_ANCHOR_ORACLE_MAX_DEV: float = float(os.getenv("MORPHO_ANCHOR_ORACLE_MAX_DEV", "0.01"))
# OAK2 (10.11): USD-фиды стейблов вне CHAINLINK_FEEDS, «адрес:символ,…» — оракул рынка с ними считается
# известным (WETH/USDC, AERO/USDC, USDC/WETH шли legacy-якорем). Пусто — как было.
MORPHO_STABLE_USD_FEEDS: str = os.getenv("MORPHO_STABLE_USD_FEEDS",
                                         "0x7e860098f58bbfc8648a4311b374b1d669a2bc6b:USDC")
# OAK3 (10.11): якорь HF по каждому фиду оракула (ответ фида в aggregate3 скана, тот же блок, что hf_anchor).
# Покрывает составные оракулы (курс LST × ETH/USD ÷ USDC, LBTC × cbBTC) и фиды-псевдонимы. 0 — OAK1/2 как было.
MORPHO_ANCHOR_FEEDS: bool = os.getenv("MORPHO_ANCHOR_FEEDS", "1").lower() in ("1", "true", "yes")
MORPHO_ANCHOR_FEEDS_MAX_DEV: float = float(os.getenv("MORPHO_ANCHOR_FEEDS_MAX_DEV", "0.02"))
# Фиды оракулов на ТОМ ЖЕ агрегаторе, что фид движка (проверено aggregator() 10.11): ZEC/USD → cbZEC, HYPE/USD → cbHYPE.
MORPHO_FEED_ALIASES: str = os.getenv(
    "MORPHO_FEED_ALIASES",
    "0x69e5bc4988a9af30ec827c5609c0d41028446ec0:cbZEC,0xedb56c5de751ed3182dda337f7d9ab33cf091dca:cbHYPE")
# Фиды-константы между сканами (курсы LST/LRT, LBTC fundamental, композит Moonwell, EUR/USD) — HF ими не двигается.
MORPHO_CONST_FEEDS: str = os.getenv("MORPHO_CONST_FEEDS", ",".join([
    "0x35e9d7001819ea3b39da906ae6b06a62cfe2c181",   # weETH / eETH Exchange Rate
    "0x43a5c292a453a3bf3606fa856197f09d7b74251a",   # WSTETH / ETH
    "0x4b28dfaf2acaf982524a75409ab59dff85942ad7",   # JITOSOL-SOL Calculated
    "0x5c4c8d6f6bf79b718f3e8399aabdfed01cb7e48f",   # RedStone LBTC_FUNDAMENTAL
    "0x31d099c106cd73e731972fdf1390cab77f59dade",   # Moonwell Bounded Composite Oracle
    "0x806b4ac04501c29769051e42783cf04dce41440b",   # CBETH / ETH
    "0x868a501e68f3d1e89cfc0d22f6b22e8dabce5f04",   # cbETH-ETH Exchange Rate
    "0xa669e5272e60f78299f4824495ce01a3923f4380",   # wstETH-ETH Exchange Rate
    "0xb88bac61a4ca37c43a3725912b1f472c9a5bc061",   # wstETH-stETH Exchange Rate
    "0xc4300b7cf0646f0fe4c5b2acfccc4dca1346f5d8",   # ezETH / ETH Exchange Rate
    "0xe8dd07ccf5bc4922424140e44eb970f5950725ef",   # wrsETH-ETH Exchange Rate
    "0xf397bf97280b488ca19ee3093e81c0a77f02e9a5",   # RETH / ETH
    "0xc91d87e81fab8f93699ecf7ee9b44d11e1d53f0f",   # EUR / USD
]))
# Сколько живёт отметка «кэш впереди оракула», если APPLIED не пришёл (cutoff Base ≤ 30 с).
MORPHO_ANCHOR_AHEAD_MAX_SEC: float = float(os.getenv("MORPHO_ANCHOR_AHEAD_MAX_SEC", "120"))
# Возраст applied-store: цена — ступенька между раундами (без warm под фидом), поэтому долго.
MORPHO_ANCHOR_APPLIED_MAX_AGE_SEC: float = float(os.getenv("MORPHO_ANCHOR_APPLIED_MAX_AGE_SEC", "172800"))
# BR12 (F15): на разлоке откатывать подписанные выстрелы разлоченных раундов сверху вниз по nonce
# каждой полосы — иначе нижний «подпёрт» соседом, который сам отменится, и уходит вхолостую.
SVR_SHOT_ABORT_TOPDOWN: bool = os.getenv("SVR_SHOT_ABORT_TOPDOWN", "0").lower() in ("1", "true", "yes")
# ATD (04.11): abort atlas_took по таймеру → все взятые чужими подписанные выстрелы откатываются сверху вниз по
# nonce каждой полосы (03:02 cbBTC: 9 из 12 ушли вхолостую — таймеры вразнобой). 0 — как было.
SVR_SHOT_TOOK_TOPDOWN: bool = os.getenv("SVR_SHOT_TOOK_TOPDOWN", "1").lower() in ("1", "true", "yes")
# BR15a (08.10): снайпер не берёт полосу, на которой висит подписанный, ещё не ушедший выстрел раунда
# (nonce над ним застревает до t_send, а при разлоке — за дырой). Все полосы заняты — как было.
# 0 = как было; строка `[SNIPER] lane_reserve` — только при обходе (в обоих состояниях: would_avoid).
SVR_SHOT_LANE_RESERVE: bool = os.getenv("SVR_SHOT_LANE_RESERVE", "0").lower() in ("1", "true", "yes")
# BR13b (07.10): TG «наш раунд» — раунд с целями (would_fire ≥ 1), который Atlas не разлочил до момента
# отправки: приз, наши выстрелы (ставка, блок/idx по квитанции), победители (адрес, idx, ставка). Пишется
# после сверки (N*+5 с), вне горячего пути. 0 = только строка `[SVR_SHOT] our_round … tg=off` в журнале.
SVR_SHOT_TG_ROUND: bool = os.getenv("SVR_SHOT_TG_ROUND", "0").lower() in ("1", "true", "yes")
# TGM (26.10): «наш раунд» без пуша (строка журнала `tg=muted`), если ликвидаций 0, наших 0, все цели
# отбиты цепью (hf_round_ge_1) и приз < порога. 0 = пушить всё, как было.
SVR_SHOT_TG_ROUND_MUTE_USD: float = float(os.getenv("SVR_SHOT_TG_ROUND_MUTE_USD", "5"))
# ── BR20a (13.10): выстрел раунда — по РАЗЛОКУ Atlas, а не по таймеру N* ───────────
# Замер BR20-1 (30 дн): остатки после разлока Atlas берут на флешблок позже ($10k) и в том же
# ($50.9k); наш реактивный путь (confirm ~650 мс, p50 1.7 с) достаёт $0.5k. Подпись — та же, что
# у B4b (за 2–12 с до разлока, confirm × цена раунда / применённая), но отправка — в миг, когда
# лента флешблоков увидела SecondaryRoundIdUpdated этого фида; цели, которые Atlas ликвидировал
# в той же транзакции, откатываются. Разлока нет до t_send — откат, ведёт реактивный путь
# (таймер N* остаётся за SVR_SHOT_LIVE; он выключен с 08.10 из-за cbZEC).
# 0 = как было. Ничего не печатает при 0 (метрика — `[SVR_SHOT] unlock FIRE|drop`).
SVR_SHOT_ON_UNLOCK: bool = os.getenv("SVR_SHOT_ON_UNLOCK", "0").lower() in ("1", "true", "yes")
# U1F (06.11): отправлять ли подписанные выстрелы пути 1 по разлоку Atlas (по умолчанию да, как было). 0 — откат:
# после Denim они ложатся в N+2 (БД 14 дн: ~300 svr_unlock, 1 успех $0.04); N* без разлока не затронут.
SVR_SHOT_UNLOCK_FIRE: bool = os.getenv("SVR_SHOT_UNLOCK_FIRE", "1").lower() in ("1", "true", "yes")
# MR (02.11): на разлоке из потока — выстрелы по целям, которых нет в calldata metacall Atlas, получают
# младшие nonce полосы (переподпись), цели из calldata — старшие и в путь отката. 0 — порядок как подписан.
SVR_SHOT_META_REORDER: bool = os.getenv("SVR_SHOT_META_REORDER", "1").lower() in ("1", "true", "yes")
# Пол ставки выстрела на разлок: остаток берут бэкранеры со ставкой ~1.25 gwei (13.10 0xb0E7),
# порядок во флешблоке — по priority fee. Пол ставится, только если он стоит ≤ доли оценки
# (SVR_UNLOCK_TIP_MAX_PCT × est по ожидаемому газу), и не выше потолка совместного плана.
SVR_UNLOCK_TIP_MIN_GWEI: float = float(os.getenv("SVR_UNLOCK_TIP_MIN_GWEI", "1.5"))
SVR_UNLOCK_TIP_MAX_PCT: float = float(os.getenv("SVR_UNLOCK_TIP_MAX_PCT", "0.35"))   # PCT 05.11: 0.35 → 0.20; BAL 07.11: → 0.35
# RT (25.10): ставка выстрелов по разлоку/transmit = эта доля оценки на ожидаемый газ (вместо пола выше),
# не больше, чем держит баланс полосы (gasLimit × maxFee) и потолок совместного плана. 0 — пол, как было.
# PCT (05.11, решение владельца): 0.35 → 0.20 везде в пути 1 — аукцион первой цены (после Denim все в N+2, порядок по
# tip), победитель платит ставку целиком; лидер 04.11 cbBTC `0x3c466815` ≈16% приза (С7 s07).
SVR_RACE_TIP_PCT: float = float(os.getenv("SVR_RACE_TIP_PCT", "0.35"))
# BL (29.10): проигрыш гонки (MorphoSkipped ~75–90k газа) ≤ этой доли баланса полосы — ставка урезается
# под tip × SVR_SKIP_GAS ≤ доля × баланс (метка `tip=…(cap …)` в live signed). 0 — без потолка, как было.
SVR_SKIP_LOSS_MAX_PCT: float = float(os.getenv("SVR_SKIP_LOSS_MAX_PCT", "0.10"))
SVR_SKIP_GAS: int = int(os.getenv("SVR_SKIP_GAS", "90000"))
# P4 (30.10): хвостовой режим выстрела на разлок (пути Dual, не transmit). TAIL_TIP_GWEI > 0 — чаевые фиксированы
# (вместо RT/BL-гонки за голову кадра), верх раунда TAIL_SKIP_TOP по призу не подписывается (его берёт Atlas
# в tx разлока). Пролив 30.10: хвост за разлоком с tip ≤ 0.15 gwei — 170 ликвидаций ≈ $7.2k (сборщик 0x659b
# 0.06–0.1 gwei); ранги 1–2 раунда — Atlas 122/130, не-Atlas 0. 0 — гонка RT/BL, как было.
SVR_UNLOCK_TAIL_TIP_GWEI: float = float(os.getenv("SVR_UNLOCK_TAIL_TIP_GWEI", "0"))
# DN (04.11): после Denim (цепь подтвердила, N* раунда в эпохе Denim) хвост — не фикс. TAIL_TIP, а гонка RT/BL:
# разлок виден только в запечатанном блоке, все реактивные садятся в N+2, порядок — строго по tip (E1–E3 Sepolia).
# Ставка = SVR_RACE_TIP_PCT оценки на ожидаемый газ, в бюджет полосы, проигрыш ≤ SVR_SKIP_LOSS_MAX_PCT баланса,
# потолок TIP_MAX (04.11 места 8–19 взяли с 4.5–14 gwei), пол — TAIL_TIP. 0 — как до Denim (фикс. TAIL_TIP).
SVR_DENIM_TAIL_RACE: bool = os.getenv("SVR_DENIM_TAIL_RACE", "1").lower() in ("1", "true", "yes")
# PCT (05.11, С7 s07): фикс. потолок 15 gwei снят → 0 = без фикс. потолка, ставка — только доля оценки (RACE_TIP_PCT),
# её держат бюджет полосы (GAS_BALANCE_RESERVE_PCT), проигрыш ≤ SVR_SKIP_LOSS_MAX_PCT баланса и GAS_TIP_MAX_WEI.
# 04.11 cbBTC без разлока: топ блока брали с tip 130–2100 gwei = 4–16% приза; 15 gwei проигрывал всегда.
SVR_DENIM_TAIL_TIP_MAX_GWEI: float = float(os.getenv("SVR_DENIM_TAIL_TIP_MAX_GWEI", "0"))
# PCT (05.11, решение владельца): доля оценки в tip для хвоста после Denim — 20% (не общий SVR_RACE_TIP_PCT 0.35).
# Аукцион первой цены: победитель платит ставку целиком; лидер 04.11 `0x3c466815` — ≈16% приза, прочие 4–11%.
SVR_DENIM_TAIL_TIP_PCT: float = float(os.getenv("SVR_DENIM_TAIL_TIP_PCT", "0.35"))
# DN (04.11, решение владельца «после Denim»): раунд без разлока Atlas к t_send — отправка в N* (цена применится по
# cutoff) вместо отката no_unlock. Только после подтверждения Denim цепью и для N* в эпохе Denim. 0 — откат, как было.
SVR_NO_UNLOCK_NSTAR: bool = os.getenv("SVR_NO_UNLOCK_NSTAR", "0").lower() in ("1", "true", "yes")
# MT (02.11): путь 4 на разлоке — цель в calldata metacall Atlas → ставка не гоночная, а ≤ хвостовой.
MORPHO_META_TAIL_TIP: bool = os.getenv("MORPHO_META_TAIL_TIP", "1").lower() in ("1", "true", "yes")
MORPHO_META_TAIL_TIP_GWEI: float = float(os.getenv("MORPHO_META_TAIL_TIP_GWEI", "0.15"))
# MV (02.11): гонка V6 после разлока не уходит, если ВСЕ цели пачки — в calldata metacall Atlas.
V6_SKIP_ALL_IN_META: bool = os.getenv("V6_SKIP_ALL_IN_META", "1").lower() in ("1", "true", "yes")
# MW (05.11, Denim): часть целей плана уже взята Atlas в tx разлока → первый выстрел гонки ждёт хвост логов той же
# tx (по одному сообщению на лог): пока набор взятых растёт (тишина QUIET), но не дольше WAIT. 0 — не ждать.
V6_META_TAIL_WAIT_MS: float = float(os.getenv("V6_META_TAIL_WAIT_MS", "60"))
V6_META_TAIL_QUIET_MS: float = float(os.getenv("V6_META_TAIL_QUIET_MS", "20"))
# PL (03.11): разлок пришёл опросом getLogs раньше кадра потока — тело metacall Atlas фоном по хешу
# (eth_getTransactionByHash на узлах preconf, ≈10–50/сут); V6 же считает цель взятой и по Liquidate во флешблоке.
FLASHBLOCKS_POLL_METACALL_FETCH: bool = os.getenv("FLASHBLOCKS_POLL_METACALL_FETCH", "1").lower() in ("1", "true", "yes")
SVR_UNLOCK_TAIL_SKIP_TOP: int = int(os.getenv("SVR_UNLOCK_TAIL_SKIP_TOP", "2"))
# ── BR20b (13.10): выстрел по transmit фида БЕЗ SVR (cbETH) без confirm на горячем пути ─────────
# cbETH/USDC читает CBETH/USD (OCR2): цена применяется в блоке transmit, бэкранеры встают на
# idx+2…+100 того же блока ($24.3k/30 дн, из них в 1 флешблоке $9.2k). Confirm берём ЗАРАНЕЕ:
# фоновый проход раз в SVR_TRANSMIT_WARM_SEC читает ончейн-состояние позиций рынков фида с
# модельным HF < SVR_TRANSMIT_WARM_HF (≤ SVR_TRANSMIT_WARM_MAX), раунд фида и пулы v5. На
# AnswerUpdated во флешблоке (раунд = прочитанный + 1): состояние × (цена раунда / прочитанная)^e
# → план, подпись, отправка сразу. Неудача — MorphoSkipped v5 (~90k газа).
# 0 = как было (реактивный путь BR19). Метрика — `[SVR_SHOT] transmit …`.
SVR_TRANSMIT_SHOT: bool = os.getenv("SVR_TRANSMIT_SHOT", "0").lower() in ("1", "true", "yes")
SVR_TRANSMIT_ASSETS: frozenset = frozenset(
    s.strip() for s in os.getenv("SVR_TRANSMIT_ASSETS", "cbETH").split(",") if s.strip())
SVR_TRANSMIT_WARM_HF: float = float(os.getenv("SVR_TRANSMIT_WARM_HF", "1.02"))
SVR_TRANSMIT_WARM_SEC: float = float(os.getenv("SVR_TRANSMIT_WARM_SEC", "6"))
SVR_TRANSMIT_WARM_MAX: int = int(os.getenv("SVR_TRANSMIT_WARM_MAX", "12"))
# WP (BR21, 25.10): сверх WARM_MAX ближайших — до PRIZE_MAX крупнейших призов (долг × бонус ≥ MIN_USD)
# с HF < PRIZE_HF (ход цены одного-двух раундов). 0 = как было (только ближайшие к HF=1).
SVR_TRANSMIT_WARM_PRIZE_MAX: int = int(os.getenv("SVR_TRANSMIT_WARM_PRIZE_MAX", "0"))
SVR_TRANSMIT_WARM_PRIZE_HF: float = float(os.getenv("SVR_TRANSMIT_WARM_PRIZE_HF", "1.012"))
SVR_TRANSMIT_WARM_PRIZE_MIN_USD: float = float(os.getenv("SVR_TRANSMIT_WARM_PRIZE_MIN_USD", "5"))
# Состояние старше — не стреляем (суммы позиции могли смениться действием заёмщика).
SVR_TRANSMIT_WARM_TTL_SEC: float = float(os.getenv("SVR_TRANSMIT_WARM_TTL_SEC", "30"))
# PT (15.10): transmit без боевых целей — тень подготовки на прогретых (план/оценка/calldata/ставка/подпись
# одноразовым ключом, без отправки): замер скорости под живой нагрузкой. MAX — сколько прогретых. 0 — выкл.
SVR_TRANSMIT_SHADOW_PREP: bool = os.getenv("SVR_TRANSMIT_SHADOW_PREP", "1").lower() in ("1", "true", "yes")
SVR_TRANSMIT_SHADOW_PREP_MAX: int = int(os.getenv("SVR_TRANSMIT_SHADOW_PREP_MAX", "4"))
# TP (15.10): у выстрела по transmit есть боевые цели — пробуждение реактивного пути по активу позже на N мс
# (подготовка выстрела без конкуренции за GIL). 0 — пробуждение сразу, как было.
SVR_TRANSMIT_REACTIVE_DELAY_MS: float = float(os.getenv("SVR_TRANSMIT_REACTIVE_DELAY_MS", "40"))
# TPS (15.10): TP и для тени подготовки (без боевых целей) — замер эффекта TP; реактивный путь по cbETH
# будится на SVR_TRANSMIT_REACTIVE_DELAY_MS позже на КАЖДОМ transmit. Временный — 0 после сбора данных.
SVR_TRANSMIT_SHADOW_TP: bool = os.getenv("SVR_TRANSMIT_SHADOW_TP", "1").lower() in ("1", "true", "yes")
# HY (28.10): пока поток svr_transmit готовит выстрел, переборы Morpho в hot loop (_morpho_dispatch,
# _morpho_preconf_fire) перед очередным кандидатом ждут (loop без GIL). TP выше держит только актив
# transmit; 28.10 подпись cbETH ждала GIL 89 мс за перебором 5124 кандидатов cbBTC → кадр позже.
# Окно — не дольше HOT_MAX_MS. HOT_SHADOW — то же окно для тени подготовки (замер). 0 — как было.
SVR_TRANSMIT_HOT_YIELD: bool = os.getenv("SVR_TRANSMIT_HOT_YIELD", "1").lower() in ("1", "true", "yes")
SVR_TRANSMIT_HOT_MAX_MS: float = float(os.getenv("SVR_TRANSMIT_HOT_MAX_MS", "150"))
# FT (28.10): перебор книги на раунде Dual (svr_shot.on_round) — в потоке svr_round, а не в потоке ленты
# (cbBTC p50 182 / p90 733 мс, max 22.6 с — лента не читала кадры). 0 — синхронно, как было.
SVR_ROUND_ASYNC: bool = os.getenv("SVR_ROUND_ASYNC", "1").lower() in ("1", "true", "yes")
SVR_TRANSMIT_HOT_SHADOW: bool = os.getenv("SVR_TRANSMIT_HOT_SHADOW", "1").lower() in ("1", "true", "yes")
# HY-BG (28.10): фоновые переборы (прогрев transmit, раунды MW) тоже ждут окно подписи; 36647/36651 — подпись
# ждала GIL 52–92 мс при уступившем hot loop. SAMPLE — держатели GIL в окне → `gil=` в строке выстрела.
SVR_TRANSMIT_HOT_BG: bool = os.getenv("SVR_TRANSMIT_HOT_BG", "1").lower() in ("1", "true", "yes")
SVR_TRANSMIT_HOT_SAMPLE: bool = os.getenv("SVR_TRANSMIT_HOT_SAMPLE", "1").lower() in ("1", "true", "yes")
# Когда новая цена видна на `latest` относительно ts(N*) (BR2a-1: 100% на первой отметке +0.3 с).
SVR_APPLY_LATEST_LAG_SEC: float = float(os.getenv("SVR_APPLY_LATEST_LAG_SEC", "0.3"))
# С4b: после Denim блок N* виден до своего timestampMs (С3/С4a: заголовок p99 −7.5 мс) — запас на `latest` у HTTP-узлов.
SVR_APPLY_LATEST_LAG_DENIM_SEC: float = float(os.getenv("SVR_APPLY_LATEST_LAG_DENIM_SEC", "0.1"))
# За сколько до ts(N*) начинать читать фид в тесном окне (раньше блок N* не запечатан).
SVR_APPLY_DETECT_LEAD_SEC: float = float(os.getenv("SVR_APPLY_DETECT_LEAD_SEC", "0.3"))

# ── FIX-SVR-APPLY-WINDOW (2026-07-27): хирургическое послабление Gate 12s ────
# Замер 2026-07-26 (30 дней): все реальные проигрыши конкурентам — окно ≈1 блок
# (250 мс) между применением SVR-цены и чужой ликвидацией. Мы в этот момент стоим
# в Gate 12s: apply_ts уже прошёл, но наше чтение getAssetPrice ещё не подтвердило
# смену (59% окон проходят через это состояние — stats uncertain_windows).
# Момент apply детерминирован (первый блок с ts > event_ts + cutoff), а цена
# будущего раунда известна из AnswerUpdated → HF после применения считается точно.
# Разрешаем выстрел ТОЛЬКО в этом окне и только с присайном.
#
# 🔴 НЕ путать с PRE_EVENT_FIRE_FAST_LANE (выключен 2026-06-10): тот стрелял ДО
# применения цены, что на SVR-фидах = гарантированный not_liquidatable. Здесь
# наоборот — стреляем ПОСЛЕ предсказанного момента применения.
SVR_APPLY_WINDOW_FIRE: bool = True
# Насколько РАНЬШЕ apply_ts разрешено стрелять. 0 = никогда раньше: apply_ts
# известен с точностью ~1s (block ts секундной гранулярности), выстрел раньше
# рискует лечь в блок до применения → not_liquidatable.
SVR_APPLY_WINDOW_LEAD_SEC: float = 0.0
# Сколько окно живёт после apply_ts. Дальше — либо scheduler подтвердил apply
# (окно закрыто, Gate 12s проходит штатно), либо что-то пошло не так → fail-closed.
SVR_APPLY_WINDOW_TRAIL_SEC: float = 2.0
# Цена раунда должна быть ниже liq_price хотя бы на 0.1% — стреляем только когда
# после применения HF заведомо <1, а не на границе.
SVR_APPLY_WINDOW_DEPTH_GUARD: float = 0.999
# ⚠️ Область действия: только прямые Dual-фиды (WETH/WBTC/LINK/ARB/AAVE). LST-композиты
# (weETH/wstETH/rETH) флипаются в том же apply-блоке, что и WETH, но их будущая цена =
# rate × WETH/USD, а не цена WETH-раунда — depth guard посчитать не из чего, поэтому
# они остаются на прежнем fail-closed поведении.

# Protocol State Worker: monitors Aave Borrow/Withdraw events for NEW borrowers
# (not yet in watchlist) → adds them to position monitoring pipeline immediately.
PROTOCOL_STATE_ENABLED: bool = True

# Seconds between Borrow/Withdraw event scans
PROTOCOL_STATE_SCAN_SEC: int = 30

# Minimum pre-signal score to queue a borrower for immediate on-chain HF refresh.
# Below this threshold the pre-signal is logged only (no positions_queue action).
ORDERFLOW_SCORE_THRESHOLD: float = 35.0

# ─────────────────────────────────────────────
# Strategy 4 — GMX Pyth → Chainlink Cross-Oracle Signal
# WARM P1 #18: CEX side = Binance (cex_price_worker → price_cache), NOT real Pyth.
# "GMX_PYTH_*" is the historical strategy name; no Pyth feed/decode exists in code.
# G1 calibrated: WETH 0.4%→1.6/day lead=38s, ARB 0.4%→9/day lead=34s,
# LINK 0.4%→0.6/day lead=45s, AAVE 0.5%→0.6/day lead=68s, WBTC excluded (peg bias)
# ─────────────────────────────────────────────

GMX_PYTH_SIGNAL_ENABLED:    bool       = True
GMX_PYTH_SIGNAL_THRESHOLD:  float      = 0.004   # 0.4% default (WETH, ARB, LINK)
GMX_PYTH_SIGNAL_ASSETS:     list       = ["WETH", "ARB", "LINK", "AAVE"]
# Per-asset threshold overrides (assets that need different sensitivity)
GMX_PYTH_SIGNAL_THRESHOLD_OVERRIDES: dict = {
    "AAVE": 0.005,  # 0.5%: Chainlink AAVE oracle median=26.6min; at 0.4% avg_lead=320s > TTL
}
GMX_PYTH_SIGNAL_POLL_MS:    int        = 200     # poll interval (200ms)
GMX_PYTH_SIGNAL_TTL_SEC:    int        = 45      # avg lead=34-45s + margin (G1 calibrated)
# WARM P1 #17/#18: TTL_SEC is currently display-only (shown in /gmx_signal) — it is
# NOT wired into detect_signals. CEX staleness guard is a separate concern (F17:
# GMX_PYTH_CEX_MAX_AGE_MS). Either wire this in as a real lead-TTL or treat as reserved.
GMX_PYTH_SIGNAL_COOLDOWN_SEC: int      = 300     # cooldown per asset (ARB: 9/day → throttle)
# WARM P1 #17: CEX-staleness guard for detect_signals. Liquid aggTrade streams (ETH/BTC/ARB)
# tick sub-second even without price movement → 5s is a conservative "connection alive" bound.
GMX_PYTH_CEX_MAX_AGE_MS:    int        = 5000    # skip signal if CEX price older than this
# Oracle-side guard (symmetric, §3): only cuts off a fully-frozen price_worker, NOT a normal
# Chainlink heartbeat (slow assets update in minutes) → deliberately large.
GMX_PYTH_ORACLE_MAX_AGE_MS: int        = 600000  # 10 min

# ─────────────────────────────────────────────
# BR6 (2026-10-05): cbZEC/USDC в периметр — флаг PERIMETER_CBZEC (off = как было)
# ─────────────────────────────────────────────
# Рынок Morpho 0xe458a501c1103ca3b256f2bcb45d223263fb34b6349d82675494ce3a94ce1327: loan USDC, collateral
# cbZEC, LLTV 0.625, долг $1.07M / залог $3.62M (blue-api 05.10). 14 ликвидаций с 11.09 — все ОТКРЫТЫЕ
# ($6 043, Atlas 0), движок видел их только как `collateral_not_whitelisted` (BR0 §5.5, §3.6). Второй
# рынок на том же активе — 0x3b82e29f… (LLTV 0.77, долг $15k): тот же фид, войдёт сам по символу.
# Сверено ончейн 05.10 (publicnode, блок ~52.19M → §5.5a документа BR0):
#   токен 0xB2000000000000000000008501b13360000cb2EC: symbol() = cbZEC, decimals() = 8;
#   оракул 0xa3CB2d72…A272 (MorphoChainlinkOracleV2): BASE_FEED_1 = ZEC/USD 0xc4a16165…4890, прочие
#   фиды/волты = 0, SCALE_FACTOR 1e16; фид → aggregator() 0xb00e68fb…2e0e, typeAndVersion() =
#   «DualAggregator 1.0.0» (SVR, Atlas его не обслуживает — 0 из 14).
# 🔴 decimals() фида ZEC/USD = **18**, у всех прежних фидов периметра — 8. Декодеры цены Chainlink в
# движке писали `/ 1e8` в ~15 местах; без масштаба цена cbZEC вышла бы ×1e10. Отсюда
# CHAINLINK_FEED_DECIMALS / chainlink_scale() — ниже, действуют БЕЗ флага (для прежних фидов → 1e8,
# то есть байт-в-байт как было).
CHAINLINK_FEED_DECIMALS: dict[str, int] = {
    "cbZEC": 18,
}
# Адреса (прокси фида и агрегатор) → decimals: часть декодеров знает только адрес лога.
_CHAINLINK_DECIMALS_BY_ADDR: dict[str, int] = {
    "0xc4a161651546983083aedddec5878a2eaf604890": 18,   # ZEC/USD прокси (оракул рынка cbZEC/USDC)
    "0x69e5bc4988a9af30ec827c5609c0d41028446ec0": 18,   # ZEC/USD второй прокси (рынок 0x3b82e29f…), тот же агрегатор
    "0xb00e68fb3754ee8cc7b5f61348a2f09d53fb2e0e": 18,   # ZEC/USD DualAggregator
}


def chainlink_scale(key) -> float:
    """Делитель сырого ответа Chainlink USD-фида: 10**decimals. key — символ движка или адрес
    (прокси/агрегатор, любой регистр). Неизвестное → 1e8 (все фиды периметра до BR6)."""
    if not key:
        return 1e8
    d = CHAINLINK_FEED_DECIMALS.get(key)
    if d is None:
        d = _CHAINLINK_DECIMALS_BY_ADDR.get(str(key).lower())
    return float(10 ** (d if d is not None else 8))


# Cutoff DualAggregator по активу, когда CutoffTimeSet не эмитился (геттера у агрегатора нет —
# getCutoffTime()/cutoffTime() ревертят). Замер 05.10 по истории (scripts/br6_feed_apply_delay.py → BR0 §5.5a):
# ZEC/USD — 21 раунд из 21 без разлока применён в СЛЕДУЮЩЕМ блоке после transmit (+2 с), т.е.
# cutoff ∈ [0; 2) (строгое `>`); cbXRP за тот же период — +6 блоков (12 с), дефолт 10 с верен.
# 28.09 19:36: transmit ZEC 51917435 → цена в 51917436 → 0x759915f8 idx 1 того же блока ($5 008).
# 1.0 (а не 0) — чтобы `or` в svr_apply_scheduler не принял его за «нет значения»; N* тот же: ev+1.
# CUT30 05.11: запись cbZEC=1.0 снята — замер по цепи (27 раундов 04–05.11): без разлока Atlas apply T+6 до 04.11
# 19 UTC и T+16 после; +0/+1/+3 — это разлоки Atlas, не cutoff. cbZEC берёт общий SVR_DEFAULT_CUTOFF_SEC.
SVR_CUTOFF_SEC_BY_ASSET: dict[str, float] = {}
# BR7 (05.10, тот же scripts/br6_feed_apply_delay.py с окном 40 блоков, 28.09–05.10): AAVE/USD (агрегатор
# 0x4b6f092e) — 7/7 раундов без разлока применены через +16 блоков = 32 с → cutoff 30 с, не 10. Рынков Morpho
# на AAVE в периметре нет (сверка N* по нему не идёт ни разу), поэтому — под флагом BR7, где N* решает окно.
if SVR_APPLIED_BY_FEED:
    SVR_CUTOFF_SEC_BY_ASSET["AAVE"] = 30.0


PERIMETER_CBZEC: bool = os.getenv("PERIMETER_CBZEC", "0").lower() in ("1", "true", "yes")
CBZEC_ADDRESS = "0xB2000000000000000000008501b13360000cb2EC"
if PERIMETER_CBZEC:
    # (1) фид рынка: HTTP/WS-поллер, oracle_tx feed_map, preconf-вотч (resolve_aggregators) и
    #     выстрел по времени B4b (applied_answer) читают ЭТОТ словарь.
    CHAINLINK_FEEDS["cbZEC"] = "0xC4a161651546983083AeDDDEc5878A2eAf604890"   # ZEC / USD, 18 dec
    # (2) SVR: DualAggregator — разлок/cutoff будит Morpho (svr_apply_scheduler сверит typeAndVersion).
    DUAL_AGGREGATOR_ASSETS = DUAL_AGGREGATOR_ASSETS | frozenset({"cbZEC"})
    SVR_AFFECTED_ASSETS = SVR_AFFECTED_ASSETS | frozenset({"cbZEC"})
    # (3) адрес → символ (morpho_positions_fetcher, morpho_discovery: уходит `collateral_not_whitelisted`).
    COLLATERAL_WHITELIST[CBZEC_ADDRESS] = {
        "symbol": "cbZEC", "liq_threshold": 0.0, "liq_bonus": 0.0, "decimals": 8,
    }
    COLLATERAL_BY_SYMBOL["cbZEC"] = CBZEC_ADDRESS
    # (4) границы здравости: ловят ошибку масштаба (×1e10), а не движение. ZEC 05.10 = $1 333.6.
    PRICE_SANITY_BOUNDS["cbZEC"] = (10.0, 100_000.0)
    # Маршрут продажи — таблица пулов v5 (core/adapters/v5_pools.py, строки cbZEC — BR6); на v4
    # (без v5) маршрута нет → has_swap_route = False, рынок пропускается, как раньше.


# ─────────────────────────────────────────────
# PERIMETER_EXTRA (22.10.2026): боевая проверка — залоги Morpho вне периметра, у которых есть рынок на DEX
# ─────────────────────────────────────────────
# Решение владельца 22.10: подтверждённых взятий нет ни одного → берём всё, что можно продать в той же tx.
# 30 дней Morpho Base (2 525 ликвидаций, scratchpad-скан 22.10): без маршрута 380, из них вне Atlas с рынком
# на DEX — JitoSOL 39 (пул Uni JitoSOL/cbBTC $14M), cbLTC 7, AERO 6, VVV 2, uXRP 2; cbHYPE 6 (все Atlas).
# Не берём: stkWELL (пул только к WELL, у WELL нет пулов с мидами ≥$5k — MW-FIX R4), wbCOIN (пул $1.6k,
# цена не выводится), mBASIS/yoUSD/RSS/AFAKE/mTBILL (пулов нет). Возврат «без продажи» = свои USDC на
# контракте — владелец отказал.
# HF Morpho — по oracle.price() рынка, фид Chainlink не нужен; выстрел — по обновлению записи (HOT 30 с),
# не по раунду фида. Пулы — core/adapters/v5_pools.V5_POOLS_EXTRA. AERO/VVV/MORPHO/VIRTUAL/MAMO/rETH —
# пулы уже в V5_POOLS_MOONWELL (флаг MOONWELL_V5_POOLS), здесь только адрес → символ для Morpho.
# Откат: PERIMETER_EXTRA=0 + restart (состав периметра и пулов — как до 22.10).
PERIMETER_EXTRA: bool = os.getenv("PERIMETER_EXTRA", "0").lower() in ("1", "true", "yes")
# NF (05.11.2026): пулы новых фабрик Aerodrome CL в таблице v5 (core/adapters/v5_pools.V5_POOLS_NF). 0 — как до 05.11.
V5_POOLS_NEW_FACTORY: bool = os.getenv("V5_POOLS_NEW_FACTORY", "1").lower() in ("1", "true", "yes")
PERIMETER_EXTRA_TOKENS: dict[str, tuple[str, int]] = {      # адрес (checksum), decimals()
    "JitoSOL": ("0x97bE14Dd8f994A5364573BC035D85309E7CB34de", 9),
    "cbLTC":   ("0xcb17C9Db87B595717C857a08468793f5bAb6445F", 8),
    "cbHYPE":  ("0xB200000000000000000000451d033a5000cb479e", 18),   # нативный токен Base (код 0xEF), как cbZEC
    "uXRP":    ("0x2615a94df961278DcbC41Fb0a54fEc5f10a693aE", 18),
    "AERO":    ("0x940181a94A35A4569E4529A3CDfB74e38FD98631", 18),
    "VVV":     ("0xacfE6019Ed1A7Dc6f7B508C02d1b04ec88cC21bf", 18),
    "MORPHO":  ("0xBAa5CC21fd487B8Fcc2F632f3F4E8D37262a0842", 18),
    "VIRTUAL": ("0x0b3e328455c4059EEb9e3f84b5543F74E24e7E1b", 18),
    "MAMO":    ("0x7300B37DfdfAb110d83290A29DfB31B1740219fE", 18),
    "rETH":    ("0xB6fe221Fe9EeF5aBa221c348bA20A1Bf5e73624c", 18),
}
# PE-FEEDS (22.10): чужие ликвидации JitoSOL/cbLTC/AERO — бэкран раунда фида в том же блоке (pe_callsim: в B−1
# позиция здорова). Фиды рынков Morpho (oracle → BASE_FEED_1, сверено ончейн 22.10, все 8 знаков):
#   AERO   — AERO/USD 0x4EC5…cfF0, агрегатор 0xfcdd…403e AccessControlledOCR2Aggregator (не SVR, как cbETH BR19a)
#            → выстрел по transmit: SVR_TRANSMIT_ASSETS += AERO (env). QUOTE_FEED_1 рынка — USDC/USD.
#   cbLTC  — LTC/USD  0x206a…7a69, агрегатор 0xd175…05aa DualAggregator 1.0.0 (SVR, 69/76 за 30 дн — Atlas)
#   cbHYPE — HYPE/USD 0xAdB5…8e63, агрегатор 0xaa76…abd1 DualAggregator 1.0.0 (6/6 — Atlas)
# Cutoff Dual (scripts/br6_feed_apply_delay.py, 19–22.10, раунды без разлока): LTC 10/10 и HYPE 12/12 применены
# через +6 блоков = 12 с → дефолт SVR_DEFAULT_CUTOFF_SEC 10 с верен, записи в SVR_CUTOFF_SEC_BY_ASSET не нужно.
# Без фида: uXRP (порт Pyth), VVV (свой оракул).
# PE-JITO (29.10): у JitoSOL фид ЕСТЬ — 22.10 «BASE_FEED_1 нет» оттого, что оракул рынка JitoSOL/USDC
# 0x09276541 ($4.1M долга) 0x78F7…BE1C — EIP-1167-обёртка MetaOracle (primary/backup по отклонению 2%),
# BASE_FEED_* ревертит. Текущий оракул обёртки (slot 0/5) 0x2be8…3e5b — MorphoChainlinkOracleV2:
#   BASE_FEED_1 = «JITOSOL-SOL Calculated» 0x4b28…2ad7 (OCR2, курс, раз в часы), BASE_FEED_2 = «SOL / USD»
#   0xB221…67b0 → агрегатор 0x4315…3243 DualAggregator 1.0.0 — ДРУГОЙ SOL/USD, не наш SOL 0x9750…462D.
# Этот агрегатор Atlas разлокал 24.10 (≈$760 премии JitoSOL) и 29.10 20:05 (0x201A959e $157.80) — раунда
# мы не видели. Цена движка «JitoSOL» = SOL/USD этого фида (не USD JitoSOL, ×1/1.31): HF Morpho якорный —
# двигает только отношение, а план/оценка выстрела — от oracle.price() рынка; занижены лишь USD-сводки.
# Cutoff замерен 29.10 (5/5 раундов без разлока): +16 блоков = 32 с → 30 с (как AAVE BR7).
# Backup обёртки 0x41b5…6acc читает один фид 0x0ca1…6d54 — переключится обёртка, раунд SOL её не двигает
# (выстрел по ложному HF → MorphoSkipped ~90k газа); обёртку не перечитываем.
PERIMETER_EXTRA_FEEDS: dict[str, str] = {
    "AERO":   "0x4EC5970fC728C5f65ba413992CD5fF6FD70fcfF0",
    "cbLTC":  "0x206a34e47093125fbf4C75b7c7E88b84c6A77a69",
    "cbHYPE": "0xAdB55eF366459c94a318Af2b05A44EEe463f8e63",
    "JitoSOL": "0xB221fFf161c23C6473a6316294E2d510cfb667b0",
}
PERIMETER_EXTRA_DUAL: frozenset = frozenset({"cbLTC", "cbHYPE", "JitoSOL"})
# Оракул-обёртка рынка → оракул MorphoChainlinkOracleV2, чьи фиды он читает (svr_shot.oracle_feeds).
MORPHO_ORACLE_INNER: dict[str, str] = {}
PERIMETER_EXTRA_ORACLE_INNER: dict[str, str] = {
    "0x78f772f5fcc03256260cc1165e34da9bb3f9be1c": "0x2be831d635f3d6fe4fa63c78f66cf793fa3b3e5b",   # JitoSOL/USDC
}
if PERIMETER_EXTRA:
    for _sym, (_addr, _dec) in PERIMETER_EXTRA_TOKENS.items():
        COLLATERAL_WHITELIST[_addr] = {"symbol": _sym, "liq_threshold": 0.0, "liq_bonus": 0.0, "decimals": _dec}
        COLLATERAL_BY_SYMBOL[_sym] = _addr
    CHAINLINK_FEEDS.update(PERIMETER_EXTRA_FEEDS)
    DUAL_AGGREGATOR_ASSETS = DUAL_AGGREGATOR_ASSETS | PERIMETER_EXTRA_DUAL
    SVR_AFFECTED_ASSETS = SVR_AFFECTED_ASSETS | PERIMETER_EXTRA_DUAL
    SVR_CUTOFF_SEC_BY_ASSET["JitoSOL"] = 30.0
    MORPHO_ORACLE_INNER.update(PERIMETER_EXTRA_ORACLE_INNER)
    # границы здравости — ловят ошибку масштаба, а не движение (22.10: AERO 0.74, LTC 58, HYPE 78;
    # 29.10: «JitoSOL» = SOL/USD 98.8)
    PRICE_SANITY_BOUNDS.update({"AERO": (0.01, 100.0), "cbLTC": (1.0, 10_000.0), "cbHYPE": (1.0, 10_000.0),
                                "JitoSOL": (5.0, 5_000.0)})

# Газ за наш счёт (22.10, тот же режим проверки): мягкий гейт прибыли Morpho/Moonwell сравнивает выход
# продажи минус возврат долга БЕЗ газа — выстрел идёт, если своп покрывает долг (+ MIN_PROFIT), а газ
# (~$0.01–0.05 на Base) — плата за проверку. Предохранитель — MAX_DAILY_LOSS_USD / MAX_DAILY_RACE_LOSS_USD.
# Ончейн min_profit в calldata не меняется (MORPHO_MIN_PROFIT_USD ≥ 0). 0 — газ вычитается, как было.
PROFIT_GATE_EXCL_GAS: bool = os.getenv("PROFIT_GATE_EXCL_GAS", "0").lower() in ("1", "true", "yes")


# ── MW-L L3 (13.10.2026): Moonwell (Compound v2, Base) — docs/2026-10_MOONWELL/2026-10-13_L3_TIMING_EXECUTION.md ──
# Ядро урезанного MW-L (MW0 §5.0): прямая ликвидация контрактом MoonwellLiquidatorV1 (флеш Morpho → liquidateBorrow →
# redeem → своп кодом v5). Два триггера: (1) transmit агрегатора OCR2-обёртки → цена в Comptroller в N* (первый блок
# с ts ≥ updatedAt + maxRoundDelay обёртки, R2 583/587) → подпись заранее, отправка к ts(N*) + MOONWELL_SEND_OFFSET_SEC;
# (2) реактивный: переход shortfall 0 → > 0 по процентам / действию заёмщика / применённой цене (модель без RPC),
# выстрел сразу. Позиции, которые уже висели в shortfall (ждут кэша), не стреляются — триггер притока кэша снят (R3b).
# M1: off — ни тредов, ни RPC, ни адресов в фильтре флешблоков; shadow — всё, кроме подписи ([MW_SHOT] would fire);
# live — боевой (нужен MOONWELL_CONTRACT_ADDRESS и setOperator кошельков Morpho — L4).
MOONWELL_ENABLED: str = os.getenv("MOONWELL_ENABLED", "off").strip().lower()
MOONWELL_CONTRACT_ADDRESS: str = os.getenv("MOONWELL_CONTRACT_ADDRESS", "").strip()


def moonwell_mode() -> str:
    """off | shadow | live. live без адреса контракта = shadow (подписывать нечем)."""
    m = MOONWELL_ENABLED if MOONWELL_ENABLED in ("off", "shadow", "live") else "off"
    if m == "live" and not MOONWELL_CONTRACT_ADDRESS:
        return "shadow"
    return m


# Окно попадания в fb1 N* — (−2.34; −1.82) с от ts(N*) (L3_PREP §1, 29 859 блоков R3b); −2.15 = середина.
MOONWELL_SEND_OFFSET_SEC: float = float(os.getenv("MOONWELL_SEND_OFFSET_SEC", "-2.15"))
# С4b: после Denim (N* ≥ первого блока Denim) — середина окна сборки 200-мс блока, как SVR_SHOT_SEND_OFFSET_DENIM_SEC.
MOONWELL_SEND_OFFSET_DENIM_SEC: float = float(os.getenv("MOONWELL_SEND_OFFSET_DENIM_SEC", "-0.30"))
# Серия: N выстрелов по РАЗНЫМ полосам, смещения offset ± gap·k по краям окна (ранний, если сядет в N*−1,
# контракт закроет Skipped(HEALTHY) ~ газ предпроверки). 1 = одна tx.
MOONWELL_SERIES: int = int(os.getenv("MOONWELL_SERIES", "1"))
MOONWELL_SERIES_GAP_SEC: float = float(os.getenv("MOONWELL_SERIES_GAP_SEC", "0.2"))
MOONWELL_LATE_SEC: float = float(os.getenv("MOONWELL_LATE_SEC", "0.4"))          # опоздание отправки → откат
# MW-E1 (20.11, AERO 0xe30646c5 59985392): ocr2 при −0.30 с садится в N*+1 (4 раза: мы N*+1, конкурент 0x5ac9bc14 —
# N*+0 #2). Выстрел ocr2 уходит на столько секунд раньше (≈ блок), но только если цена посадки в N*−1 — газ
# предпроверки MOONWELL_SKIP_GAS × (база + ставка) — не больше MOONWELL_EARLY_MAX_SKIP_USD; иначе прежний сдвиг.
# 0 — выкл. (как было).
MOONWELL_OCR2_EARLY_SEC: float = float(os.getenv("MOONWELL_OCR2_EARLY_SEC", "0.2"))
MOONWELL_EARLY_MAX_SKIP_USD: float = float(os.getenv("MOONWELL_EARLY_MAX_SKIP_USD", "3"))
MOONWELL_SKIP_GAS: int = int(os.getenv("MOONWELL_SKIP_GAS", "500000"))      # факт 20.11: Skipped(healthy) 480 471
# MW-E2 (20.11): ноги продажи ocr2 по ставке гонки (race_legs, как MVT/MW-RL): тот же $ ставки на меньший газ =
# выше gwei (AERO: мы 3.08 gwei на 2.31M/4 ноги, конкурент 4.84 на 1.39M при равных ≈$12). Потеря оценки ≤
# MOONWELL_PAID_LEG_RACE_MAX_LOSS. 0 — как было.
MOONWELL_OCR2_RACE_LEGS: bool = os.getenv("MOONWELL_OCR2_RACE_LEGS", "1").lower() in ("1", "true", "yes")
# MTK (04.11): чужой LiquidateBorrow заёмщика (платный путь за 4 блока до N*) → его подписанные выстрелы
# снимаются, новые не подписываются столько секунд (0x13258bee: подписали через 2.7 с после чужого взятия,
# MoonwellSkipped(healthy), газ $0.72). 0 — выкл.
MOONWELL_TAKEN_HOLD_SEC: float = float(os.getenv("MOONWELL_TAKEN_HOLD_SEC", "30"))
# SEQ-MW (28.10): выстрел с наступившим t_send (платный, реактивный, разлок fire_now) — в секвенсер потоком
# seq_sender сразу, мимо hot loop (было t_send +10/+17/+86 мс у платных). 0 — через fire_at, как было.
MOONWELL_DIRECT_SEND: bool = os.getenv("MOONWELL_DIRECT_SEND", "1").lower() in ("1", "true", "yes")
# HY-MW (28.10): срочная подготовка Moonwell (платный OCR2, реактивный) — в окне HY (services/hot_prep).
MOONWELL_HOT_YIELD: bool = os.getenv("MOONWELL_HOT_YIELD", "1").lower() in ("1", "true", "yes")
MOONWELL_MIN_PREP_SEC: float = float(os.getenv("MOONWELL_MIN_PREP_SEC", "0.3"))
MOONWELL_MIN_PROFIT_USD: float = float(os.getenv("MOONWELL_MIN_PROFIT_USD", "3.0"))
# minProfit в calldata (после возврата флеша, до газа) — страховка свопа, а не порог решения.
MOONWELL_MIN_PROFIT_ONCHAIN_USD: float = float(os.getenv("MOONWELL_MIN_PROFIT_ONCHAIN_USD", "0.5"))
# MPB (07.11, вариант 2 к GF): выстрел/звено MVT подписывается, только если ожидаемая прибыль (своп − погашение, без
# газа — как MOONWELL_MIN_PROFIT_USD) ≥ MULT × ожидаемого газа при ЕГО ставке (exp_gas × (base + tip) × ETH). Порог $3
# газ не видит (PROFIT_GATE_EXCL_GAS 22.10): 21 сут — 56 взятий, ожид. $2.03 при газе $2.82. На цепи (частично взятая
# позиция до нашего блока) не ловит — для этого нужен контракт V4 с порогом до флеш-займа. 0 — выкл.
MOONWELL_PAYBACK_MULT: float = float(os.getenv("MOONWELL_PAYBACK_MULT", "1.2"))
MOONWELL_DEADLINE_SEC: int = int(os.getenv("MOONWELL_DEADLINE_SEC", "6"))       # от ts целевого блока
# MW-FIX R8 (15.10.2026): 3 → 6 — в резком раунде краха кандидатов больше трёх; полоса/бюджет — R1 ниже.
MOONWELL_MAX_SHOTS_PER_ROUND: int = int(os.getenv("MOONWELL_MAX_SHOTS_PER_ROUND", "6"))
# MW-FIX (15.10.2026, docs/2026-10_MOONWELL/2026-10-15_MW_REVIEW.md §5) — у каждой правки свой откат флагом:
# R1: кандидат раунда → своя полоса (по кругу от индекса кандидата), ставка — под баланс полосы минус уже
#     зарезервированное её выстрелами (gas × maxFee, подписанные + ушедшие MOONWELL_COMMIT_HOLD_SEC);
#     0 — как было (серия по lanes[k], каждый под полный баланс).
MOONWELL_LANE_BY_CANDIDATE: bool = os.getenv("MOONWELL_LANE_BY_CANDIDATE", "1").lower() in ("1", "true", "yes")
MOONWELL_COMMIT_HOLD_SEC: float = float(os.getenv("MOONWELL_COMMIT_HOLD_SEC", "6"))
# R2: подписанный выстрел Moonwell держит полосу в резерве снайпера (BR15a), свои полосы — мимо SVR_SHOT.
MOONWELL_LANE_RESERVE: bool = os.getenv("MOONWELL_LANE_RESERVE", "1").lower() in ("1", "true", "yes")
# MWL (13.11): свои полосы прямых выстрелов Moonwell (реактив/стоящие/платные/OCR2/governance). С 09.11 пул Morpho пуст
# (OP_POOL_EXCLUDE: только условные tx) → все выстрелы Moonwell — `skip no_operator` (7 сут: $1.16k премии). Адреса
# отсюда Moonwell берёт мимо пула (пул Morpho остаётся пустым — снайпер/SVR_SHOT их не видят); полосы V6/LEFT/MVT/EXTRA
# сюда не берутся. Пусто — как было (пул Morpho).
MOONWELL_OWN_LANES: tuple = tuple(a.strip().lower() for a in os.getenv("MOONWELL_OWN_LANES", "").split(",") if a.strip())
# MWC (13.11): пара в ОДНОМ рынке (USDC→USDC и т.п.) при сухом рынке — погашение урезается до r ≤ кэш·FRAC/(k−1)
# (было: «нулевой размер»); запас — кэш меняется до исполнения (контракт перепроверит: SKIP_NO_CASH без отката газа).
MOONWELL_SAME_MARKET_CASH_FRAC: float = float(os.getenv("MOONWELL_SAME_MARKET_CASH_FRAC", "0.98"))
# R3: пара без маршрута → следующая по премии (до MOONWELL_PAIR_ALTS запасных).
MOONWELL_PAIR_FALLBACK: bool = os.getenv("MOONWELL_PAIR_FALLBACK", "1").lower() in ("1", "true", "yes")
MOONWELL_PAIR_ALTS: int = int(os.getenv("MOONWELL_PAIR_ALTS", "3"))
# R4: пулы v5 залогов Moonwell вне периметра (AERO/VVV/MORPHO/VIRTUAL/MAMO/rETH — core/adapters/v5_pools.py).
MOONWELL_V5_POOLS: bool = os.getenv("MOONWELL_V5_POOLS", "1").lower() in ("1", "true", "yes")
# NR (30.10): тонкие пулы WELL/WETH и wrsETH/WETH (ниже порога $5k) — no_route пролива 30.10; 0 — откат.
MOONWELL_V5_POOLS_THIN: bool = os.getenv("MOONWELL_V5_POOLS_THIN", "1").lower() in ("1", "true", "yes")
# R5: процент оценки на ставку (tip) у Moonwell; пусто — общий GAS_TIP_PROFIT_PCT (0.15). Потолок всё равно —
#     баланс полосы (R1); решение по капиталу — владелец (06.10: пополнение по взятиям).
MOONWELL_TIP_PROFIT_PCT: float | None = (float(os.environ["MOONWELL_TIP_PROFIT_PCT"])
                                         if os.getenv("MOONWELL_TIP_PROFIT_PCT", "").strip() else None)
# R6: цена раунда применена раньше N* (чужой updatePriceEarlyAndLiquidate) → подписанный выстрел уходит сразу,
#     а без подписанного — снимается подавление реактива. 0 — ждать N*, как было.
MOONWELL_EARLY_UNLOCK: bool = os.getenv("MOONWELL_EARLY_UNLOCK", "1").lower() in ("1", "true", "yes")
# MW-PAID (19.10.2026, docs/2026-10_MOONWELL/2026-10-19_MW_PAID.md): платный разлок сами — на transmit OCR2-обёртки
# кандидат, чей залог на этой обёртке, берётся сразу в блоке transmit через MoonwellLiquidatorV3.liquidatePaid
# (обёртка отдаёт погашение + 30% излишка), если оценка ≥ MOONWELL_PAID_MIN_USD; иначе — ждём N*, как было.
# Нужен контракт V3 в MOONWELL_CONTRACT_ADDRESS (у V1 нет liquidatePaid). 0 — как было.
MOONWELL_PAID_UNLOCK: bool = os.getenv("MOONWELL_PAID_UNLOCK", "0").lower() in ("1", "true", "yes")
MOONWELL_PAID_MIN_USD: float = float(os.getenv("MOONWELL_PAID_MIN_USD", "5"))
# MW-RQ (27.10): процент оценки на ставку у платного выстрела (OCR2 и Dual). Платный разлок — гонка за голову
# кадра после transmit: 26.10 23:05 AERO конкурент 0xcbE8B450 отдал 63% приза (0.924 gwei, голова кадра k+1),
# 22:00 VIRTUAL — 70%; наш общий процент ≈17%. Пусто — MOONWELL_TIP_PROFIT_PCT / общий (как было).
MOONWELL_PAID_TIP_PCT: float | None = (float(os.environ["MOONWELL_PAID_TIP_PCT"])
                                       if os.getenv("MOONWELL_PAID_TIP_PCT", "").strip() else None)
# MW-RQ2 (27.10): ноги продажи платного — по цене ставки гонки (как MORPHO_V5_LEG_GAS_RACE у Morpho): меньше ног →
# меньше газа → выше ставка на газ при том же проценте. План газа точен (успехи 26.10: факт/план 0.96–1.01), лишний
# газ — только ноги. MAX_LOSS — сколько оценки можно отдать за меньший газ. 0 — как было.
MOONWELL_PAID_LEG_RACE: bool = os.getenv("MOONWELL_PAID_LEG_RACE", "1").lower() in ("1", "true", "yes")
MOONWELL_PAID_LEG_RACE_MAX_LOSS: float = float(os.getenv("MOONWELL_PAID_LEG_RACE_MAX_LOSS", "0.10"))
# liquidatorFeeBps обёрток (все 14 = 3000, MW0 §2.2); газ обёртки сверх обычного выстрела (переводы mColl, цены).
MOONWELL_PAID_FEE_BPS: int = int(os.getenv("MOONWELL_PAID_FEE_BPS", "3000"))
MOONWELL_PAID_GAS_EXTRA: int = int(os.getenv("MOONWELL_PAID_GAS_EXTRA", "250000"))
# MVG (16.11, ревью пролива 14–15.11 §4.2): лимит газа условной tx MVT = ожидаемый (план + EXTRA) × MULT. Было 1.3:
# взятая 20:54:54 — лимит 3.575M, расход 2.92M (1.06 ожидаемого); при 1.2 — 3.30M (запас 13%). Узел держит баланс
# полосы под лимит × maxFee — ниже лимит, выше потолок ставки (KEY_2). Не ниже 1.15: расход до 1.06 ожидаемого.
MW_VT_GAS_LIMIT_MULT: float = max(1.15, float(os.getenv("MW_VT_GAS_LIMIT_MULT", "1.2")))
# MW-LITE (20.11, liquidation_engine_core/docs/PLAN_2026-11-20_MOONWELL_LITE.md): условные tx MVT/MCV (одна цель на tx)
# → MoonwellLiteLiquidator: без accrue/getAccountLiquidity/сайзинга на цепи (стражи V4/V5 и clamp close factor —
# остаются), маршрут упакован. Форк тех же состояний: платный −124…−158k газа к V6 (P2 1.69M / VVV 1.81M = газ
# победителей 1.68/1.78M), прямой сухой кэш −235k (1.20M = победитель 1.18M), профит тот же. Пустой адрес или
# ENABLED=0 — V6 как было. GAS_SAVE — сколько модель газа V6 (ядро + рынки + ноги) снимает для лайта.
MOONWELL_LITE_ADDRESS: str = os.getenv("MOONWELL_LITE_ADDRESS", "").strip()
MOONWELL_LITE_ENABLED: bool = os.getenv("MOONWELL_LITE_ENABLED", "0").lower() in ("1", "true", "yes")
MOONWELL_LITE_GAS_SAVE_PAID: int = int(os.getenv("MOONWELL_LITE_GAS_SAVE_PAID", "110000"))
MOONWELL_LITE_GAS_SAVE_DIRECT: int = int(os.getenv("MOONWELL_LITE_GAS_SAVE_DIRECT", "200000"))
# MW-RL (20.11): ноги продажи условных tx MVT/MCV — по цене ставки гонки (как MW-RQ2 у реактивного платного). Трасса
# взятой 14.11 20:54 (cbXRP, 2.92M): 4 ноги × 2 хопа = 1.66M газа свопов; победитель раунда того же размера 15.11 —
# 1 нога, 0.52M. Форк P1: 1 нога −0.92M газа (2.78M → 1.86M), профит $366 → $325 (−11%) — ставка на газ ×1.33, потолок
# баланса ×1.49. MAX_LOSS — доля оценки, которую можно отдать за меньший газ (выше, чем у реактивного: условная tx
# MVT упирается в баланс полосы × лимит газа). 0 — как было.
MW_VT_LEG_RACE: bool = os.getenv("MW_VT_LEG_RACE", "1").lower() in ("1", "true", "yes")
MW_VT_LEG_RACE_MAX_LOSS: float = float(os.getenv("MW_VT_LEG_RACE_MAX_LOSS", "0.15"))
# MW_CV_LITE (20.11): MCV через лайт — успех −235k газа, но отказ «здорова к посадке» ≈873k (флеш + revert
# liquidateBorrow) против ≈350k предпроверки V6 (живой eth_call 20.11). Успехов MCV ещё не было — пока V6.
MW_CV_LITE: bool = os.getenv("MW_CV_LITE", "0").lower() in ("1", "true", "yes")
MW_CV_LEG_RACE: bool = os.getenv("MW_CV_LEG_RACE", "1").lower() in ("1", "true", "yes")
# MW-PAID-D (19.10.2026, MW_PAID §6–7): то же на Dual-обёртках (WETH, cbBTC, cbXRP) — страховка краха. На transmit
# платный выстрел подписывается заранее и уходит в миг разлока Atlas во флешблоке (блок R), а не в N* = R+4;
# без разлока — в cutoff (контракт тогда берёт путём V1). Нужны MOONWELL_PAID_UNLOCK и MOONWELL_DUAL_WRAPPER. 0 — как было.
MOONWELL_PAID_DUAL: bool = os.getenv("MOONWELL_PAID_DUAL", "0").lower() in ("1", "true", "yes")
# MW-D (14.10.2026, docs/2026-10_MOONWELL/2026-10-14_MW_D.md): transmit Dual-обёрток (WETH, cbBTC, cbXRP) — деньги
# краха (MW_CRASH: 85–95%). Цена в Comptroller = max(R, первый блок ts ≥ U + 10) (R2 117/119): разлок Atlas в T+1 →
# N* = T+5; без разлока — cutoff Dual (строго ts > U + CUTOFF) → T+6. Решение «разлочен ли раунд» — по прокси
# за MOONWELL_DUAL_DECIDE_SEC до отправки на T+5 (ошибка чтения → cutoff: он открыт наверняка). 0 — как было.
MOONWELL_DUAL_WRAPPER: bool = os.getenv("MOONWELL_DUAL_WRAPPER", "0").lower() in ("1", "true", "yes")
# MC (24.10): composite-цена ETH-LST в Moonwell (cbETH, wstETH, …) = курс LST/ETH × ETH/USD с того же сырого Dual — на
# раунд ETH/USD она движется вместе с WETH. Без этого пара cbETH/WETH (0x689584e4, долг $36.6k) давала ложный
# shortfall: долг по новой цене, залог по старой → 21 выстрел-пустышка за 24.10 (not_liquidatable). 0 — как было.
MOONWELL_COMPOSITE_ETH: bool = os.getenv("MOONWELL_COMPOSITE_ETH", "1").lower() in ("1", "true", "yes")
# MWE (13.11): composite ETH-LST Moonwell — свой список (общий LST_COLLATERAL_SYMBOLS берут Morpho/Aave): на Moonwell
# токен — wrsETH, а в общем списке rsETH → цена wrsETH на раунде ETH/USD не двигалась (12.11 14:28 $204 мимо).
MOONWELL_ETH_COMPOSITE_SYMBOLS: tuple = tuple(x.strip() for x in os.getenv(
    "MOONWELL_ETH_COMPOSITE_SYMBOLS", "wstETH,rETH,weETH,rsETH,wrsETH,cbETH,ezETH").split(",") if x.strip())
# CUT30 (05.11): Chainlink поднял cutoff Dual на Base до 30 с (≈04.11) — дефолт как у SVR_DEFAULT_CUTOFF_SEC.
MOONWELL_DUAL_CUTOFF_SEC: int = int(os.getenv("MOONWELL_DUAL_CUTOFF_SEC", "30"))
# FP (06.11.2026): новые обёртки WETH/cbBTC/cbXRP читают БЫСТРЫЙ прокси Dual — раунд виден в блоке transmit, разлок
# Atlas не нужен (по цепи: WETH 12331 в T+0, cbXRP 2302 — конкурент платно в T+2, Atlas в T+12). Такой агрегатор
# ведём как OCR2-обёртку: платный разлок сразу на transmit, бесплатно — первый блок ts ≥ U + 10.
# MOONWELL_FAST_PROXY_AGGS — заранее известные (WETH 0x05c84a58, cbXRP 0xfa9ebd1f — доказаны 06.11);
# MOONWELL_DUAL_FAST_PROXY=1 — доказательство по цепи на каждом раунде Dual: в блоке T+3 прокси уже отдаёт раунд R,
# а latestSecondaryRoundId < R (Atlas ещё не разлочил) → агрегатор быстрый (MOONWELL_FAST_PROXY_PATH — помнить
# между рестартами). 0 — как было (всё на DualAggregator — Dual).
MOONWELL_DUAL_FAST_PROXY: bool = os.getenv("MOONWELL_DUAL_FAST_PROXY", "1").lower() in ("1", "true", "yes")
MOONWELL_FAST_PROXY_AGGS: tuple = tuple(a.strip().lower() for a in os.getenv(
    "MOONWELL_FAST_PROXY_AGGS",
    "0x05c84a58fe042275b37db038baacd15f410c7bb0,0xfa9ebd1fc381c5babb495bb53664ae9b6665e4e4").split(",") if a.strip())
MOONWELL_FAST_PROXY_PATH: str = os.getenv("MOONWELL_FAST_PROXY_PATH", os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data", "moonwell_fast_proxy.json"))
MOONWELL_FAST_PROXY_PROBE_BLOCKS: int = int(os.getenv("MOONWELL_FAST_PROXY_PROBE_BLOCKS", "3"))
MOONWELL_DUAL_DECIDE_SEC: float = float(os.getenv("MOONWELL_DUAL_DECIDE_SEC", "1.5"))
MOONWELL_SEED_PATH: str = os.getenv("MOONWELL_SEED_PATH", os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data", "moonwell_seed_52523399.json.gz"))
# Курсор логов (L4): снимок набора адресов книги на блоке курсора — рестарт догоняет от него, не от посева.
# Пишется раз в MOONWELL_STATE_SAVE_SEC, только без отставания (lag 0); пусто — выключено.
MOONWELL_STATE_PATH: str = os.getenv("MOONWELL_STATE_PATH", os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data", "moonwell_state.json.gz"))
MOONWELL_STATE_SAVE_SEC: float = float(os.getenv("MOONWELL_STATE_SAVE_SEC", "300"))
# Рынки долга без флеша Morpho (MW0 §2.4) — в v1 не берём.
MOONWELL_EXCLUDED_LOAN: frozenset = frozenset(
    s.strip() for s in os.getenv("MOONWELL_EXCLUDED_LOAN", "DAI,USDS,tBTC,VIRTUAL,WELL,MAMO,wrsETH").split(",")
    if s.strip())
# Газ: предпроверка + флеш + liquidateBorrow + redeem (без ног); ноги — по плану v5. Калибровка — fork L4.
MOONWELL_GAS_BASE: int = int(os.getenv("MOONWELL_GAS_BASE", "520000"))
MOONWELL_GAS_LIMIT_MAX: int = int(os.getenv("MOONWELL_GAS_LIMIT_MAX", "4000000"))   # MG 15.10: было 1.6M < успех 2.26M
# MG (15.10): газ выстрела = CORE + PER_MARKET × рынков заёмщика (getAssetsIn) + ноги свопа; лимит ×1.3.
MOONWELL_GAS_CORE: int = int(os.getenv("MOONWELL_GAS_CORE", "710000"))
MOONWELL_GAS_PER_MARKET: int = int(os.getenv("MOONWELL_GAS_PER_MARKET", "135000"))
MOONWELL_GAS_ASSETS_DEFAULT: int = int(os.getenv("MOONWELL_GAS_ASSETS_DEFAULT", "8"))
MOONWELL_REACTIVE: bool = os.getenv("MOONWELL_REACTIVE", "1").lower() in ("1", "true", "yes")
MOONWELL_REACTIVE_COOLDOWN_SEC: float = float(os.getenv("MOONWELL_REACTIVE_COOLDOWN_SEC", "10"))
# SF (15.10): позиция уже под водой без перехода 0→shortfall (рестарт, новый маршрут) — повтор
# через предпроверку раз в N с; 0 = откат (только переходы, как было). Пыль < MIN_USD не трогаем.
MOONWELL_STANDING_RETRY_SEC: float = float(os.getenv("MOONWELL_STANDING_RETRY_SEC", "60"))  # CUT 18.11: было 30 (нагрузка CPU le-base-44)
# 22.10 (MWRV): дефолт 0.001 под PERIMETER_EXTRA откатан через 3 мин — 15 вечных пылевых позиций каждые 30 с
# забили protocol pool (429) и дали 14 ревертов deadline → soft-pause kill switch всего движка. Не снижать.
MOONWELL_STANDING_MIN_USD: float = float(os.getenv("MOONWELL_STANDING_MIN_USD", "5"))
# SVC (18.11): кэш оценки стоящей позиции для фильтра пыли (workers/moonwell_worker._standing_value). Пересчёт
# при смене пар/квот (repay/redeem в корзинах 5%: долг, цена оракула, кэш рынка) — сразу; при смене только пулов —
# не позже TTL. 0 = без кэша (как было: best_plan на каждый повтор SF — 77% CPU потока moonwell 18.11).
MOONWELL_STANDING_VALUE_TTL_SEC: float = float(os.getenv("MOONWELL_STANDING_VALUE_TTL_SEC", "300"))
# MVN (18.11): mw_vt.scan — кэш только ОТРИЦАТЕЛЬНОГО ответа (план None / < MW_VT_MIN_USD) по отпечатку квот пар;
# квоты сменились — пересчёт сразу, только пулы — не позже TTL. Положительный — всегда свежий план. 0 = выкл.
MW_VT_NEG_TTL_SEC: float = float(os.getenv("MW_VT_NEG_TTL_SEC", "60"))
# CUT (18.11, решение владельца — без переезда на не-burstable хост): каденции под потолок CPU Lightsail 30%.
# MOONWELL_PASS_SEC — пауза прохода Moonwell (было 1.0 в коде): реактивные переходы по логам/начислению позже ≤ +2 с;
# раунды OCR2 (MOONWELL_ROUND_THREAD), CRP/MRP — свои потоки, не затронуты. MORPHO_REFRESH_LOOP_SEC — тик
# morpho_refresh (было 5.0 в коде; до MRB цикл фактически шёл 12.6 с): HOT ≤ 42 с; near-liq — morpho_attack (8 с), не затронут.
MOONWELL_PASS_SEC: float = float(os.getenv("MOONWELL_PASS_SEC", "3"))
MORPHO_REFRESH_LOOP_SEC: float = float(os.getenv("MORPHO_REFRESH_LOOP_SEC", "12"))
# MWRV2 (23.10): реактивный проход подписывал всю пачку под N = голова+1 начала прохода; 15 предпроверок под
# 429 ≈ 40 с → хвост уходил на +20 бл. и падал MoonwellSkipped(4) deadline. TARGET_DRIFT — цель и ts пересчитываются
# перед каждой предпроверкой по времени прохода (Base: 2 с/блок); STALE_GUARD — реактивный выстрел с дедлайном,
# прошедшим к подписи, не подписывается (skip stale_target). 0 — откат (как было).
MOONWELL_REACTIVE_TARGET_DRIFT: bool = os.getenv("MOONWELL_REACTIVE_TARGET_DRIFT", "1").lower() in ("1", "true", "yes")
# MW-ANKR (23.10): предпроверка reactive сначала через выделенный узел confirm Morpho
# (MORPHO_CONFIRM_RESERVED_URLS, Ankr): тёплый сокет, общий суточный потолок MORPHO_CONFIRM_RESERVED_DAILY_CAP.
# «Ликвидируем» — сразу выстрел; «нет»/сбой — бесплатный пул как раньше. Нет узла — no-op. Откат: =0.
MOONWELL_PREFLIGHT_RESERVED: bool = os.getenv("MOONWELL_PREFLIGHT_RESERVED", "1").lower() in ("1", "true", "yes")
# MW-RQ (27.10): раунды OCR2/Dual из хука ставятся своим потоком сразу, а не между фазами прохода воркера
# (getLogs/refresh): 26.10 приём кадра → [MW] OCR2 p50 0.62 с, p90 2.65 с (685 раундов) — платный выстрел
# опаздывал на кадр/блок (AERO 23:05 +806 мс). 0 — откат (как было).
MOONWELL_ROUND_THREAD: bool = os.getenv("MOONWELL_ROUND_THREAD", "1").lower() in ("1", "true", "yes")
# MW-RQ3 (27.10): раунд считает только счета у границы по снимку прохода (_reactive): после MW-RQ раунд
# ставился за arm=72–389 мс при 0 кандидатов (перебор ~2k счетов под GIL рядом с Morpho). Порог — HF/r² от сдвига
# цен/CF с прохода; счёт с новым блоком — всегда; снимок старше MAX_AGE — полный перебор. 0 — откат.
MOONWELL_ROUND_NEAR: bool = os.getenv("MOONWELL_ROUND_NEAR", "1").lower() in ("1", "true", "yes")
MOONWELL_ROUND_NEAR_MAX_AGE_SEC: float = float(os.getenv("MOONWELL_ROUND_NEAR_MAX_AGE_SEC", "60"))
MOONWELL_STALE_GUARD: bool = os.getenv("MOONWELL_STALE_GUARD", "1").lower() in ("1", "true", "yes")
# MWRV2: при PROFIT_GATE_EXCL_GAS газ ноги не барьер и в роутере Moonwell (иначе пыль = no_profit_route), но пыли
# (премия по оракулу < DUST_USD) — не больше DUST_PER_PASS кандидатов за реактивный проход (залп 22.10 20:59).
# Morpho не трогаем: у него нет своего kill switch. ROUTER_EXCL_GAS=0 — откат.
MOONWELL_ROUTER_EXCL_GAS: bool = os.getenv("MOONWELL_ROUTER_EXCL_GAS", "1").lower() in ("1", "true", "yes")
MOONWELL_DUST_USD: float = float(os.getenv("MOONWELL_DUST_USD", "1.0"))
MOONWELL_DUST_PER_PASS: int = int(os.getenv("MOONWELL_DUST_PER_PASS", "1"))
# MW-REST (18.10.2026, docs/2026-10_MOONWELL/2026-10-18_MW_GOV.md §добор): разлок 15.02 — повторные ликвидации
# ≈ $405k по рынку, 75 из 98 на +2…+15 бл. от предыдущей; SF раз в 30 с достаёт $3.5k. Залог cbETH по оракулу ≈ $0 →
# пара по премии оракула ставит его последним, а фильтр пыли SF его режет ($158k).
# PAIR_BY_PLAN: пара — по оценке плана (рынок пулов, без RPC) среди до PAIR_PLAN_MAX пар; пыль SF — по плану.
#   0 — как было (лучшая по оракулу, при no_route — следующая).
MOONWELL_PAIR_BY_PLAN: bool = os.getenv("MOONWELL_PAIR_BY_PLAN", "1").lower() in ("1", "true", "yes")
MOONWELL_PAIR_PLAN_MAX: int = int(os.getenv("MOONWELL_PAIR_PLAN_MAX", "8"))
# STANDING_ON_LIQ: новая LiquidateBorrow по заёмщику, а он всё ещё под водой → повтор в следующем тике, без
#   ожидания STANDING_RETRY_SEC (один раз на событие). 0 — как было.
MOONWELL_STANDING_ON_LIQ: bool = os.getenv("MOONWELL_STANDING_ON_LIQ", "1").lower() in ("1", "true", "yes")
# CR (30.10): у рынка залога кэш был 0 (< MOONWELL_NO_CASH_USD) и появился (чужой Mint/Repay) → стоящие под водой
#   позиции с этим залогом — повтор в этом же тике, без STANDING_RETRY_SEC. USDC Moonwell (util ≈ 100%): 29.10 20:47
#   $67 (кэш и ликвидация в одном блоке), 30.10 01:31 $26 (ликвидация в следующем). 0 — как было.
# MRP (06.11): добор остатка (путь 7) по пушу LiquidateBorrow из WS-подписки denim_feed (mToken в фильтре logs) —
# сразу, а не через проход книги (p50 ≈0.5 с + ожидание 1 с + getLogs; после Denim это ≈10 блоков). 0 — как было.
MOONWELL_REST_PUSH: bool = os.getenv("MOONWELL_REST_PUSH", "1").lower() in ("1", "true", "yes")
# MTKP (14.11): LiquidateBorrow из пуша denim → moonwell_shot.mark_taken сразу (было: только сверка MW_TG, ~9 с).
MOONWELL_TAKEN_PUSH: bool = os.getenv("MOONWELL_TAKEN_PUSH", "1").lower() in ("1", "true", "yes")
MOONWELL_CASH_REFILL: bool = os.getenv("MOONWELL_CASH_REFILL", "1").lower() in ("1", "true", "yes")
# CRP (09.11): пополнение кэша сухого рынка залога — пушем Mint/RepayBorrow (WS denim_feed), не тиком книги
# (09.11 cbBTC 0x2e29: конкурент в N+2 от Mint, тик увидел в N+4). Предпроверка — до RETRIES раз через RETRY_SEC
# (Mint из preconf: блок мог ещё не стать latest). Выстрелов на пополнение — не больше MAX_SHOTS (кэш общий).
MOONWELL_CASH_PUSH: bool = os.getenv("MOONWELL_CASH_PUSH", "1").lower() in ("1", "true", "yes")
MOONWELL_CASH_PUSH_MAX_SHOTS: int = int(os.getenv("MOONWELL_CASH_PUSH_MAX_SHOTS", "2"))
MOONWELL_CASH_PUSH_PREFLIGHT_RETRIES: int = int(os.getenv("MOONWELL_CASH_PUSH_PREFLIGHT_RETRIES", "3"))
MOONWELL_CASH_PUSH_RETRY_SEC: float = float(os.getenv("MOONWELL_CASH_PUSH_RETRY_SEC", "0.12"))
# MWCL (13.11, −$16.8: 3 выстрела по одному кэшу cbETH ≈$109, выбранному конкурентами за 3 блока → ProfitTooLow ×3):
# кэш рынка = тик книги + пуши Mint/RepayBorrow/Redeem/Borrow после его блока; размер режется под свободный кэш
# (× FRAC, минус занятое выстрелами за CLAIM_SEC); перед отправкой кэш < SEND_FRAC × redeem → abort cash_gone.
MOONWELL_CASH_GATE: bool = os.getenv("MOONWELL_CASH_GATE", "1").lower() in ("1", "true", "yes")
MOONWELL_CASH_GATE_FRAC: float = float(os.getenv("MOONWELL_CASH_GATE_FRAC", "0.98"))
MOONWELL_CASH_GATE_SEND_FRAC: float = float(os.getenv("MOONWELL_CASH_GATE_SEND_FRAC", "0.5"))
MOONWELL_CASH_CLAIM_SEC: float = float(os.getenv("MOONWELL_CASH_CLAIM_SEC", "3.0"))
# Ставка выстрела cash push (доля оценки на чаевые); пусто — общая MOONWELL_TIP_PROFIT_PCT. Реверт = все чаевые.
MOONWELL_CASH_PUSH_TIP_PCT: float | None = (float(os.environ.get("MOONWELL_CASH_PUSH_TIP_PCT", "0.15"))
                                            if os.environ.get("MOONWELL_CASH_PUSH_TIP_PCT", "0.15").strip() else None)
# ProfitTooLow(got, need): got < FRAC × need — кэш залога выбран до нас (гонка, «competitor»), иначе swap_unprofitable.
MOONWELL_PTL_RACE_FRAC: float = float(os.getenv("MOONWELL_PTL_RACE_FRAC", "0.5"))
# MWACK: убытки Moonwell до этого unix-времени квитированы (kill switch считает серию/лосс с него); /resume — «сейчас».
MOONWELL_KS_ACK_SINCE: float = float(os.getenv("MOONWELL_KS_ACK_SINCE", "0") or 0)
# MWV4 (13.11): MOONWELL_CONTRACT_ADDRESS — MoonwellLiquidatorV4: граница нашего redeem в старших битах deadline
# (кэш залога ниже — Skipped(5) за ≈62k газа до проверки ликвидности; размер после клампов ниже — Skipped(9)).
# Только вместе с адресом V4: на V3 упакованный deadline — «без срока». Граница = FRAC × redeem плана.
MOONWELL_CONTRACT_V4: bool = os.getenv("MOONWELL_CONTRACT_V4", "0").lower() in ("1", "true", "yes")
MOONWELL_MIN_REDEEM_FRAC: float = float(os.getenv("MOONWELL_MIN_REDEEM_FRAC", "0.5"))
# MWV5 (14.11): MoonwellLiquidatorV5 = V4 + граница долга заёмщика (borrowBalanceStored) в битах 64..127 deadline:
# долг ниже — Skipped(10) за ≈60k газа ДО accrue/флеша (ночь 13→14.11: платные по уже взятым — Skipped(8) за
# 0.84–1.17M газа, −$21). Чужая ликвидация гасит до close factor 50%, граница = FRAC × долга книги на плане.
# Только вместе с адресом V5 (V4 биты 64..127 игнорирует — безвредно, но и защиты нет).
MOONWELL_CONTRACT_V5: bool = os.getenv("MOONWELL_CONTRACT_V5", "0").lower() in ("1", "true", "yes")
MOONWELL_MIN_DEBT_FRAC: float = float(os.getenv("MOONWELL_MIN_DEBT_FRAC", "0.75"))
# MWV6 (15.11): MoonwellLiquidatorV6 = V5 + один рынок (долг = залог) на сухом рынке: погашение на весь close factor,
# redeem только сколько платит кэш (наше погашение в нём), остаток mTokens остаётся в контракте (owner withdraw).
# Ночь 14→15.11: USDC→USDC $3 551 и $746 ушли конкуренту при кэше mUSDC $0.0018 (V5 резал размер до кэша → 0).
# Только вместе с адресом V6 (на V5 полный размер = Skipped(5)).
MOONWELL_CONTRACT_V6: bool = os.getenv("MOONWELL_CONTRACT_V6", "0").lower() in ("1", "true", "yes")
# RC (15.10): проигранная гонка (competitor) не идёт в глобальный тормоз протокола (10/60 с → 5 мин).
CB_GLOBAL_COUNT_COMPETITOR: bool = os.getenv("CB_GLOBAL_COUNT_COMPETITOR", "0").lower() in ("1", "true", "yes")
# CBN (30.10): not_liquidatable (MorphoSkipped) — не в общий тормоз 10/60 с → 5 мин, а в свой: ≥25 за 60 с →
# стоп протокола 60 с; ≥100 за 10 мин → 10 мин (системная ошибка книги, как холодный старт Compound 17.06 —
# 25 разных заёмщиков). 30.10 00:19 общий тормоз остановил Morpho на пике пролива (не-Atlas $16.5k в окне);
# not_liquidatable за всю ночь — 36. CB_GLOBAL_COUNT_NOT_LIQ=1 — откат (как было).
CB_GLOBAL_COUNT_NOT_LIQ: bool = os.getenv("CB_GLOBAL_COUNT_NOT_LIQ", "0").lower() in ("1", "true", "yes")
CB_GLOBAL_NOT_LIQ_RULES: list = [(60.0, int(os.getenv("CB_GLOBAL_NOT_LIQ_COUNT", "25")),
                                  float(os.getenv("CB_GLOBAL_NOT_LIQ_BLOCK_SEC", "60"))),
                                 (600.0, 100, 600.0)]
MOONWELL_HOT_REFRESH_SEC: float = float(os.getenv("MOONWELL_HOT_REFRESH_SEC", "60"))  # CUT 18.11: было 30 (нагрузка CPU le-base-44)
MOONWELL_FULL_REFRESH_SEC: float = float(os.getenv("MOONWELL_FULL_REFRESH_SEC", "1200"))
MOONWELL_FEEDS_REFRESH_SEC: float = float(os.getenv("MOONWELL_FEEDS_REFRESH_SEC", "3600"))
# dRPC free accepts 100 blocks for the Moonwell multi-address filter; larger
# windows make the whole pass fail.  Several batches are consumed per pass only
# while the seed cursor is behind the head, so bootstrap does not take hours.
MOONWELL_CATCHUP_WINDOW: int = int(os.getenv("MOONWELL_CATCHUP_WINDOW", "100"))
MOONWELL_CATCHUP_BATCHES: int = int(os.getenv("MOONWELL_CATCHUP_BATCHES", "4"))
MOONWELL_STARTUP_RETRIES: int = int(os.getenv("MOONWELL_STARTUP_RETRIES", "3"))
MOONWELL_STARTUP_RETRY_SEC: float = float(os.getenv("MOONWELL_STARTUP_RETRY_SEC", "5"))
# Attempts within one eth_call after a transport/rate-limit error.  The failed
# provider is cooled before each retry, so the next call selects another one.
MOONWELL_CALL_RETRIES: int = int(os.getenv("MOONWELL_CALL_RETRIES", "3"))
# Свой бюджет поверх провайдеров протокольного пула (общий слот 3 req/s — Morpho; его не трогаем).
MOONWELL_RPC_MAX_RPS: float = float(os.getenv("MOONWELL_RPC_MAX_RPS", "4"))
MOONWELL_TG: bool = os.getenv("MOONWELL_TG", "1").lower() in ("1", "true", "yes")
# MW-TG (14.10.2026, docs/2026-10_MOONWELL/2026-10-14_MW_TG.md): пуши Moonwell под MOONWELL_TG — сверка раунда,
# пропуск (чужая ликвидация), здоровье воркера, параметры Comptroller, старт, сутки. Строка журнала — всегда.
MOONWELL_TG_MISSED_MIN_USD: float = float(os.getenv("MOONWELL_TG_MISSED_MIN_USD", "5"))
# NC (16.10): пропуск, где у всех рынков залога кэш 0 (флеш не закрыть) — только журнал и сутки; 1 — пушить.
MOONWELL_TG_MISSED_NO_CASH_PUSH: bool = os.getenv("MOONWELL_TG_MISSED_NO_CASH_PUSH", "0").lower() in ("1", "true", "yes")
# MPO (21.11): свои выстрелы Moonwell/MCV выкл (только MVT до средств) — пуш пропуска только платного разлока (область MVT);
#   прочие (бэкран кэша cbBTC 0xceb3fe7e и т. п.) — журнал и сутки. 0 — пушить все, как было.
MOONWELL_TG_MISSED_PAID_ONLY: bool = os.getenv("MOONWELL_TG_MISSED_PAID_ONLY", "0").lower() in ("1", "true", "yes")
# NCD (25.10): кэш рынка залога дешевле этого (USD) — считается 0 (пыль wei не выкупает залог).
MOONWELL_NO_CASH_USD: float = float(os.getenv("MOONWELL_NO_CASH_USD", "1.0"))
MOONWELL_TG_MISSED_MAX_AGE_BLOCKS: int = int(os.getenv("MOONWELL_TG_MISSED_MAX_AGE_BLOCKS", "150"))  # догон — без пуша
MOONWELL_TG_LAG_BLOCKS: int = int(os.getenv("MOONWELL_TG_LAG_BLOCKS", "30"))
MOONWELL_TG_LAG_SEC: float = float(os.getenv("MOONWELL_TG_LAG_SEC", "120"))
MOONWELL_TG_STALL_SEC: float = float(os.getenv("MOONWELL_TG_STALL_SEC", "120"))
MOONWELL_TG_ERR_STREAK: int = int(os.getenv("MOONWELL_TG_ERR_STREAK", "5"))
MOONWELL_TG_GRACE_SEC: float = float(os.getenv("MOONWELL_TG_GRACE_SEC", "900"))   # догон после старта — lag не тревога
MOONWELL_TG_DAILY: bool = os.getenv("MOONWELL_TG_DAILY", "1").lower() in ("1", "true", "yes")
# MW-GOV (17.10.2026): сторож очереди TemporalGovernor без выстрелов — пуш предложения (новые CF/фиды → позиции под
# угрозой), напоминание за REMIND_SEC до ETA, итог исполнения через FOLLOW_BLOCKS; причина «разлок governance» в пропусках.
# 0 — фильтр курсора и причины как до MW-GOV (откат).
MOONWELL_GOV_WATCH: bool = os.getenv("MOONWELL_GOV_WATCH", "1").lower() in ("1", "true", "yes")
MOONWELL_GOV_REMIND_SEC: float = float(os.getenv("MOONWELL_GOV_REMIND_SEC", "1800"))
MOONWELL_GOV_FOLLOW_BLOCKS: int = int(os.getenv("MOONWELL_GOV_FOLLOW_BLOCKS", "30"))
MOONWELL_GOV_PENDING_PATH: str = os.getenv("MOONWELL_GOV_PENDING_PATH", "")   # пусто — рядом с MOONWELL_STATE_PATH
# MW-GOV-SHADOW (27.10): тень пути 8 — вердикт MoonwellLiquidatorV2.simulateAfterProposal через eth_call с подменой
# кода (без деплоя и без tx): прогноз в пушах очереди/напоминания, «would fire» в ETA − LEAD, сверка с победителем.
MOONWELL_GOV_SHADOW: bool = os.getenv("MOONWELL_GOV_SHADOW", "1").lower() in ("1", "true", "yes")
MOONWELL_GOV_SHADOW_LEAD_SEC: float = float(os.getenv("MOONWELL_GOV_SHADOW_LEAD_SEC", "2"))
# MW-GOV-FIRE (27.10): путь 8, вариант Б — MoonwellLiquidatorV2.executeAndLiquidate(VAA, shots) в блок ETA
# (workers/moonwell_gov_fire.py). Нужны MOONWELL_ENABLED=live и адрес V2; без адреса — только тень. Ставка — максимум
# по свободному балансу полосы (решение владельца 27.10), но расход ≤ COST_PCT оценки пачки.
MOONWELL_GOV_FIRE: bool = os.getenv("MOONWELL_GOV_FIRE", "0").lower() in ("1", "true", "yes")
MOONWELL_GOV_CONTRACT: str = os.getenv("MOONWELL_GOV_CONTRACT", "").strip()
MOONWELL_GOV_FIRE_PREP_SEC: float = float(os.getenv("MOONWELL_GOV_FIRE_PREP_SEC", "10"))
# Окно fb1 блока — (−2.34; −1.82) с от его ts (как OCR2); −2.0 — ближе к позднему краю: сесть в N_eta−1 =
# исполнение не проходит, все Skipped(HEALTHY) за газ проверок (форк G3: 1.37M на 2 жертвы).
MOONWELL_GOV_FIRE_OFFSET_SEC: float = float(os.getenv("MOONWELL_GOV_FIRE_OFFSET_SEC", "-2.0"))
# С4b: после Denim — N_eta−1 запечатан ≈ t(N_eta)−0.23 с; −0.1 ближе к позднему краю (как −2.0 выше).
MOONWELL_GOV_FIRE_OFFSET_DENIM_SEC: float = float(os.getenv("MOONWELL_GOV_FIRE_OFFSET_DENIM_SEC", "-0.28"))
MOONWELL_GOV_FIRE_DEADLINE_SEC: int = int(os.getenv("MOONWELL_GOV_FIRE_DEADLINE_SEC", "4"))
MOONWELL_GOV_FIRE_EXEC_GAS: int = int(os.getenv("MOONWELL_GOV_FIRE_EXEC_GAS", "1500000"))   # форк 17.10: ≈1.0M
MOONWELL_GOV_FIRE_GAS_CAP: int = int(os.getenv("MOONWELL_GOV_FIRE_GAS_CAP", "16000000"))    # EIP-7825: 2^24
MOONWELL_GOV_FIRE_GAS_MARGIN: float = float(os.getenv("MOONWELL_GOV_FIRE_GAS_MARGIN", "1.2"))
MOONWELL_GOV_FIRE_COST_PCT: float = float(os.getenv("MOONWELL_GOV_FIRE_COST_PCT", "0.8"))   # GBL 20.11: 0.8 — решение 09.11, без ручного переключения
# MGT (09.11): хвост — выпавшие из головной пачки (газ по её ставке дороже оценки) второй tx с той же полосы, nonce+1,
# низкий tip, через TAIL_DELAY_SEC после головной. 09.11: голова 3/24 ($85), ≈$15–23 хвоста забрали бэкраны (tip 0.26 gwei #5).
MOONWELL_GOV_TAIL: bool = os.getenv("MOONWELL_GOV_TAIL", "1").lower() in ("1", "true", "yes")
MOONWELL_GOV_TAIL_TIP_GWEI: float = float(os.getenv("MOONWELL_GOV_TAIL_TIP_GWEI", "0.3"))
MOONWELL_GOV_TAIL_DELAY_SEC: float = float(os.getenv("MOONWELL_GOV_TAIL_DELAY_SEC", "0.15"))
MOONWELL_GOV_TAIL_DEADLINE_SEC: int = int(os.getenv("MOONWELL_GOV_TAIL_DEADLINE_SEC", "20"))
MOONWELL_GOV_TAIL_MIN_USD: float = float(os.getenv("MOONWELL_GOV_TAIL_MIN_USD", "0.5"))
# GBL (20.11): полоса пути 8 «взаймы» на событие — вместо ручного scripts/mw_gov_lane.sh (V6 выкл + рестарты).
# За BORROW_LEAD_SEC до ETA (если есть позиции под угрозой) — самая богатая из ВСЕХ зарегистрированных полос, которая
# оператор V2, баланс ≥ MIN_ETH и на ней ничего не висит (счётчик процесса = latest = pending, nonce не выдавала
# IDLE_SEC); до ETA + хвост + HOLD_SEC её nonce получает только путь 8 (остальным -1 = no_nonce), потом возврат.
# Откат — MOONWELL_GOV_BORROW=0 (прежний выбор из moonwell_shot._lanes()).
MOONWELL_GOV_BORROW: bool = os.getenv("MOONWELL_GOV_BORROW", "1").lower() in ("1", "true", "yes")
MOONWELL_GOV_BORROW_LEAD_SEC: float = float(os.getenv("MOONWELL_GOV_BORROW_LEAD_SEC", "45"))
MOONWELL_GOV_BORROW_HOLD_SEC: float = float(os.getenv("MOONWELL_GOV_BORROW_HOLD_SEC", "10"))
MOONWELL_GOV_BORROW_IDLE_SEC: float = float(os.getenv("MOONWELL_GOV_BORROW_IDLE_SEC", "10"))
MOONWELL_GOV_BORROW_MIN_ETH: float = float(os.getenv("MOONWELL_GOV_BORROW_MIN_ETH", "0.01"))
# L3_PREP §18: строка [MW] heartbeat (раунды, lag логов, would fire, проход p50/max) — приёмка shadow по событию.
MOONWELL_HEARTBEAT_SEC: float = float(os.getenv("MOONWELL_HEARTBEAT_SEC", "300"))
