"""
RPC Protocol Pool — ISOLATED cold pool for NON-Aave protocols (Phase B, 2026-06-17).

Variant A of the RPC-separation decision: Compound (and later Morpho/Fluid) COLD scans
(refresh + admission multicalls in compound_positions_fetcher / compound_scan_worker /
compound_discovery) MUST NOT share the Aave cold pool's 3 req/s budget — otherwise an
aggressive Compound census sweep starves Aave breakdown/refresh freshness (the bread-
winner). This module is a self-contained twin of services/rpc_cold_pool with:

  • its OWN rate limiter / slot budget (independent 3 req/s — does not touch Aave's),
  • its OWN provider ring, deliberately avoiding Aave's hot primary (base.org) except as a
    last-resort fallback, favouring no-quota MC×100 providers (Tenderly/Lava/Chainstack).

API mirrors rpc_cold_pool 1:1 so callers swap the import only:
    from services.rpc_protocol_pool import get_protocol_w3, on_protocol_429, acquire_protocol_slot
"""

import threading
import time as _time
import weakref

from web3 import Web3

from services.url_mask import mask_urls as _mask_urls  # R7: ключи провайдеров не в лог
import config
from services import rpc_tiers as _tiers  # KT (02.11): ключи — только запас

_lock = threading.Lock()

# ── Independent slot throttle (SEPARATE budget from Aave cold pool) ───────────────
# EXACT mirror of rpc_cold_pool: 3 req/s global slot cap. Separate INSTANCE (independent
# throttle state) so it is a distinct "engine" to the providers, identical configuration.
_slot_lock = threading.Lock()
_last_slot_ts: float = 0.0
_SLOT_RPS: float = float(getattr(config, "PROTOCOL_POOL_RPS", 3.0))
_SLOT_INTERVAL: float = 1.0 / _SLOT_RPS
# Слот-телеметрия (fixplan C4): сколько вызовов прошло и сколько времени из них
# ушло в чистое ожидание троттла. Читается heartbeat'ом morpho_scan_worker.
_slot_calls: int = 0
_slot_wait_sec: float = 0.0

COOLDOWN_SEC: int = 60
_AUTH_COOLDOWN_SEC: int = 1800
_EXTENDED_COOLDOWN: dict = {"base.org": 120}
# G7: потолок экспоненциального кулдауна (см. _Provider.mark_error). Ниже AUTH-кулдауна:
# повторный 429 — это «слишком часто ходим», а не «ключ мёртв».
_MAX_COOLDOWN_SEC: int = int(getattr(config, "PROTOCOL_POOL_MAX_COOLDOWN_SEC", 600))
# Окно, в котором отказы считаются ОДНОЙ серией (см. _Provider.mark_error).
_ERROR_WINDOW_SEC: float = float(getattr(config, "PROTOCOL_POOL_ERROR_WINDOW_SEC", 300.0))


class _Provider:
    __slots__ = (
        "name", "url", "w3", "errors", "cooldown_until", "last_error_at",
        "total_errors", "total_requests", "total_ok", "total_latency_sec",
    )

    def __init__(self, name: str, url: str):
        self.name              = name
        self.url               = url
        self.w3                = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 15}))
        self.errors            = 0
        self.cooldown_until    = 0.0
        self.last_error_at     = 0.0     # G7: окно затухания серии отказов
        self.total_errors      = 0
        self.total_requests    = 0
        self.total_ok          = 0
        self.total_latency_sec = 0.0

    @property
    def is_available(self) -> bool:
        return _time.time() >= self.cooldown_until

    @property
    def score(self) -> float:
        if self.total_ok == 0:
            return 0.5
        success_rate = self.total_ok / max(self.total_requests, 1)
        avg_lat      = self.total_latency_sec / self.total_ok
        lat_score    = max(0.0, 1.0 - (avg_lat - 0.1) / 1.9)
        return round(success_rate * 0.6 + lat_score * 0.4, 3)

    def mark_error(self):
        """G7: кулдаун РАСТЁТ с числом НЕДАВНИХ отказов, а не остаётся плоским.

        Прежняя модель — ровно 60 с на любой отказ, после чего провайдер снова получал
        полный траффик и снова отвечал 429. При постоянном 3 req/s это давало ровный
        цикл «отказ → 60 с → отказ», то есть те самые ~470 переключений в час
        круглосуточно (§3.4 разбора 02.09), а не всплеск.

        🔴 Затухание обязано быть здесь, а не в `mark_ok`: `mark_protocol_ok()` в ЭТОМ
        пуле не вызывает никто (в отличие от rpc_cold_pool), поэтому счётчик, который
        сбрасывается только успехом, рос бы монотонно — и за сутки КАЖДЫЙ провайдер
        уполз бы в потолочный кулдаун. Считаем отказы в скользящем окне: тишина
        длиннее _ERROR_WINDOW_SEC обнуляет серию."""
        now = _time.time()
        if self.last_error_at and (now - self.last_error_at) > _ERROR_WINDOW_SEC:
            self.errors = 0
        self.errors += 1
        self.total_errors += 1
        self.last_error_at = now
        cd = _EXTENDED_COOLDOWN.get(self.name, COOLDOWN_SEC)
        cd = min(cd * (2 ** max(0, self.errors - 1)), _MAX_COOLDOWN_SEC)
        self.cooldown_until = now + cd
        return cd

    def mark_auth_error(self):
        self.errors       += 1
        self.total_errors += 1
        self.cooldown_until = _time.time() + _AUTH_COOLDOWN_SEC
        print(f"[RPC_PROTOCOL_POOL] ⚠️  AUTH/QUOTA: {self.name} — ключ отозван или квота выбрана "
              f"(401/402/-32005), кулдаун {_AUTH_COOLDOWN_SEC}s — ретраями не лечится")

    def mark_ok(self, latency_sec: float = 0.0):
        self.errors            = 0
        self.last_error_at     = 0.0
        self.cooldown_until    = 0.0
        self.total_ok         += 1
        self.total_latency_sec += latency_sec

    @property
    def host(self) -> str:
        return self.url.split("//")[-1].split("/")[0][:40]


# ИЗОЛИРОВАННЫЙ пул для Compound/Morpho. Порядок ОТЛИЧАЕТСЯ от rpc_cold_pool
# намеренно: publicnode — PRIMARY здесь, base.org — PRIMARY в Aave cold pool. Оба
# пула бьют в РАЗНЫХ провайдеров в штатном режиме → каждый видит 3 req/s с
# одного IP, а не 6 при одинаковом порядке (тот же принцип get_attack_w3 ниже).
# 2026-08-12, полная ревалидация из реального us-east-1 (RPC_MAP_BASE.md §2.5-2.6,
# тот же метод что rpc_cold_pool.py — см. заголовок там для методологии
# direct-EC2 vs SOCKS-туннель). PRIMARY = publicnode (27ms confirmed direct,
# не PRIMARY нигде больше — диверсификация).
# 2026-08-14 (диагностика каскада): base.org демотирован с [2] на [5] — он же
# PRIMARY в rpc_cold_pool (freshness), rank ~2 в oracle-пуле; при одновременном
# всплеске нескольких пулов на bootstrap (реально наблюдалось: серия 429 от
# mainnet.base.org в первые секунды после рестарта, все пулы стартуют вызовы
# почти одновременно) он получал траффик от трёх пулов сразу, хотя не PRIMARY
# ни в одном кроме cold. Tenderly/blastapi/dRPC — все подтверждены с того же
# us-east-1 прогона в том же быстром кластере (29-48ms), но НЕ PRIMARY нигде —
# ставим их перед base.org, чтобы протокольный пул поглощал bootstrap-нагрузку
# не тем же провайдером, что cold/oracle-пулы. base.org остаётся выше SOCKS-
# туннельного тира (GetBlock/BlockPI/Chainstack/Lava, 600ms+) — латентность не
# страдает, только порядок относительно других sub-50ms провайдеров.
# 🔴 R5 RPC-ревизии (2026-09-27, docs/2026-09-27_RPC_REVISION.md §1.4): голова пересобрана
# по `rpc_probe_prod.py --heavy` с Lightsail (реальный вызов состояния рынков, 15 подряд).
# get_protocol_w3 раскладывает round-robin по первым _SPREAD_N=4 ЖИВЫМ — значит, голова —
# это ровно четыре узла, которые держат тяжёлый aggregate3 подряд:
#     publicnode 15/15 · Chainstack 15/15 · dRPC-key 15/15 · blastapi 15/15 (14/15 в 10:30)
# Прежние [2]–[4] (Tenderly, blastapi, dRPC) давали 429 под нашей же нагрузкой
# (`off[dRPC:89/125]`), лучшие по тяжёлым чтениям стояли на [8] и [15].
# Пул начинается с publicnode, attack-путь — с Chainstack (R5 п.3: не сходиться первым
# номером). publicnode под частым опросом (4 Гц) даёт 429 и расходящиеся реплики — поэтому
# oracle-луп и SVR сидят на blastapi, а publicnode здесь, где нагрузка ≤2 req/s на узел.
# Tenderly/Infura/GetBlock/base.org/dRPC/Zan — хвост. Мёртвые (R3) из списка убраны.
_PROVIDER_DEFS: list[tuple[str, str]] = [
    ("publicnode",   config.RPC_PUBLICNODE),       # [1] без ключа, heavy 15/15, p50 48 мс
    ("Chainstack",   config.RPC_CHAINSTACK),       # [2] ключ, heavy 15/15, MC×700 98 мс — первый у attack
    ("blastapi",     config.RPC_BLASTAPI),         # [3] без ключа, heavy 15/15 (14/15 в 10:30)
    ("Tenderly",     config.RPC_TENDERLY),         # [5] без ключа; heavy 5–14/15, 429 под общей нагрузкой; 20.10 tick 40/40 p50 109 мс
    # 20.10 MW-IE: Infura вынесена из головы (Chainstack в карантине → [5] попадал в round-robin
    # первых 4): ночью 1 433 × -32603 «Internal error», днём после фикса 11 × за 77 мин; tick p50 460 мс.
    ("Infura",       config.RPC_INFURA),           # [6] ключ общий с v3 Ohio; heavy 11–12/15, burst 8/10
    ("Infura-2",     config.RPC_INFURA_2),         # [6b] IK2 (30.10): второй ключ, свой лимит в секунду
    ("Infura-3",     config.RPC_INFURA_3),         # [6c] IK3 (02.11): третий ключ
    ("GetBlock",     config.RPC_GETBLOCK),         # [7] ключ, квота плавает (402 27.09 07:04 и 11:00)
    ("base.org",     config.RPC_NATIVE),           # [8] лимит общий с mainnet-preconf; heavy 0–2/15
    ("dRPC",         config.RPC_DRPC),             # [9] без ключа; heavy — 429 на первом вызове
    ("Zan",          config.RPC_ZAN),              # [10] живой, но ~1 с на вызов
    # DT (25.10): dRPC-key из головы в хвост — бесплатный план («free plan rate limit», code 15):
    # новый ключ 15/15 на пробе, через ~5 мин нашей нагрузки 429 на всё; 6 208 × 429 за 25.10.
    ("dRPC-key",     config.RPC_DRPC_KEY),         # [11] ключ, бесплатный план — последний резерв
    ("dRPC-key-2",   config.RPC_DRPC_KEY_2),       # [11b] IK2 (30.10): второй ключ
    ("Lava",         config.RPC_LAVA),             # 410 Gone с 28.08 — пуст (карантин), строка для истории
]

_providers: list[_Provider] = [
    _Provider(name, url) for name, url in _PROVIDER_DEFS if url
]

# ── Dedicated keep-alive Web3 for the event-driven attack refresh. NOT throttled — the
#    attack worker controls its own cadence.
#
# R1 RPC-ревизии (docs/2026-09-27_RPC_REVISION.md §1.2): было `[RPC_LAVA, RPC_NATIVE]`.
# Lava пуст с 28.08 (410 Gone, карантин) → единственным кандидатом остался mainnet.base.org,
# а `rotate=True` возвращал его же. Проход morpho_attack — один aggregate3 на все рынки
# (686 подвызовов, 143 КБ calldata) + по aggregate3 на рынок; base.org держит такой вызов
# 2 раза подряд, дальше 429 (замер с прода 27.09: 1–2/15). Итог — КАЖДЫЙ проход с 28.08
# обрывался, воркер месяц работал вхолостую.
# Порядок — по `rpc_probe_prod.py --heavy` с прода 27.09: 15/15 подряд у всех четырёх.
# base.org и blastapi сюда не ставим (base.org — общий лимит с preconf, blastapi 14/15).
# GetBlock — резерв: квота плавает (402 в 07:04 27.09, в 10:30 уже работал).
_ATTACK_URL_DEFS: list[tuple[str, str]] = [
    # KT (02.11): при RPC_KEYS_FALLBACK_ONLY выбор по ярусам (rpc_tiers): publicnode → blastapi →
    # ключ по остатку бюджета; порядок ниже — только для отката (флаг 0).
    ("Chainstack", config.RPC_CHAINSTACK),
    ("publicnode", config.RPC_PUBLICNODE),
    ("blastapi",   config.RPC_BLASTAPI),      # KT: heavy 14/15 (R5) — второй бесключевой
    ("GetBlock",   config.RPC_GETBLOCK),
    ("dRPC-key",   config.RPC_DRPC_KEY),      # DT (25.10): бесплатный план — последним
    ("dRPC-key-2", config.RPC_DRPC_KEY_2),    # IK2 (30.10): второй ключ
]
_ATTACK_CANDIDATES: list[tuple[str, str]] = [(n, u) for n, u in _ATTACK_URL_DEFS if u]
_ATTACK_URL_CANDIDATES = [u for _n, u in _ATTACK_CANDIDATES]
_attack_w3 = None
_attack_idx = 0
_attack_at = 0.0                          # KT: когда выбран текущий attack-узел
_attack_cool: dict[str, float] = {}       # KT: url → до какого времени не брать после сбоя
# Все Web3, выданные attack-пути. Их ошибки НЕ принадлежат пулу: фетчер зовёт
# on_protocol_429(e, w3), а `_provider_index_for` матчит по URL — и attack-воркер на
# Chainstack остужал бы Chainstack пула (раньше так же base.org пула копил
# `off[base.org:…]` ≈7.5/мин от чужих проходов). Такие ошибки идут в `foreign_errors`.
_attack_clients: "weakref.WeakSet" = weakref.WeakSet()


def get_attack_w3(rotate: bool = False):
    """Keep-alive Web3 for the Morpho/Compound attack refresh (dedicated, un-throttled).
    `rotate=True` advances to the next candidate (call after an error)."""
    global _attack_w3, _attack_idx, _attack_at
    if not _ATTACK_URL_CANDIDATES:
        return get_protocol_w3()
    if _tiers.enabled():
        # KT (02.11): было — Chainstack первым и «прилипание» до ошибки. Теперь бесключевые первыми,
        # ключ — запас по остатку бюджета, с ключа раз в ATTACK_HEAD_RETRY_SEC назад к бесключевым.
        now = _time.time()
        cur = _ATTACK_URL_CANDIDATES[_attack_idx % len(_ATTACK_URL_CANDIDATES)]
        if rotate and _attack_w3 is not None:
            _attack_cool[cur] = now + COOLDOWN_SEC
        retry = (_attack_w3 is not None and _tiers.is_keyed(cur)
                 and now - _attack_at >= float(getattr(config, "ATTACK_HEAD_RETRY_SEC", 60.0)))
        if rotate or retry or _attack_w3 is None:
            _attack_at = now
            avail = [now >= _attack_cool.get(u, 0.0) for u in _ATTACK_URL_CANDIDATES]
            pick = _tiers.choose(_ATTACK_URL_CANDIDATES, avail)
            if pick is None:
                pick = min(range(len(_ATTACK_URL_CANDIDATES)),
                           key=lambda i: _attack_cool.get(_ATTACK_URL_CANDIDATES[i], 0.0))
            if pick != _attack_idx or _attack_w3 is None:
                _attack_idx = pick
                _attack_w3 = Web3(Web3.HTTPProvider(_ATTACK_URL_CANDIDATES[pick],
                                                    request_kwargs={"timeout": (3.0, 4.0)}))
                _attack_clients.add(_attack_w3)
        return _attack_w3
    if rotate or _attack_w3 is None:
        if rotate:
            _attack_idx = (_attack_idx + 1) % len(_ATTACK_URL_CANDIDATES)
        url = _ATTACK_URL_CANDIDATES[_attack_idx % len(_ATTACK_URL_CANDIDATES)]
        _attack_w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": (3.0, 4.0)}))
        _attack_clients.add(_attack_w3)
    return _attack_w3


def attack_endpoint_name() -> str:
    """Имя текущего attack-эндпоинта (без ключа — для логов)."""
    if not _ATTACK_CANDIDATES:
        return "protocol_pool"
    return _ATTACK_CANDIDATES[_attack_idx % len(_ATTACK_CANDIDATES)][0]


# ── Dedicated rotating Web3 for the DEX-spot price poller (P1-2, 2026-08-21) ──────
# Тот воркер — ЕДИНСТВЕННЫЙ источник цены для USDe/cbXRP/SOL (Chainlink-фидов у них на Base
# нет), и он был прибит к одному хардкодному `RPC_NATIVE` (= mainnet.base.org) без ротации и
# фолбэка — к тому самому эндпоинту, который уже демотирован в этом пуле за 429. Замер за 9
# суток: cbXRP 4 293 отказа против 3 911 успехов (48%), USDe 7 107 отказов, SOL 4 744. Своя
# ротация (а не get_protocol_w3) — потому что у поллера собственная каденция 30с и ему нечего
# делать в общем 3 rps-бюджете, где он ждал бы слот наравне с бутстрапом.
_SPOT_URL_CANDIDATES = [u for u in (config.RPC_PUBLICNODE, config.RPC_TENDERLY,
                                    config.RPC_BLASTAPI, config.RPC_DRPC,
                                    config.RPC_NATIVE, config.RPC_LAVA) if u]
_spot_w3 = None
_spot_idx = 0


def get_spot_w3(rotate: bool = False):
    """Keep-alive Web3 for the DEX-spot price poller (dedicated, un-throttled). `rotate=True`
    advances to the next candidate — call it after a failed read."""
    global _spot_w3, _spot_idx
    if not _SPOT_URL_CANDIDATES:
        return get_protocol_w3()
    if rotate or _spot_w3 is None:
        if rotate:
            _spot_idx = (_spot_idx + 1) % len(_SPOT_URL_CANDIDATES)
        url = _SPOT_URL_CANDIDATES[_spot_idx % len(_SPOT_URL_CANDIDATES)]
        _spot_w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": (3.0, 6.0)}))
    return _spot_w3


def spot_endpoint_name() -> str:
    """Имя текущего spot-эндпоинта (для лога отказов — иначе не видно, кто именно молчит)."""
    if not _SPOT_URL_CANDIDATES:
        return "protocol_pool"
    url = _SPOT_URL_CANDIDATES[_spot_idx % len(_SPOT_URL_CANDIDATES)]
    for name, u in _PROVIDER_DEFS:
        if u == url:
            return name
    return url[:24]


_idx: int = 0
# G7: курсор round-robin внутри «головы» списка живых провайдеров.
_rr: int = 0
# Сколько первых ЖИВЫХ провайдеров делят нагрузку. 1 = прежнее поведение (всегда самый
# быстрый). 4 при бюджете 3 req/s даёт 0.75 req/s на провайдера — ниже лимита free-тира
# у всех четырёх (publicnode / Tenderly / blastapi / dRPC, все MC×100 ✓).
_SPREAD_N: int = max(1, int(getattr(config, "PROTOCOL_POOL_SPREAD_N", 4)))
# KT (02.11): голова без ключей = publicnode/blastapi/Tenderly; 4-м в бесключевом порядке стоял бы
# публичный dRPC — тяжёлый aggregate3 даёт 429 на первом вызове (R5 27.09), поэтому 3.
_KT_SPREAD_N: int = max(1, int(getattr(config, "PROTOCOL_POOL_KT_SPREAD_N", 3)))
# Потолок сна, когда в кулдауне ОКАЗАЛСЯ ВЕСЬ пул (см. get_protocol_w3).
_ALL_COOLED_MAX_WAIT: float = float(getattr(config, "PROTOCOL_POOL_ALL_COOLED_MAX_WAIT", 5.0))

# ── G7: телеметрия здоровья пула ────────────────────────────────────────────────
# До этого единственным следом были построчные `switching to …` — из них и родилось
# «~470 переключений в час», но не было видно НИ кто ошибается, НИ сколько ошибок
# вообще не принадлежит этому пулу.
_health: dict = {
    "foreign_errors": 0,       # ошибка чужого клиента (confirm-цепочка гейта и т.п.)
    "unattributed_errors": 0,  # вызывающий не передал w3 — штраф по _idx, как раньше
    "rotations": 0,
    "all_cooled": 0,           # сколько раз пул был выбран целиком (→ сон в вызывающем)
    "all_cooled_wait_sec": 0.0,
}


def _provider_index_for(w3):
    """Индекс провайдера, которому принадлежит `w3`.

    None — клиент вообще не из этого пула (чужая ошибка, пул не трогаем);
    -1   — вызывающий не передал клиента (обратная совместимость → штраф по `_idx`).
    Вызывается под `_lock`."""
    if w3 is None:
        return -1
    if w3 in _attack_clients:
        return None   # attack-путь: свой эндпоинт, к пулу не относится (R1)
    for i, p in enumerate(_providers):
        if p.w3 is w3:
            return i
    # Не тот же объект, но, возможно, тот же URL (кто-то пересоздал Web3 на нашем URL).
    try:
        url = getattr(getattr(w3, "provider", None), "endpoint_uri", None)
    except Exception:
        url = None
    if url:
        for i, p in enumerate(_providers):
            if p.url == url:
                return i
    return None


def get_pool_health() -> dict:
    """Снимок для heartbeat. `foreign` > 0 = кто-то сообщает пулу о чужих ошибках."""
    with _lock:
        out = dict(_health)
    out["providers"] = len(_providers)
    out["cooled"] = sum(1 for p in _providers if not p.is_available)
    return out


def top_offenders(n: int = 3) -> list:
    """[(name, total_errors, total_requests)] — кто именно генерирует 429."""
    with _lock:
        rows = sorted(_providers, key=lambda p: -p.total_errors)[:n]
        return [(p.name, p.total_errors, p.total_requests) for p in rows if p.total_errors]


# ── Public API (mirrors rpc_cold_pool) ───────────────────────────────────────────

def get_protocol_w3() -> Web3:
    """Best available protocol-pool Web3.

    G7 (пролив 2026-09-02, находка №8): раньше поиск ВСЕГДА шёл от индекса 0, то есть
    весь бюджет 3 req/s круглосуточно приходился на одного провайдера — модель «долбим
    первого, пока не ответит 429, потом 60 с кулдауна, потом снова долбим». Это COLD-пул
    (admission/refresh-сканы), в горячем пути он не участвует, и разница 27 мс против
    48 мс здесь ничего не решает — решает пропускная способность. Поэтому запросы
    раскладываются round-robin по первым _SPREAD_N ЖИВЫМ провайдерам: каждый видит
    3/_SPREAD_N req/s вместо 3, то есть заведомо ниже лимита любого из них.
    Порядок списка (быстрые первыми) сохраняется — раскладываем по началу, не по всем 19.
    """
    global _idx, _rr
    _all_cooled = False
    with _lock:
        if not _providers:
            raise RuntimeError("[RPC_PROTOCOL_POOL] no providers configured")
        n = len(_providers)
        alive = [i for i in range(n) if _providers[i].is_available]
        if alive and _tiers.enabled():
            # KT (02.11): голова раскладки — только бесключевые; ключи — запас по остатку бюджета.
            # Было: Chainstack вторым в round-robin первых 4 → morpho_refresh/Moonwell/discovery
            # ходили на ключ постоянно; при Chainstack в кулдауне в четвёрку вставал Infura.
            _rr = (_rr + 1) % 1_000_000
            pick = _tiers.choose([p.url for p in _providers], [p.is_available for p in _providers],
                                 spread=_KT_SPREAD_N, rr=_rr)
            if pick is not None:
                _idx = pick
                p = _providers[pick]
                p.total_requests += 1
                return p.w3
            alive = []
        if alive:
            head = alive[:max(1, _SPREAD_N)]
            _rr = (_rr + 1) % len(head)
            _idx = head[_rr]
            p = _providers[_idx]
            p.total_requests += 1
            return p.w3
        best = min(range(n), key=lambda i: _providers[i].cooldown_until)
        _idx = best
        p = _providers[best]
        p.total_requests += 1
        _all_cooled = True
        remaining = max(0.0, p.cooldown_until - _time.time())
        # G7: было min(remaining + 1, 30). Тридцатисекундный сон живёт внутри
        # admission-скана и напрямую растягивает цикл допуска (adm_lag=3067s,
        # cycle≈49m в heartbeat пролива). Ждём столько, сколько нужно ПЕРВОМУ
        # восстановлению, но не больше _ALL_COOLED_MAX_WAIT — лучше один отказ
        # скана, чем полминуты стоящей очереди.
        backoff = min(remaining + 0.5, _ALL_COOLED_MAX_WAIT)
        _health["all_cooled"] += 1
        _health["all_cooled_wait_sec"] += backoff
        print(f"[RPC_PROTOCOL_POOL] all providers in cooldown — using {p.name} "
              f"(expires in {remaining:.0f}s) — backing off {backoff:.1f}s")
        _result_w3 = p.w3
    if _all_cooled:
        _time.sleep(backoff)
    return _result_w3



# P3 (разбор пролива 2026-08-28): исчерпанная КВОТА — не «икота» на 60 секунд.
# За 3 часа 28.08 пул собрал ≈950 ошибок, из них 58 × HTTP 402 «Out of CU» (GetBlock) и
# 24 × 402 (BlockPI) — то есть каждые 60с провайдер, у которого кончились деньги, снова
# получал траффик, снова отказывал и снова уводил вызов в ротацию. Квота чинится
# пополнением, а не ретраем: 402 / «Out of CU» / monthly-quota (-32005) / «API key
# disabled» получают тот же длинный кулдаун, что и 401.
_QUOTA_MARKERS = (
    "402", "Payment Required", "Out of CU", "out of cu",
    "-32005", "32005", "monthly quota", "quota limit", "API key disabled",
)


def _is_quota_or_auth_error(msg: str) -> bool:
    if "401" in msg or (("Unauthorized" in msg or "401 Client" in msg) and "ankr" in msg.lower()):
        return True
    return any(m in msg for m in _QUOTA_MARKERS)

def on_protocol_429(exc: Exception, w3=None) -> bool:
    """Mark the FAILING provider on a rate-limit/transport error and rotate.
    Returns True if rotated.

    ── G7 (пролив 2026-09-02, находка №8) ────────────────────────────────────────────
    `w3` — клиент, на котором вызов РЕАЛЬНО упал. Раньше параметра не было и штраф
    всегда получал `_providers[_idx]`, то есть «кто сейчас активен», а не «кто ошибся».
    Два следствия, оба наблюдались на проде:

    1. ЧУЖИЕ ошибки списывались на пул. Confirm-цепочки обоих гейтов
       (`morpho_gate._get_confirm_fetchers`, `compound_gate:87`) строят фетчеры на
       СОБСТВЕННЫХ Web3 — preconf/Alchemy/base.org, к пулу отношения не имеющих, — а
       `confirm_liquidatable` / `is_liquidatable_now` на ошибке зовут эту функцию.
       Каждый таймаут preconf-узла (188 × 429 + 35 × ReadTimeout за 2 сентября) остужал
       НЕВИНОВНОГО провайдера пула на 60 с.
    2. Каскад стирал пул целиком. Воспроизведено локально: 19 подряд «ошибок» одного
       чужого эндпоинта уводят в кулдаун все 19 провайдеров, у которых `total_requests=0`,
       после чего `get_protocol_w3()` уходит в `sleep(30)` — внутри admission-скана.
       Это и есть «в момент файра все 19 провайдеров ушли в кулдаун за одну секунду»
       (§3.4 разбора) и, через 30-секундные сны, вклад в `adm_lag=3067s` / `cycle≈49m`
       (находка №9).

    Клиент, которого нет в пуле, теперь НЕ ТРОГАЕТ пул вообще (возврат False).
    `w3=None` — прежнее поведение по `_idx`, чтобы не сломать ещё не обновлённые
    вызовы; счётчик таких случаев виден в `get_pool_health()`.
    """
    global _idx
    msg = str(exc)
    should_rotate = (
        "429" in msg or "Too Many Requests" in msg or "402" in msg or "Payment Required" in msg
        or "413" in msg or "32001" in msg or "32003" in msg or "wrong json-rpc" in msg
        or "403" in msg or "Forbidden" in msg or "Unauthorized" in msg or "Server Error" in msg
        or "NameResolutionError" in msg or "Failed to resolve" in msg or "Max retries exceeded" in msg
        or "ConnectionError" in msg or "RemoteDisconnected" in msg or "timeout" in msg.lower()
        or "too heavy" in msg.lower() or "32000" in msg
        # G7: -32016 «over rate limit» — ровно тот ответ, которым свободный публичный узел
        # отвечает под нагрузкой (замер 2026-09-01, зафиксирован в config.py у
        # MORPHO_CONFIRM_PRECONF_TIMEOUT_MS), — сюда не входил, то есть НАСТОЯЩИЙ
        # rate-limit провайдера пула ротацию не вызывал. Как и -32005 (исчерпанная
        # месячная квота): он есть в _QUOTA_MARKERS, но тот список проверяется ПОСЛЕ
        # should_rotate и до него не доходил.
        or "32016" in msg or "32005" in msg or "over rate limit" in msg.lower()
        or "return data: b'\\x00'" in msg or "return data: b''" in msg
        or "malformed_multicall_response" in msg
        # 20.10: -32603 «Internal error» — сбой узла (MW tick error ×1 433 за ночь).
        or "32603" in msg
    )
    if not should_rotate:
        return False
    is_auth_error = _is_quota_or_auth_error(msg)
    with _lock:
        if not _providers:
            return False
        guilty = _provider_index_for(w3)
        if guilty is None:
            # Клиент не из этого пула (confirm-цепочка гейта, spot/attack-поллер и т.п.).
            # Наказывать за него некого: раньше здесь молча страдал случайный провайдер.
            _health["foreign_errors"] += 1
            return False
        if guilty < 0:
            _health["unattributed_errors"] += 1
            guilty = _idx
        _idx = guilty
        old_p = _providers[_idx]
        if is_auth_error:
            old_p.mark_auth_error()
        else:
            old_p.mark_error()
        n = len(_providers)
        new_idx = _idx
        for offset in range(1, n):
            candidate = (_idx + offset) % n
            if _providers[candidate].is_available:
                new_idx = candidate
                break
        else:
            new_idx = (_idx + 1) % n
        _idx = new_idx
        new_p = _providers[new_idx]
        _health["rotations"] += 1
        actual_cd = max(0.0, old_p.cooldown_until - _time.time())
        print(f"[RPC_PROTOCOL_POOL] {old_p.name} error ({_mask_urls(msg)[:40]}) — "
              f"cooldown {actual_cd:.0f}s (подряд {old_p.errors}) — "
              f"switching to {new_p.name} ({new_idx + 1}/{n})")
    return True


def acquire_protocol_slot() -> None:
    """Throttle protocol-pool RPC calls to a SEPARATE 3 req/s budget (isolated from Aave)."""
    global _last_slot_ts, _slot_calls, _slot_wait_sec
    with _slot_lock:
        now = _time.time()
        wait = _last_slot_ts + _SLOT_INTERVAL - now
        if wait > 0.0:
            _time.sleep(wait)
            _slot_wait_sec += wait
        _slot_calls += 1
        _last_slot_ts = _time.time()


def get_slot_stats(reset: bool = False) -> dict:
    """Слот-счётчики с прошлого reset: сколько RPC-вызовов прошло через пул и сколько
    секунд из них было ЧИСТЫМ ОЖИДАНИЕМ троттла (fixplan C4).

    Ключевое число — `wait_sec`: если оно сопоставимо с длиной цикла рефреша, значит
    цикл упирается не в latency провайдера, а в наш собственный 3 req/s бюджет, и
    заявленные каденции тиров (near-liq 5s, HOT 30s) физически не соблюдаются."""
    global _slot_calls, _slot_wait_sec
    with _slot_lock:
        out = {"calls": _slot_calls, "wait_sec": round(_slot_wait_sec, 2), "rps": _SLOT_RPS}
        if reset:
            _slot_calls, _slot_wait_sec = 0, 0.0
    return out


def mark_protocol_ok():
    with _lock:
        if _providers:
            _providers[_idx].mark_ok()


def get_provider_status() -> list[dict]:
    now = _time.time()
    with _lock:
        out = []
        for i, p in enumerate(_providers):
            out.append({
                "name": p.name, "host": p.host, "active": i == _idx,
                "available": p.is_available, "errors": p.errors,
                "total_errors": p.total_errors, "total_requests": p.total_requests,
                "total_ok": p.total_ok, "score": p.score,
                "cooldown_remaining_sec": round(max(0, p.cooldown_until - now), 1),
            })
        return out


def get_provider_count() -> int:
    return len(_providers)


def log_provider_map():
    print("[RPC_PROTOCOL_POOL] ── Protocol (non-Aave) Cold Provider Map ──")
    for i, p in enumerate(_providers):
        marker = " ← active" if i == _idx else ""
        print(f"  [{i + 1}] {p.name:12s} {p.host}{marker}")
    if not _providers:
        print("  (no protocol providers configured!)")
    slot_rps = round(1.0 / _SLOT_INTERVAL)
    print(f"[RPC_PROTOCOL_POOL] slot={slot_rps}req/s (ISOLATED from Aave) | "
          f"providers={len(_providers)} | multicall/eth_call for non-Aave protocols")
