import asyncio
import time
import threading

from config import CHAINLINK_FEEDS, STABLECOINS as _CFG_STABLECOINS
from cache.boundary_stats import bump as _bstats_bump

# ── Thread-safe price cache ──────────────────────────────────────────────────
_lock = threading.Lock()

# Initialised from config so it always matches the tracked feed list
price_cache: dict[str, float] = {symbol: 0.0 for symbol in CHAINLINK_FEEDS}

# Oracle-only price cache — updated exclusively by price_worker (Chainlink).
# CEX prices (Binance) never write here (except cbETH, historically — no Chainlink feed on
# Arbitrum. ⚠️ Base DOES have one, see workers/cex_price_worker.py warning, 2026-08-05 —
# this exception may no longer be needed, not changed in this session).
# Used as oracle gate: tx fires only when oracle_price < liq_price.
# B9: excludes *_ETH ratio feed names (wstETH_ETH etc.) — those keys are never queried.
# Composite LST names (wstETH/rETH/weETH) are added explicitly since price_worker writes them.
_ORACLE_CACHE_SYMBOLS = (
    [s for s in CHAINLINK_FEEDS if not s.endswith("_ETH")]
    + ["wstETH", "rETH", "weETH"]
)
oracle_price_cache: dict[str, float] = {s: 0.0 for s in _ORACLE_CACHE_SYMBOLS}

# Timestamp of last VALUE CHANGE in oracle_price_cache (not every write).
# Used by sniper_loop fresh oracle guard to detect Alchemy-ahead-of-sequencer window.
_oracle_updated_ts: dict[str, float] = {s: 0.0 for s in _ORACLE_CACHE_SYMBOLS}

# FIX-2026-05-14-P3: timestamp of last on-chain Chainlink round we *observed*
# (oracle_tx_worker calls set_onchain_round_seen() each time it processes a new
# AnswerUpdated log via eth_getLogs poll). Comparing this to _oracle_updated_ts
# tells us how far ahead the WS feed is of on-chain confirmation — the metric
# behind the dynamic oracle gate margin in sniper_loop.
_onchain_round_seen_ts: dict[str, float] = {s: 0.0 for s in _ORACLE_CACHE_SYMBOLS}

# BUG-83-FOLLOWUP-1 (2026-05-16): per-asset highest Chainlink roundId we have
# pushed into oracle_price_cache. Used by update_oracle_price() to reject writes
# carrying a smaller round_id — closes the HTTP-poll-rolls-back-WS-update race.
_oracle_round_id: dict[str, int] = {s: 0 for s in _ORACLE_CACHE_SYMBOLS}

# FIX-ROUND-NS (2026-06-11, аудит WS_LEAD_LST stuck): callers передают roundId из
# ДВУХ несовместимых пространств — HTTP latestRoundData на PROXY возвращает
# phase<<64 | aggRound (≈3.7e19), а WS/getLogs/sentinel decode'ят aggregator round
# из топика AnswerUpdated (≈1e5). Первый же HTTP-poll/force_fetch записывал
# proxy-round → ВСЕ последующие WS/getLogs/sentinel записи отвергались навсегда
# (доказано логом 16:07:15: force_fetch WBTC round=36893488147419219624 = phase2|116392,
# следом [ORACLE_TX] WBTC round=116393 молча отвергнут; кэш протух на 0.17%).
# Нормализуем к aggregator-пространству маской. Откат раундов после маски возможен
# только при апгрейде агрегатора (phase bump → раунды начинаются заново) — большой
# разрыв назад принимаем как reset; настоящие stale-записи отстают на единицы раундов.
_AGG_ROUND_MASK = (1 << 64) - 1
_ROUND_RESET_GAP = 10_000
# FIX-STALE-RPC (2026-07-19): reset-эскейп (откат ≥ _ROUND_RESET_GAP) принимается только
# при свежем on-chain updatedAt. Инцидент 2026-07-18 17:27: замороженная реплика Alchemy
# вернула latestRoundData 17-дневной давности (round 175835, WETH $1581.85 от 07-01);
# разрыв 11 490 ≥ 10 000 прошёл как «апгрейд агрегатора» → фантомный краш −14% → 2 реверта.
# Настоящий phase bump всегда приходит со свежим раундом, поэтому 1ч запаса достаточно.
_ROUND_RESET_MAX_AGE_SEC = 3600.0

# Gate 12b (2026-05-28): oracle price confirmed by oracle_tx_worker HTTP poll.
# Captures oracle_price_cache value at the moment set_onchain_round_seen() fires.
# Used to detect the "ws_lead=0ms but round unconfirmed" race: WS delivers round N+1
# immediately after oracle_tx_worker confirmed round N → ws_lead ≈ 0ms but new price
# is not yet on-chain (incident: 0x00F5 WETH/USDC, inclusion=-507ms, 2026-05-28).
_last_http_confirmed_price: dict[str, float] = {s: 0.0 for s in _ORACLE_CACHE_SYMBOLS}


# P1-2 (2026-08-21): ЛИВНЕСС источника цены, отдельно от «цена изменилась».
# `_oracle_updated_ts` бампается только при СМЕНЕ значения — по нему нельзя отличить тихий
# рынок от мёртвого фида. Здесь штампуется КАЖДАЯ выборка, даже если число то же самое:
# так «источник жив» и «цена стоит» становятся разными вопросами. Нужно для Morpho-гейта,
# где `price_is_fresh` до этого проверял только «цена есть и правдоподобна», и замершая на
# 47 минут цена cbXRP (тонкий пул, 48% отказов RPC) проходила его как свежая.
_price_sample_ts: dict[str, float] = {}


def update_price(asset: str, price: float):
    with _lock:
        price_cache[asset] = price
        _price_sample_ts[asset] = time.time()
    _bstats_bump("price_write")


def get_price_sample_age_sec(asset: str) -> float | None:
    """Секунды с последней ВЫБОРКИ цены (не с последнего изменения). None — ни одной."""
    with _lock:
        ts = _price_sample_ts.get(asset, 0.0)
    return (time.time() - ts) if ts > 0 else None


# BUG-LUSD fix: stablecoins with no active Chainlink feed on Arbitrum.
# LUSD: legacy stablecoin, borrowingEnabled=False, no active price feed in price_worker.
# Without a fallback, get_price("LUSD") returns None → profit_simulator can't compute
# debt_token_price → 196 pool_too_shallow skips per session (pure noise, no real losses
# since LUSD is also in SWAP_OOG_SKIP_DEBT_SYMBOLS — execution always skipped anyway).
# FRAX: similar situation, thin legacy market.
#
# D4 (2026-08-14): сюда же добавлены config.STABLECOINS. Ни один из них не имеет
# записи в CHAINLINK_FEEDS на Base (движок и так считает их $1 через
# config.STABLECOINS), поэтому get_price("USDC") возвращал None — а
# morpho_hf_worker честно шлёт notify_update("USDC") по стейбл-коллатералю, и
# sniper_loop глушит такой тик на `if not price or price <= 0: continue`. Тик
# уходил в никуда. Сейчас крупных стейбл-коллатеральных рынков на Base нет, но
# это тихая дыра: рынок появится — файра не будет, и в логах не будет причины.
_STATIC_PRICE_FALLBACK: dict[str, float] = (
    {"LUSD": 1.0, "FRAX": 1.0} | {s: 1.0 for s in _CFG_STABLECOINS}
)


def get_price(asset: str) -> float | None:
    with _lock:
        v = price_cache.get(asset)
    # `not v` (а не `v is not None`): для стейблов из CHAINLINK_FEEDS-инициализации
    # в кэше может лежать нулевой плейсхолдер — он ничем не лучше отсутствия записи,
    # и потребитель всё равно отбрасывает такой тик по `price <= 0`.
    if v:
        return v
    fb = _STATIC_PRICE_FALLBACK.get(asset)
    return fb if fb is not None else v


# WARM P1 #17: CEX liveness timestamps. price_cache itself carries NO timestamp, and it is
# written by BOTH cex_price_worker (Binance) and price_worker (Chainlink), so "last write to
# price_cache" can't tell whether the CEX feed is alive. cex_price_worker stamps this on every
# accepted tick (BEFORE the rate-limit filter, so a quiet market doesn't look stale). Used by
# gmx_pyth_signal_detector to skip computing a CEX-vs-oracle delta on a frozen CEX price.
_cex_seen_ts: dict[str, float] = {}
_cex_seen_lock = threading.Lock()


def mark_cex_seen(asset: str) -> None:
    """Record wall-clock time of the latest CEX tick for `asset` (liveness, WARM P1 #17)."""
    with _cex_seen_lock:
        _cex_seen_ts[asset] = time.time()


def get_cex_age_ms(asset: str) -> float | None:
    """ms since the last CEX tick for `asset`; None if no CEX price seen yet (WARM P1 #17)."""
    with _cex_seen_lock:
        ts = _cex_seen_ts.get(asset, 0.0)
    return (time.time() - ts) * 1000.0 if ts > 0 else None


def update_oracle_price(
    asset: str,
    price: float,
    round_id: int | None = None,
    updated_at: float | None = None,
) -> bool:
    """Update oracle-only price cache. Called exclusively by price_worker.

    BUG-83-FOLLOWUP-1 (2026-05-16): monotonic guard via round_id.
    HTTP poll and force_fetch can return a roundId older than the latest WS update
    (Alchemy WS observes new round ~200-700ms ahead of the HTTP endpoint catching
    up via its propagation chain). Without the guard, the cache flips from new→old
    every ~30-300s when HTTP poll fires — re-opening the BUG-83-A blind window.

    round_id=None preserves legacy behavior (always-overwrite) — used by composite
    LST recomputes (wstETH/rETH/weETH) which derive from WETH×ratio and don't have
    their own Chainlink round.

    updated_at — on-chain updatedAt раунда (unix sec), если у вызывающего он есть
    (HTTP latestRoundData / force_fetch). Требуется ТОЛЬКО для принятия reset-эскейпа
    (FIX-STALE-RPC): без свежего updated_at большой откат round_id отвергается.

    Returns True if cache was updated, False if rejected as stale.
    """
    with _lock:
        if round_id is not None:
            # FIX-ROUND-NS: привести proxy-roundId (phase<<64|round) к aggregator-round.
            round_id &= _AGG_ROUND_MASK
            last = _oracle_round_id.get(asset, 0)
            if last and round_id <= last:
                if (last - round_id) < _ROUND_RESET_GAP:
                    # Stale write — newer round already observed; ignore.
                    return False
                # FIX-STALE-RPC (2026-07-19): откат ≥ _ROUND_RESET_GAP = «апгрейд
                # агрегатора» ТОЛЬКО при доказанной свежести раунда. Замороженная
                # RPC-реплика (инцидент 2026-07-18) отдаёт древний round без шанса
                # предъявить свежий updatedAt — отвергаем.
                if updated_at is None or (time.time() - updated_at) > _ROUND_RESET_MAX_AGE_SEC:
                    return False
            _oracle_round_id[asset] = round_id
        else:
            # BUG-IMPL-5: calldata decode path (round_id=None). Set a non-zero
            # sentinel so the monotonic guard is armed for the ~12s window before
            # Alchemy WS delivers the real round_id. Sentinel=1 is smaller than
            # any real Chainlink round_id (~3.6e19) so the first WS write wins.
            # Without this, _oracle_round_id[asset]=0 → "if 0 and X<0" is always
            # False → HTTP adaptive poll could overwrite the fresh calldata price.
            if _oracle_round_id.get(asset, 0) == 0:
                _oracle_round_id[asset] = 1
            # LST dedup: wstETH/rETH/weETH compute from WETH×ratio and have no own
            # round_id. Both WETH-triggered and ratio-triggered paths call this within
            # the same WETH tick. If the computed price is unchanged, skip downstream
            # notify to prevent duplicate HF batches flooding decision_worker queue.
            if oracle_price_cache.get(asset, 0.0) == price:
                return False
        if oracle_price_cache.get(asset, 0.0) != price:
            _oracle_updated_ts[asset] = time.time()
        oracle_price_cache[asset] = price
    _bstats_bump("oracle_price_write")
    return True


def get_oracle_price(asset: str) -> float | None:
    """Return latest Chainlink oracle price, or None if not yet received."""
    with _lock:
        v = oracle_price_cache.get(asset, 0.0)
        return v if v > 0 else None


def get_oracle_update_age_ms(asset: str) -> float | None:
    """Returns ms since oracle_price_cache last changed for asset, or None if never set."""
    with _lock:
        ts = _oracle_updated_ts.get(asset, 0.0)
        return (time.time() - ts) * 1000 if ts > 0 else None


def set_onchain_round_seen(asset: str, ts: float | None = None,
                           confirmed_price: float | None = None) -> None:
    """Record the wall-clock time at which oracle_tx_worker observed a new on-chain
    Chainlink round for `asset`. Used by `get_ws_lead_ms` to estimate how far the
    WS price feed has run ahead of on-chain confirmation.

    confirmed_price: the genuinely on-chain price for this round, taken from the
    confirming source itself (getLogs AnswerUpdated event, or HTTP latestRoundData
    read). ALL confirmation callers MUST pass it.

    BUG-GATE12B-POISON (2026-05-29): previously this snapshotted the confirmed price
    by reading oracle_price_cache.get(asset). That cache is ALSO written by the
    pre-confirmation path (Arbitrum: sequencer_feed calldata; Base since 2026-08-11:
    services/flashblocks_feed.py) with the *pending* (not-yet-sealed) price ~2s before
    the block seals. So the "confirmed"
    snapshot captured the pending price → _last_http_confirmed_price == oracle_p →
    Gate 12b condition (_last_confirmed_p > _oracle_p) became False → the inclusion<0
    guard silently disabled. Incident 0x40D2 WETH/USDC: our tx reverted in block
    467824328 (fired before on-chain oracle) while competitor liquidated in 467824330.
    Fix: store the explicit confirmed_price, decoupled from the pending-write cache.

    WARM P1 #6 (2026-05-29, defense-in-depth): the legacy oracle_price_cache-read
    fallback is REMOVED. All callers now pass confirmed_price explicitly, so the
    fallback only ever fired when a caller passed None/0 — which snapshotted the
    pending price (the exact poisoning BUG-GATE12B-POISON closed). A None/0
    confirmed_price now leaves _last_http_confirmed_price untouched (no-op), so
    Gate 12b stays in its safe default instead of being poisoned."""
    if ts is None:
        ts = time.time()
    with _lock:
        if asset in _onchain_round_seen_ts or asset in oracle_price_cache:
            _onchain_round_seen_ts[asset] = ts
            # Gate 12b: record only the explicit on-chain confirmed_price. No
            # cache-read fallback (poisoning-prone — see docstring). None/0 → no-op.
            if confirmed_price is not None and confirmed_price > 0:
                _last_http_confirmed_price[asset] = confirmed_price


def get_last_http_confirmed_oracle_price(asset: str) -> float:
    """Return the oracle price that oracle_tx_worker last confirmed via HTTP poll.
    Zero if never confirmed. Used by Gate 12b in sniper_loop."""
    with _lock:
        return _last_http_confirmed_price.get(asset, 0.0)


# ── FIX-SVR-APPLY: ПРИМЕНЁННАЯ AaveOracle-цена для DualAggregator-фидов ───────
# AaveOracle.getAssetPrice(asset) = ровно то, что Aave читает при liquidationCall,
# ВКЛЮЧАЯ SVR apply-задержку (DualAggregator отдаёт primary-раунд Aave-прокси
# только через cutoffTime=30s). Общий store: пишут два источника —
# svr_apply_scheduler (predictive, в apply-блок) и sniper_gates async-fetch
# (fallback). Читает Gate 12s. См. docs/2026-06-12_SVR_DUAL_AGGREGATOR_MECHANICS.md.
_applied_oracle_price: dict[str, tuple[float, float]] = {}   # asset → (price, ts)
_applied_oracle_lock = threading.Lock()


def set_applied_oracle_price(asset: str, price: float) -> None:
    """Записать применённую AaveOracle-цену (ground truth для Gate 12s)."""
    if price <= 0:
        return
    with _applied_oracle_lock:
        _applied_oracle_price[asset] = (price, time.time())


def get_applied_oracle_price(asset: str, max_age_s: float = 1.0) -> float | None:
    """Применённая цена, если замер свежий (< max_age_s); иначе None."""
    with _applied_oracle_lock:
        entry = _applied_oracle_price.get(asset)
    if entry is None or (time.time() - entry[1]) > max_age_s:
        return None
    return entry[0]


# ── FIX-A (2026-06-14, кейс WBTC svr_applied_unknown) ────────────────────────
# Applied-цена — STEP-функция: меняется только в apply-событиях, которые
# svr_apply_scheduler детектит и пишет в store. До фикса Gate 12s читал store с
# TTL=1s → почти всё время между апплаями возвращался None (svr_applied_unknown),
# хотя on-chain applied-цена была известна и статична. Теперь Gate 12s доверяет
# store как долгоживущему значению, ПОКА:
#   (1) svr_apply_scheduler жив (heartbeat свежий) — поддерживает store warm-поллом;
#   (2) актив НЕ в окне неопределённости apply (apply_ts прошёл, новая цена ещё
#       не подтверждена) — там applied-цена честно неизвестна → блок.
# См. docs/fixesfromdashboard/2026-06-14_CASE_WBTC_GATE12s_svr_applied_unknown.md.
_applied_sched_heartbeat: float = 0.0
_applied_uncertain: dict[str, float] = {}   # asset → ts когда помечен uncertain


def set_applied_scheduler_heartbeat() -> None:
    """svr_apply_scheduler зовёт каждый виток — доказательство, что store жив."""
    global _applied_sched_heartbeat
    with _applied_oracle_lock:
        _applied_sched_heartbeat = time.time()


def applied_scheduler_alive(max_age_s: float) -> bool:
    """True если scheduler стучал не позже max_age_s назад."""
    with _applied_oracle_lock:
        hb = _applied_sched_heartbeat
    return hb > 0 and (time.time() - hb) <= max_age_s


def mark_applied_uncertain(asset: str) -> None:
    """apply_ts прошёл, новая применённая цена ещё не подтверждена → applied
    неизвестна для этого актива (Gate 12s блокирует консервативно)."""
    with _applied_oracle_lock:
        _applied_uncertain[asset] = time.time()


def clear_applied_uncertain(asset: str) -> None:
    """apply подтверждён (или pending истёк) → окно неопределённости закрыто."""
    with _applied_oracle_lock:
        _applied_uncertain.pop(asset, None)


def is_applied_uncertain(asset: str) -> bool:
    with _applied_oracle_lock:
        return asset in _applied_uncertain


# ── FIX-SVR-APPLY-WINDOW (2026-07-27) ────────────────────────────────────────
# Момент применения SVR-раунда детерминирован: первый блок с
# ts > event_block_ts + cutoffTime. svr_apply_scheduler публикует сюда окно
# (apply_ts + цена раунда, который вот-вот применится), а Gate 12s использует его,
# чтобы разрешить выстрел в узком окне ПОСЛЕ apply_ts, пока наше собственное
# чтение getAssetPrice ещё не подтвердило смену. Именно в этом зазоре конкуренты
# забирали позиции: замер 2026-07-26 — 9 реальных проигрышей за 30 дней, окно у
# всех ≈1 блок (250 мс). Пишет только scheduler; читает только gate.
_apply_window: dict[str, tuple[float, float, int]] = {}   # asset → (apply_ts, round_price, round_id)


def set_apply_window(asset: str, apply_ts: float, round_price: float, round_id: int = 0) -> None:
    """Зарегистрировать предсказанное окно применения раунда для актива."""
    with _applied_oracle_lock:
        _apply_window[asset] = (float(apply_ts), float(round_price or 0.0), int(round_id or 0))


def clear_apply_window(asset: str) -> None:
    """apply подтверждён / pending истёк → окна больше нет."""
    with _applied_oracle_lock:
        _apply_window.pop(asset, None)


def get_apply_window(asset: str) -> tuple[float, float, int] | None:
    """(apply_ts, цена раунда, round_id) или None, если окна нет."""
    with _applied_oracle_lock:
        return _apply_window.get(asset)


## ── BR12 (BR0 §5.10, F13): кэш цены ВПЕРЕДИ оракула рынка ────────────────────
# oracle_price_cache для Dual-актива пишется по квитанции transmit (sentinel/preconf), а
# оракул Morpho отдаёт новую цену только после cutoff/разлока — 07.10 02:01:05→02:01:19.
# Скан в этом окне якорил запись парой (HF по СТАРОЙ цене, НОВАЯ цена) → модель «уже
# учла» движение раунда, и следующий раунд выкинул 0xB2D08067 ($5.7k) из выстрела.
# Отметка: раунд актива передан, но ещё не применён. Ставят preconf-фид и scheduler
# (AnswerUpdated), снимает scheduler на APPLIED этого раунда; страховка — срок жизни.
_svr_ahead: dict[str, tuple[int, float]] = {}   # asset → (round_id, ts отметки)


def mark_svr_ahead(asset: str, round_id: int) -> None:
    """Раунд `round_id` передан (transmit), в оракуле рынка ещё прошлая цена."""
    if not asset:
        return
    rid = int(round_id or 0)
    with _applied_oracle_lock:
        cur = _svr_ahead.get(asset)
        if cur is None or rid >= cur[0]:
            _svr_ahead[asset] = (rid, time.time())


def clear_svr_ahead(asset: str, round_id: int = 0) -> None:
    """Раунд применён. round_id=0 — снять безусловно; иначе только отметку не новее него
    (запоздалый APPLIED прошлого раунда не снимает отметку следующего)."""
    with _applied_oracle_lock:
        cur = _svr_ahead.get(asset)
        if cur is not None and (not round_id or cur[0] <= int(round_id)):
            _svr_ahead.pop(asset, None)


def svr_ahead(asset: str, max_age_s: float = 120.0, now: float | None = None) -> int | None:
    """round_id непримененного раунда или None. Старше max_age_s — считаем применённым
    (scheduler мог пропустить apply; к тому времени кэш и оракул снова совпадают)."""
    with _applied_oracle_lock:
        cur = _svr_ahead.get(asset)
    if cur is None or ((now or time.time()) - cur[1]) > max_age_s:
        return None
    return cur[0]


def svr_apply_pending(asset: str, now: float | None = None) -> tuple[float, float, int] | None:
    """H2-1: окно применения ЕЩЁ НЕ ОТКРЫТО → (apply_ts, round_price, round_id).

    None означает одно из двух и для гейта это одно и то же «можно судить обычным
    путём»: окна нет вовсе (никакой transmit не летит) либо apply_ts уже прошёл
    (цена применена или применяется прямо сейчас).

    Разбор 2026-09-15: между transmit'ом и применением проходит cutoff = 10 с
    (замер: AnswerUpdated в блоке 51347148 ts=1789483643 → цена оракула Morpho
    сменилась ровно в 51347154 ts=1789483655, SecondaryRoundIdUpdated не было
    вообще). Всё это время позиция здорова для ВСЕХ, включая нас: выстрел в этом
    окне — гарантированный `position is healthy`, а не лотерейный билет."""
    w = get_apply_window(asset)
    if not w:
        return None
    return w if (now or time.time()) < w[0] else None


# ── H2-3 (разбор 2026-09-15): досрочный разлок и ставка транзакции, его оплатившей ──
# Когда цена появляется ВНУТРИ чужой транзакции (Atlas `SecondaryRoundIdUpdated`), наша
# посылка держится на её месте в блоке. Секвенсер Base сортирует внутри батча по убыванию
# priority fee, поэтому ставка ВЫШЕ означает позицию ВПЕРЕДИ разлока — то есть
# гарантированный `position is healthy`. Замер 15.09, блок 51346909, батч [180..207]:
#     idx 180  наша       0.050000 gwei  → 1-я в батче → revert
#     idx 182  Atlas      0.009666 gwei  → 3-я         → разлок + 4 × Liquidate
# Здесь лежит ставка разлочившей транзакции (scheduler снимает её вне горячего пути,
# один eth_getTransactionByHash на разлок, а они ~9% раундов), чтобы гейт мог встать
# ПОЗАДИ неё осознанно, а не случайно.
_svr_unlock: dict[str, tuple[float, int]] = {}   # asset → (ts разлока, tip транзакции wei)


def mark_svr_unlock(asset: str, ts: float, tip_wei: int = 0) -> None:
    with _applied_oracle_lock:
        _svr_unlock[asset] = (float(ts), int(tip_wei or 0))


def get_svr_unlock(asset: str) -> tuple[float, int] | None:
    """(ts последнего досрочного разлока, tip оплатившей его tx в wei) или None."""
    with _applied_oracle_lock:
        return _svr_unlock.get(asset)


# ── BR19b (разбор 13.10): разлок Atlas, увиденный во ФЛЕШБЛОКЕ ─────────────────────
# 13.10 00:51:27.415 лента увидела транзакцию Atlas (разлок cbXRP + 15 ликвидаций), бэкранер
# 0xb0E7 забрал остаток через 365 мс, а scheduler узнал о разлоке по запечатанному блоку
# через 2.4 с — всё это время гейт держал цели как «SVR цена не применена». Здесь — факт
# разлока в preconf: блок, в котором он лёг, и множитель цены раунда к применённой (на него
# confirm@latest, ещё не видящий разлока, двигает HF; 0.0 — множитель неизвестен).
# Транзакция разлока уже стоит во флешблоке — встать ВПЕРЕДИ неё нельзя, поэтому ставка
# здесь гоночная, а не «зависимая» (см. morpho_gate._tip_mode).
_svr_unlock_landed: dict[str, tuple[float, int, float]] = {}   # asset → (ts, блок, множитель)


def mark_svr_unlock_landed(asset: str, block: int, price_mult: float = 0.0,
                           ts: float | None = None) -> None:
    with _applied_oracle_lock:
        _svr_unlock_landed[asset] = (float(ts if ts is not None else time.time()),
                                     int(block or 0), float(price_mult or 0.0))


def get_svr_unlock_landed(asset: str, max_age_s: float,
                          now: float | None = None) -> tuple[float, int, float] | None:
    """(ts, блок разлока, множитель цены) разлока, увиденного во флешблоке не старше
    max_age_s, или None."""
    with _applied_oracle_lock:
        e = _svr_unlock_landed.get(asset)
    if e is None or ((now or time.time()) - e[0]) > max_age_s:
        return None
    return e


def get_ws_lead_ms(asset: str) -> float | None:
    """Return the positive ms by which the latest WS oracle update for `asset`
    leads the most recently observed on-chain round.

    Positive value = WS already saw a fresh price that on-chain hasn't yet caught
    up to (the lag window where Aave still reads the OLD price and reverts
    `not_liquidatable`). None when either signal hasn't been seeded yet — caller
    should fall back to the static base margin in that case.

    Note: oracle_tx_worker polls every ORACLE_TX_SCAN_SEC seconds, so the
    on-chain timestamp can lag actual block inclusion by up to that interval.
    The returned value is therefore an *upper bound* on real lead; that bias is
    acceptable for the gate (it can only over-protect, never under-protect)."""
    with _lock:
        t_ws    = _oracle_updated_ts.get(asset, 0.0)
        t_chain = _onchain_round_seen_ts.get(asset, 0.0)
    if t_ws <= 0 or t_chain <= 0:
        return None
    return max(0.0, (t_ws - t_chain) * 1000.0)


# ── FIX-WETH-LST-SYNC (2026-06-11, аудит WS_LEAD_LST stuck) ──────────────────
# Composite LST (wstETH/rETH/weETH) = ratio × WETH: их _oracle_updated_ts бампается
# при каждом изменении WETH-производной цены, а _onchain_round_seen_ts обязан
# синкаться при КАЖДОМ подтверждении WETH-раунда — иначе ws_lead растёт и gate 16
# блокирует LST-fires (пролив 06-05: 57,688 скипов, ~$115k). До фикса синк жил
# копипастой только в 2 из 6 WETH-confirm путей (oracle_tx_worker getLogs и
# oracle_logs_loop); sentinel/_oracle_poll_and_fire/HTTP-poll/force_fetch не синкали,
# а HTTP-poll WETH-ветка сама создавала ложный lead (пересчёт composite без синка).
# Единая точка: вызывать из всех путей, подтверждающих WETH-раунд on-chain.
_LST_COMPOSITE_SYMBOLS: tuple[str, ...] = ("wstETH", "rETH", "weETH")
# price_worker регистрирует getter своих ratio-глобалов (wstETH_ETH и т.д.) —
# прямой импорт отсюда невозможен (price_worker импортирует price_cache).
_lst_ratio_getter = None


def register_lst_ratio_getter(fn) -> None:
    """price_worker отдаёт callable(symbol)->float (LST/ETH ratio, 0.0 если нет)."""
    global _lst_ratio_getter
    _lst_ratio_getter = fn


def confirm_weth_derived_round_seen(confirmed_weth_price: float,
                                    ts: float | None = None) -> None:
    """Синк round_seen для всех WETH-производных composite LST при подтверждении
    WETH-раунда on-chain. confirmed_weth_price — цена из подтверждающего источника
    (getLogs AnswerUpdated / receipt / latestRoundData), НЕ из pending-кэша.

    FIX-WSL-CONFIRMED-WETH (P2): confirmed_price для LST = ratio × confirmed WETH
    (ratio on-chain-стабилен, меняется ~раз в сутки) — а не текущий composite из
    кэша, который мог быть посчитан по pending WETH (загрязнение Gate 12b)."""
    if not confirmed_weth_price or confirmed_weth_price <= 0:
        return
    getter = _lst_ratio_getter
    for _sym in _LST_COMPOSITE_SYMBOLS:
        _ratio = 0.0
        if getter is not None:
            try:
                _ratio = getter(_sym) or 0.0
            except Exception:
                _ratio = 0.0
        if _ratio > 0:
            _confirmed = _ratio * confirmed_weth_price
        else:
            # Фолбэк (ratio ещё не засеян): прежнее поведение — текущий composite.
            _confirmed = get_oracle_price(_sym) or 0.0
        if _confirmed > 0:
            set_onchain_round_seen(_sym, ts, confirmed_price=_confirmed)
            # Будим phase1/main loop сразу — иначе composite-позиции ждут следующего
            # WS-тика (~0.05–1s), чтобы увидеть ws_lead=0.
            notify_update(_sym)


# ── Sequencer feed oracle pending flag ───────────────────────────────────────
# set_oracle_pending(asset) → called by flashblocks_feed when a Chainlink AnswerUpdated
# is seen in a preconfirmed (not yet sealed) Base block.
# is_oracle_pending(asset) → checked by sniper_loop as presign signal.
# FIX-PROLIV-DIAG (2026-05-23): TTL 2.0 → 10.0s. Phase 2 fast lane таймаутится через
# _ORACLE_POLL_TIMEOUT_S = 8s; ORACLE_PENDING_TTL должен жить дольше чтобы main loop
# не стрелял в момент когда Phase 2 ещё опрашивает (PASS_RISKY blocked by is_oracle_pending).
# Если round действительно не пришёл за 10s — feed снимет pending через clear_oracle_pending
# в Phase 2 sentinel или через естественный expire.
# BUG-6-FIX (2026-05-25): 10→15s — ARB oracle lag наблюдался до 9618ms (близко к 10s TTL).
# Slow assets (ARB, LINK, AAVE) могут иметь Chainlink confirmation > 10s при нагрузке.
# 15s даёт margin без влияния на latency (sentinel очищается при реальном Oracle update).
# 2026-05-25: 15→20s — в логах ARB sentinel_confirmed lag=14599ms (буквально в 0.4s от TTL).
# 20s даёт 5s margin. Нет latency downside: sentinel сам вызывает clear_oracle_pending()
# при реальном подтверждении; 20s TTL применяется только если sentinel тайм-аутится.
ORACLE_PENDING_TTL = 20.0
_oracle_pending: dict[str, float] = {}
# WARM P1 #11: optional per-entry TTL override. Default (no entry) = ORACLE_PENDING_TTL.
# A non-authoritative fallback marking (Arbitrum sequencer_feed shared-forwarder, unknown
# digest; no Base equivalent — flashblocks_feed reads the aggregator's own log, so every
# Base marking is authoritative)
# passes a SHORT ttl so a possibly-wrong-symbol pending self-expires (~8s) instead of
# blocking/speculating for the full 20s. A later authoritative set (ttl=None) resets it.
_oracle_pending_ttl: dict[str, float] = {}
# P1-4 (2026-06-11, SENTINEL_LAG audit): источник пендинга. fallback=True — пендинг
# поставлен по non-authoritative карте forwarder→symbol (shared forwarder, чужой фид
# в 72% случаев). Fast lane НЕ спавнит sentinel для таких — они дали 1464 sentinel
# таймаутов/сутки и выбивали RPC-пул в cooldown (429/slow → Tenderly).
_oracle_pending_fallback: set[str] = set()
_oracle_pending_lock = threading.Lock()


def set_oracle_pending(asset: str, ttl: float | None = None, fallback: bool = False) -> None:
    """Mark asset oracle as pending update. Called by flashblocks_feed_worker.
    ttl: optional per-entry lifetime (WARM P1 #11). None → default ORACLE_PENDING_TTL
    (and clears any prior custom TTL, so an authoritative mark overrides a fallback one).
    fallback: True — non-authoritative source (P1-4); authoritative set clears the flag."""
    with _oracle_pending_lock:
        _oracle_pending[asset] = time.time()
        if ttl is not None:
            _oracle_pending_ttl[asset] = ttl
        else:
            _oracle_pending_ttl.pop(asset, None)
        if fallback:
            _oracle_pending_fallback.add(asset)
        else:
            _oracle_pending_fallback.discard(asset)


def is_oracle_pending(asset: str) -> bool:
    """Return True if a Chainlink oracle TX for asset was seen in sequencer feed within its TTL."""
    with _oracle_pending_lock:
        ts = _oracle_pending.get(asset, 0.0)
        ttl = _oracle_pending_ttl.get(asset, ORACLE_PENDING_TTL)
        return (time.time() - ts) < ttl


def is_oracle_pending_fallback(asset: str) -> bool:
    """True если текущий пендинг поставлен fallback-путём (non-authoritative, P1-4)."""
    with _oracle_pending_lock:
        return asset in _oracle_pending_fallback


def clear_oracle_pending(asset: str) -> None:
    """Clear oracle pending flag early — called by Phase 2 sentinel after on-chain confirmation.
    Allows main loop to fire without PASS_RISKY block on the next price update."""
    with _oracle_pending_lock:
        _oracle_pending.pop(asset, None)
        _oracle_pending_ttl.pop(asset, None)   # WARM P1 #11
        _oracle_pending_fallback.discard(asset)
    clear_oracle_pending_keeper_hash(asset)


# ── Oracle persist flag ───────────────────────────────────────────────────────
# sentinel_persist: oracle round confirmed, near-liq positions exist, waiting for
# the NEXT round to confirm price stability. Compound fires are blocked during this
# window because Comet's own oracle (which can differ from Chainlink by 1-2%) may
# not yet have updated — leading to our model HF<1 while Comet.isLiquidatable=False.
# Expires automatically (TTL) if sentinel exits without clearing (e.g. timeout).
# 2026-06-28: WBTC $59,293 (Chainlink round 125770) vs Comet $60,014 (+1.2%) —
# Comet's WBTC feed is a composite (WBTC/BTC × BTC/USD), not raw Chainlink WBTC/USD.
_ORACLE_PERSIST_TTL = 65.0   # covers max 3 × ~12s Chainlink rounds + margin
_oracle_persisting: dict[str, float] = {}   # asset → expires_at
_oracle_persisting_lock = threading.Lock()


def set_oracle_persisting(asset: str) -> None:
    """Mark asset as in sentinel_persist state. Called at each persist tick."""
    with _oracle_persisting_lock:
        _oracle_persisting[asset] = time.time() + _ORACLE_PERSIST_TTL


def clear_oracle_persisting(asset: str) -> None:
    """Clear persist state. Called when sentinel exits persist (price stable or timeout)."""
    with _oracle_persisting_lock:
        _oracle_persisting.pop(asset, None)


def is_oracle_persisting(asset: str) -> bool:
    """True while sentinel is watching for the next oracle round after price confirmation."""
    with _oracle_persisting_lock:
        expires = _oracle_persisting.get(asset)
        return expires is not None and time.time() < expires


# ── Keeper TX hash from sequencer feed (receipt-based oracle confirmation) ───
# When the preconf feed sees a Chainlink AnswerUpdated it stores that tx hash here.
# _oracle_poll_and_fire uses it to poll eth_getTransactionReceipt instead of
# eth_getLogs(toBlock=curr-4) — receipt != None is a provably-correct committed proof,
# no CDN offset heuristic needed.  TTL is implicitly bounded by ORACLE_PENDING_TTL (20s).
_oracle_pending_keeper_hash: dict[str, str] = {}
_oracle_pending_hash_lock = threading.Lock()


def set_oracle_pending_keeper_hash(asset: str, tx_hash: str) -> None:
    """Store keeper TX hash alongside set_oracle_pending(). tx_hash = '0x...'."""
    with _oracle_pending_hash_lock:
        _oracle_pending_keeper_hash[asset] = tx_hash


def get_oracle_pending_keeper_hash(asset: str) -> str | None:
    """Return keeper TX hash for asset, or None if not stored."""
    with _oracle_pending_hash_lock:
        return _oracle_pending_keeper_hash.get(asset)


def clear_oracle_pending_keeper_hash(asset: str) -> None:
    """Clear keeper TX hash after oracle is confirmed (called by clear_oracle_pending)."""
    with _oracle_pending_hash_lock:
        _oracle_pending_keeper_hash.pop(asset, None)


# ── Pending oracle price (decoded from feed calldata) ────────────────────────
# The preconf feed stores the incoming oracle price here (Arbitrum: decoded from OCR2
# transmit() calldata; Base: read straight off the aggregator's AnswerUpdated log in a
# flashblock — no decoding, no guessing). sniper_loop reads it before PRE_EVENT_FIRE to
# detect upward oracle moves: if the pending price > liq_price the position will
# be SAFER after the oracle update, so firing would produce not_liquidatable revert.
# TTL=5.0s: oracle keeper TX lands in 1-3 blocks (~250-750ms); 5s gives margin
# for slow blocks without letting a stale price interfere with the next oracle round.
_ORACLE_PENDING_PRICE_TTL = 5.0
_oracle_pending_price: dict[str, tuple[float, float]] = {}
# B1 (разбор пролива 2026-08-28): последний ПРИНЯТЫЙ round по активу. Без него preconf-фид
# перезаписывал pending-цену БОЛЕЕ СТАРЫМ раундом — в логах 28.08 буквально:
#   16:33:24 oracle_preconf cbBTC price=77843.68 round=87528 blk=50572729
#   16:34:12 oracle_preconf cbBTC price=77701.39 round=87527 blk=50572669   ← старше
#   16:34:24 oracle_preconf cbBTC price=77707.44 round=87529 blk=50572759
# Класс тот же, что BUG-DUP-WBTC ([[feedback-price-cache-round-id-guard]]) и фантомный
# краш от stale RPC: цена, на которой строится PRE_EVENT depth-guard, ехала назад во
# времени. Гейт монотонности здесь, а не у вызывающего: источников pending-цены больше
# одного, а инвариант один.
_oracle_pending_round: dict[str, int] = {}
_oracle_pending_stale_drops: dict[str, int] = {}
_oracle_pending_price_lock = threading.Lock()


def set_oracle_pending_price(asset: str, price: float, round_id: int | None = None) -> None:
    """Store the incoming oracle price seen by the preconf feed (flashblocks_feed).

    `round_id` (когда источник его знает — у AnswerUpdated он в topics[2]) включает гейт
    монотонности: раунд строго новее последнего принятого, иначе запись отбрасывается.
    Без round_id поведение прежнее (последняя запись побеждает) — чтобы не сломать
    источники, у которых раунда нет."""
    if price <= 0:
        return
    with _oracle_pending_price_lock:
        if round_id is not None:
            last = _oracle_pending_round.get(asset, 0)
            if last and int(round_id) <= last:
                _oracle_pending_stale_drops[asset] = (
                    _oracle_pending_stale_drops.get(asset, 0) + 1)
                return
            _oracle_pending_round[asset] = int(round_id)
        _oracle_pending_price[asset] = (price, time.time())


def get_oracle_pending_stale_drops() -> dict[str, int]:
    """Сколько pending-записей отброшено как «раунд старее принятого» (телеметрия B1)."""
    with _oracle_pending_price_lock:
        return dict(_oracle_pending_stale_drops)


def get_oracle_pending_price(asset: str) -> float | None:
    """Return the decoded pending oracle price if fresh (< _ORACLE_PENDING_PRICE_TTL), else None."""
    with _oracle_pending_price_lock:
        entry = _oracle_pending_price.get(asset)
    if entry is None:
        return None
    price, ts = entry
    if time.time() - ts > _ORACLE_PENDING_PRICE_TTL:
        return None
    return price


def get_oracle_pending_at(asset: str) -> float | None:
    """G3: когда preconf-фид записал текущую pending-цену (unix epoch), или None.

    Это единственная честная точка отсчёта латентности файра: момент, в который новая
    цена стала ВИДНА движку. Прежний `[LATENCY]` считал от t_wake — а t_wake ставился
    один раз на весь тик sniper_loop, до обхода активов."""
    with _oracle_pending_price_lock:
        entry = _oracle_pending_price.get(asset)
    if entry is None:
        return None
    _price, ts = entry
    if time.time() - ts > _ORACLE_PENDING_PRICE_TTL:
        return None
    return ts


def clear_oracle_pending_price(asset: str) -> None:
    """FIX-REVERTED-TRANSMIT (2026-06-12): keeper transmit ревертнулся on-chain
    (receipt status=0) — декодированная из его calldata цена фантомна, гасим её,
    чтобы PRE_EVENT depth-guard не строился на нелёгшем раунде (кейс 0x4B98 20:41:
    второй пресайн-фаер ушёл после уже известного status=0)."""
    with _oracle_pending_price_lock:
        _oracle_pending_price.pop(asset, None)


# ── Oracle keeper TX fast lane event ─────────────────────────────────────────
# Separate from notify_update() — exclusively for the PRE_EVENT fast lane thread
# in sniper_loop. When the preconf feed sees a Chainlink oracle update it calls
# notify_oracle_event(); the fast lane wakes immediately and scans candidates for
# that asset, bypassing the main sniper loop's full candidate scoring loop.
# Reduces PRE_EVENT latency from ~400ms to <100ms.
_oracle_fast_event = threading.Event()
# P2 #19 (2026-05-30): set, not list — if the PRE_EVENT fast-lane consumer ever stalls/dies,
# an unbounded list would grow one entry per keeper-TX notification; a set is naturally
# deduplicated and bounded by the number of tracked assets (the consumer already dedups anyway).
_oracle_fast_assets: set[str] = set()
_oracle_fast_lock = threading.Lock()


def notify_oracle_event(asset: str) -> None:
    """Signal that a Chainlink keeper TX was seen for `asset`. Wakes PRE_EVENT fast lane."""
    with _oracle_fast_lock:
        _oracle_fast_assets.add(asset)
    _oracle_fast_event.set()
    _wake_hot_loop(_oracle_fast_event_aio)


def wait_for_oracle_event(timeout: float = 1.0) -> list[str]:
    """Block until oracle keeper TX signal. Returns deduplicated list of asset symbols."""
    _oracle_fast_event.wait(timeout)
    _oracle_fast_event.clear()
    with _oracle_fast_lock:
        assets = list(_oracle_fast_assets)
        _oracle_fast_assets.clear()
    return assets


# ── Async wakeup bridge (Этап 0.3, 2026-06-12) ───────────────────────────────
# _scan_loop и _run_pre_event_fast_lane ждали threading.Event через
# asyncio.to_thread() — каждый тик занимал поток default executor и проходил
# через GIL дважды (туда и обратно). Нативные asyncio.Event'ы, созданные в hot
# event loop и взводимые из любых тредов через call_soon_threadsafe, убирают
# оба тред-хопа. threading.Event'ы и sync-ожидатели сохранены как есть —
# писатели взводят обе стороны.
_hot_loop_ref: "asyncio.AbstractEventLoop | None" = None
_price_event_aio: "asyncio.Event | None" = None
_oracle_fast_event_aio: "asyncio.Event | None" = None


def register_hot_loop(loop: "asyncio.AbstractEventLoop") -> None:
    """Вызывается ОДИН раз из hot_main() при старте hot event loop."""
    global _hot_loop_ref, _price_event_aio, _oracle_fast_event_aio
    _hot_loop_ref = loop
    _price_event_aio = asyncio.Event()
    _oracle_fast_event_aio = asyncio.Event()


def _wake_hot_loop(ev: "asyncio.Event | None") -> None:
    """Взвести asyncio.Event hot loop'а из любого треда (включая сам loop)."""
    loop = _hot_loop_ref
    if loop is None or ev is None or ev.is_set():
        # is_set() из чужого треда — лишь подсказка для дедупа шторма Binance;
        # гонка безопасна (худший случай — лишний call_soon_threadsafe).
        return
    try:
        loop.call_soon_threadsafe(ev.set)
    except RuntimeError:
        pass  # loop закрыт (shutdown)


async def wait_for_update_aio(timeout: float = 1.0) -> list[str]:
    """Async-версия wait_for_update для _scan_loop — без to_thread."""
    ev = _price_event_aio
    if ev is None:
        return await asyncio.to_thread(wait_for_update, timeout)  # мост не зарегистрирован
    try:
        await asyncio.wait_for(ev.wait(), timeout)
    except asyncio.TimeoutError:
        pass
    ev.clear()
    with _update_lock:
        assets = list(_updated_assets)
        _updated_assets.clear()
    return assets


async def wait_for_oracle_event_aio(timeout: float = 1.0) -> list[str]:
    """Async-версия wait_for_oracle_event для PRE_EVENT fast lane — без to_thread."""
    ev = _oracle_fast_event_aio
    if ev is None:
        return await asyncio.to_thread(wait_for_oracle_event, timeout)
    try:
        await asyncio.wait_for(ev.wait(), timeout)
    except asyncio.TimeoutError:
        pass
    ev.clear()
    with _oracle_fast_lock:
        assets = list(_oracle_fast_assets)
        _oracle_fast_assets.clear()
    return assets


# ── Sniper notification (bypass event_bus) ───────────────────────────────────
# Sniper loop calls wait_for_update() — blocks until price_worker/cex_price_worker
# calls notify_update(). Zero Queue overhead, zero context switch overhead.

_price_event = threading.Event()
# P2 #19: set, not list — mirrors _attack_refresh_pending. A stalled/dead sniper consumer
# would otherwise grow this list unboundedly (one entry per price tick). Order is not used by
# the consumer (it scores candidates by score, not by asset arrival order); dedup is desirable.
_updated_assets: set[str] = set()
_update_lock = threading.Lock()


def notify_update(asset: str):
    """Called by price_worker/cex_price_worker after update_price()."""
    with _update_lock:
        _updated_assets.add(asset)
    _price_event.set()
    _wake_hot_loop(_price_event_aio)
    _bstats_bump("notify_update")
    _notify_attack_refresh(asset)


def wait_for_update(timeout: float = 1.0) -> list[str]:
    """Block until price update. Returns deduplicated list of updated asset symbols."""
    _price_event.wait(timeout)
    _price_event.clear()
    with _update_lock:
        assets = list(_updated_assets)
        _updated_assets.clear()
    return assets


# ── Attack refresh notification (separate from sniper_loop channel) ──────────
# Separate event so attack_window_refresh_worker doesn't race with sniper_loop
# for the same _price_event / _updated_assets list.
# Uses a set to deduplicate Binance-tick storms: if WETH fires 100×/s, we
# accumulate 1 "WETH" entry, not 100 — the worker's per-asset cooldown handles rate.

_attack_refresh_event = threading.Event()
_attack_refresh_pending: set[str] = set()
_attack_refresh_lock = threading.Lock()


def _notify_attack_refresh(asset: str) -> None:
    with _attack_refresh_lock:
        _attack_refresh_pending.add(asset)
    _attack_refresh_event.set()


def notify_attack_refresh(asset: str) -> None:
    """Публичный pre-warm только attack_window_refresh_worker'а (БЕЗ пробуждения
    scan_loop на fire). FIX-B: svr_apply_scheduler зовёт перед apply_ts, чтобы
    liq_price/presign были свежими ровно к моменту применения цены."""
    _notify_attack_refresh(asset)


def wait_for_attack_refresh(timeout: float = 60.0) -> list[str]:
    """Block until any price update. Returns deduplicated list of updated assets.
    Returns empty list on timeout (caller should do fallback full scan)."""
    _attack_refresh_event.wait(timeout)
    _attack_refresh_event.clear()
    with _attack_refresh_lock:
        assets = list(_attack_refresh_pending)
        _attack_refresh_pending.clear()
    return assets
