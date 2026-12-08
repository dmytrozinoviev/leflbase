"""
sniper_oracle — oracle detection and PRE_EVENT fast lane.

Фаза 2 (async oracle):
  _oracle_poll_and_fire()   — async coroutine (нет ThreadPoolExecutor, нет time.sleep)
  _oracle_poll_sentinel()   — async coroutine
  _run_pre_event_fast_lane()— async coroutine (asyncio.create_task вместо pool.submit)
  oracle_logs_loop()        — новый: async getLogs каждые 250ms (=oracle_tx_worker hot path)
  price_feed_loop()         — новый: async AsyncWeb3 WS + inline _scan_watchlist()
  _scan_watchlist()         — новый: inline HF check (убирает hop event_bus→hf_worker)

Граница asyncio ↔ threads:
  _try_execute_aio() вызывается с await в event loop — gate chain in-memory без IO.
  try_claim() внутри _try_execute_aio гарантирует отсутствие дублей.

Фаза 4 (2026-06-12, Этап 0.3): слияние выполнено — единственный event loop hot_main.
_oracle_aio_loop (мёртвый тред, Phase-2 fallback) и start_oracle_async_workers удалены.
"""

import asyncio
import json
import re
import time
import threading

from concurrent.futures import Future

import config
import core.kill_switch as _ks
from core.kill_switch import KILL_EVENT
from services import progress_watch as _progress
from services import hot_prep as _hot_prep

from cache.price_cache import (
    is_oracle_pending,
    is_oracle_pending_fallback,
    get_price,
    get_oracle_price,
    update_oracle_price,
    update_price,
    notify_update,
    set_onchain_round_seen,
    confirm_weth_derived_round_seen,
    clear_oracle_pending,
    clear_oracle_pending_price,
    get_oracle_pending_keeper_hash,
    set_oracle_persisting,
    clear_oracle_persisting,
)
from cache.watchlist_cache import get_positions, get_positions_by_debt
from cache.liquidation_index import get_nearest
from cache.execution_state import is_executing
from cache import presigned_tx_cache as _presign_cache
from cache.aggression_state import get_profile as _get_aggr_profile

from config import HF_EXECUTION_THRESHOLD, MIN_PROFIT_USD
from config import chainlink_scale
from workers.sniper_state import MAX_TX_PER_TICK, PRICE_DRIFT_MAX
# _try_execute_aio imported lazily inside functions to avoid circular import at module level
from analysis.debt_side_utils import compute_debt_hf, is_correlated_debt_pair, get_debt_trigger_price
from workers.price_worker import (
    get_aggregator_for_symbol as _get_aggregator_addr,
    is_lst_composite as _is_lst_composite,
)

try:
    from tg import notifier as _tg_notifier
except Exception:
    _tg_notifier = None


# ── Oracle poll constants ──────────────────────────────────────────────────────
_ORACLE_POLL_INTERVAL_MS = 15    # ms между getLogs poll calls
_ORACLE_POLL_TIMEOUT_S   = 8.0   # abort poll если oracle не подтвердился за 8s

# Для чтения committed oracle logs и on-chain round polling.
# base.org — официальный Coinbase-CDN, держится первым не за raw latency (274ms,
# не самый быстрый — см. RPC_MAP_BASE.md §2), а за freshness: собственный RPC
# протокола обычно видит новые блоки без репликационного лага сторонних
# провайдеров, тот же принцип, что был у arb1 CDN на Arbitrum. Нет отдельного
# write-only intake-эндпоинта вроде arb1-sequencer на Base (RPC_EXEC_PRIMARY
# пуст, см. config.py) — этот URL используется только для чтения.
# 🔴 R2 (RPC-ревизия 2026-09-27): base.org отсюда убран. Довод «свежее сторонних» замер
# с Lightsail не подтвердил — latest у publicnode/Chainstack/blastapi совпадает с
# mainnet-preconf блок-в-блок. А лимит у base.org общий с mainnet-preconf: sentinel/poll_fire
# ходят сюда каждые 15 мс ровно в горячую секунду, когда preconf-фид нужнее всего.
# Поправка того же дня (замер 4 Гц, 10 мин): publicnode под частым опросом отдаёт 429 уже
# на 170-й секунде — а sentinel опрашивает каждые 15 мс. Chainstack: 4493/4493, p50 8 мс.
# Ключ, но sentinel редкий (64 подтверждения за 5 ч LIVE 27.09) — квоте не опасно.
_ONCHAIN_READ_URL = (config.RPC_CHAINSTACK or config.RPC_BLASTAPI
                     or config.RPC_PUBLICNODE or config.RPC_WARM)
# _ONCHAIN_READ_URL_ALT удалён (FIX-READ-RPC-ROTATE): был определён, но никогда
# не использовался — failover теперь через _ORACLE_LOGS_URL_POOL + ротацию.

# oracle_logs_loop rotation pool: на 429 или slow переключаемся на следующий URL.
# ПЕРЕСОБРАН 2026-08-12 (Phase 6.5 hot-path gap): этот список был единственным
# RPC-путём в кодовой базе, который Phase 6.5 (RPC_MAP_BASE.md) пропустила —
# всё ещё нёс дословный Arbitrum-снимок 2026-06-10 (латентности arb1/Lava/
# AllThatNode с Arbitrum, GetBlock/Nodereal как резерв). Пересобран по реально
# замеренным на Base числам (RPC_MAP_BASE.md §2/§1.5-1.7): это самый горячий
# путь в системе (250ms каданс, oracle-confirmation), поэтому порядок — по
# latency среди провайдеров, у которых getLogs вообще доступен (Chainstack/
# publicnode дают лучший raw ping, но getLogs у них не работает — не годятся
# сюда, годятся только в cold/broadcast). Nodereal (квота исчерпана) и GetBlock
# (нестабильный getLogs-потолок 1k-9999) сознательно не включены в ЭТОТ
# конкретный список — на 250ms-каденсе гарантированно мёртвый/нестабильный
# провайдер тратит цикл ротации впустую; они остаются в основном rpc_logs_pool
# (14 провайдеров) для путей с менее жёстким таймингом.
# 2026-08-12, полная ревалидация из реального us-east-1 (RPC_MAP_BASE.md
# §2.5-2.6, direct-EC2 + SOCKS-туннель метод, см. rpc_cold_pool.py header).
# BlockPI promoted [6]→[3]: relative p50 621ms via SOCKS-туннель — тот же
# быстрый кластер что Tenderly/base.org/dRPC, был underrated на dev
# (382-408ms). Ankr demoted [3]→[7] и ИСПРАВЛЕН: getLogs потолок 1000 blk
# (упал при 5000), не 10k как считалось — вместе с плохой relative latency
# (888ms) больше не годится в топ этого hot-пути. AllThatNode: getLogs 500k
# confirmed (апгрейд с 100k) — оставлен глубоким резервом несмотря на
# медленную latency (915ms relative), диапазон того стоит. Lava —
# ПРОТИВОРЕЧИЕ (262-544ms direct плохо vs 640ms через туннель нормально),
# демотирована по direct-числу.
#
# 🔴 ПЕРЕСОБРАН 2026-09-03 по замеру С САМОЙ VIRGINIA (не с ноутбука, не через туннель).
# Повод: в логе сутками висело `[ORACLE_AIO] get_logs error: 408 base.drpc.org` каждые
# ~7 с — dRPC стоял головой пула и отдавал 408 на КАЖДЫЙ запрос, а ротация в этом цикле
# срабатывала только на 429 (см. except-ветку ниже), поэтому loop был приколочен к
# мёртвому узлу навсегда. Замер (aggregators периметра, окно 500 блоков):
#     dRPC         408 Request Timeout даже на eth_blockNumber
#     Tenderly     blockNumber 83ms · getLogs 33ms (500 блоков) / 84ms (5000)  ✅
#     base.org     blockNumber 75ms · getLogs 34ms (500) / 268ms (5000)        ✅
#     Ankr         blockNumber 73ms · getLogs 102ms (500); 5000 → «range too large»
#     BlockPI      blockNumber 131ms · getLogs 613ms
#     AllThatNode  429 · Thirdweb-key 401 Unauthorized · blastapi 400
#     publicnode   getLogs 403 Forbidden на 500 блоках — комментарий выше верен,
#                  сюда он по-прежнему НЕ ГОДИТСЯ (быстр только на ~20 блоках)
# dRPC не удалён: его WSS живой (проверено тем же прогоном), деградировал именно HTTP.
# Ушёл в хвост как резерв — если восстановится, ротация его подхватит.
#
# 🔴 ПЕРЕСОБРАН 2026-09-27 (R2, docs/2026-09-27_RPC_REVISION.md) по замеру с Lightsail.
# Из 8 URL прежнего списка 4 были мертвы (Ankr 401, BlockPI 402, AllThatNode 429-квота,
# Thirdweb-key 401), Lava пуст с 28.08. Сам луп выжигал квоты по очереди: 2 ч 19 мин на
# AllThatNode (≈33k вызовов) → квота кончилась → Thirdweb-key → Tenderly → base.org, а
# base.org делит лимит с mainnet-preconf: с 09:40 preconf-фид ~60 poll error / 10 мин,
# и в замере 27.09 base.org отдавал 429 на всё, пока луп на нём сидел.
# Порядок — голова без ключа, ключевые — короткий резерв: луп возвращается к голове
# раз в _LOGS_HEAD_RETRY_SEC.
# 🔴 Поправка того же дня — soak с прода, ровно паттерн лупа (4 Гц blockNumber+getLogs, 10 мин):
#     blastapi    4187/4187  p50 18 мс   ✅ без ключа → ГОЛОВА
#     Chainstack  4493/4493  p50  8 мс   ✅ ключ → резерв №2 (квота тратится только на уходах)
#     publicnode  1171/1181 — 429 ×8 и «block range extends beyond current head» ×2
#                 (реплики расходятся) → остановлен на 170 с. Первый вариант R2 ставил его головой.
#     Tenderly    429 на 18-й с · dRPC-key 408 на 47-й с
# У blastapi потолок getLogs 10 блоков: обычный тик — 2–3 блока; догонялка после паузы
# получает 400 → 15 с кулдауна → следующий (Chainstack ≤50, publicnode/Tenderly — 500).
# getLogs AnswerUpdated по 7 агрегаторам, замер 27.09 (3 / 50 / 500 блоков):
#     publicnode   52 / 53 / 53 мс   — все окна, burst 10/10 (в 03.09 было 403 — ожило)
#     Tenderly     93 / 100 / 131 мс — все окна; но в 429 под общей нагрузкой пулов
#     Chainstack   56 / 59 мс / 403  — у головы ок, архивное окно закрыто планом
#     blastapi     51 мс / 400 / 400 — потолок 10 блоков: только обычный тик у головы
#     dRPC-key     498 / 166 мс / 400
#     Infura       67 / 55 мс / 429  — ключ общий с v3 Ohio, burst 8/10 — последним
# ❌ base.org — не здесь (лимит общий с preconf); ❌ мёртвые — см. выше.
_ORACLE_LOGS_URL_POOL: list[str] = [
    u for u in [
        config.RPC_BLASTAPI,       # [0] blastapi    — 4 Гц 10 мин чисто, p50 18 мс; окно ≤10 блоков
        # [1] Chainstack — 4 Гц чисто, p50 8 мс; окно ≤50. OLC (02.11): по умолчанию ВНЕ пула — луп
        # подтверждает запечатанный блок (первая засечка — поток/опрос флешблоков), а нёс ≈35% cs#2
        # и закрывал суточный потолок RPC_BUDGET за ~2 ч. Вернуть: ORACLE_LOGS_CHAINSTACK=1.
        config.RPC_CHAINSTACK if getattr(config, "ORACLE_LOGS_CHAINSTACK", False) else "",
        config.RPC_PUBLICNODE,     # [2] publicnode  — окно 500 ✅ (догонялка), но 4 Гц → 429
        config.RPC_TENDERLY,       # [3] Tenderly    — окно 500 ✅, 429 под нагрузкой
        config.RPC_INFURA,         # [4] Infura      — ключ общий с Ohio, пачку держит плохо
        config.RPC_INFURA_2,       # [4b] Infura-2   — IK2 (30.10): второй ключ, свой лимит в секунду
        config.RPC_INFURA_3,       # [4c] Infura-3   — IK3 (02.11): третий ключ
        config.RPC_DRPC_KEY,       # [5] dRPC-key    — DT (25.10): бесплатный план, 4 Гц выжигает за минуты — последним
        config.RPC_DRPC_KEY_2,     # [5b] dRPC-key-2 — IK2 (30.10): второй ключ
    ] if u and not config._is_dead_rpc(u)
]
_ORACLE_LOGS_URL_POOL = list(dict.fromkeys(_ORACLE_LOGS_URL_POOL))

# R2: кулдаун по КЛАССУ отказа. Раньше мёртвый узел пропускался «следующим по кругу через
# 3 с», и 07:17 обход base.org → Ankr 401 → BlockPI 402 → dRPC → AllThatNode стоил ~19 с
# без oracle-логов. 401/402/403/410 — ключ или квота: за секунды не оживёт.
_LOGS_DEAD_COOLDOWN_SEC  = 900.0
_LOGS_LIMIT_COOLDOWN_SEC = 60.0
_LOGS_ERROR_COOLDOWN_SEC = 15.0
# Сидя НЕ на голове, раз в столько секунд пробуем вернуться к первому остывшему URL.
# Без этого луп оставался на любом резерве, пока тот не упадёт (AllThatNode — 2 ч 19 мин).
_LOGS_HEAD_RETRY_SEC = 60.0
_LOGS_KEY_HEAD_RETRY_SEC = float(getattr(config, "ORACLE_LOGS_KEY_HEAD_RETRY_SEC", 15.0))  # KT (02.11)
_logs_url_cool_until: dict[str, float] = {}
# R7: счётчик отказов по URL — для строки [RPC] (services/rpc_health).
_logs_url_err_count: dict[str, int] = {}


_DEAD_STATUS_RE = re.compile(r"\b(401|402|403|410)\b|Unauthorized|Payment Required|Forbidden|usage limit")
_LIMIT_STATUS_RE = re.compile(r"\b429\b|Too Many|-32016")


def _logs_cooldown_for(err_text: str) -> float:
    # Без URL: в тексте ошибки aiohttp лежит URL с ключом, а hex-ключ может содержать «403».
    t = _mask_urls(err_text)
    if _DEAD_STATUS_RE.search(t):
        return _LOGS_DEAD_COOLDOWN_SEC
    if _LIMIT_STATUS_RE.search(t):
        return _LOGS_LIMIT_COOLDOWN_SEC
    return _LOGS_ERROR_COOLDOWN_SEC


def _logs_idx_available(pool: list[str], idx: int, now: float) -> bool:
    if _logs_url_cool_until.get(pool[idx], 0.0) > now:
        return False
    # RBC (02.11): ключ под суточным потолком RPC_BUDGET — мимо до 00:00 UTC (oracle_logs_loop
    # и ORACLE_TX возвращались на cs#2 каждые 15 с: ≈2.5k строк ротации в час).
    from services import rpc_budget
    return not rpc_budget.is_closed(pool[idx])


def _logs_soonest_idx(pool: list[str]) -> int:
    return min(range(len(pool)), key=lambda k: _logs_url_cool_until.get(pool[k], 0.0))


def _tiers_pick(pool: list[str], now: float, after: int | None = None) -> int | None:
    """KT (02.11): бесключевые (по кругу после `after` / по порядку) → ключ с наибольшим остатком
    суточного бюджета → None. Было: по кругу дальше в Infura/dRPC и сидеть там до сбоя."""
    from services import rpc_tiers as _t
    if not _t.enabled() or not pool:
        return None
    return _t.choose(pool, [_logs_idx_available(pool, k, now) for k in range(len(pool))], after=after)


def _head_retry_sec(url: str) -> float:
    """KT: на ключе — назад к бесключевым чаще (4 Гц × 60 с ≈ 480 вызовов ключа за эпизод)."""
    from services import rpc_tiers as _t
    if _t.enabled() and _t.is_keyed(url):
        return min(_LOGS_HEAD_RETRY_SEC, _LOGS_KEY_HEAD_RETRY_SEC)
    return _LOGS_HEAD_RETRY_SEC


def _next_logs_idx(pool: list[str], cur: int, now: float) -> int:
    """Следующий по кругу после cur вне кулдауна; все остывают → кто оживёт раньше."""
    k = _tiers_pick(pool, now, after=cur)
    if k is not None:
        return k
    for step in range(1, len(pool) + 1):
        k = (cur + step) % len(pool)
        if _logs_idx_available(pool, k, now):
            return k
    return _logs_soonest_idx(pool)


def _preferred_logs_idx(pool: list[str], now: float) -> int:
    """Первый по порядку пула вне кулдауна — туда луп возвращается с резерва."""
    k = _tiers_pick(pool, now)
    if k is not None:
        return k
    for k in range(len(pool)):
        if _logs_idx_available(pool, k, now):
            return k
    return _logs_soonest_idx(pool)


# R7: общий хелпер (services/url_mask) — в пуле ключевые узлы, aiohttp кладёт URL в текст ошибки.
from services.url_mask import mask_urls as _mask_urls  # noqa: E402

# FIX-READ-RPC-ROTATE (2026-06-10): _oracle_poll_sentinel / _oracle_poll_and_fire
# сидели на одиночном _ONCHAIN_READ_URL (arb1 CDN) без ротации — при деградации CDN
# (медленный, но не 429) каждый вызов тянул 3s+ и переключаться было некуда
# (SENTINEL_LAG 2–7s; _ONCHAIN_READ_URL_ALT был определён, но не подключён).
# Теперь оба пути ходят по пулу с ротацией на ошибку/медленный ответ.
# ⚠ Порог 2500ms (был 1000): _call_ms — wall-time вокруг await, в него входит
# ожидание GIL/event loop (замер 2026-06-10 с Ohio: реальная сеть 60–230ms на ВСЕХ
# провайдерах, а изнутри бота — спайки 1.1–2.9s на тех же запросах = contention
# одиночного loop-треда с sync-тредами на 2 vCPU). При 1000ms провайдеры серийно
# улетали в cooldown за наш собственный GIL; 2500ms пропускает contention-спайки,
# но ловит реальную деградацию провайдера (режим «3s+ на каждый вызов»).
_READ_ROTATE_SLOW_MS = 2500.0


def _read_url_host(url: str) -> str:
    return url.split("//")[-1].split("/")[0]


def logs_range_to(url: str, from_block: int, to_block: int) -> int:
    """OLR (13.11): верхний блок getLogs под потолок диапазона узла (ORACLE_LOGS_RANGE_CAPS, включительно).
    Отставание догоняется кусками со следующих опросов — last_block = возвращённое значение."""
    host = _read_url_host(url or "").lower()
    for sub, cap in (getattr(config, "ORACLE_LOGS_RANGE_CAPS", None) or {}).items():
        if sub and sub in host:
            return min(int(to_block), int(from_block) + int(cap) - 1)
    return int(to_block)


# FIX-READ-W3-SHARED (2026-06-10, v2 фикса): per-coroutine ротация не решила проблему —
# сами провайдеры быстрые (curl с Ohio: Lava 83–188ms, arb1 66ms), но каждый sentinel
# создавал СВЕЖИЙ AsyncWeb3 → холодный DNS+TLS handshake на первом вызове (1–4s по логам)
# → ложный «slow» → ротация → следующий sentinel снова стартовал с холодной Lava
# (индекс пула был локальным для корутины). Теперь:
#   • один AsyncWeb3 на URL на процесс (_read_w3_cache, keep-alive) — handshake
#     платится один раз, дальше sentinel/poll_fire ходят по тёплому сокету;
#   • warmup-вызов block_number при создании не попадает в slow-метрику;
#   • slow/err → URL в ОБЩИЙ cooldown 120s — новые корутины его пропускают.
_read_w3_cache: dict[str, object] = {}
_read_url_slow_until: dict[str, float] = {}
_READ_SLOW_COOLDOWN_SEC = 120.0


async def _get_read_w3(url: str):
    """Общий (на процесс) AsyncWeb3 для URL — с одноразовым warmup-вызовом."""
    w3 = _read_w3_cache.get(url)
    if w3 is None:
        from services.web3_factory import make_async_w3   # BR2b (F9)
        w3 = make_async_w3(url)
        _read_w3_cache[url] = w3
        try:
            await w3.eth.block_number  # прогрев сокета; cold handshake вне slow-метрики
        except Exception:
            pass
    return w3


def _read_url_closed(url: str) -> bool:
    """SPM (04.11): ключ закрыт суточным потолком RPC_BUDGET — отказ локальный и мгновенный."""
    try:
        from services import rpc_budget as _rb
        return bool(_rb.is_closed(url))
    except Exception:
        return False


def _pick_read_url(urls: list[str]) -> str:
    """Первый URL пула вне slow-cooldown и не закрытый потолком.
    SPM (04.11): все в cooldown → тот, что оживёт раньше (не urls[0]: им был Chainstack под суточным
    потолком — sentinel долбил локальный отказ RPC_BUDGET каждые 15 мс, ≈30k строк/ч)."""
    now = time.time()
    open_ = [u for u in urls if not _read_url_closed(u)] or list(urls)
    for u in open_:
        if _read_url_slow_until.get(u, 0.0) <= now:
            return u
    return min(open_, key=lambda u: _read_url_slow_until.get(u, 0.0))


# SPM (04.11): пул исчерпан (все на кулдауне/закрыты) — пауза после отказа вместо 15 мс.
_READ_EXHAUSTED_BACKOFF_SEC = 0.25


def _read_retry_sleep(urls: list[str]) -> float:
    """Пауза после отказа чтения: обычный шаг опроса, а при исчерпанном пуле — _READ_EXHAUSTED_BACKOFF_SEC."""
    now = time.time()
    for u in urls:
        if _read_url_slow_until.get(u, 0.0) <= now and not _read_url_closed(u):
            return _ORACLE_POLL_INTERVAL_MS / 1000
    return _READ_EXHAUSTED_BACKOFF_SEC


# P1-6 (SENTINEL_LAG audit 2026-06-11): реальный сигнал деградации RPC — не confirm-lag
# sentinel'а (он включает ожидание реального раунда), а исчерпание пула: когда после
# очередного slow/err доступным остаётся ≤1 URL, hot path фактически деградирован.
_read_pool_alert_last: float = 0.0
_READ_POOL_ALERT_COOLDOWN = 300.0


def _mark_read_url_slow(url: str, reason: str, tag: str) -> None:
    global _read_pool_alert_last
    _was_cooling = _read_url_slow_until.get(url, 0.0) > time.time()
    _read_url_slow_until[url] = time.time() + _READ_SLOW_COOLDOWN_SEC
    if _was_cooling:
        return          # SPM (04.11): запасной ход по уже остывающему URL — продлить молча, без строки/алерта
    print(
        f"[SNIPER_FAST] read-rpc slow [{tag}]: {_read_url_host(url)} {reason} "
        f"→ cooldown {_READ_SLOW_COOLDOWN_SEC:.0f}s"
    )
    now = time.time()
    _pool = _ORACLE_LOGS_URL_POOL or []
    _avail = [u for u in _pool if _read_url_slow_until.get(u, 0.0) <= now]
    if len(_avail) <= 1 and _tg_notifier and now - _read_pool_alert_last > _READ_POOL_ALERT_COOLDOWN:
        _read_pool_alert_last = now
        try:
            _tg_notifier.send_direct(
                f"⚠️ READ_POOL_DEGRADED: {len(_avail)}/{len(_pool)} read-RPC доступно "
                f"(последний: {_read_url_host(url)} {reason} [{tag}])"
            )
        except Exception:
            pass


# AnswerUpdated(int256 indexed current, uint256 indexed roundId, uint256 updatedAt)
_ANSWER_UPDATED_TOPIC = "0x0559884fd3a460db3073b7fc896cc77986f16e378210ded43186175bf646fc5f"

# ── Sentinel dedup state ──────────────────────────────────────────────────────
_active_sentinels: set[str] = set()
_sentinel_lock = threading.Lock()

_sentinel_lag_last_alert: float = 0.0
# FIX-SENTINEL-LAG-THR (2026-06-10): 3000 → 5000ms. Порог 3000 считал пол пути по
# MIN feed lead (165ms), но p50 feed lead = 1.2–2.3s (Canary F/G: keeper TX виден
# в фиде за 1–2s ДО включения в блок — это время входит в lag и не зависит от RPC).
# Здоровый p50 = feed lead (1.2–2.3s) + toBlock=curr-4 ≈1s (getLogs-путь)
# + 2 RTT/итерацию + GIL contention спайки 1.1–2.9s (2 vCPU) ≈ 2.5–4s →
# порог 3000 алертил на пол пути (LINK 3.2s / tBTC 3.6–3.9s — шум).
# 5000ms ловит только реальную деградацию (режим ARB 5.7–7.9s от 2026-06-10).
# FIX-SENTINEL-RECEIPT снижает пол на ~1s для раундов с известным keeper hash.
_SENTINEL_LAG_ALERT_MS       = 5000.0
_SENTINEL_LAG_ALERT_COOLDOWN = 300.0
_SENTINEL_NEAR_LIQ_THRESHOLD = 1.015   # oracle/liq_price < 1.5% → persist
_SENTINEL_PERSIST_MAX_ROUNDS = 3


# ── Async getLogs helper (CDN committed blocks only) ──────────────────────────

async def _fetch_oracle_committed_log_aio(
    w3,
    agg_addr: str,
    scan_from: int,
    is_lst: bool = False,
    raise_on_error: bool = False,
) -> tuple[int | None, float | None, int]:
    """Async версия _fetch_oracle_committed_log: eth_getLogs(toBlock=current-4).

    Полностью эквивалентна sync-версии по логике. Используется в async coroutines
    _oracle_poll_and_fire / _oracle_poll_sentinel чтобы не держать поток.
    v2.18: -2 → -4 (CDN реально 3-4 блока впереди committed state).
    raise_on_error=True (FIX-READ-RPC-ROTATE): RPC-ошибка пробрасывается наружу,
    чтобы вызывающий цикл мог ротировать URL (иначе fast-fail неотличим от «логов нет»).
    """
    try:
        curr     = await w3.eth.block_number
        to_block = curr - 4

        if scan_from == 0:
            return None, None, max(1, curr - 4)

        if to_block < scan_from:
            return None, None, scan_from

        logs = await w3.eth.get_logs({
            "address":   w3.to_checksum_address(agg_addr),
            "topics":    [_ANSWER_UPDATED_TOPIC],
            "fromBlock": hex(scan_from),
            "toBlock":   hex(to_block),
        })

        new_scan_from = to_block + 1

        if not logs:
            return None, None, new_scan_from

        log    = logs[-1]
        topics = log.get("topics", [])
        if len(topics) < 3:
            return None, None, new_scan_from

        def _ti(t, signed=False):
            v = int.from_bytes(t, "big") if isinstance(t, (bytes, bytearray)) else int(str(t), 16)
            if signed and v >= (1 << 255):
                v -= (1 << 256)
            return v

        raw_price = _ti(topics[1], signed=True)
        round_id  = _ti(topics[2])

        if round_id <= 0 or raw_price <= 0:
            return None, None, new_scan_from

        value = raw_price / 1e18 if is_lst else raw_price / chainlink_scale(agg_addr)
        return round_id, value, new_scan_from

    except Exception:
        if raise_on_error:
            raise
        return None, None, scan_from


# ── Receipt-based oracle confirmation (replaces toBlock=curr-4 heuristic) ────

async def _poll_receipt_for_oracle(
    w3,
    tx_hash: str,
    agg_addr: str,
    is_lst: bool,
) -> tuple[int | None, float | None, bool | None]:
    """Poll eth_getTransactionReceipt and extract AnswerUpdated from receipt logs.

    Returns (round_id, price, committed):
      committed=None  — TX not yet in chain (keep polling every 15ms)
      committed=False — receipt found but no AnswerUpdated for agg_addr
                        (fall through to getLogs fallback — wrong TX or decode issue)
      committed=True  — oracle confirmed; round_id and price are set

    Why this is better than toBlock=curr-4:
      receipt != None is provably-correct committed proof — no CDN soft-block
      ambiguity, no magic offset. Eliminates ~1000ms of unnecessary conservatism
      (4 blocks × 250ms) that the heuristic imposed.

    FIX-RECEIPT-ROTATE (P0-2, 2026-06-11): транспортные ошибки (429/timeout/connect)
    ПРОБРАСЫВАЮТСЯ наружу — раньше глотались как committed=None («TX ещё не в чейне»),
    и корутина до 8s долбила мёртвый URL каждые 15ms без ротации (пул arb1-first,
    429 от arb1 в логах). Только TransactionNotFound = нормальный полл.
    """
    try:
        receipt = await w3.eth.get_transaction_receipt(tx_hash)
    except Exception as _rc_err:
        from web3.exceptions import TransactionNotFound
        if isinstance(_rc_err, TransactionNotFound):
            return None, None, None   # not committed yet — keep polling
        raise   # transport error → caller rotates URL

    if not receipt:
        return None, None, None   # not committed yet

    # P2-8 (SENTINEL_LAG audit): ревертнутый transmit — конкурирующий OCR-узел успел
    # с тем же раундом («stale report»), логов в receipt нет by design. Отличаем от
    # decode mismatch в диагностике; getLogs fallback найдёт раунд победителя.
    if receipt.get("status", 1) == 0:
        print(f"[SNIPER_FAST] receipt status=0 (reverted transmit) tx={str(tx_hash)[:18]}… → getLogs fallback")
        return None, None, False

    # TX is in a committed block — parse AnswerUpdated
    agg_lower = agg_addr.lower()

    def _ti(t, signed=False):
        v = int.from_bytes(t, "big") if isinstance(t, (bytes, bytearray)) else int(str(t), 16)
        if signed and v >= (1 << 255):
            v -= (1 << 256)
        return v

    for log in receipt.get("logs", []):
        if (log.get("address") or "").lower() != agg_lower:
            continue
        topics = log.get("topics", [])
        if len(topics) < 3:
            continue
        t0 = topics[0]
        t0_hex = t0.hex() if isinstance(t0, (bytes, bytearray)) else str(t0)
        if not t0_hex.startswith("0x"):
            t0_hex = "0x" + t0_hex
        if t0_hex.lower() != _ANSWER_UPDATED_TOPIC.lower():
            continue
        raw_price = _ti(topics[1], signed=True)
        round_id  = _ti(topics[2])
        if round_id <= 0 or raw_price <= 0:
            continue
        value = raw_price / 1e18 if is_lst else raw_price / chainlink_scale(agg_addr)
        return round_id, value, True

    # Receipt exists but no matching AnswerUpdated — fall through to getLogs
    return None, None, False


# ── Async oracle poll & fire (Phase 2) ───────────────────────────────────────

async def _oracle_poll_and_fire(
    asset: str,
    agg_addr: str,
    last_round_id: int,
    phase1_candidates: list,
    t_wake: float,
    account,
    contract_addr: str,
    aggr_profile,
    is_lst: bool = False,
    keeper_tx_hash: str | None = None,
) -> None:
    """Async Phase 2 fast lane — полностью в asyncio event loop.

    Фаза 0/1: использовал _oracle_poll_pool (ThreadPoolExecutor) + time.sleep().
    Фаза 2: asyncio.create_task() + await asyncio.sleep() + AsyncWeb3 getLogs.
    Фаза 3: keeper_tx_hash → eth_getTransactionReceipt вместо getLogs(toBlock=curr-4).
      receipt != None = провабельное доказательство committed state.
      Нет CDN offset magic. ~15–20ms vs ~1000ms для getLogs-4 пути.
      Fallback на getLogs если hash не задан или receipt без AnswerUpdated.

    Ключевой выигрыш: нет thread pool overhead, нет GIL-wait при сетевом IO.
    """
    from workers.sniper_gates import _try_execute_aio as _try_execute

    # FIX-READ-RPC-ROTATE / FIX-READ-W3-SHARED: пул URL + общий кэш тёплых AsyncWeb3.
    # Порядок arb1-first (не Lava-first как у sentinel): receipt-путь — самый горячий
    # (PRE_EVENT-выстрелы), arb1 CDN ближе всех к sequencer по видимости свежих блоков —
    # здоровый случай не меняется, деградация уводит на Lava/Tenderly через cooldown.
    _urls = list(dict.fromkeys(
        ([_ONCHAIN_READ_URL] if _ONCHAIN_READ_URL else []) + _ORACLE_LOGS_URL_POOL
    )) or [_ONCHAIN_READ_URL]
    t_start = asyncio.get_event_loop().time()
    fired = 0
    scan_from = 0
    effective_min_profit = aggr_profile.min_profit or MIN_PROFIT_USD
    effective_drift_max  = aggr_profile.drift_max  or PRICE_DRIFT_MAX
    _use_logs_fallback = not keeper_tx_hash  # True → skip receipt path, go straight to getLogs

    while asyncio.get_event_loop().time() - t_start < _ORACLE_POLL_TIMEOUT_S:
        if KILL_EVENT.is_set():
            return

        _url = _pick_read_url(_urls)
        w3 = await _get_read_w3(_url)

        confirmed_round: int | None = None
        raw_value: float | None     = None

        if not _use_logs_fallback:
            # ── Receipt path (fast, provably-correct) ────────────────────────
            _t_call = asyncio.get_event_loop().time()
            try:
                confirmed_round, raw_value, committed = await _poll_receipt_for_oracle(
                    w3, keeper_tx_hash, agg_addr, is_lst
                )
            except Exception as _rc_err:
                # FIX-RECEIPT-ROTATE (P0-2): транспортная ошибка → cooldown + rotate,
                # как в getLogs-пути (raise_on_error=True).
                _mark_read_url_slow(_url, f"receipt err: {str(_rc_err)[:60]}", f"poll_fire {asset}")
                await asyncio.sleep(_read_retry_sleep(_urls))
                continue
            _call_ms = (asyncio.get_event_loop().time() - _t_call) * 1000
            if _call_ms > _READ_ROTATE_SLOW_MS:
                _mark_read_url_slow(_url, f"receipt {_call_ms:.0f}ms", f"poll_fire {asset}")
            if committed is None:
                # TX not committed yet — poll again
                await asyncio.sleep(_ORACLE_POLL_INTERVAL_MS / 1000)
                continue
            if committed is False:
                # Receipt found but no matching AnswerUpdated — fall to getLogs
                # FIX-REVERTED-TRANSMIT (2026-06-12): transmit ревертнулся/чужой —
                # его pending-цена фантомна, гасим (depth-guard не должен на ней строиться).
                clear_oracle_pending_price(asset)
                _use_logs_fallback = True

        if _use_logs_fallback:
            # ── getLogs fallback (toBlock=curr-4, CDN-safe) ──────────────────
            _t_call = asyncio.get_event_loop().time()
            try:
                confirmed_round, raw_value, scan_from = await _fetch_oracle_committed_log_aio(
                    w3, agg_addr, scan_from, is_lst, raise_on_error=True
                )
            except Exception as _gl_err:
                _mark_read_url_slow(_url, f"getLogs err: {str(_gl_err)[:60]}", f"poll_fire {asset}")
                await asyncio.sleep(_read_retry_sleep(_urls))
                continue
            _call_ms = (asyncio.get_event_loop().time() - _t_call) * 1000
            if _call_ms > _READ_ROTATE_SLOW_MS:
                _mark_read_url_slow(_url, f"getLogs {_call_ms:.0f}ms", f"poll_fire {asset}")
            if confirmed_round is None:
                await asyncio.sleep(_ORACLE_POLL_INTERVAL_MS / 1000)
                continue

        if last_round_id > 0 and confirmed_round <= last_round_id:
            await asyncio.sleep(_ORACLE_POLL_INTERVAL_MS / 1000)
            continue

        if is_lst:
            _weth_p = get_oracle_price("WETH") or get_price("WETH") or 0.0
            if _weth_p <= 0:
                await asyncio.sleep(_ORACLE_POLL_INTERVAL_MS / 1000)
                continue
            confirmed_price = raw_value * _weth_p
        else:
            confirmed_price = raw_value

        if not confirmed_price or confirmed_price <= 0:
            await asyncio.sleep(_ORACLE_POLL_INTERVAL_MS / 1000)
            continue

        lag_ms = (time.time() - t_wake) * 1000
        print(
            f"[SNIPER_FAST] oracle_confirmed[logs_committed] {asset} "
            f"price={confirmed_price:.4f} lag={lag_ms:.0f}ms round={confirmed_round}"
        )
        update_oracle_price(asset, confirmed_price, round_id=confirmed_round)
        set_onchain_round_seen(asset, confirmed_price=confirmed_price)
        # FIX-WETH-LST-SYNC (2026-06-11): receipt/getLogs-подтверждение WETH здесь
        # приходит на ~1-8s раньше ORACLE_TX getLogs-петли — без синка composite LST
        # оставались под gate 16 hard-block в самый горячий момент после раунда.
        if asset == "WETH" and not is_lst:
            confirm_weth_derived_round_seen(confirmed_price)

        # _try_execute_aio — gate chain в event loop thread, gate-внутренности без await.
        for cand in phase1_candidates:
            if fired >= MAX_TX_PER_TICK:
                break
            borrower   = cand["borrower"]
            pos        = cand["pos"]
            coll_sym   = cand["coll_sym"]
            debt_sym   = cand["debt_sym"]
            exec_price = cand["exec_price"]
            hf         = cand["hf"]
            is_debt    = cand["is_debt_side"]

            if is_executing(borrower):
                continue
            ok = await _try_execute(
                borrower, pos, coll_sym, debt_sym, exec_price,
                hf, t_wake, account, contract_addr,
                effective_min_profit, effective_drift_max,
                is_debt_side=is_debt,
                oracle_confirmed=True,   # receipt/getLogs confirmed — skip GATE10a
            )
            if ok:
                fired += 1

        _via = "receipt" if (not _use_logs_fallback) else "logs_committed"
        print(f"[SNIPER_FAST] oracle_poll_done {asset} fired={fired} via={_via} lag={lag_ms:.0f}ms")
        # FIX-READ-W3-SHARED: w3 общий (кэш на процесс) — НЕ disconnect'им.
        return

    print(f"[SNIPER_FAST] oracle_poll_timeout {asset} after {_ORACLE_POLL_TIMEOUT_S:.1f}s")


async def _oracle_poll_sentinel(
    asset: str, agg_addr: str, last_round_id: int, is_lst: bool = False,
    account=None, contract_addr: str = "", aggr=None, t_wake: float = 0.0,
    keeper_tx_hash: str | None = None,
) -> None:
    """Async sentinel — Phase 2: нет ThreadPoolExecutor, нет time.sleep blocking."""
    # FIX-READ-RPC-ROTATE / FIX-READ-W3-SHARED: пул oracle_logs + общий кэш тёплых
    # AsyncWeb3 (handshake один раз на процесс) + общий slow-cooldown по URL.
    # FIX-SENTINEL-RECEIPT (2026-06-10): keeper_tx_hash (sequencer feed его уже
    # извлекает) → receipt-путь как в _oracle_poll_and_fire — без toBlock=curr-4,
    # ~1s быстрее (Canary E: receipt p50 616ms, 100% wins vs getLogs). Receipt
    # валиден только для ПЕРВОГО round'а — persist-раунды идут getLogs.
    # Пул: с hash — arb1-first (видимость свежих блоков, как у poll_and_fire);
    # без hash — Lava-first (163ms vs 249ms, sentinel без кандидатов не hot path).
    if keeper_tx_hash:
        _urls = list(dict.fromkeys(
            ([_ONCHAIN_READ_URL] if _ONCHAIN_READ_URL else []) + _ORACLE_LOGS_URL_POOL
        )) or [_ONCHAIN_READ_URL]
    else:
        _urls = _ORACLE_LOGS_URL_POOL or [_ONCHAIN_READ_URL]
    t_start = asyncio.get_event_loop().time()
    scan_from = 0
    _persist_rounds = 0
    _url = _urls[0]
    _use_logs_fallback = not keeper_tx_hash
    # FIX-SENTINEL-HASH-UPGRADE (P0-1, 2026-06-11): hash'и, по которым receipt-путь
    # уже исчерпан (committed=False — revert конкурента / decode mismatch).
    _tried_hashes: set[str] = set()

    while asyncio.get_event_loop().time() - t_start < _ORACLE_POLL_TIMEOUT_S:
        if KILL_EVENT.is_set():
            return

        # FIX-SENTINEL-HASH-UPGRADE (P0-1): sentinel чаще всего спавнится БЕЗ hash
        # (fallback-pending от чужого фида на shared forwarder). Когда настоящий
        # keeper TX приходит, fast lane видит «sentinel already running» и hash
        # пропадал — реальный раунд подтверждался медленным getLogs (curr-4, +~1s).
        # Теперь бегущий sentinel перечитывает hash и апгрейдится на receipt-путь
        # (Canary E: receipt p50 616ms, 100% wins vs getLogs).
        if _use_logs_fallback:
            _new_hash = get_oracle_pending_keeper_hash(asset)
            if _new_hash and _new_hash != keeper_tx_hash and _new_hash not in _tried_hashes:
                keeper_tx_hash = _new_hash
                _use_logs_fallback = False
                # Receipt-путь — пул arb1-first (видимость свежих блоков, как poll_and_fire)
                _urls = list(dict.fromkeys(
                    ([_ONCHAIN_READ_URL] if _ONCHAIN_READ_URL else []) + _ORACLE_LOGS_URL_POOL
                )) or [_ONCHAIN_READ_URL]
                print(f"[SNIPER_FAST] sentinel_upgrade {asset} → receipt path (keeper hash arrived)")

        _url = _pick_read_url(_urls)
        w3 = await _get_read_w3(_url)

        confirmed_round: int | None = None
        raw_value: float | None     = None

        if not _use_logs_fallback:
            # ── Receipt path (FIX-SENTINEL-RECEIPT, зеркало _oracle_poll_and_fire) ──
            _t_call = asyncio.get_event_loop().time()
            try:
                confirmed_round, raw_value, committed = await _poll_receipt_for_oracle(
                    w3, keeper_tx_hash, agg_addr, is_lst
                )
            except Exception as _rc_err:
                # FIX-RECEIPT-ROTATE (P0-2): транспортная ошибка → cooldown + rotate.
                _mark_read_url_slow(_url, f"receipt err: {str(_rc_err)[:60]}", f"sentinel {asset}")
                await asyncio.sleep(_read_retry_sleep(_urls))
                continue
            _call_ms = (asyncio.get_event_loop().time() - _t_call) * 1000
            if _call_ms > _READ_ROTATE_SLOW_MS:
                _mark_read_url_slow(_url, f"receipt {_call_ms:.0f}ms", f"sentinel {asset}")
            if committed is None:
                # keeper TX ещё не в чейне — poll снова
                await asyncio.sleep(_ORACLE_POLL_INTERVAL_MS / 1000)
                continue
            if committed is False:
                # receipt есть, но без AnswerUpdated нашего агрегатора → getLogs
                # P0-1: hash исчерпан — не апгрейдиться на него повторно
                # FIX-REVERTED-TRANSMIT (2026-06-12): фантомную pending-цену — гасим.
                clear_oracle_pending_price(asset)
                if keeper_tx_hash:
                    _tried_hashes.add(keeper_tx_hash)
                _use_logs_fallback = True

        if _use_logs_fallback:
            _t_call = asyncio.get_event_loop().time()
            try:
                confirmed_round, raw_value, scan_from = await _fetch_oracle_committed_log_aio(
                    w3, agg_addr, scan_from, is_lst, raise_on_error=True
                )
            except Exception as _gl_err:
                _mark_read_url_slow(_url, f"getLogs err: {str(_gl_err)[:60]}", f"sentinel {asset}")
                await asyncio.sleep(_read_retry_sleep(_urls))
                continue
            _call_ms = (asyncio.get_event_loop().time() - _t_call) * 1000
            if _call_ms > _READ_ROTATE_SLOW_MS:
                _mark_read_url_slow(_url, f"getLogs {_call_ms:.0f}ms", f"sentinel {asset}")

            if confirmed_round is None:
                await asyncio.sleep(_ORACLE_POLL_INTERVAL_MS / 1000)
                continue

        if last_round_id > 0 and confirmed_round <= last_round_id:
            await asyncio.sleep(_ORACLE_POLL_INTERVAL_MS / 1000)
            continue

        if is_lst:
            _weth_p = get_oracle_price("WETH") or get_price("WETH") or 0.0
            if _weth_p <= 0:
                await asyncio.sleep(_ORACLE_POLL_INTERVAL_MS / 1000)
                continue
            confirmed_price = raw_value * _weth_p
            update_oracle_price(asset, confirmed_price, round_id=confirmed_round)
        else:
            confirmed_price = raw_value
            update_oracle_price(asset, confirmed_price, round_id=confirmed_round)

        if not confirmed_price or confirmed_price <= 0:
            await asyncio.sleep(_ORACLE_POLL_INTERVAL_MS / 1000)
            continue

        lag_ms = (asyncio.get_event_loop().time() - t_start) * 1000
        _via = "receipt" if not _use_logs_fallback else "logs_committed"
        set_onchain_round_seen(asset, confirmed_price=confirmed_price)
        # FIX-WETH-LST-SYNC (2026-06-11): см. _oracle_poll_and_fire — sentinel
        # подтверждает WETH-раунд раньше ORACLE_TX, LST обязаны синкаться здесь же.
        if asset == "WETH" and not is_lst:
            confirm_weth_derived_round_seen(confirmed_price)
        clear_oracle_pending(asset)
        notify_update(asset)
        print(
            f"[SNIPER_FAST] sentinel_confirmed[{_via}] {asset} price={confirmed_price:.4f} "
            f"lag={lag_ms:.0f}ms → pending cleared, main loop woken"
        )

        # BUG-6 fix: sentinel path (no presign) → fire directly with oracle_confirmed=True.
        # Phase 1 (pre-event) reverts set NOT_LIQ_BLOCK(incl). BUG-4 bypass only works
        # when borrower is in phase1_candidates passed to _oracle_poll_and_fire.
        # Sentinel path has no candidates → sniper_loop fires with oracle_confirmed=False
        # → incl bypass doesn't trigger → blocked. Fix: fire here with oracle_confirmed=True.
        if account is not None and contract_addr:
            try:
                from workers.sniper_gates import _try_execute_aio as _s_try_exec
                from cache.execution_state import is_executing as _s_is_exec
                _s_aggr = aggr or _get_aggr_profile()
                _s_min_profit = _s_aggr.min_profit or MIN_PROFIT_USD
                _s_drift_max  = _s_aggr.drift_max  or PRICE_DRIFT_MAX
                _s_t_wake = t_wake or time.time()
                _s_cex_p = get_price(asset) or confirmed_price
                # FIX-4.3 (C8): urgency-ранжирование — boundary первыми, зомби в хвост.
                _s_tgts  = get_nearest(asset, 500, ref_price=_s_cex_p if _s_cex_p > 0 else None)
                _s_posns = get_positions(asset) if _s_tgts else {}
                _s_fired = 0
                for _sb in _s_tgts:
                    if _s_fired >= MAX_TX_PER_TICK:
                        break
                    _sp = _s_posns.get(_sb)
                    if not _sp or _sp.liq_price <= 0:
                        continue
                    if _s_is_exec(_sb):
                        continue
                    _shf = _s_cex_p / _sp.liq_price if _s_cex_p > 0 else 1.0
                    if _shf >= HF_EXECUTION_THRESHOLD:
                        continue
                    ok = await _s_try_exec(
                        _sb, _sp, asset, _sp.debt_symbol, _s_cex_p,
                        _shf, _s_t_wake, account, contract_addr,
                        _s_min_profit, _s_drift_max,
                        is_debt_side=False,
                        oracle_confirmed=True,
                    )
                    if ok:
                        _s_fired += 1
                if _s_fired:
                    print(f"[SNIPER_FAST] sentinel_oracle_fire {asset} fired={_s_fired} lag={lag_ms:.0f}ms")
            except Exception as _sfe:
                print(f"[SNIPER_FAST] sentinel_fire_err {asset}: {_sfe}")

        global _sentinel_lag_last_alert
        # P1-6 (SENTINEL_LAG audit): persist-раунды (_persist_rounds > 0) НЕ алертим —
        # их lag по построению включает весь межраундовый интервал (t_start сбрасывается,
        # дальше ждём СЛЕДУЮЩИЙ keeper TX): любой раунд через 5-8s давал ложный алерт
        # при здоровой системе (WETH 4462/4796/5781ms в логах 2026-06-11 — это оно).
        # Реальная деградация RPC ловится отдельно: READ_POOL_DEGRADED в
        # _mark_read_url_slow (пул исчерпан) — это сигнал, который SENTINEL_LAG маскировал.
        if lag_ms > _SENTINEL_LAG_ALERT_MS and _tg_notifier and _persist_rounds == 0:
            _now = time.time()
            if _now - _sentinel_lag_last_alert > _SENTINEL_LAG_ALERT_COOLDOWN:
                _sentinel_lag_last_alert = _now
                try:
                    # FIX-2.4: send_admin не существует в tg.notifier — алерт молча падал.
                    # FIX-READ-RPC-ROTATE: + текущий RPC — иначе деградацию провайдера
                    # не отличить от структурного пола пути (toBlock=curr-4 + 2 RTT/iter).
                    # FIX-SENTINEL-RECEIPT: + путь (receipt/logs) — у них разный пол.
                    # _tg_notifier.send_direct(  # ВРЕМЕННО ОТКЛЮЧЕНО
                    #     f"⚠️ SENTINEL_LAG {asset}: {lag_ms:.0f}ms HTTP confirm "
                    #     f"(threshold {_SENTINEL_LAG_ALERT_MS:.0f}ms) "
                    #     f"via {_read_url_host(_url)} [{_via}]"
                    # )
                    pass
                except Exception:
                    pass

        _near_liq = False
        if _persist_rounds < _SENTINEL_PERSIST_MAX_ROUNDS:
            try:
                _p_tgts = get_nearest(asset, 500)
                if _p_tgts:
                    _p_posns = get_positions(asset)
                    for _p_b in _p_tgts:
                        _p_pos = _p_posns.get(_p_b)
                        if (_p_pos and _p_pos.liq_price > 0
                                and confirmed_price / _p_pos.liq_price < _SENTINEL_NEAR_LIQ_THRESHOLD):
                            _near_liq = True
                            break
            except Exception:
                pass

        if _near_liq:
            _persist_rounds += 1
            last_round_id = confirmed_round
            t_start = asyncio.get_event_loop().time()
            # FIX-SENTINEL-RECEIPT: hash относится к уже подтверждённому round'у —
            # следующие раунды ловим только getLogs-путём.
            _use_logs_fallback = True
            set_oracle_persisting(asset)   # block Compound fires until next round confirmed
            print(
                f"[SNIPER_FAST] sentinel_persist {asset} "
                f"oracle/liq={confirmed_price:.2f} round={confirmed_round} "
                f"persist={_persist_rounds}/{_SENTINEL_PERSIST_MAX_ROUNDS} → watching next round"
            )
            continue

        clear_oracle_persisting(asset)     # price stable — unblock Compound fires
        with _sentinel_lock:
            _active_sentinels.discard(asset)
        # FIX-READ-W3-SHARED: w3 общий (кэш на процесс) — НЕ disconnect'им.
        return

    clear_oracle_persisting(asset)         # sentinel timeout — unblock
    print(f"[SNIPER_FAST] sentinel_timeout {asset} — pending expires naturally")
    with _sentinel_lock:
        _active_sentinels.discard(asset)


# ── Morpho preconf fast lane (F4, пролив 30/31.08) ───────────────────────────

_MORPHO_ACTIVE = "morpho" in getattr(config, "SUPPORTED_PROTOCOLS", ["aave"])
_MORPHO_FAST_ENABLED = bool(getattr(config, "MORPHO_FAST_LANE_ENABLED", True))
_MORPHO_FAST_PARALLEL = int(getattr(config, "MORPHO_PARALLEL_CANDIDATES", 8))


async def _morpho_preconf_fire(assets, t_wake: float, account, contract_addr: str,
                               aggr) -> int:
    """Стрельба по Morpho прямо на preconf-событии, минуя sniper_loop.

    Триггер — `notify_oracle_event` из flashblocks_feed, т.е. AnswerUpdated, увиденный в
    ещё не запечатанном блоке (~2 с форы). Кандидаты берутся из ИЗОЛИРОВАННОГО
    `morpho_watchlist` — того самого, про который phase1 не знает.

    Проверка на трогание: HF считается по **preconf-цене** (`get_oracle_pending_price`),
    а не по той, что уже лежит в price_cache — иначе фора теряется ровно в этой точке.
    Дальше решение принимает обычный гейт: он пересчитает HF по оракулу самого рынка и
    подтвердит его ончейн (F1 — на preconf-состоянии). Вход в гейт параллельный (F3).

    Возвращает число файров. Критерий приёмки F4 — строки `[SNIPER_FAST] phase1_armed
    morpho …` в логе (за ночь 30/31.08 их было 0 из 303)."""
    from cache.price_cache import get_oracle_pending_price as _pending_p
    from core.adapters import registry as _adapters_m
    from workers.sniper_loop import (
        _morpho_candidates_for_asset, _morpho_loan_leg_count, _morpho_batch_lanes, _LOOP_YIELD,
    )

    _max_tx = aggr.max_tx_per_tick or MAX_TX_PER_TICK
    fired_total = 0
    for asset in assets:
        # preconf-цена приоритетна; фолбэк на обычную — если pending уже протух.
        price = _pending_p(asset) or get_oracle_price(asset) or get_price(asset) or 0.0
        if price <= 0:
            continue
        # HY (28.10): отбор ниже синхронный (~20 мс на 1150 позиций cbETH) — не начинать его в окне подписи
        await _hot_prep.yield_if_hot()
        # LOAN-LEG (2026-09-21): кандидаты по ОБЕИМ ногам. Пустой коллатеральный бакет
        # больше не повод пропустить актив: на рынке cbBTC/WETH тик по WETH поднимает
        # позицию именно долговой ногой, а `_mwl.get_positions("WETH")` про неё не знает.
        # Ровно здесь и терялась preconf-фора ~2с на тех рынках.
        # LY2 (30.10): отбор — в потоке, как LY в sniper_loop. 00:23:30 loop стоял 1.78 с (cpu 1.70 с) ровно здесь:
        # _morpho_loan_leg_candidates → compute_live_hf_morpho по всей книге долговой ноги.
        cands = (await asyncio.to_thread(_morpho_candidates_for_asset, asset, price)
                 if _LOOP_YIELD else _morpho_candidates_for_asset(asset, price))
        if not cands:
            continue
        print(f"[SNIPER_FAST] phase1_armed morpho {asset} candidates={len(cands)} "
              f"loan_leg={_morpho_loan_leg_count(asset, cands)} "
              f"preconf_price={price:.6f} elapsed={(time.time() - t_wake) * 1000:.0f}ms")
        fired = 0
        for off in range(0, len(cands), _MORPHO_FAST_PARALLEL):
            if fired >= _max_tx:
                break
            await _hot_prep.yield_if_hot()       # HY (28.10): подпись по transmit — loop отпускает GIL
            if _LOOP_YIELD:
                await asyncio.sleep(0)           # LY2: гейты пачки синхронны до первого await
            batch = cands[off:off + _MORPHO_FAST_PARALLEL]
            lanes = _morpho_batch_lanes(batch, fired)       # B6
            coros = [
                # coll_symbol — из самой позиции: для долговой ноги `asset` это символ
                # ЗАЙМА, а не коллатераля.
                _adapters_m.get_adapter_for(pos).try_execute(
                    borrower, pos,
                    getattr(pos, "collateral_symbol", "") or asset,
                    pos.debt_symbol, price, hf,
                    t_wake, account, contract_addr,
                    aggr.min_profit or MIN_PROFIT_USD,
                    aggr.drift_max or PRICE_DRIFT_MAX,
                    operator=lanes[i],
                )
                for i, (borrower, pos, hf) in enumerate(batch)
            ]
            for r in await asyncio.gather(*coros, return_exceptions=True):
                if r is True:
                    fired += 1
                elif isinstance(r, BaseException):
                    print(f"[SNIPER_FAST] morpho preconf error {asset}: {r}")
        if fired:
            print(f"[SNIPER_FAST] morpho preconf {asset} fired={fired}")
        fired_total += fired
    return fired_total


# ── Async pre-event fast lane (Phase 2) ──────────────────────────────────────

async def _run_pre_event_fast_lane(account, contract_addr: str) -> None:
    """Async PRE_EVENT fast lane — Phase 2.

    Фаза 0/1: sync thread + _oracle_poll_pool.submit().
    Фаза 2: async coroutine + asyncio.create_task().
    Фаза 4 (Этап 0.3): wait_for_oracle_event_aio — нативный asyncio.Event,
    взводится из любого треда через call_soon_threadsafe; to_thread-хоп убран.
    """
    from cache.price_cache import wait_for_oracle_event_aio as _wfoe_aio
    while not KILL_EVENT.is_set():
        try:
            oracle_assets = await _wfoe_aio(2.0)

            if not oracle_assets or account is None:
                continue
            if KILL_EVENT.is_set():
                break
            if time.time() < _ks.EXEC_PAUSED_UNTIL:
                continue

            t_wake = time.time()
            aggr = _get_aggr_profile()

            _p1_armed: list = []

            # ── F4 (пролив 30/31.08): morpho-ветка быстрого пути ────────────────────
            # phase1 ниже читает ОБЩИЙ Aave-индекс (get_nearest/get_positions) и требует
            # presign-кэш, который наполняет position_breakdown_worker — а он стартует
            # только внутри `if AAVE_ENABLED:` (main.py). Aave выключен с 12.08, значит
            # кэш пуст, а Morpho-заёмщики в общий индекс не кладутся вообще (Option B /
            # plan §Invariant #3 — своя изолированная morpho_watchlist). Итог за ночь:
            # 303 события oracle_preconf → 303 × `phase1 no_candidates`, то есть
            # единственный путь, который стреляет по preconf-событию за десятки мс, для
            # Morpho не был подключён НИКАК. Своя ветка на своём вотчлисте.
            if _MORPHO_FAST_ENABLED and _MORPHO_ACTIVE:
                # Своя обёртка, а не общий except ниже: сбой morpho-ветки не должен
                # уносить с собой phase1 остальных протоколов.
                try:
                    await _morpho_preconf_fire(oracle_assets, t_wake, account,
                                               contract_addr, aggr)
                except Exception as _mf_err:
                    print(f"[SNIPER_FAST] morpho preconf branch error: {_mf_err}")

            for asset in oracle_assets:
                if not is_oracle_pending(asset):
                    continue

                agg_addr = _get_aggregator_addr(asset)
                _is_lst = _is_lst_composite(asset)

                if not agg_addr:
                    # Fallback: no aggregator known — single-phase
                    _cex_p = get_price(asset)
                    if not _cex_p or _cex_p <= 0:
                        continue
                    from workers.sniper_gates import _try_execute_aio as _try_execute
                    # FIX-4.3 (C8): urgency-ранжирование — boundary первыми, зомби в хвост.
                    targets   = get_nearest(asset, 500, ref_price=_cex_p)
                    positions = get_positions(asset) if targets else {}
                    _fl_fired = 0
                    for borrower in targets:
                        if _fl_fired >= MAX_TX_PER_TICK:
                            break
                        pos = positions.get(borrower)
                        if not pos or pos.liq_price <= 0:
                            continue
                        if not _presign_cache.has_any(borrower) or is_executing(borrower):
                            continue
                        if not ((_cex_p / pos.liq_price) < HF_EXECUTION_THRESHOLD):
                            continue
                        hf = _cex_p / pos.liq_price
                        if await _try_execute(borrower, pos, asset, pos.debt_symbol, _cex_p,
                                              hf, t_wake, account, contract_addr,
                                              aggr.min_profit or MIN_PROFIT_USD,
                                              aggr.drift_max or PRICE_DRIFT_MAX):
                            _fl_fired += 1
                    print(f"[SNIPER_FAST] no_agg_fallback {asset} fired={_fl_fired}")
                    continue

                phase1_candidates: list[dict] = []
                _p1_max_tx = aggr.max_tx_per_tick or MAX_TX_PER_TICK

                _cex_p = get_price(asset) or 0.0
                if _cex_p > 0:
                    # 2000 matches scan_loop limit; 500 missed presigned positions ranked
                    # below stale-index zombies (attack_refresh updates pos.liq_price but
                    # not the liquidation_index until add_position() is called).
                    # FIX-4.3 (C8): ref_price → boundary первыми, зомби в хвост — cap
                    # _p1_max_tx больше не съедается зомби.
                    targets   = get_nearest(asset, 2000, ref_price=_cex_p)
                    positions = get_positions(asset) if targets else {}
                    for borrower in targets:
                        if len(phase1_candidates) >= _p1_max_tx:
                            break
                        pos = positions.get(borrower)
                        if not pos or pos.liq_price <= 0:
                            continue
                        if not _presign_cache.has_any(borrower) or is_executing(borrower):
                            continue
                        if not ((_cex_p / pos.liq_price) < HF_EXECUTION_THRESHOLD):
                            continue
                        phase1_candidates.append({
                            "borrower":    borrower,
                            "pos":         pos,
                            "coll_sym":    asset,
                            "debt_sym":    pos.debt_symbol,
                            "exec_price":  _cex_p,
                            "hf":          _cex_p / pos.liq_price,
                            "is_debt_side": False,
                        })

                _cex_debt_p = get_price(asset) or 0.0
                if _cex_debt_p > 0 and len(phase1_candidates) < _p1_max_tx:
                    debt_positions = get_positions_by_debt(asset)
                    for borrower, pos in debt_positions.items():
                        if len(phase1_candidates) >= _p1_max_tx:
                            break
                        if pos.debt_liq_price <= 0:
                            continue
                        if not (_cex_debt_p >= pos.debt_liq_price):
                            continue
                        if not _presign_cache.has_any(borrower) or is_executing(borrower):
                            continue
                        coll_sym = getattr(pos, "collateral_symbol", "") or ""
                        if not coll_sym:
                            continue
                        coll_p = get_price(coll_sym) or 0.0
                        if coll_p <= 0:
                            continue
                        phase1_candidates.append({
                            "borrower":    borrower,
                            "pos":         pos,
                            "coll_sym":    coll_sym,
                            "debt_sym":    asset,
                            "exec_price":  coll_p,
                            "hf":          compute_debt_hf(pos, _cex_debt_p),
                            "is_debt_side": True,
                        })

                _p1_armed.append((
                    asset, agg_addr, phase1_candidates, _is_lst,
                    (time.time() - t_wake) * 1000,
                    get_oracle_pending_keeper_hash(asset),  # keeper TX hash for receipt path
                ))

            # Batch-submit Phase 2 coroutines (asyncio.create_task вместо pool.submit)
            for _a, _agg, _cands, _lst, _el, _keeper_hash in _p1_armed:
                if not _cands:
                    # P1-4 (SENTINEL_LAG audit): fallback-пендинг без keeper hash —
                    # sentinel НЕ спавним. 72% таких пендингов — чужие фиды на shared
                    # forwarder (карта non-authoritative): sentinel поллил впустую 8s,
                    # выбивал arb1/Lava в cooldown и занимал dedup-слот, из-за чего
                    # РЕАЛЬНОЕ событие подтверждалось медленным getLogs-путём.
                    # Покрытие без sentinel: oracle_logs_loop (250ms) + force_fetch;
                    # настоящий TX придёт с hash → authoritative pending → спавн ниже.
                    if not _keeper_hash and is_oracle_pending_fallback(_a):
                        print(
                            f"[SNIPER_FAST] phase1 {_a} no_candidates elapsed={_el:.0f}ms "
                            f"→ fallback pending, sentinel skipped"
                        )
                        continue
                    with _sentinel_lock:
                        _already = _a in _active_sentinels
                        if not _already:
                            _active_sentinels.add(_a)
                    if _already:
                        print(f"[SNIPER_FAST] phase1 {_a} no_candidates elapsed={_el:.0f}ms → sentinel already running")
                        continue
                    print(
                        f"[SNIPER_FAST] phase1 {_a} no_candidates elapsed={_el:.0f}ms "
                        f"→ sentinel (lazy-init round) is_lst={_lst} "
                        f"receipt={'Y' if _keeper_hash else 'N'}"
                    )
                    # Фаза 2: asyncio.create_task вместо _oracle_poll_pool.submit
                    # FIX-SENTINEL-RECEIPT: keeper hash → receipt-путь (как poll_and_fire)
                    asyncio.create_task(
                        _oracle_poll_sentinel(_a, _agg, 0, _lst,
                                             account=account,
                                             contract_addr=contract_addr,
                                             aggr=aggr,
                                             t_wake=t_wake,
                                             keeper_tx_hash=_keeper_hash),
                        name=f"sentinel_{_a}",
                    )
                else:
                    print(
                        f"[SNIPER_FAST] phase1_armed {_a} candidates={len(_cands)} "
                        f"round=0 elapsed={_el:.0f}ms is_lst={_lst} → spawning poll"
                    )
                    asyncio.create_task(
                        _oracle_poll_and_fire(
                            _a, _agg, 0, _cands,
                            t_wake, account, contract_addr, aggr,
                            _lst,
                            keeper_tx_hash=_keeper_hash,
                        ),
                        name=f"poll_fire_{_a}",
                    )

        except Exception as _fl_err:
            print(f"[SNIPER_FAST] ERROR: {_fl_err}")


# ── oracle_logs_loop — async oracle confirmation (Phase 2) ───────────────────

async def oracle_logs_loop(account, contract_addr: str) -> None:
    """Async getLogs oracle confirmation — replaces oracle_tx_worker hot path.

    Polls eth_getLogs every ORACLE_TX_SCAN_SEC (250ms), scanning up to the current head
    with a small re-scan overlap. Calls set_onchain_round_seen() + update_oracle_price()
    + notify_update(). Runs in hot_main event loop (Phase 3) — no thread overhead, no GIL
    holding during IO.

    Two Base fixes, 2026-08-11 (Phase 6 подсессия 2/2):

    1. ADDRESSES. This loop filtered on the *proxy* addresses in CHAINLINK_FEEDS, with a
       comment claiming "some RPCs also index by proxy". They do not: AnswerUpdated is
       emitted by the aggregator. Measured on Base over a 1000-block window — proxy filter
       0 logs, aggregator filter 4 logs. This loop has therefore never confirmed a single
       oracle round; oracle_tx_worker (which resolves aggregators properly) was carrying
       the whole confirmation path alone. Now uses the shared resolver.

    2. BLOCK MARGIN. `toBlock = head - 4` was calibrated against arb1's CDN streaming
       soft blocks 3-4 ahead of committed state (~1s on Arbitrum). Base has no such CDN
       and 2s blocks, so the same margin meant confirming oracle rounds **8 seconds** late
       — four blocks of free head start handed to competitors on every update. Replaced
       with toBlock = head plus a 2-block re-scan overlap: a replica that has not indexed
       the head yet simply yields the log on a later poll instead of it being skipped
       forever, and (symbol, round_id) dedup makes the re-scan free of side effects.
    """
    from web3 import AsyncWeb3
    from config import ORACLE_TX_SCAN_SEC, LST_FEED_TO_ASSET
    from services.chainlink_aggregators import (
        get_aggregator_map as _get_agg_map,
        resolve_aggregators as _resolve_aggs,
    )

    _pool = _ORACLE_LOGS_URL_POOL
    _url_idx: int = 0
    _switched_at: float = time.time()
    from services.web3_factory import make_async_w3   # BR2b (F9): без повторов под WEB3_NO_RETRY
    w3 = make_async_w3(_pool[_url_idx])

    def _switch_to(idx: int, reason: str) -> "AsyncWeb3":
        nonlocal _url_idx, _switched_at
        _url_idx = idx
        _switched_at = time.time()
        print(f"[ORACLE_AIO] oracle_logs_loop → rotating to [{idx}] "
              f"{_read_url_host(_pool[idx])} ({_mask_urls(reason)[:120]})")
        return make_async_w3(_pool[idx])

    def _rotate_url(reason: str, err_text: str = "") -> "AsyncWeb3":
        # R2: текущий URL уходит в кулдаун по классу отказа, следующий берётся вне кулдауна.
        cd = _logs_cooldown_for(err_text or reason)
        _logs_url_cool_until[_pool[_url_idx]] = time.time() + cd
        _logs_url_err_count[_pool[_url_idx]] = _logs_url_err_count.get(_pool[_url_idx], 0) + 1
        nxt = _next_logs_idx(_pool, _url_idx, time.time())
        return _switch_to(nxt, f"{reason}; {_read_url_host(_pool[_url_idx])} cooldown {cd:.0f}s")

    # Aggregator → feed symbol map (shared resolver; see docstring fix #1).
    _agg_map: dict[str, str] = _get_agg_map() or await asyncio.to_thread(_resolve_aggs)
    feed_addresses_cs = [w3.to_checksum_address(a) for a in _agg_map.keys()]
    _agg_refresh_at: float = time.time()
    # R2: 27.09 луп стартовал в 10:14:50 с пустой картой, общий резолвер получил 7
    # агрегаторов уже в 10:15:20, а луп перечитал карту только в 10:20:00 (_AGG_REFRESH_SEC)
    # — 5 минут без oracle-логов после каждого рестарта. Пока карта пуста: общую карту
    # (без RPC) смотрим каждый тик, сами резолвим не чаще _AGG_RETRY_EMPTY_SEC.
    _AGG_RETRY_EMPTY_SEC = 30.0

    print(f"[ORACLE_AIO] oracle_logs_loop started — monitoring {len(feed_addresses_cs)} aggregators, "
          f"poll={ORACLE_TX_SCAN_SEC}s, pool={len(_pool)} URLs: "
          f"{' → '.join(_read_url_host(u) for u in _pool)}")

    last_block: int = 0
    from services import local_head as _local_head          # LH (02.11)
    try:
        from workers import oracle_tx_worker as _otx_merge     # OM (02.11): слияние поллеров
    except Exception:
        _otx_merge = None
    _lh_seen, _lh_at = 0, 0.0
    _LH_RESCAN_SEC = float(getattr(config, "ORACLE_LOGS_RESCAN_WINDOW_SEC", 0.8))
    _MAX_SCAN_RANGE = 500
    _AHEAD_RESET_BLOCKS = int(getattr(config, "ORACLE_LAST_BLOCK_AHEAD_RESET", 150))   # HJ: ≈30 с Base
    _consecutive_errors: int = 0
    # Re-scan overlap (see docstring fix #2): head-1 and head are re-queried on the next
    # poll so a replica lagging the head loses latency, never a round.
    _RESCAN_OVERLAP = 2
    _AGG_REFRESH_SEC = 300.0
    _seen_rounds: dict[tuple, float] = {}   # (symbol, round_id) → t_seen
    _SEEN_ROUND_TTL = 300.0

    def _round_is_new(sym: str, rid: int) -> bool:
        now = time.time()
        if len(_seen_rounds) > 2048:
            for k in [k for k, t in _seen_rounds.items() if now - t > _SEEN_ROUND_TTL]:
                _seen_rounds.pop(k, None)
        key = (sym, rid)
        if now - _seen_rounds.get(key, 0.0) < _SEEN_ROUND_TTL:
            return False
        _seen_rounds[key] = now
        return True

    while not KILL_EVENT.is_set():
        await asyncio.sleep(ORACLE_TX_SCAN_SEC)
        if KILL_EVENT.is_set():
            break
        # R2: на резерве — раз в _LOGS_HEAD_RETRY_SEC назад к первому остывшему URL пула.
        if _url_idx != 0 and time.time() - _switched_at >= _head_retry_sec(_pool[_url_idx]):
            _pref = _preferred_logs_idx(_pool, time.time())
            if _pref < _url_idx:
                try:
                    await w3.provider.disconnect()
                except Exception:
                    pass
                w3 = _switch_to(_pref, "возврат к голове пула")
            else:
                _switched_at = time.time()
        # LH (02.11): голова из потока newHeads — без eth_blockNumber на 4 Гц; getLogs только на новом
        # блоке и в окне перескана после него (реплика узла могла не успеть), а не на каждом опросе.
        _lh = _local_head.sealed_head("oracle_logs")
        if _lh:
            if _lh != _lh_seen:
                _lh_seen, _lh_at = _lh, time.monotonic()
            elif last_block >= _lh and time.monotonic() - _lh_at > _LH_RESCAN_SEC:
                continue
        try:
            if _lh:
                current_block = _lh
            else:
                current_block = await w3.eth.block_number
                _consecutive_errors = 0
        except Exception as _bn_err:
            _bn_str = str(_bn_err)
            _consecutive_errors += 1
            # R2: 401/402/403/429 — ротация сразу (было: только 429, иначе 3 ошибки подряд).
            if _logs_cooldown_for(_bn_str) > _LOGS_ERROR_COOLDOWN_SEC or _consecutive_errors >= 3:
                if _logs_cooldown_for(_bn_str) == _LOGS_LIMIT_COOLDOWN_SEC:
                    await asyncio.sleep(1.0)
                try:
                    await w3.provider.disconnect()
                except Exception:
                    pass
                w3 = _rotate_url(f"block_number err: {_bn_str[:60]}", _bn_str)
                _consecutive_errors = 0
            else:
                print(f"[ORACLE_AIO] block_number error: {_mask_urls(_bn_err)[:200]}")
            continue

        # Base: scan to the head itself, with a re-scan overlap instead of a blind
        # margin (docstring fix #2 — the Arbitrum `-4` cost 8s here).
        safe_to = current_block

        # HJ (13.11): last_block, взятый с ложной головы (чужая цепь в потоке), стоял впереди цепи —
        # цикл молча делал continue 40+ мин. Далеко впереди головы — сброс с громкой строкой.
        if last_block and last_block > safe_to + _AHEAD_RESET_BLOCKS:
            print(f"[ORACLE_AIO] ⚠️ HJ: last_block {last_block} впереди головы {safe_to} на "
                  f"{last_block - safe_to} блоков — сброс на голову")
            last_block = safe_to

        if last_block == 0:
            last_block = safe_to
            continue

        # A feed added later (or a resolution that failed at startup) must not stay
        # invisible for the process lifetime.
        if not feed_addresses_cs:
            _shared = _get_agg_map()
            if _shared:
                _agg_map = _shared
                feed_addresses_cs = [w3.to_checksum_address(a) for a in _agg_map.keys()]
                print(f"[ORACLE_AIO] oracle_logs_loop aggregator map → {len(feed_addresses_cs)} feeds (shared)")
        if (time.time() - _agg_refresh_at) > (_AGG_REFRESH_SEC if feed_addresses_cs
                                               else _AGG_RETRY_EMPTY_SEC):
            _agg_refresh_at = time.time()
            _new_map = await asyncio.to_thread(_resolve_aggs)
            if _new_map and len(_new_map) != len(_agg_map):
                _agg_map = _new_map
                feed_addresses_cs = [w3.to_checksum_address(a) for a in _agg_map.keys()]
                print(f"[ORACLE_AIO] oracle_logs_loop aggregator map → {len(feed_addresses_cs)} feeds")
        if not feed_addresses_cs:
            continue

        from_block = max(1, last_block + 1 - _RESCAN_OVERLAP)
        if from_block > safe_to:
            continue
        if safe_to - from_block > _MAX_SCAN_RANGE:
            from_block = safe_to - _MAX_SCAN_RANGE
        # OLR (13.11): окно под потолок узла (blastapi ≤10 блоков) — догон кусками, а не 400 и ротация по кругу
        safe_to = logs_range_to(_pool[_url_idx], from_block, safe_to)

        try:
            _t_gl = asyncio.get_event_loop().time()
            _addrs = feed_addresses_cs
            _extra = _otx_merge.merged_addresses() if _otx_merge else []
            if _extra:                                   # OM: один getLogs за оба поллера
                _addrs = list(dict.fromkeys(feed_addresses_cs + _extra))
            logs = await w3.eth.get_logs({
                "fromBlock": hex(from_block),
                "toBlock":   hex(safe_to),
                "address":   _addrs,
                "topics":    [[_ANSWER_UPDATED_TOPIC]],
            })
            last_block = safe_to
            if _extra:
                _otx_merge.deliver(logs, safe_to)         # OM: ORACLE_TX обработает своим обработчиком
            _consecutive_errors = 0     # успешный опрос закрывает серию отказов
            _progress.mark("oracle_logs")
            # FIX-READ-RPC-ROTATE: ротация по slow — коммит 2026-06-10 обещал
            # «на 429 или slow», но кода не было. Деградация без 429 (3s+ вместо
            # 250ms) держала loop на медленном URL бесконечно.
            _gl_ms = (asyncio.get_event_loop().time() - _t_gl) * 1000
            if _gl_ms > _READ_ROTATE_SLOW_MS:
                await w3.provider.disconnect()
                w3 = _rotate_url(f"slow get_logs {_gl_ms:.0f}ms", "slow")
        except Exception as _gl_err:
            # 2026-09-03: ротация была ТОЛЬКО на 429 — любой другой отказ печатался, и
            # цикл оставался на мёртвом URL НАВСЕГДА. На Virginia это выглядело как
            # `[ORACLE_AIO] get_logs error: 408 base.drpc.org` каждые ~7 с сутками: dRPC
            # стоял головой пула (индекс [0]) и отдавал 408 на КАЖДЫЙ запрос, то есть
            # подтверждение оракульных раундов на этом пути не работало вообще.
            # Замер с сервера 03.09: dRPC — 408 даже на eth_blockNumber, при живых
            # Tenderly (getLogs 33 мс) и base.org (34 мс).
            # Тот же класс ошибки, что чинил FIX-READ-RPC-ROTATE выше: обещанная в
            # комментарии ротация «на 429 или slow» существовала только для 429.
            _err_str = str(_gl_err)
            if _lh and _local_head.is_ahead_error(_err_str):
                # LH: узел ещё не видит голову, которую уже принёс поток — «рано», не сбой: без ротации.
                _local_head.note("oracle_logs:ahead")
                continue
            _rate_limited = "429" in _err_str or "Too Many" in _err_str
            _consecutive_errors += 1
            if _rate_limited:
                await asyncio.sleep(1.0)
            try:
                await w3.provider.disconnect()
            except Exception:
                pass
            w3 = _rotate_url("429 rate-limited" if _rate_limited
                             else f"error: {_err_str[:60]}", _err_str)
            # Весь пул обошли без успеха — это уже не «плохой узел», а общая деградация;
            # не крутим ротацию на полной скорости.
            if _consecutive_errors % len(_pool) == 0:
                print(f"[ORACLE_AIO] get_logs: весь пул ({len(_pool)} URL) "
                      f"отказал подряд {_consecutive_errors}× — пауза 2s "
                      f"(последняя ошибка: {_mask_urls(_err_str)[:80]})")
                await asyncio.sleep(2.0)
            continue

        for log in logs:
            try:
                topics = log.get("topics", [])
                if len(topics) < 3:
                    continue

                def _ti(t, signed=False):
                    v = int.from_bytes(t, "big") if isinstance(t, (bytes, bytearray)) else int(str(t), 16)
                    if signed and v >= (1 << 255):
                        v -= (1 << 256)
                    return v

                raw_price = _ti(topics[1], signed=True)
                round_id  = _ti(topics[2])
                addr_lower = (log.get("address") or "").lower()

                feed_sym = _agg_map.get(addr_lower)
                if not feed_sym or raw_price <= 0:
                    continue

                # The overlap re-scan re-delivers the previous poll's logs; skip them
                # before any side effect (set_onchain_round_seen resets freshness timers —
                # [[feedback-bug-stale-corr-timer-reset]] is the same class of bug).
                if not _round_is_new(feed_sym, round_id):
                    continue

                lst_composite = LST_FEED_TO_ASSET.get(feed_sym)
                if lst_composite:
                    ratio = raw_price / 1e18
                    _weth_p = get_oracle_price("WETH") or get_price("WETH") or 0.0
                    if ratio <= 0 or _weth_p <= 0:
                        continue
                    confirmed_price = ratio * _weth_p
                    set_onchain_round_seen(lst_composite, confirmed_price=confirmed_price)
                    if update_oracle_price(lst_composite, confirmed_price, round_id=round_id):
                        notify_update(lst_composite)
                else:
                    confirmed_price = raw_price / chainlink_scale(feed_sym)
                    if confirmed_price <= 0:
                        continue
                    set_onchain_round_seen(feed_sym, confirmed_price=confirmed_price)
                    # BUG-WS_LEAD_LST: sync composite LST ws_lead when WETH oracle confirms.
                    # FIX-WETH-LST-SYNC (2026-06-11): единый хелпер вместо копипасты,
                    # confirmed_price = ratio × on-chain WETH (см. price_cache).
                    if feed_sym == "WETH":
                        try:
                            confirm_weth_derived_round_seen(confirmed_price)
                        except Exception:
                            pass
                    if update_oracle_price(feed_sym, confirmed_price, round_id=round_id):
                        update_price(feed_sym, confirmed_price)
                        notify_update(feed_sym)

            except Exception as _log_err:
                print(f"[ORACLE_AIO] log processing error: {_log_err}")

    await w3.provider.disconnect()
    print("[ORACLE_AIO] oracle_logs_loop stopped")


# ── _scan_watchlist — inline HF check (Phase 2) ──────────────────────────────

async def _scan_watchlist(
    asset: str,
    oracle_price: float,
    account,
    contract_addr: str,
    max_fires: int = 3,
) -> int:
    """Inline HF check после oracle update — убирает hop event_bus→hf_worker.

    Вызывается из price_feed_loop() после получения нового oracle price via WS.
    _try_execute_aio() вызывается с await в event loop thread — gate chain in-memory без IO.

    Returns: количество запущенных TX.
    """
    from workers.sniper_gates import _try_execute_aio as _try_execute, _corr_ratio_hf

    targets = get_nearest(asset, 2000)
    positions = get_positions(asset)
    fired = 0
    t_wake = time.time()

    for borrower in targets:
        if fired >= max_fires:
            break
        pos = positions.get(borrower)
        if not pos or pos.liq_price <= 0:
            continue

        # Correlated pair: ratio-based HF check
        if is_correlated_debt_pair(asset, pos.debt_symbol):
            hf = _corr_ratio_hf(asset, pos.debt_symbol, pos, oracle=True)
            if hf is None or hf >= 1.0:
                continue
        else:
            hf = oracle_price / pos.liq_price
            if hf >= HF_EXECUTION_THRESHOLD:
                break  # sorted by liq_price desc — further positions even safer

        if pos.pre_computed_at == 0 or pos.pre_profit <= 0:
            continue  # breakdown not ready yet

        if is_executing(borrower):
            continue

        ok = await _try_execute(
            borrower, pos, asset, pos.debt_symbol, oracle_price, hf,
            t_wake, account, contract_addr, MIN_PROFIT_USD, PRICE_DRIFT_MAX,
        )
        if ok:
            fired += 1

    # Debt-side: positions where `asset` is debt and rising price crosses debt_liq_price.
    # Skips corr-pairs (handled by ratio gate) and unbroken-down positions.
    # Gate 10 + WS-ahead guard protect against WS-ahead oracle race.
    _debt_posns = get_positions_by_debt(asset)
    for _db, _dpos in _debt_posns.items():
        if fired >= max_fires:
            break
        if _dpos.debt_liq_price <= 0:
            continue
        _dcoll_sym = getattr(_dpos, "collateral_symbol", "") or ""
        if not _dcoll_sym:
            continue
        if is_correlated_debt_pair(_dcoll_sym, asset):
            continue
        if oracle_price < get_debt_trigger_price(_dpos):
            continue
        _dcoll_price = get_price(_dcoll_sym) or 0.0
        if _dcoll_price <= 0:
            continue
        if _dpos.pre_computed_at == 0 or _dpos.pre_profit <= 0:
            continue
        if is_executing(_db):
            continue
        _d_hf = compute_debt_hf(_dpos, oracle_price)
        ok = await _try_execute(
            _db, _dpos, _dcoll_sym, asset, _dcoll_price, _d_hf,
            t_wake, account, contract_addr, MIN_PROFIT_USD, PRICE_DRIFT_MAX,
            is_debt_side=True,
        )
        if ok:
            fired += 1

    return fired


# ── price_feed_loop — async WS oracle subscription (Phase 2) ─────────────────

async def price_feed_loop(account, contract_addr: str) -> None:
    """Async Chainlink WS subscription с inline HF check — Phase 2.

    Заменяет pipeline: price_worker → notify_update() → sniper_loop → gate chain.
    Новый путь: WS event → update_price() → _scan_watchlist() → _try_execute_aio().
    Ключевой выигрыш: нет thread hops, нет GIL-конкуренции во время gate chain.

    price_worker.py продолжает работать как fallback (HTTP polling + forwarder discovery).
    Оба пишут в price_cache идемпотентно (monotonic round_id guard в update_oracle_price).
    """
    from web3 import AsyncWeb3
    from web3.providers.persistent import WebSocketProvider
    from config import CHAINLINK_FEEDS

    # R4 (27.09): гейт был `if not WS_ORACLE: return` — пустой WS_ORACLE (Alchemy снят)
    # молча выключил бы WS-цены целиком. Гейт — по общему пулу ниже, как у price_worker.

    # Aggregator addresses (разрешены price_worker при старте)
    # Ждём заполнения _module_aggregators (max 30s)
    from workers.price_worker import _module_aggregators as _agg_map
    _wait_start = time.time()
    while not _agg_map and time.time() - _wait_start < 30:
        await asyncio.sleep(1.0)

    if _agg_map:
        agg_addresses = list(_agg_map.values())
        addr_to_sym = {v.lower(): k for k, v in _agg_map.items()}
    else:
        # Fallback: proxy addresses (less accurate but functional)
        agg_addresses = [AsyncWeb3.to_checksum_address(a) for a in CHAINLINK_FEEDS.values()]
        addr_to_sym = {a.lower(): sym for sym, a in CHAINLINK_FEEDS.items()}

    print(f"[ORACLE_AIO] price_feed_loop: subscribing to {len(agg_addresses)} aggregators via WS")

    # 2026-09-03: выбор эндпоинта отдан ОБЩЕМУ пулу (services/ws_endpoint_pool).
    # Прежний локальный список был правильным по составу, но состояние жило только
    # внутри этого цикла, и после успешной подписки индекс сбрасывался в 0 («back to
    # primary»). Когда Alchemy начал отвечать 429 на рукопожатии, это означало, что
    # КАЖДЫЙ реконнект снова начинался с мёртвого узла: ~3 минуты экспоненциального
    # бэкоффа вслепую (0.5→15 с, шесть отказов), потом переход на dRPC — и по кругу.
    # В логе Virginia это связка 20:24:51 → 20:27:34. Плюс морфо-WS-воркер параллельно
    # долбил тот же URL каждые 3 с, поддерживая лимит, в который мы упирались.
    # Теперь кулдаун общий: пока Alchemy остывает, его пропускают ОБА воркера.
    import services.ws_endpoint_pool as _wsp
    _ws_candidates = _wsp.candidates()
    if not _ws_candidates:
        print("[ORACLE_AIO] price_feed_loop: нет ни одного WSS-эндпоинта — выходим")
        return
    _reconnect_delay = 0.5

    while not KILL_EVENT.is_set():
        _ws_url = _wsp.pick(_ws_candidates)
        try:
            async with AsyncWeb3(WebSocketProvider(_ws_url)) as w3:
                await w3.eth.subscribe("logs", {
                    "address": agg_addresses,
                    "topics":  [_ANSWER_UPDATED_TOPIC],
                })
                print(f"[ORACLE_AIO] price_feed_loop: WS subscribed via "
                      f"{_wsp.label(_ws_url)}")
                _wsp.mark_ok(_ws_url)
                _reconnect_delay = 0.5

                async for message in w3.socket.process_subscriptions():
                    if KILL_EVENT.is_set():
                        break

                    result = message.get("result", {}) if isinstance(message, dict) else {}
                    topics = result.get("topics", [])
                    if len(topics) < 3:
                        continue

                    addr_lower = (result.get("address") or "").lower()
                    symbol = addr_to_sym.get(addr_lower)
                    if not symbol:
                        continue

                    def _ti(t, signed=False):
                        v = int.from_bytes(t, "big") if isinstance(t, (bytes, bytearray)) else int(str(t), 16)
                        if signed and v >= (1 << 255):
                            v -= (1 << 256)
                        return v

                    raw_val  = _ti(topics[1], signed=True)
                    round_id = _ti(topics[2])

                    if raw_val <= 0:
                        continue

                    from config import LST_FEED_TO_ASSET as _LST_MAP, LST_ASSET_TO_RATIO_FEED as _LST_ART
                    lst_composite = _LST_MAP.get(symbol)

                    if lst_composite:
                        # LST ratio feed: USD = ratio × WETH
                        ratio = raw_val / 1e18
                        _weth_p = get_oracle_price("WETH") or get_price("WETH") or 0.0
                        if ratio <= 0 or _weth_p <= 0:
                            continue
                        oracle_price = ratio * _weth_p
                        target_sym = lst_composite
                    elif symbol.endswith("_ETH"):
                        # Skip bare ratio feeds — handled as composite above
                        continue
                    else:
                        oracle_price = raw_val / chainlink_scale(symbol)
                        target_sym = symbol

                    if oracle_price <= 0:
                        continue

                    # Update caches
                    changed = update_oracle_price(target_sym, oracle_price, round_id=round_id)
                    update_price(target_sym, oracle_price)

                    if not changed:
                        continue  # stale round — skip downstream processing

                    # Inline HF scan — replaces notify_update() → sniper_loop hop
                    fired = await _scan_watchlist(target_sym, oracle_price, account, contract_addr)
                    if fired:
                        print(f"[ORACLE_AIO] price_feed_loop: {target_sym} oracle={oracle_price:.4f} → fired={fired}")
                    else:
                        # Также будим main loop для полного candidate scoring
                        notify_update(target_sym)

        except Exception as _ws_err:
            # Переключение больше не ждёт, пока бэкофф доползёт до 15 с (шесть отказов
            # = ~3 минуты слепоты на КАЖДОМ реконнекте). Отказ рукопожатия сразу уводит
            # эндпоинт в кулдаун, и `pick()` на следующей итерации отдаёт следующий.
            _cd = _wsp.mark_fail(_ws_url, _ws_err)
            _next = _wsp.pick(_ws_candidates)
            _host = _wsp.label(_ws_url)
            if _next != _ws_url:
                print(f"[ORACLE_AIO] price_feed_loop: {_host} → кулдаун {_cd:.0f}s "
                      f"({_mask_urls(_ws_err)[:70]}) — переключаюсь на {_wsp.label(_next)}")
                _reconnect_delay = 0.5
            else:
                print(f"[ORACLE_AIO] price_feed_loop WS error: {_mask_urls(_ws_err)[:90]} — "
                      f"reconnecting in {_reconnect_delay:.1f}s")
            await asyncio.sleep(_reconnect_delay)
            _reconnect_delay = min(_reconnect_delay * 2, 15.0)

    print("[ORACLE_AIO] price_feed_loop stopped")


# ── Arbitrum sequencer feed (retired on Base) ────────────────────────────────
# `sequencer_feed_loop()` lived here: an aiohttp WS client for Arbitrum's raw Nitro
# `/feed` stream. Base has no such protocol (docs/PUBLIC_MEMPOOL_HYPOTHESIS_2026-08-11.md
# — its mempool is sequencer-private, same as Arbitrum's, so there is nothing to stream).
# Retired with services/sequencer_feed.py in Phase 6 подсессия 2/2; the Base analogue is
# services/flashblocks_feed.py, which polls the ~200ms preconfirmed block over HTTP.

# ── Sync compatibility (Фаза 0/1 backward compat, не используется в Phase 2) ─

def _fetch_oracle_committed_log(w3, agg_addr, scan_from, is_lst=False):
    """Sync fallback для backward compatibility (используется в sniper_oracle cold path).
    v2.18: -2 → -4 (CDN 3-4 blocks ahead of committed state).
    """
    try:
        curr     = w3.eth.block_number
        to_block = curr - 4
        if scan_from == 0:
            return None, None, max(1, curr - 4)
        if to_block < scan_from:
            return None, None, scan_from
        from web3 import Web3 as _W3
        logs = w3.eth.get_logs({
            "address":   _W3.to_checksum_address(agg_addr),
            "topics":    [_ANSWER_UPDATED_TOPIC],
            "fromBlock": hex(scan_from),
            "toBlock":   hex(to_block),
        })
        new_scan_from = to_block + 1
        if not logs:
            return None, None, new_scan_from
        log    = logs[-1]
        topics = log.get("topics", [])
        if len(topics) < 3:
            return None, None, new_scan_from
        def _ti(t, signed=False):
            v = int.from_bytes(t, "big") if isinstance(t, (bytes, bytearray)) else int(str(t), 16)
            if signed and v >= (1 << 255):
                v -= (1 << 256)
            return v
        raw_price = _ti(topics[1], signed=True)
        round_id  = _ti(topics[2])
        if round_id <= 0 or raw_price <= 0:
            return None, None, new_scan_from
        value = raw_price / 1e18 if is_lst else raw_price / chainlink_scale(agg_addr)
        return round_id, value, new_scan_from
    except Exception:
        return None, None, scan_from
