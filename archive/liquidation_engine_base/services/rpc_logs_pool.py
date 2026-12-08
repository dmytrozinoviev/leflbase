"""
RPC Logs Pool — thread-safe provider pool dedicated to eth_getLogs workers.

Provider roles (LOGS POOL — ONLY eth_getLogs, Base, live-tested 2026-08-11/12 —
Phase 6.5 RPC map, replaces the stale Arbitrum-era 2026-06-03 roster):
  Workers: aave_event_listener, aave_state_listener, oracle_tx_worker
  Providers, ranked by verified getLogs range ceiling:
    Tenderly[1, 500k] → Lava[2, 100k] → AllThatNode[3, 100k, reused v3 key] →
    base.org[4, 10k] → dRPC[5, 10k] → Ankr[6, 10k, reused v3 key] →
    Tatum[7, 10k, reused v3 key — logs-only, eth_call blocked on free plan] →
    Infura[8, 10k, reused v3 key, slow p50~1.3s] → BlockPI[9, 5k, keyed] →
    GetBlock[10, ~1-9.9k unconfirmed exact] → Zan[11, ~1-9.9k, slow] →
    Thirdweb[12 fallback, 1k]
  Alchemy (500k, paid) exists but is deliberately NOT in this pool — scoped to
  RPC_RECEIPT/WS_ORACLE/preconf only (user decision 2026-08-11), not general
  logs rotation.

Why separate from cold_pool (multicall/eth_call):
  - Providers can be strong at one and weak at the other (e.g. publicnode:
    fastest raw latency for eth_call, but getLogs needs a paid archive token —
    confirmed 2026-08-11, so it lives in cold_pool only, not here)
  - getLogs workers не burst при старте (нет 16k borrower queue)
  - Независимые слоты → нет cross-contamination getLogs vs multicall

Excluded here (confirmed getLogs range too small or broken, 2026-08-11):
  publicnode (needs paid archive token), blastapi (10 blocks), 1rpc (50 blocks) —
  all three still live in rpc_cold_pool for eth_call, just not here.

─────────────────────────────────────────────────────────────────────────────
FEATURES (2026-04-10):

1. PRIORITY LANES — two separate rate-limit budgets:
     HIGH (4 req/s): oracle_tx_worker, aave_event_listener
       → feeds positions_queue → decision_worker → sniper — never blocked by background workers
     LOW  (2 req/s): aave_state_listener
       → background/analytics — separate budget, can wait

2. RPC SCORING — score-based provider selection instead of round-robin:
     score = 0.6×success_rate + 0.4×latency_score
     Untested providers start at 0.5 (neutral). Best scorer wins on each call.

3. ADAPTIVE RANGE — get_logs_adaptive() halves block range on size/timeout errors:
     413 / "too heavy" / timeout → halve toBlock → retry on SAME provider (up to max_halves)
     429 / auth errors           → raise immediately → caller rotates provider

Usage:
    from services.rpc_logs_pool import (
        get_logs_w3, on_logs_429,
        acquire_logs_slot_high,   # HIGH-priority workers
        acquire_logs_slot_low,    # LOW-priority workers
        get_logs_adaptive,        # adaptive-range getLogs call
    )

    # Pattern:
    acquire_logs_slot_high()   # rate gate
    try:
        logs, scanned_to = get_logs_adaptive(w3, filter_params)
        last_block = scanned_to
    except Exception as e:
        if on_logs_429(e):
            w3 = get_logs_w3()
─────────────────────────────────────────────────────────────────────────────
"""

import threading
import time as _time

from web3 import Web3

from services.url_mask import mask_urls as _mask_urls  # R7: ключи провайдеров не в лог
import config
from services import rpc_tiers as _tiers  # KT (02.11): ключи — только запас

_lock = threading.Lock()

# ── Provider-selection rate limiter ───────────────────────────────────────────
# Called only at startup and on error rotation — not on every getLogs request.
_rate_lock    = threading.Lock()
_last_call_ts: float = 0.0
_MIN_CALL_INTERVAL: float = 1.0 / 3.0   # 333ms → 3 selection/s

# ── Priority slot rate limiters ────────────────────────────────────────────────
# HIGH: oracle_tx_worker, aave_event_listener → critical path
#   Their actual poll rate: 5–30s each → actual load ≈ 0.07–0.2 req/s.
#   Cap at 4 req/s (250ms) gives burst headroom while protecting free RPCs.
#
# LOW: aave_state_listener → background/analytics
#   Cap at 2 req/s (500ms). Separate budget → HIGH never blocked by LOW.
#
# Total provider load: max 6 req/s (both bursting simultaneously — pathological case).
# Normal operation: ≪1 req/s combined.

_hp_slot_lock = threading.Lock()
_last_hp_ts:   float = 0.0
_HP_SLOT_INTERVAL: float = 1.0 / 4.0   # 250ms → 4 req/s HIGH-priority cap

_lp_slot_lock = threading.Lock()
_last_lp_ts:   float = 0.0
_LP_SLOT_INTERVAL: float = 1.0 / 2.0   # 500ms → 2 req/s LOW-priority cap

# ── Provider registry ──────────────────────────────────────────────────────────

COOLDOWN_SEC: int = 60

# Auth failure cooldown: 401 means API key expired/revoked — not a transient error.
# 1800s (30 min) prevents hammering a dead key every 60s (symmetric with rpc_cold_pool).
_AUTH_COOLDOWN_SEC: int = 1800

# base.org's public CDN uses a sliding window > 60s — give it 120s to fully recover.
_EXTENDED_COOLDOWN: dict = {"base.org": 120}


class _Provider:
    __slots__ = (
        "name", "url", "w3", "errors", "cooldown_until",
        "total_errors", "total_requests", "total_ok", "total_latency_sec",
    )

    def __init__(self, name: str, url: str):
        self.name              = name
        self.url               = url
        self.w3                = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 15}))
        self.errors            = 0
        self.cooldown_until    = 0.0
        self.total_errors      = 0
        self.total_requests    = 0
        self.total_ok          = 0
        self.total_latency_sec = 0.0

    @property
    def is_available(self) -> bool:
        return _time.time() >= self.cooldown_until

    @property
    def score(self) -> float:
        """0.0 (bad) → 1.0 (perfect) — used for weighted provider selection.

        Formula: 60% success_rate + 40% latency_score.
        Latency scoring: 0.1s → 1.0, 2.0s → 0.0 (linear).
        Untested providers score 0.5 (neutral) — tried before known-bad ones.
        """
        if self.total_ok == 0:
            return 0.5   # neutral — not yet tested
        success_rate = self.total_ok / max(self.total_requests, 1)
        avg_lat      = self.total_latency_sec / self.total_ok
        lat_score    = max(0.0, 1.0 - (avg_lat - 0.1) / 1.9)
        return round(success_rate * 0.6 + lat_score * 0.4, 3)

    def mark_error(self):
        self.errors       += 1
        self.total_errors += 1
        cd = _EXTENDED_COOLDOWN.get(self.name, COOLDOWN_SEC)
        self.cooldown_until = _time.time() + cd

    def mark_auth_error(self):
        """401 Unauthorized / 402 квота выбрана — ретраями не лечится, длинный кулдаун."""
        self.errors       += 1
        self.total_errors += 1
        self.cooldown_until = _time.time() + _AUTH_COOLDOWN_SEC
        print(f"[RPC_LOGS_POOL] ⚠️  AUTH/QUOTA: {self.name} — ключ отозван или квота "
              f"выбрана (401/402/-32005), кулдаун {_AUTH_COOLDOWN_SEC}s")

    def mark_ok(self, latency_sec: float = 0.0):
        self.errors            = 0
        self.cooldown_until    = 0.0
        self.total_ok         += 1
        self.total_latency_sec += latency_sec

    @property
    def host(self) -> str:
        return self.url.split("//")[-1].split("/")[0][:40]


# Состав ранжирован по подтверждённому потолку getLogs-диапазона (primary
# критерий), latency — тай-брейк внутри одного диапазонного тира.
# 2026-08-12, полная ревалидация из us-east-1 (RPC_MAP_BASE.md §2.5-2.6, тот
# же метод direct-EC2 + SOCKS-туннель что rpc_cold_pool.py — см. заголовок
# там). Две реальные находки поменяли тиры: AllThatNode — getLogs 500k
# confirmed (апгрейд с ранее считавшихся 100k, теперь тир Tenderly), Ankr —
# getLogs потолок оказался 1k, НЕ 10k как было ошибочно задокументировано
# (упал при 5k) — передвинут в младший тир.
# 🔴 R8 RPC-ревизии (2026-09-27): 4-Гц oracle_tx_worker из этого пула ВЫВЕДЕН (свой порядок,
# как у oracle_logs_loop). Остались редкие вызовы с широкими окнами (morpho_discovery раз в
# 30 с ≈15 блоков, догонялки до сотен блоков) — голова по потолку окна с прода 27.09:
#     publicnode  1k ✅ / 10k ✅ 9 593 лога      Tenderly  1k ✅ / 10k — invalid params
#     Infura      1k ✅ / 10k — >10000 results   GetBlock  1k ✅ (квота плавает) · Zan 1k ✅ (~1.8 с)
# ❌ base.org (лимит общий с mainnet-preconf), dRPC (400 уже на 1k), Chainstack (403 >~50),
#    blastapi (потолок 10 блоков); мёртвые R3 из списка убраны.
# Выбор в get_logs_w3 — по score среди доступных; все пятеро годятся под эти окна.
_PROVIDER_DEFS: list[tuple[str, str]] = [
    ("publicnode",   config.RPC_PUBLICNODE),      # [1] без ключа, 10k ✅
    ("Tenderly",     config.RPC_TENDERLY),        # [2] без ключа, 500–1k ✅
    ("Infura",       config.RPC_INFURA),          # [3] ключ общий с v3 Ohio, 1k ✅
    ("Infura-2",     config.RPC_INFURA_2),        # [3b] IK2 (30.10): второй ключ, свой лимит в секунду
    ("Infura-3",     config.RPC_INFURA_3),        # [3c] IK3 (02.11): третий ключ
    ("GetBlock",     config.RPC_GETBLOCK),        # [4] ключ, 1k ✅, квота плавает
    ("Zan",          config.RPC_ZAN),             # [5] 1k ✅, медленный
]

_providers: list[_Provider] = [
    _Provider(name, url) for name, url in _PROVIDER_DEFS if url
]

_idx: int = 0   # index of last-selected provider — used by on_logs_429/mark_logs_ok


# ── Public API ─────────────────────────────────────────────────────────────────

def get_logs_w3() -> Web3:
    """Return best-scoring available getLogs Web3 instance.

    Selection: highest score among available (not in cooldown) providers.
    Score = 60% success_rate + 40% latency_score (tracks real call history).
    If ALL in cooldown: waits for soonest expiry (capped 30s) and returns that.
    """
    global _last_call_ts
    with _rate_lock:
        now  = _time.time()
        wait = _last_call_ts + _MIN_CALL_INTERVAL - now
        if wait > 0.0:
            _time.sleep(wait)
        _last_call_ts = _time.time()

    global _idx

    with _lock:
        if not _providers:
            raise RuntimeError("[RPC_LOGS_POOL] no getLogs providers configured")

        now       = _time.time()
        available = [(i, p) for i, p in enumerate(_providers) if p.is_available]

        if available and _tiers.enabled():
            # KT (02.11): лучший по score среди бесключевых; ключ — только когда все бесключевые
            # в кулдауне, и тот, у кого больше остаток суточного бюджета. Было: score по всем —
            # быстрый Infura выигрывал у публичных и получал getLogs Moonwell/discovery постоянно.
            pick = _tiers.choose([p.url for p in _providers], [p.is_available for p in _providers],
                                 rank0=lambda i: _providers[i].score)
            if pick is not None:
                _idx = pick
                _providers[pick].total_requests += 1
                return _providers[pick].w3

        if available:
            # Score-based selection: best performer wins
            best_i, best_p = max(available, key=lambda x: x[1].score)
            _idx = best_i
            best_p.total_requests += 1
            return best_p.w3

        # All in cooldown — use soonest expiry
        best_i    = min(range(len(_providers)), key=lambda i: _providers[i].cooldown_until)
        _idx      = best_i
        p         = _providers[best_i]
        p.total_requests += 1
        remaining = max(0.0, p.cooldown_until - now)
        backoff   = min(remaining + 1.0, 30.0)
        print(f"[RPC_LOGS_POOL] all providers in cooldown — using {p.name} "
              f"(expires in {remaining:.0f}s) — backing off {backoff:.0f}s")
        w3_backup = p.w3

    _time.sleep(backoff)
    return w3_backup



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

def on_logs_429(exc: Exception) -> bool:
    """Mark current getLogs provider as failed and rotate to next healthy one.

    Returns True if rotated — caller should reassign w3 = get_logs_w3().
    """
    global _idx
    msg = str(exc)
    should_rotate = (
        "429"                    in msg
        or "Too Many Requests"   in msg
        or "402"                 in msg
        or "Payment Required"    in msg
        or "413"                 in msg
        or "32001"               in msg
        or "32003"               in msg
        or "wrong json-rpc"      in msg
        or "403"                 in msg
        or "Forbidden"           in msg
        or "Unauthorized"        in msg
        or "Server Error"        in msg
        or "NameResolutionError" in msg
        or "Failed to resolve"   in msg
        or "Max retries exceeded" in msg
        or "ConnectionError"     in msg
        or "RemoteDisconnected"  in msg
        or "timeout"             in msg.lower()
        or "too heavy"           in msg.lower()
        or "32000"               in msg
        or "32602"               in msg     # 18.10: Tenderly «Block range too large» — без ротации стоял курсор
        or "range too large"     in msg.lower()
    )
    if not should_rotate:
        return False

    # FIX-57-2: 401 = key revoked — 1800s cooldown (symmetric with rpc_cold_pool)
    # 2026-08-28: сюда же 402/«Out of CU»/monthly-quota — выбранная квота не лечится ретраем
    is_auth_error = _is_quota_or_auth_error(msg)

    with _lock:
        if not _providers:
            return False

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

        new_p     = _providers[new_idx]
        _idx      = new_idx
        reason    = msg[:40]
        actual_cd = _AUTH_COOLDOWN_SEC if is_auth_error else _EXTENDED_COOLDOWN.get(old_p.name, COOLDOWN_SEC)
        print(f"[RPC_LOGS_POOL] {old_p.name} error ({_mask_urls(reason)}) — "
              f"cooldown {actual_cd}s — → {new_p.name} ({new_idx + 1}/{n})")
    return True


# ── Priority slot rate limiters ────────────────────────────────────────────────

def acquire_logs_slot_high() -> None:
    """HIGH-priority slot — oracle_tx_worker, aave_event_listener.

    Cap: 4 req/s (250ms interval).
    These workers feed the critical path (oracle detection → positions_queue →
    decision_worker → sniper) and must never wait for background workers.
    """
    global _last_hp_ts
    with _hp_slot_lock:
        now  = _time.time()
        wait = _last_hp_ts + _HP_SLOT_INTERVAL - now
        if wait > 0.0:
            _time.sleep(wait)
        _last_hp_ts = _time.time()


def acquire_logs_slot_low() -> None:
    """LOW-priority slot — aave_state_listener.

    Cap: 2 req/s (500ms interval).
    Background/analytics workers. Separate budget from HIGH — high-priority
    workers are never blocked by these.
    """
    global _last_lp_ts
    with _lp_slot_lock:
        now  = _time.time()
        wait = _last_lp_ts + _LP_SLOT_INTERVAL - now
        if wait > 0.0:
            _time.sleep(wait)
        _last_lp_ts = _time.time()


# Backward-compat alias — new code should use explicit _high / _low.
acquire_logs_slot = acquire_logs_slot_low


# ── Adaptive range getLogs helper ──────────────────────────────────────────────

def get_logs_adaptive(
    w3: Web3,
    filter_params: dict,
    *,
    max_halves: int = 2,
) -> tuple[list, int]:
    """Execute eth_getLogs with automatic block-range reduction on size/timeout errors.

    On 413 ("block range too large"), "too heavy", timeout, or "result set" errors:
        → halves toBlock and retries on the SAME provider (up to max_halves times).
    On 429 / auth / other errors:
        → raises immediately — caller handles with on_logs_429() + get_logs_w3().

    Latency is tracked per provider for score-based selection.

    Args:
        w3:            Web3 instance from get_logs_w3()
        filter_params: dict with fromBlock, toBlock, address, topics, etc.
        max_halves:    max number of range-halving retries (default 2)

    Returns:
        (logs, actual_to_block) — actual_to_block ≤ filter_params["toBlock"]
        if the range was halved.

    Caller pattern:
        acquire_logs_slot_high()
        try:
            logs, scanned_to = get_logs_adaptive(w3, {
                "fromBlock": from_block,
                "toBlock":   current_block,
                "address":   contract_addr,
                "topics":    [TOPICS],
            })
            last_block = scanned_to   # may be < current_block if range was halved
        except Exception as e:
            if on_logs_429(e):
                w3 = get_logs_w3()
    """
    from_block  = filter_params.get("fromBlock", 0)
    to_block    = filter_params.get("toBlock",   from_block)
    orig_range  = max(1, to_block - from_block)

    for attempt in range(max_halves + 1):
        params = {**filter_params, "fromBlock": from_block, "toBlock": to_block}
        t0 = _time.time()
        try:
            logs       = w3.eth.get_logs(params)
            latency_ms = (_time.time() - t0) * 1000

            # Record success + latency for scoring
            with _lock:
                if _providers:
                    _providers[_idx].mark_ok(latency_ms / 1000.0)

            if attempt > 0:
                reduced = orig_range - (to_block - from_block)
                print(f"[RPC_LOGS_POOL] adaptive: range halved {attempt}× "
                      f"(−{reduced} blocks) {latency_ms:.0f}ms OK")

            return logs, to_block

        except Exception as e:
            msg         = str(e)
            is_too_large = (
                "413"                  in msg
                or "too heavy"         in msg.lower()
                or "block range"       in msg.lower()
                or "limit exceeded"    in msg.lower()
                or "result set"        in msg.lower()
                or "response too large" in msg.lower()
            )
            is_timeout = "timeout" in msg.lower()

            if (is_too_large or is_timeout) and attempt < max_halves:
                mid = from_block + (to_block - from_block) // 2
                if mid > from_block:
                    to_block = mid
                    continue   # retry with halved range on SAME provider

            # 429 / auth / can't halve further → caller rotates provider
            raise


# ── State helpers ──────────────────────────────────────────────────────────────

def mark_logs_ok(latency_ms: float = 0.0) -> None:
    """Record a successful raw getLogs call (clears cooldown, updates scoring).

    Called automatically by get_logs_adaptive(). Call manually only when using
    w3.eth.get_logs() directly (without get_logs_adaptive).
    """
    with _lock:
        if _providers:
            _providers[_idx].mark_ok(latency_ms / 1000.0)


def get_logs_provider_status() -> list[dict]:
    """Return status of all getLogs providers (for TG /rpc debug command)."""
    now = _time.time()
    with _lock:
        result = []
        for i, p in enumerate(_providers):
            cd_remaining = max(0, p.cooldown_until - now)
            avg_lat_ms = (
                round(p.total_latency_sec / p.total_ok * 1000, 0)
                if p.total_ok > 0 else 0
            )
            result.append({
                "name":                   p.name,
                "host":                   p.host,
                "active":                 i == _idx,
                "available":              p.is_available,
                "score":                  p.score,
                "errors":                 p.errors,
                "total_errors":           p.total_errors,
                "total_requests":         p.total_requests,
                "total_ok":               p.total_ok,
                "avg_latency_ms":         avg_lat_ms,
                "cooldown_remaining_sec": round(cd_remaining, 1),
            })
        return result


def get_logs_provider_count() -> int:
    """Return number of configured getLogs providers."""
    return len(_providers)


def log_logs_provider_map():
    """Print getLogs provider role map at startup."""
    print("[RPC_LOGS_POOL] ── getLogs Provider Map ──")
    for i, p in enumerate(_providers):
        marker = " ← active" if i == _idx else ""
        print(f"  [{i + 1}] {p.name:12s} score={p.score:.2f} {p.host}{marker}")
    if not _providers:
        print("  (no getLogs providers configured!)")
    hp_rps = round(1.0 / _HP_SLOT_INTERVAL)
    lp_rps = round(1.0 / _LP_SLOT_INTERVAL)
    print(
        f"[RPC_LOGS_POOL] high={hp_rps}req/s (oracle_tx/event_listener) | "
        f"low={lp_rps}req/s (state_listener) | "
        f"cooldown={COOLDOWN_SEC}s | providers={len(_providers)} | scoring=enabled"
    )
