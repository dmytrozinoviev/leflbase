"""
Flashblocks preconf feed — Base-native replacement for the Arbitrum sequencer feed.

WHAT IT REPLACES
────────────────
`services/sequencer_feed.py` (retired in this session) decoded Arbitrum Nitro's raw
binary `l2Msg` WSS stream to see a Chainlink keeper TX ~250ms *before* it executed,
guessing the new price out of OCR2 `transmit()` calldata. Base has no such protocol.
What Base has is **Flashblocks**: the builder emits a sub-block every ~200ms, so the
current block's already-executed transactions are readable ~0.2-2.0s before the block
seals (`docs/FLASHBLOCKS_OEV_RESEARCH_2026-08-11.md`).

That makes the Base signal *stronger* than the Arbitrum one: we read the aggregator's
actual `AnswerUpdated` log (real price, real roundId, real tx hash) instead of decoding
a pending TX's calldata and hoping it lands. The old fallback machinery it needed —
OCR2 forwarder discovery, config-digest matching, the 72%-wrong forwarder→symbol map
(P1-4, SENTINEL_LAG audit) — is simply not needed here and is gone with it.

TRANSPORT: HTTP, NOT WEBSOCKET — AND WHY
────────────────────────────────────────
The plan called this "the Flashblocks WS client". Live probes on 2026-08-11 say that
door is shut on the free tier:

    wss://mainnet-preconf.base.org   → HTTP 405 on upgrade (same for sepolia)
    wss://base.drpc.org              → eth_subscribe("newFlashblocks") = "Unsupported
                                       subscription" (code 23)
    docs.base.org/base-chain/flashblocks/apps: "The public Base endpoints are HTTP
    only... use a node provider such as Alchemy or QuickNode for WebSocket support."

The same host, however, serves ordinary JSON-RPC over HTTPS where the `pending` tag
means *the current flashblock state* — verified live: `eth_getBlockByNumber("pending")`
grows within one block (56→102→168 tx) and `eth_getLogs{fromBlock:"pending"}` returns
the partial block's logs, address/topic filters included. So this feed polls that
filtered view instead of subscribing. When a keyed provider is provisioned, a WS
transport (`eth_subscribe(["newFlashblocks"])`) can be added behind the same dispatch;
no placeholder config is left behind for it, per the Phase 6 rule about not shipping
config that was never tested (see config.py, retired Kairos block).

Cloudflare fronts the endpoint and 403s requests without a browser User-Agent — the
same gotcha already recorded for thegraph ([[feedback-web3py-hex-and-cloudflare-gotchas]]).

PRECONFIRMATION IS NOT FINALITY
───────────────────────────────
Base's own deep-dive says flashblocks cut reorgs "from 0.2% to effectively 0" — cut,
not eliminate — and warns that trailing flashblocks have historically been streamed
without making the final block. So this feed **arms, it never confirms**: it sets the
pending-oracle flags that wake the fast lane and stores the keeper tx hash, and the
authoritative update stays with the sealed-block path (`oracle_tx_worker` /
`_oracle_poll_and_fire`'s receipt poll). That is the Gate-12b lesson applied verbatim —
act on the on-chain event, not on a cache that says the event is coming
([[feedback-gate12b-poisoning-inclusion-race]]).

CADENCE
───────
Not a hot-path poller: it runs in its own thread and never blocks execution. Cadence is
armed/idle, mirroring how the seed loop treats block-scale work — 200ms (one flashblock)
while there is anything presigned to fire or a broadcast of ours in flight, 1s otherwise.
Idle polls are a single filtered getLogs over ~16 addresses and cost one request.

OPTIONAL WS COMPLEMENT (Phase 6.5, 2026-08-11) — own-tx signal only
────────────────────────────────────────────────────────────────────
Alchemy's keyed WSS *does* support `eth_subscribe(["newFlashblocks"])` (live-tested
2026-08-11 — the door the module header above says is shut on the free tier). But its
frames are a full block-shaped object (`transactions: [...]`, growing within a Base
block) with NO logs/receipts array, so it cannot replace the getLogs(pending) polling
above for the oracle/competitor signals without decoding each tx's calldata per
protocol — real work, not done here (same rule the module header already states:
guessing an ABI mapping is how the 72%-wrong Arbitrum forwarder→symbol map happened).
What the frame shape DOES fit as-is: matching tx hashes against our own in-flight
broadcasts (`register_pending_tx`) — a push-based, lower-latency complement to
`_check_own_tx()`'s HTTP poll, gated behind `config.RPC_FLASHBLOCKS_PRECONF_WS` (unset
by default; the paid Alchemy key lives only in .env, never hardcoded — see config.py).
"""

import json
import threading
import time

import requests
from web3 import Web3

import config
import services.worker_health_monitor as _health
from services import progress_watch as _progress
from services import base_time as _base_time
from cache.price_cache import (
    set_oracle_pending,
    set_oracle_pending_price,
    set_oracle_pending_keeper_hash,
    notify_oracle_event,
    get_oracle_price,
    get_price,
)
from core.kill_switch import KILL_EVENT
from services.chainlink_aggregators import (
    ANSWER_UPDATED_TOPIC,
    get_aggregator_map,
    resolve_aggregators,
    unresolved_symbols,
)

# ── Event topics we watch in the preconfirmed block ──────────────────────────
_T_ANSWER_UPDATED = ANSWER_UPDATED_TOPIC
_T_AAVE_LIQ = Web3.keccak(
    text="LiquidationCall(address,address,address,uint256,uint256,address,bool)"
).hex()
_T_MORPHO_LIQ = Web3.keccak(
    text="Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)"
).hex()
_T_COMET_ABSORB = Web3.keccak(
    text="AbsorbCollateral(address,address,address,uint256,uint256)"
).hex()


def _hx(topic: str) -> str:
    """web3 7.x HexBytes.hex() drops the 0x prefix — normalise
    ([[feedback-web3py-hex-and-cloudflare-gotchas]])."""
    t = topic.lower()
    return t if t.startswith("0x") else "0x" + t


_T_AAVE_LIQ = _hx(_T_AAVE_LIQ)
_T_MORPHO_LIQ = _hx(_T_MORPHO_LIQ)
_T_COMET_ABSORB = _hx(_T_COMET_ABSORB)
# BR19b (13.10): досрочный разлок SVR (Atlas) — DualAggregator.SecondaryRoundIdUpdated(uint32).
# Тот же топик, что слушает svr_apply_scheduler по запечатанным блокам; агрегаторы уже в
# адресном фильтре (get_aggregator_map), добавлять адреса не нужно.
_T_SECONDARY_ROUND = _hx(Web3.keccak(text="SecondaryRoundIdUpdated(uint32)").hex())

# Borrower position inside `topics` per event (topic0 is the signature).
_LIQ_BORROWER_TOPIC_IDX = {
    _T_AAVE_LIQ:     3,   # LiquidationCall(collateralAsset, debtAsset, user)
    _T_MORPHO_LIQ:   3,   # Liquidate(id, caller, borrower)
    _T_COMET_ABSORB: 2,   # AbsorbCollateral(absorber, borrower, asset)
}
_LIQ_PROTOCOL = {
    _T_AAVE_LIQ: "aave",
    _T_MORPHO_LIQ: "morpho",
    _T_COMET_ABSORB: "compound",
}

_HEADERS = {
    "Content-Type": "application/json",
    # Cloudflare 403s the default python-requests UA on this host (probed 2026-08-11).
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
}

# G1 (пролив 2026-09-02): таймаут больше одного блока Base — не «терпимость к медленной
# ноде», а слепота на всю гонку. 02.09 `ReadTimeout` пришёл ровно в секунду transmit'а.
_REQ_TIMEOUT = float(getattr(config, "FLASHBLOCKS_REQ_TIMEOUT_SEC", 1.2))
_AGGR_RETRY_SEC = 60.0        # re-attempt aggregator resolution while the map is empty
_SEEN_TTL = 90.0              # dedup horizon for (feed, roundId) / (borrower, tx)
_SEEN_MAX = 4096
_PENDING_TX_TTL = 30.0
_PRECONF_LIQ_TTL = 45.0       # how long a preconf competitor sighting stays queryable
_MAX_BACKOFF = float(getattr(config, "FLASHBLOCKS_MAX_BACKOFF_SEC", 1.0))
_ENDPOINT_COOLDOWN = float(getattr(config, "FLASHBLOCKS_ENDPOINT_COOLDOWN_SEC", 5.0))
# Потолок на ВЕСЬ вызов (обход источников), а не на одну попытку — один блок Base.
_POLL_BUDGET = float(getattr(config, "FLASHBLOCKS_POLL_BUDGET_SEC", 2.0))


# ── Our own broadcast registry (early inclusion signal) ──────────────────────
# sniper_broadcast registers a tx hash right after sending; seeing that hash inside a
# flashblock means the sequencer accepted it ~0.2-2.0s before the block seals. Used for
# latency accounting only — the receipt path stays the authority on success/revert.
_PENDING_TX: dict[str, float] = {}
_PENDING_TX_LOCK = threading.Lock()


def register_pending_tx(tx_hash: str, t_send: float) -> None:
    """Register a tx we just broadcast so the feed can measure preconf landing time."""
    if not tx_hash:
        return
    with _PENDING_TX_LOCK:
        _PENDING_TX[tx_hash.lower()] = t_send
        cutoff = time.time() - _PENDING_TX_TTL
        for k in [k for k, v in _PENDING_TX.items() if v < cutoff]:
            del _PENDING_TX[k]


def deregister_pending_tx(tx_hash: str) -> None:
    if not tx_hash:
        return
    with _PENDING_TX_LOCK:
        _PENDING_TX.pop(tx_hash.lower(), None)


def _pending_tx_snapshot() -> dict[str, float]:
    with _PENDING_TX_LOCK:
        return dict(_PENDING_TX)


# ── Competitor liquidations seen in preconfirmed state (observation only) ────
# Deliberately NOT wired into the gate chain this session: a dropped trailing flashblock
# would make us skip a position that is still live. The signal is recorded, counted and
# queryable so the next session can decide on real data whether it is trustworthy enough
# to gate on. Same staged approach the engine used for every other new signal.
_preconf_liq: dict[str, tuple[float, str]] = {}   # borrower(lower) → (ts, protocol)
_preconf_liq_lock = threading.Lock()


def is_preconf_liquidated(borrower: str) -> bool:
    """True if a competitor's liquidation of `borrower` was seen in a flashblock
    within _PRECONF_LIQ_TTL. Advisory — preconfirmations are not final."""
    if not borrower:
        return False
    with _preconf_liq_lock:
        entry = _preconf_liq.get(borrower.lower())
    return entry is not None and (time.time() - entry[0]) < _PRECONF_LIQ_TTL


def preconf_liquidated_age(borrower: str) -> float | None:
    """BR16a: сколько секунд назад чужая ликвидация `borrower` замечена во флешблоке
    (или в догоняющем чтении запечатанного блока); None — не замечена в пределах TTL."""
    if not borrower:
        return None
    with _preconf_liq_lock:
        entry = _preconf_liq.get(borrower.lower())
    if entry is None:
        return None
    age = time.time() - entry[0]
    return age if age < _PRECONF_LIQ_TTL else None


def get_preconf_liquidations() -> dict[str, tuple[float, str]]:
    with _preconf_liq_lock:
        return dict(_preconf_liq)


def _record_preconf_liq(borrower: str, protocol: str) -> None:
    now = time.time()
    with _preconf_liq_lock:
        _preconf_liq[borrower.lower()] = (now, protocol)
        if len(_preconf_liq) > 512:
            for b in [b for b, (ts, _) in _preconf_liq.items()
                      if now - ts > _PRECONF_LIQ_TTL]:
                _preconf_liq.pop(b, None)


# MR (02.11 17:47, JitoSOL round 5596): цели, которые Atlas ликвидирует В САМОЙ транзакции разлока.
# Кадр потока не несёт квитанций (проверено 02.11: metadata = block_number, prev_flashblock_id), но
# адрес заёмщика лежит в calldata metacall: бэктест 3 сут — 81/81 ликвидаций Atlas в calldata, 2 FP
# (30.10 53298519: в calldata, Atlas не взял, взял 0x4da50). Поэтому это НЕ запрет выстрела, а знание
# для порядка nonce в svr_shot.on_unlock: цели не из calldata — первыми.
_META_TTL = 6.0
_meta_bodies: list = []               # [(monotonic, calldata hex lower без 0x)]
_meta_lock = threading.Lock()


_meta_txs: dict = {}                  # PL: tx_hash(lower) → monotonic — metacall уже записан / запрошен


def note_metacall(body_hex: str, tx_hash: str = "") -> None:
    now = time.monotonic()
    with _meta_lock:
        if tx_hash:
            _meta_txs[tx_hash.lower()] = now
            if len(_meta_txs) > 64:
                for h in [h for h, t in _meta_txs.items() if now - t > 60.0]:
                    _meta_txs.pop(h, None)
        _meta_bodies.append((now, body_hex.lower()))
        while _meta_bodies and (now - _meta_bodies[0][0] > _META_TTL or len(_meta_bodies) > 8):
            _meta_bodies.pop(0)


def _fetch_metacall_async(tx_hash: str) -> None:
    """PL (03.11 05:32 cbZEC round 5280): разлок пришёл опросом getLogs раньше кадра потока — у лога нет
    calldata, metacall не записан, V6 счёл «metacall не видели» и стрелял. Тело tx — фоном по хешу
    (eth_getTransactionByHash на узлах preconf), разлок не ждёт. ≈10–50 вызовов/сут."""
    h = (tx_hash or "").lower()
    if not h or not getattr(config, "FLASHBLOCKS_POLL_METACALL_FETCH", True):
        return
    with _meta_lock:
        if h in _meta_txs:
            return
        _meta_txs[h] = time.monotonic()           # запрошен — второй запрос не нужен

    def _run() -> None:
        t0 = time.monotonic()
        sess = requests.Session()
        for url in _preconf_urls():
            try:
                tx = _rpc_at(sess, url, "eth_getTransactionByHash", [h])
            except Exception:
                continue
            inp = ((tx or {}).get("input") or "").lower().removeprefix("0x")
            if not inp:
                continue
            if inp[:8] != _METACALL_SEL:
                _bump("poll_meta_not_metacall")
                return
            note_metacall(inp, h)
            _bump("poll_meta_fetched")
            print(f"[FLASHBLOCKS] metacall by hash tx={h[:12]} {(time.monotonic() - t0) * 1000:.0f}ms "
                  f"via={url.split('//')[-1].split('/')[0]}")
            return
        _bump("poll_meta_fetch_failed")
        print(f"[FLASHBLOCKS] metacall by hash tx={h[:12]} — не получен ни с одного узла")

    threading.Thread(target=_run, daemon=True, name="fb_meta_fetch").start()


def in_recent_metacall(borrower: str) -> bool | None:
    """True — заёмщик в calldata metacall последних _META_TTL с; False — нет; None — metacall не видели."""
    if not borrower:
        return None
    now = time.monotonic()
    with _meta_lock:
        bodies = [b for t, b in _meta_bodies if now - t <= _META_TTL]
    if not bodies:
        return None
    a = borrower.lower().removeprefix("0x")
    return any(a in b for b in bodies)


# ── Stats ────────────────────────────────────────────────────────────────────
_STATS: dict = {
    "polls":              0,
    "poll_errors":        0,
    "consecutive_errors": 0,
    "last_error":         None,
    "logs_seen":          0,
    "oracle_marks":       0,   # AnswerUpdated → pending oracle armed
    "oracle_unknown_addr": 0,  # AnswerUpdated from an address not in our map
    "stale_block_drops":  0,   # B1: лог из уже пройденного pending-блока (переигровка)
    "competitor_marks":   0,   # rival liquidation seen preconfirmed
    "own_tx_preconf":     0,   # our broadcast seen in a flashblock (HTTP poll OR WS)
    "own_tx_preconf_ws":  0,   # subset of the above credited to the Alchemy WS push
    "own_tx_lead_ms_last": None,
    "last_pending_block": 0,
    "healthy_since":      0.0,
    "total_healthy_sec":  0.0,
    "total_degraded_sec": 0.0,
}
_STATS_LOCK = threading.Lock()


def _bump(field: str, n: int = 1) -> None:
    with _STATS_LOCK:
        _STATS[field] = (_STATS.get(field) or 0) + n


def get_feed_stats() -> dict:
    """Snapshot for /status and TG heartbeat."""
    with _STATS_LOCK:
        snap = dict(_STATS)
    snap["aggregators"] = len(get_aggregator_map())
    # Permanent gap (adapter feeds) vs "not resolved yet" (RPC 429/521) — reporting the
    # second as the first is how the first live run mislabelled 5 healthy feeds.
    snap["feeds_without_aggregator"] = sorted(unresolved_symbols(structural_only=True))
    snap["feeds_pending_resolve"] = sorted(
        s for s in unresolved_symbols() if s not in snap["feeds_without_aggregator"]
    )
    # G1: без разбивки по источникам «103 poll error за сутки» не отличить от
    # «один узел лежит, два держат фид» — а это принципиально разные ситуации.
    snap["endpoints"] = get_endpoint_stats()
    return snap


def get_feed_uptime_pct() -> float | None:
    """% of process lifetime the feed was polling successfully; None below 60s."""
    with _STATS_LOCK:
        up = _STATS["total_healthy_sec"]
        if _STATS["healthy_since"] > 0:
            up += time.time() - _STATS["healthy_since"]
        down = _STATS["total_degraded_sec"]
    total = up + down
    if total < 60:
        return None
    return round(100.0 * up / total, 1)


# ── Dedup + курсор по блоку (B1, разбор пролива 2026-08-28) ──────────────────
# The same log is returned by every poll until its block seals (the pending view is
# cumulative), and the sealed-block scanner sees it again afterwards. Dedup here only
# prevents re-arming on the same round; the sealed path does its own dedup by roundId.
#
# TTL-дедупа НЕ ХВАТАЕТ. `mainnet-preconf.base.org` фронтит несколько бэкендов, и часть
# из них отдаёт УСТАРЕВШИЙ pending-вид. 28.08 одна и та же чужая ликвидация переиграна
# четырежды (16:24:40, 16:26:40, 16:53:29 и 18:29:29 — через два часа, тот же tx, тот же
# блок 50572467), а оракульные события приходили не по порядку:
#   16:33:24 cbBTC round=87528 blk=50572729
#   16:34:12 cbBTC round=87527 blk=50572669   ← СТАРШЕ предыдущего
# После _SEEN_TTL=90s ключ выпадал и лог проходил заново как новый.
#
# Курсор монотонен: лог из блока НИЖЕ уже обработанного отбрасывается независимо от TTL.
# Регресс бывает и легитимным (нода переключилась назад, реорг флешблока), поэтому если
# наблюдаемый блок держится ниже курсора дольше _CURSOR_RESET_SEC — курсор сбрасывается
# на наблюдаемое значение с явным логом, а не молча блокирует фид навсегда.
_seen: dict[tuple, float] = {}
_seen_lock = threading.Lock()

_CURSOR_RESET_SEC = 120.0
_cursor_block: int = 0
_cursor_ts: float = 0.0
_cursor_lock = threading.Lock()


def _block_is_stale(blk: int) -> bool:
    """True → лог из уже пройденного блока (переигровка), обрабатывать не надо."""
    global _cursor_block, _cursor_ts
    if blk <= 0:
        return False          # блок неизвестен — судить нечем, пропускаем как раньше
    now = time.time()
    with _cursor_lock:
        if blk > _cursor_block:
            _cursor_block = blk
            _cursor_ts = now
            return False
        if blk == _cursor_block:
            return False      # тот же блок — дальше разбирается обычный дедуп по ключу
        if _cursor_ts and (now - _cursor_ts) > _CURSOR_RESET_SEC:
            print(f"[FLASHBLOCKS] ⚠️  pending-блок {blk} держится ниже курсора "
                  f"{_cursor_block} дольше {_CURSOR_RESET_SEC:.0f}s — сбрасываю курсор "
                  f"(нода откатилась назад?)")
            _cursor_block = blk
            _cursor_ts = now
            return False
    _bump("stale_block_drops")
    return True


def get_cursor_block() -> int:
    with _cursor_lock:
        return _cursor_block


def _is_duplicate(key: tuple) -> bool:
    now = time.time()
    with _seen_lock:
        ts = _seen.get(key)
        if ts is not None and now - ts < _SEEN_TTL:
            return True
        _seen[key] = now
        if len(_seen) > _SEEN_MAX:
            cutoff = now - _SEEN_TTL
            for k in [k for k, t in _seen.items() if t < cutoff]:
                _seen.pop(k, None)
        return False


# ── Источники preconf-вида (G1, пролив 2026-09-02) ───────────────────────────
# Раньше здесь был ОДИН URL и одна Session. `ReadTimeout` = потерянное событие: фид
# уходил в backoff, а не к следующему узлу, и в секунду transmit'а мы были слепы.
#
# Замер 2026-09-03 (curl): растущий pending-вид и рабочий `eth_getLogs{fromBlock:
# "pending"}` отдают ТРИ бесплатных узла — mainnet-preconf.base.org, mainnet.base.org,
# base-rpc.publicnode.com. `base.drpc.org` и `1rpc.io/base` отстают на сотни блоков
# (мёртвые реплики) и в список НЕ входят: preconf-источник, отдающий вчерашний блок,
# хуже отсутствующего — он проходит `_block_is_stale` как регресс курсора.
#
# Порядок = предпочтение. Кулдаун индивидуальный: 429/таймаут выводит из ротации ОДИН
# узел на _ENDPOINT_COOLDOWN, остальные продолжают отвечать в ту же секунду.
#
# R2 (2026-09-27): фолбэки — config.RPC_FLASHBLOCKS_FEED_FALLBACKS (Chainstack → blastapi).
# Из списка 03.09 оба фолбэка оказались ложными: publicnode на ЭТОМ вызове — таймаут 20/20,
# mainnet.base.org делит лимит с mainnet-preconf и падал вместе с ним в одном тике.
# R7: общий хелпер — у Chainstack ключ в пути, а текст HTTPError requests несёт URL.
from services.url_mask import mask_urls as _mask  # noqa: E402


def _preconf_urls() -> list[str]:
    urls = [u for u in (getattr(config, "RPC_FLASHBLOCKS_FEED_FALLBACKS", ()) or ()) if u]
    primary = getattr(config, "RPC_FLASHBLOCKS_PRECONF", "")
    if primary and primary not in urls:
        urls.insert(0, primary)
    return urls


_ep_cooldown: dict[str, float] = {}
_ep_stats: dict[str, dict] = {}
_ep_lock = threading.Lock()


def _is_429(e) -> bool:
    return "429" in str(e) or "Too Many" in str(e)


def _ep_note(url: str, ok: bool, err: Exception | None = None) -> None:
    """RL (15.10): 429 — короткая пауза узла (FLASHBLOCKS_429_COOLDOWN_SEC), прочие ошибки — прежние 5 с.
    Было: один 429 основного узла → 5 с весь опрос на запасном blastapi, который сам почти всегда в 429 →
    191–391 эпизод слепоты в час (01:00–02:00 15.10, > 6 мин/ч)."""
    now = time.time()
    with _ep_lock:
        st = _ep_stats.setdefault(url, {"ok": 0, "err": 0})
        st["ok" if ok else "err"] += 1
        if ok:
            _ep_cooldown.pop(url, None)
        else:
            rl = err is not None and _is_429(err)
            if rl:
                st["err429"] = st.get("err429", 0) + 1
            _ep_cooldown[url] = now + (float(getattr(config, "FLASHBLOCKS_429_COOLDOWN_SEC", 0.5))
                                       if rl else _ENDPOINT_COOLDOWN)


def _ep_available(url: str, now: float) -> bool:
    with _ep_lock:
        if now < _ep_cooldown.get(url, 0.0):
            return False
    # RBC (02.11): ключ под суточным потолком RPC_BUDGET — мимо до 00:00 UTC (было: кулдаун 5 с
    # и снова он первым → резерв опроса слеп 60 с/мин с 10:26).
    from services import rpc_budget
    return not rpc_budget.is_closed(url)


def get_endpoint_stats() -> dict:
    """{url → {ok, err, cooldown_left}} — видно, кто именно держит фид (heartbeat)."""
    now = time.time()
    with _ep_lock:
        return {u: {**s, "cooldown_left": round(max(0.0, _ep_cooldown.get(u, 0.0) - now), 1)}
                for u, s in _ep_stats.items()}


def _rpc_at(session: requests.Session, url: str, method: str, params: list):
    r = session.post(
        url,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        headers=_HEADERS,
        timeout=_REQ_TIMEOUT,
    )
    r.raise_for_status()
    body = r.json()
    if "error" in body:
        raise RuntimeError(f"{method}: {str(body['error'])[:120]}")
    return body.get("result")


# RL2 (15.10): узел режет конкретный МЕТОД (mainnet-preconf.base.org: eth_getLogs → 429 -32011 «request limit
# reached» на 100% запросов, getBlockByNumber pending — 200). Такой узел исключается для метода на
# FLASHBLOCKS_METHOD_BLOCK_SEC после FLASHBLOCKS_METHOD_BLOCK_AFTER подряд без единого успеха.
_m_fail: dict = {}                       # (url, method) → подряд «лимит метода»
_m_block: dict = {}                      # (url, method) → monotonic до


def _method_skip_hosts(method: str) -> set[str]:
    """PG (02.11): FLASHBLOCKS_METHOD_SKIP="eth_getLogs=host1|host2,метод=…" — узлы, которым метод не слать."""
    out: set[str] = set()
    for part in str(getattr(config, "FLASHBLOCKS_METHOD_SKIP", "") or "").split(","):
        m, _, hosts = part.strip().partition("=")
        if m.strip() == method:
            out.update(h.strip().lower() for h in hosts.split("|") if h.strip())
    return out


def _method_blocked(url: str, method: str, now: float) -> bool:
    return _m_block.get((url, method), 0.0) > now


def _method_note(url: str, method: str, ok: bool, err: Exception | None = None) -> None:
    key = (url, method)
    if ok:
        _m_fail.pop(key, None)
        return
    if err is None or not _is_429(err):
        return
    n = _m_fail[key] = _m_fail.get(key, 0) + 1
    if n >= int(getattr(config, "FLASHBLOCKS_METHOD_BLOCK_AFTER", 3)) and not _method_blocked(url, method, time.monotonic()):
        sec = float(getattr(config, "FLASHBLOCKS_METHOD_BLOCK_SEC", 600.0))
        _m_block[key] = time.monotonic() + sec
        _bump("method_blocks")
        print(f"[FLASHBLOCKS] {url.split('//')[-1].split('/')[0]} не отдаёт {method} (429 подряд {n}) — "
              f"исключён для метода на {sec / 60:.0f} мин")


def _rpc(session: requests.Session, method: str, params: list):
    """Один вызов по цепочке источников. Ошибка → СЛЕДУЮЩИЙ узел в том же тике.

    Спим (backoff в вызывающем цикле) только если упали ВСЕ — при трёх независимых
    узлах это уже настоящая деградация, а не рядовой 429 одного из них."""
    urls = _preconf_urls()
    if not urls:
        raise RuntimeError("no preconf endpoints configured")
    now = time.time()
    _mono = time.monotonic()
    # PG (02.11): узел, который метод не отдаёт НИКОГДА (preconf: eth_getLogs → 429 -32011), — мимо сразу.
    _skip = _method_skip_hosts(method)
    if _skip:
        urls = [u for u in urls if u.split("//")[-1].split("/")[0] not in _skip] or urls
    usable = [u for u in urls if not _method_blocked(u, method, _mono)]
    if not usable:
        # PG: все под блоком метода (рядовые 429 blastapi/Tenderly тоже копят «подряд») — раньше
        # откат к полному списку ставил первым preconf: 615 × 429 за 10 мин (12:18–12:28 02.11),
        # лишний круг в каждом опросе. Теперь — кто раньше выйдет из блока.
        usable = sorted(urls, key=lambda u: _m_block.get((u, method), 0.0))
    ordered = [u for u in usable if _ep_available(u, now)] or usable
    # Общий бюджет вызова. Без него три источника по _REQ_TIMEOUT дали бы худший случай
    # хуже прежнего одиночного (3 × 1.2 = 3.6 с против 4.0 с, но при каденции 200 мс это
    # всё равно полтора блока слепоты). Ходим по цепочке, пока укладываемся в один блок
    # Base; дальше отдаём ошибку и идём в общий backoff.
    deadline = now + _POLL_BUDGET
    last_err: Exception | None = None
    for url in ordered:
        if time.time() >= deadline and last_err is not None:
            break
        try:
            res = _rpc_at(session, url, method, params)
            _ep_note(url, True)
            _method_note(url, method, True)
            return res
        except Exception as e:
            _ep_note(url, False, e)
            _method_note(url, method, False, e)
            last_err = e
    raise last_err if last_err else RuntimeError("preconf rpc failed")


def _to_int(topic, signed: bool = False) -> int:
    v = int(topic, 16)
    if signed and v >= (1 << 255):
        v -= (1 << 256)
    return v


# ── Dispatch ─────────────────────────────────────────────────────────────────
def _handle_answer_updated(log: dict, agg_map: dict[str, str]) -> None:
    # FT (15.10): раунд — только из настоящего лога (у кадра потока он угадан = последний + 1);
    # тот же transmit, уже разобранный из кадра, опрос второй раз не обрабатывает.
    _tps = log.get("topics") or []
    _txh = (log.get("transactionHash") or "").lower()
    if log.get("_src") != "stream" and len(_tps) >= 3:
        _note_round((log.get("address") or "").lower(), _to_int(_tps[2]),
                    _to_int(log.get("blockNumber") or "0x0"), _txh)
    if _txh and _is_duplicate(("oracle_tx", _txh)):
        return
    # Moonwell OCR2 wrappers have their own aggregator map, not the engine's price-feed
    # map. The hook only enqueues work and never blocks the Flashblocks poller.
    if getattr(config, "moonwell_mode", lambda: "off")() != "off":
        try:
            from workers import moonwell_worker as _mw
            # MW-RQ: приём и номер кадра — в строку [MW] OCR2/Dual (кадр → постановка раунда)
            _mw.on_preconf_answer({**log, "_fb_recv": _frame_recv_t[0], "_fb_idx": _frame_meta[0][1]}
                                  if log.get("_src") == "stream" else log)
        except Exception as _mwe:
            print(f"[MW] flashblocks hook error: {type(_mwe).__name__}: {_mwe}")
    topics = log.get("topics") or []
    if len(topics) < 3:
        return
    addr = (log.get("address") or "").lower()
    symbol = agg_map.get(addr)
    if not symbol:
        _bump("oracle_unknown_addr")
        return

    round_id = _to_int(topics[2])
    if _is_duplicate(("oracle", addr, round_id)):
        return

    raw = _to_int(topics[1], signed=True)
    if raw <= 0:
        return

    # Ratio feeds (wstETH/ETH etc.) are 1e18 and only meaningful × the WETH price;
    # USD feeds are 1e8. Same split the sealed scanner applies.
    composite = config.LST_FEED_TO_ASSET.get(symbol)
    if composite:
        weth = get_oracle_price("WETH") or get_price("WETH") or 0.0
        if weth <= 0:
            return
        asset = composite
        price = (raw / 1e18) * weth
    else:
        asset = symbol
        price = raw / config.chainlink_scale(symbol)   # 1e8; ZEC/USD 1e18 (BR6)
    if price <= 0:
        return

    tx_hash = log.get("transactionHash") or ""
    # Authoritative (not fallback=True): unlike Arbitrum's shared-forwarder guess, this
    # is the aggregator's own log with its own roundId — there is no symbol ambiguity.
    set_oracle_pending(asset)
    # BR12 (F13): Dual-фид — кэш цены сейчас уйдёт ВПЕРЁД оракула рынка (до cutoff/разлока);
    # якорь HF Morpho на это время берётся из применённой цены. Ratio-композит — не SVR.
    if not composite:
        try:
            from workers import svr_shot as _ss
            if _ss.cutoff_for(asset) is not None:
                from cache.price_cache import mark_svr_ahead
                for _sib in _ss._siblings(asset):
                    mark_svr_ahead(_sib, round_id)
        except Exception:
            pass
    # B1: round_id включает гейт монотонности в price_cache — pending-цену больше нельзя
    # перезаписать более СТАРЫМ раундом (см. set_oracle_pending_price).
    set_oracle_pending_price(asset, price, round_id=round_id)
    if tx_hash:
        set_oracle_pending_keeper_hash(asset, tx_hash)
    from workers import svr_shot as _svr_shot
    # TP (15.10): выстрел по transmit (BR20b) — ДО пробуждения реактивного пути. Есть боевые цели —
    # пробуждение по активу откладывается на SVR_TRANSMIT_REACTIVE_DELAY_MS: замер тенью подготовки —
    # у первой цели wall 24–40 мс при CPU 8–11 мс (ждёт GIL, пока реактивный путь пересчитывает ~680
    # кандидатов того же раунда). Реактивный путь (confirm ~650 мс) прогретый выстрел не обгонит.
    _tp_delay = 0.0
    if not composite and _svr_shot.transmit_enabled():   # BR20b: фид без SVR — выстрел сразу
        try:
            _tshot = _svr_shot.on_transmit(asset, round_id, price, _to_int(log.get("blockNumber") or "0x0"))
            if _tshot and _tshot.get("borrowers"):
                _tp_delay = float(getattr(config, "SVR_TRANSMIT_REACTIVE_DELAY_MS", 40.0)) / 1000.0
            elif _tshot and _tshot.get("tp_ms"):          # TPS: тень подготовки — тот же приоритет (замер)
                _tp_delay = float(_tshot["tp_ms"]) / 1000.0
        except Exception as _se:
            print(f"[SVR_SHOT] on_transmit error {asset}: {_se}")
    if _tp_delay > 0:
        _bump("transmit_reactive_delayed")
        _t = threading.Timer(_tp_delay, notify_oracle_event, args=(asset,))
        _t.daemon = True
        _t.start()
    else:
        notify_oracle_event(asset)
    _bump("oracle_marks")
    # B4a: тень выстрела по времени — ПОСЛЕ пробуждения горячего пути, не перед ним.
    if not composite and _svr_shot.enabled():             # B4a тень / B4b боевой
        try:
            # FT (28.10): перебор книги — в потоке svr_round; лента сразу читает следующий кадр
            _on_round = (_svr_shot.on_round_async if getattr(config, "SVR_ROUND_ASYNC", True)
                         else _svr_shot.on_round)
            _on_round(asset, round_id, price, _to_int(log.get("blockNumber") or "0x0"), None, "preconf")
        except Exception as _se:
            print(f"[SVR_SHOT] on_round error {asset}: {_se}")
    print(f"[FLASHBLOCKS] oracle_preconf {asset} price={price:.4f} round={round_id} "
          f"blk={_to_int(log.get('blockNumber') or '0x0')} tx={tx_hash[:12]}"
          + (" src=stream" if log.get("_src") == "stream" else ""))


def _handle_liquidation(log: dict, topic0: str) -> None:
    topics = log.get("topics") or []
    idx = _LIQ_BORROWER_TOPIC_IDX.get(topic0, -1)
    if idx < 0 or len(topics) <= idx:
        return
    borrower = "0x" + topics[idx][-40:]
    tx_hash = (log.get("transactionHash") or "").lower()
    if _is_duplicate(("liq", borrower.lower(), tx_hash)):
        return
    protocol = _LIQ_PROTOCOL.get(topic0, "?")
    _record_preconf_liq(borrower, protocol)
    _bump("competitor_marks")
    print(f"[FLASHBLOCKS] competitor_preconf {protocol} borrower={borrower[:10]}... "
          f"tx={tx_hash[:12]} blk={_to_int(log.get('blockNumber') or '0x0')}")


def _handle_secondary_round(log: dict, agg_map: dict[str, str]) -> None:
    """BR19b: разлок Atlas во флешблоке → scheduler закрывает окно применения и будит Morpho
    сейчас, а не через ~2 с по запечатанному блоку (разбор 13.10, cbXRP round 1720)."""
    if not getattr(config, "FLASHBLOCKS_SVR_UNLOCK", True):
        return
    addr = (log.get("address") or "").lower()
    asset = agg_map.get(addr)
    if not asset:
        _bump("unlock_unknown_addr")
        return
    tx_hash = (log.get("transactionHash") or "").lower()
    if _is_duplicate(("unlock", addr, tx_hash)):
        return
    blk = _to_int(log.get("blockNumber") or "0x0")
    _bump("unlock_marks")
    print(f"[FLASHBLOCKS] unlock_preconf {asset} blk={blk} tx={tx_hash[:12]}")
    from workers import svr_apply_scheduler as _sched
    _sched.on_preconf_unlock(asset, blk, tx_hash)
    _mw_dual_unlock(addr, blk)
    _fetch_metacall_async(tx_hash)         # PL: опрос без calldata — тело metacall фоном, после разлока


def _mw_dual_unlock(agg: str, blk: int) -> None:
    """MW-PAID-D: тот же разлок будит платные выстрелы Dual-раунда Moonwell (после Morpho — там денег больше)."""
    try:
        from workers import moonwell_worker as _mw
        _mw.on_dual_unlock(agg, blk)
    except Exception as exc:                                           # noqa: BLE001
        print(f"[FLASHBLOCKS] mw dual unlock error: {type(exc).__name__}: {exc}")


def _mark_own_tx_seen(tx_hash: str, t_send: float, *, source: str, blk: str = "?") -> None:
    """Shared by the HTTP poll and the optional WS push — record + deregister once."""
    lead_ms = (time.time() - t_send) * 1000.0
    with _STATS_LOCK:
        _STATS["own_tx_preconf"] += 1
        _STATS["own_tx_lead_ms_last"] = round(lead_ms, 1)
        if source == "ws":
            _STATS["own_tx_preconf_ws"] += 1
    print(f"[FLASHBLOCKS{'_WS' if source == 'ws' else ''}] own_tx_preconf {tx_hash[:14]} "
          f"seen {lead_ms:.0f}ms after send, blk={blk}")
    deregister_pending_tx(tx_hash)


def _check_own_tx(session: requests.Session) -> None:
    """Look for our in-flight broadcasts in the preconfirmed block."""
    pending = _pending_tx_snapshot()
    if not pending:
        return
    block = _rpc(session, "eth_getBlockByNumber", ["pending", False])
    if not block:
        return
    hashes = {h.lower() for h in (block.get("transactions") or [])}
    blk = str(_to_int(block.get("number") or "0x0"))
    for tx_hash, t_send in pending.items():
        if tx_hash in hashes:
            _mark_own_tx_seen(tx_hash, t_send, source="http", blk=blk)


_near_liq_cache: tuple = (0.0, False)      # (checked_at, verdict) — снимок вотчлиста дорог


def _has_near_liq_position() -> bool:
    """G1: есть ли в Morpho-вотчлисте позиция у границы (on-chain HF < порога).

    Прежний `_is_armed()` считал «взведено» только когда уже есть присайненная или
    летящая транзакция — то есть быструю каденцию мы включали ПОСЛЕ того, как решение
    принято. В секунду transmit'а (единственную, которая и решает гонку) фид почти
    всегда стоял на IDLE=1s, то есть полблока Base терялось до старта. Наличие позиции
    у границы — это и есть «сегодня может выстрелить», и стоит она снимка вотчлиста
    раз в секунду, а не на каждый полл."""
    global _near_liq_cache
    if not getattr(config, "FLASHBLOCKS_ARM_ON_NEAR_LIQ", True):
        return False
    now = time.time()
    ts, verdict = _near_liq_cache
    if now - ts < 1.0:
        return verdict
    thr = float(getattr(config, "FLASHBLOCKS_ARM_NEAR_HF", 1.02))
    found = False
    try:
        from cache import morpho_watchlist as _mwl
        for bucket in _mwl.snapshot().values():
            for pos in bucket.values():
                hf = float(getattr(pos, "onchain_hf", 0.0) or 0.0)
                if 0.0 < hf < thr:
                    found = True
                    break
            if found:
                break
    except Exception:
        found = False
    _near_liq_cache = (now, found)
    return found


def _is_armed() -> bool:
    """Fast cadence while something could actually fire, slow otherwise."""
    with _PENDING_TX_LOCK:
        if _PENDING_TX:
            return True
    try:
        from cache import presigned_tx_cache
        if presigned_tx_cache.size() > 0:
            return True
    except Exception:
        pass
    return _has_near_liq_position()


_watch_cache: dict[tuple, list[str]] = {}


def _watch_addresses(agg_map: dict[str, str]) -> list[str]:
    """Address filter for the poll. Cached per aggregator-map size — this runs 5×/s in
    armed cadence and the protocol addresses never change at runtime."""
    moonwell_addrs: tuple[str, ...] = ()
    if getattr(config, "moonwell_mode", lambda: "off")() != "off":
        try:
            from workers import moonwell_worker as _mw
            moonwell_addrs = tuple(_mw.ocr2_aggregators())
        except Exception:
            pass
    cache_key = (len(agg_map), moonwell_addrs)
    cached = _watch_cache.get(cache_key)
    if cached is not None:
        return cached
    addrs = list(agg_map.keys())
    # M1: when disabled we do not add Moonwell addresses to the shared preconf filter.
    addrs.extend(moonwell_addrs)
    for a in (config.AAVE_POOL_ADDRESS, config.MORPHO_BLUE_ADDRESS):
        if a:
            addrs.append(a.lower())
    try:
        from services.compound_positions_fetcher import COMPOUND_MARKETS
        for m in COMPOUND_MARKETS.values():
            if m.get("comet_address"):
                addrs.append(m["comet_address"].lower())
    except Exception:
        pass
    out = sorted(set(addrs))
    _watch_cache[cache_key] = out
    return out


# BR16b (каскад 08.10 15:23): `getLogs(pending)` видит только ТЕКУЩИЙ блок — хвост
# флешблоков, запечатанных между поллами, и целиком пропущенные блоки теряются (блок
# 52341831: 10 чужих ликвидаций, ни одной в ленте). При смене pending-блока дочитываем
# ликвидации предыдущих блоков диапазоном; дубли отсекает дедуп по (borrower, tx).
_CATCHUP_MAX_BLOCKS = int(getattr(config, "FLASHBLOCKS_LIQ_CATCHUP_BLOCKS", 5))
_catchup_last_blk: int = 0


def _catchup_liquidations(session: requests.Session, agg_map: dict[str, str],
                          new_blk: int) -> None:
    global _catchup_last_blk
    prev = _catchup_last_blk
    if new_blk <= prev:
        return
    _catchup_last_blk = new_blk
    if prev <= 0 or _CATCHUP_MAX_BLOCKS <= 0:
        return
    frm = max(prev, new_blk - _CATCHUP_MAX_BLOCKS)
    try:
        logs = _rpc(session, "eth_getLogs", [{
            "fromBlock": hex(frm),
            "toBlock":   hex(new_blk - 1),
            "address":   _watch_addresses(agg_map),
            "topics":    [[_T_AAVE_LIQ, _T_MORPHO_LIQ, _T_COMET_ABSORB]],
        }]) or []
    except Exception as e:
        _bump("catchup_errors")
        print(f"[FLASHBLOCKS] liq catchup {frm}..{new_blk - 1} error: {type(e).__name__}: "
              f"{str(e)[:100]}")
        return
    _bump("catchup_polls")
    for log in logs:
        try:
            t0 = ((log.get("topics") or [""])[0]).lower()
            if t0 in _LIQ_BORROWER_TOPIC_IDX:
                _handle_liquidation(log, t0)
        except Exception as e:
            print(f"[FLASHBLOCKS] liq catchup dispatch error: {type(e).__name__}: {e}")


def _poll_once(session: requests.Session, agg_map: dict[str, str]) -> None:
    logs = _rpc(session, "eth_getLogs", [{
        "fromBlock": "pending",
        "toBlock":   "pending",
        "address":   _watch_addresses(agg_map),
        "topics":    [[_T_ANSWER_UPDATED, _T_SECONDARY_ROUND,
                       _T_AAVE_LIQ, _T_MORPHO_LIQ, _T_COMET_ABSORB]],
    }]) or []
    _bump("polls")
    if logs:
        _bump("logs_seen", len(logs))
        _pblk = _to_int(logs[0].get("blockNumber") or "0x0")
        with _STATS_LOCK:
            _STATS["last_pending_block"] = _pblk
        if _pblk > 0:
            _catchup_liquidations(session, agg_map, _pblk)
    # BR20a: разлок — ПОСЛЕ всех ликвидаций выборки. Atlas разлочивает и ликвидирует одной
    # транзакцией (SecondaryRoundIdUpdated раньше Liquidate по logIndex), а выстрел по разлоку
    # обязан знать, кого Atlas уже взял.
    unlocks: list = []
    if _doorbell_want:
        _doorbell_seen({(l.get("transactionHash") or "").lower() for l in logs})
    for log in logs:
        try:
            topics = log.get("topics") or []
            if not topics:
                continue
            # B1: курсор по блоку ПЕРЕД любым разбором — переигранный лог не должен ни
            # арминг ставить, ни pending-цену писать, ни в конкурентов попадать.
            if _block_is_stale(_to_int(log.get("blockNumber") or "0x0")):
                continue
            t0 = topics[0].lower()
            if t0 == _T_ANSWER_UPDATED:
                _handle_answer_updated(log, agg_map)
            elif t0 == _T_SECONDARY_ROUND:
                unlocks.append(log)
            elif t0 in _LIQ_BORROWER_TOPIC_IDX:
                _handle_liquidation(log, t0)
        except Exception as e:
            # Never swallow silently — a decode change must be visible, not invisible
            # ([[feedback-breakdown-silent-skip-fix]]).
            print(f"[FLASHBLOCKS] log dispatch error: {type(e).__name__}: {e}")
    for log in unlocks:
        try:
            _handle_secondary_round(log, agg_map)
        except Exception as e:
            print(f"[FLASHBLOCKS] log dispatch error: {type(e).__name__}: {e}")
    _check_own_tx(session)


def _mark_healthy(healthy: bool) -> None:
    now = time.time()
    with _STATS_LOCK:
        since = _STATS["healthy_since"]
        if healthy and since == 0:
            _STATS["healthy_since"] = now
        elif not healthy and since > 0:
            _STATS["total_healthy_sec"] += now - since
            _STATS["healthy_since"] = 0.0


_rl_last = [time.time()]
_rl_prev: dict = {}


def _rl_report() -> None:
    """RL: строка раз в 60 с — опросы, ошибки, 429 по узлам, секунды слепоты (в обоих состояниях флага)."""
    _rl_last[0] = time.time()
    st = get_feed_stats()
    cur = {"polls": st.get("polls", 0) or 0, "poll_errors": st.get("poll_errors", 0) or 0,
           "blind_ms": st.get("blind_ms", 0) or 0}
    d = {k: cur[k] - _rl_prev.get(k, 0) for k in cur}
    _rl_prev.update(cur)
    eps = " ".join(f"{(u.split('//')[-1].split('/')[0])[:22]}={v.get('ok', 0)}/{v.get('err', 0)}/{v.get('err429', 0)}"
                   for u, v in (st.get("endpoints") or {}).items())
    print(f"[FLASHBLOCKS] poll 60s: polls={d['polls']} errors={d['poll_errors']} blind={d['blind_ms'] / 1000:.1f}s "
          f"| узлы ok/err/429 всего: {eps}")


def _denim(takeover: bool) -> bool:
    """С4a: новый путь Denim (services/denim_feed). takeover — включён и поток живой (опросу молчать);
    иначе — только включён (флешблоков больше нет, звонку подключаться не к чему)."""
    try:
        from services import denim_feed as _dn
        return _dn.takes_over() if takeover else _dn.active()
    except Exception:
        return False


def flashblocks_feed_worker() -> None:
    """Thread entry point (main.py). Polls the preconfirmed block for oracle updates,
    competitor liquidations and our own in-flight broadcasts."""
    if not config.FLASHBLOCKS_FEED_ENABLED or not _preconf_urls():
        print("[FLASHBLOCKS] disabled (FLASHBLOCKS_FEED_ENABLED / RPC_FLASHBLOCKS_PRECONF unset)")
        return

    _health.register("flashblocks_feed")
    print(f"[FLASHBLOCKS] feed worker started — sources: "
          f"{' → '.join(u.split('//')[-1].split('/')[0] for u in _preconf_urls())} "
          f"(armed {config.FLASHBLOCKS_POLL_ARMED_SEC}s / idle {config.FLASHBLOCKS_POLL_IDLE_SEC}s, "
          f"timeout {_REQ_TIMEOUT:.1f}s, max backoff {_MAX_BACKOFF:.1f}s)")

    session = requests.Session()
    backoff = 0.0
    last_aggr_try = 0.0
    standby = False

    while not KILL_EVENT.is_set():
        _health.heartbeat("flashblocks_feed")

        # С4a: после Denim сигнал несёт поток logs/newHeads; опрос — резерв на время, пока поток лежит
        if _denim(takeover=True) != standby:
            standby = not standby
            print("[FLASHBLOCKS] Denim: поток logs/newHeads живой — опрос pending в резерве" if standby
                  else "[FLASHBLOCKS] Denim: поток logs/newHeads молчит — опрос pending (= latest) снова работает")
        if standby:
            KILL_EVENT.wait(timeout=0.2)
            continue

        agg_map = get_aggregator_map()
        if not agg_map and (time.time() - last_aggr_try) > _AGGR_RETRY_SEC:
            last_aggr_try = time.time()
            try:
                agg_map = resolve_aggregators()
            except Exception as e:
                print(f"[FLASHBLOCKS] aggregator resolution failed: {e}")

        try:
            _poll_once(session, agg_map)
            with _STATS_LOCK:
                _STATS["consecutive_errors"] = 0
            _mark_healthy(True)
            backoff = 0.0
        except Exception as e:
            _bump("poll_errors")
            with _STATS_LOCK:
                _STATS["consecutive_errors"] += 1
                _STATS["last_error"] = f"{type(e).__name__}: {_mask(e)[:90]}"
                n_err = _STATS["consecutive_errors"]
                _STATS["total_degraded_sec"] += max(backoff, 0.0)
            _mark_healthy(False)
            if _is_429(e):                         # RL: лимит — короткий откат, узел вернётся через 0.5 с
                backoff = min(_MAX_BACKOFF, max(backoff, float(getattr(config, "FLASHBLOCKS_429_BACKOFF_SEC", 0.3))))
            else:
                backoff = min(_MAX_BACKOFF, (backoff or 0.5) * 2)
            _bump("blind_ms", int(backoff * 1000))
            if n_err in (1, 5) or n_err % 50 == 0:
                print(f"[FLASHBLOCKS] poll error #{n_err}: {type(e).__name__}: "
                      f"{_mask(e)[:120]} — backoff {backoff:.1f}s")

        if time.time() - _rl_last[0] >= 60.0:
            _rl_report()
        interval = (config.FLASHBLOCKS_POLL_ARMED_SEC if _is_armed()
                    else config.FLASHBLOCKS_POLL_IDLE_SEC)
        if backoff <= 0 and _doorbell_live():
            # FD: звонок потока флешблоков будит опрос сразу; tx звонка ещё не видна в pending
            # (узел не успел) — короткий повтор вместо полного интервала.
            _DOORBELL.wait(timeout=_DOORBELL_RETRY_SEC if _doorbell_pending() else interval)
            _DOORBELL.clear()
        else:
            KILL_EVENT.wait(timeout=max(interval, backoff))

    _mark_healthy(False)
    print("[FLASHBLOCKS] feed worker stopped")


# ── Optional WS complement (own-tx signal only, see module header) ───────────

def _handle_ws_frame(raw: str) -> None:
    try:
        msg = json.loads(raw)
    except (TypeError, ValueError):
        return
    result = (msg.get("params") or {}).get("result") or {}
    tx_list = result.get("transactions") or []
    if not tx_list:
        return
    pending = _pending_tx_snapshot()
    if not pending:
        return
    hashes = {
        tx["hash"].lower() for tx in tx_list
        if isinstance(tx, dict) and tx.get("hash")
    }
    if not hashes:
        return
    blk = str(_to_int(result.get("number") or "0x0"))
    for tx_hash, t_send in pending.items():
        if tx_hash in hashes:
            _mark_own_tx_seen(tx_hash, t_send, source="ws", blk=blk)


def _flashblocks_ws_loop(url: str) -> None:
    """Blocking reconnect loop — run inside its own daemon thread. Subscribes to
    `newFlashblocks` and matches frames against our own in-flight broadcasts only;
    never touches the oracle/competitor signals (see module header for why)."""
    from websockets.exceptions import ConnectionClosed
    from websockets.sync.client import connect

    backoff = 0.0
    while not KILL_EVENT.is_set():
        try:
            with connect(url, open_timeout=8.0, close_timeout=2.0) as ws:
                ws.send(json.dumps({
                    "jsonrpc": "2.0", "id": 1, "method": "eth_subscribe",
                    "params": ["newFlashblocks"],
                }))
                first = json.loads(ws.recv(timeout=8.0))
                if "error" in first:
                    raise RuntimeError(f"newFlashblocks subscribe rejected: {first['error']}")
                print("[FLASHBLOCKS_WS] subscribed to newFlashblocks")
                backoff = 0.0
                while not KILL_EVENT.is_set():
                    _health.heartbeat("flashblocks_ws")
                    try:
                        raw = ws.recv(timeout=10.0)
                    except TimeoutError:
                        # No frame in 10s is normal at idle (no live block activity
                        # burst) — not a connection error, just keep waiting.
                        continue
                    _handle_ws_frame(raw)
        except ConnectionClosed:
            pass
        except Exception as e:
            print(f"[FLASHBLOCKS_WS] error: {type(e).__name__}: {_mask(e)[:120]}")
        if KILL_EVENT.is_set():
            break
        backoff = min(_MAX_BACKOFF, (backoff or 0.5) * 2)
        KILL_EVENT.wait(timeout=backoff)


def flashblocks_ws_worker() -> None:
    """Thread entry point (main.py). No-op unless RPC_FLASHBLOCKS_PRECONF_WS is set
    (paid Alchemy key, .env only — see config.py). Purely additive to
    flashblocks_feed_worker: same own-tx signal, pushed instead of polled."""
    url = getattr(config, "RPC_FLASHBLOCKS_PRECONF_WS", "")
    if not config.FLASHBLOCKS_FEED_ENABLED or not url:
        print("[FLASHBLOCKS_WS] disabled (FLASHBLOCKS_FEED_ENABLED / RPC_FLASHBLOCKS_PRECONF_WS unset)")
        return

    _health.register("flashblocks_ws")
    print("[FLASHBLOCKS_WS] worker started")
    _flashblocks_ws_loop(url)
    print("[FLASHBLOCKS_WS] worker stopped")


# ── FD (15.10): «звонок» официального потока флешблоков ─────────────────────────
# HTTP-опрос pending (0.2 с взведённый / 1 с в покое, откат по 429) видел transmit на 59–235 мс позже
# push-потока Base (замер 15.10, p50 159 мс; в пролив — с 429 и откатами до 1 с). Поток шлёт каждый
# флешблок сырыми tx (brotli). Ищем селекторы OCR2 transmit и Atlas metacall (разлок) и будим опрос
# сразу; разбор, цены и решения — прежний _poll_once. Поток упал — всё работает по таймеру, как было.
_DOORBELL = threading.Event()
_DOORBELL_RETRY_SEC = float(getattr(config, "FLASHBLOCKS_DOORBELL_RETRY_MS", 50.0)) / 1000.0
_DOORBELL_TTL_SEC = float(getattr(config, "FLASHBLOCKS_DOORBELL_TTL_MS", 600.0)) / 1000.0
_DOORBELL_SELECTORS = tuple(s.lower().removeprefix("0x") for s in
                            getattr(config, "FLASHBLOCKS_DOORBELL_SELECTORS", ("0x6fadcf72", "0x4317ca01", "0xb1dc65a4")))
_doorbell_lock = threading.Lock()
_doorbell_want: dict = {}                  # tx_hash → monotonic звонка
_doorbell_up = [0.0]                       # monotonic последнего кадра потока (0 — потока нет)
_doorbell_lat: list = []                   # мс звонок → опрос увидел (для строки раз в 60 с)


def _doorbell_live() -> bool:
    return bool(getattr(config, "FLASHBLOCKS_DOORBELL", True)) and \
        _doorbell_up[0] > 0 and time.monotonic() - _doorbell_up[0] < 5.0


def _doorbell_pending() -> bool:
    """Есть tx звонка, которую опрос ещё не увидел (и звонок не протух)."""
    now = time.monotonic()
    with _doorbell_lock:
        for h in [h for h, t in _doorbell_want.items() if now - t > _DOORBELL_TTL_SEC]:
            _doorbell_want.pop(h)
            _bump("doorbell_expired")
        return bool(_doorbell_want)


def _doorbell_seen(hashes: set) -> None:
    now = time.monotonic()
    with _doorbell_lock:
        for h in hashes & set(_doorbell_want):
            _doorbell_lat.append((now - _doorbell_want.pop(h)) * 1000.0)
            _bump("doorbell_hits")


def _doorbell_watched() -> tuple:
    """Адреса фильтра опроса (агрегаторы, Moonwell, протоколы) без 0x, нижний регистр."""
    try:
        return tuple(a.lower().removeprefix("0x") for a in _watch_addresses(get_aggregator_map()))
    except Exception:
        return ()


_frame_meta = [(0, -1, None)]         # FBLAT: (блок, index, ts) последнего разобранного кадра


def _v6_frame() -> None:
    try:
        from workers import v6_batch
        v6_batch.on_frame()
    except Exception:
        pass
_frame_txs: list = [()]               # FX: сырые tx текущего кадра (для хвоста после transmit)


def _doorbell_frame(raw) -> int:
    """Кадр потока → число tx-звонков (селектор в сырой tx). Хэш = keccak сырой tx."""
    _v6_frame()                            # V6: «стоящий» выстрел — сразу по приходу кадра, до разбора
    if isinstance(raw, (bytes, bytearray)):
        import brotli
        raw = brotli.decompress(raw)
    msg = json.loads(raw)
    try:                                   # FBLAT: блок/индекс/ts кадра — в сводку frames 60s
        _b = msg.get("base") or {}
        _ts = _b.get("timestamp")
        _ts = (int(_ts, 16) if isinstance(_ts, str) else int(_ts)) if _ts else None
        _frame_meta[0] = (int((msg.get("metadata") or {}).get("block_number") or 0),
                          int(msg.get("index", -1)), _ts)
    except Exception:
        _frame_meta[0] = (0, -1, None)
    txs = (msg.get("diff") or {}).get("transactions") or []
    _frame_txs[0] = txs
    hits = [tx for tx in txs if isinstance(tx, str) and any(sel in tx for sel in _DOORBELL_SELECTORS)]
    if not hits:
        return 0
    # Только наши фиды: адрес из фильтра опроса — в `to` (transmit) или в calldata (metacall Atlas несёт
    # адрес агрегатора внутри). Чужой transmit опрос не увидит никогда — звонок по нему = пустые опросы.
    watched = _doorbell_watched()
    hits = [tx for tx in hits if any(a in tx.lower() for a in watched)]
    if not hits:
        _bump("doorbell_foreign")
        return 0
    now = time.monotonic()
    with _doorbell_lock:
        for tx in hits:
            _doorbell_want["0x" + Web3.keccak(hexstr=tx).hex().removeprefix("0x").lower()] = now
    _bump("doorbell_rings", len(hits))
    _DOORBELL.set()          # опрос будим всё равно: разлоки Atlas, ликвидации, запасной путь
    blk = int((msg.get("metadata") or {}).get("block_number") or 0)
    agg_map = get_aggregator_map()
    done: set = set()
    if bool(getattr(config, "FLASHBLOCKS_STREAM_UNLOCK", True)):
        for tx in hits:
            if _METACALL_SEL in tx:
                done.add(tx)                      # метакол несёт forward(transmit) внутри — не transmit-путь
                try:
                    _doorbell_unlock(tx, blk, agg_map)
                except Exception as e:
                    _bump("fu_errors")
                    print(f"[FLASHBLOCKS_DOORBELL] unlock decode error: {type(e).__name__}: {str(e)[:100]}")
    if bool(getattr(config, "FLASHBLOCKS_STREAM_TRANSMIT", True)):
        for tx in hits:
            if tx not in done and (_FWD_SEL in tx or _OCR2_SEL in tx):
                try:
                    _doorbell_transmit(tx, blk, agg_map)
                except Exception as e:
                    _bump("ft_errors")
                    print(f"[FLASHBLOCKS_DOORBELL] transmit decode error: {type(e).__name__}: {str(e)[:100]}")
    return len(hits)


# ── FT (пролив 15.10): выстрел по transmit прямо из кадра потока ─────────────────
# 52641031 / 52641556: transmit idx 295 / 1323 → бэкраны конкурентов idx 297–298 / 1324–1325
# (следующий флешблок), наши — idx 385 / следующий блок. В журнале transmit и уже вошедшие
# чужие ликвидации приходили ОДНИМ опросом: звонок → опрос 40–513 мс, 25% звонков протухали
# (429 узлов). Кадр несёт сырую tx — цена из calldata (G7: forward → OCR2 report → медиана
# наблюдений = answer AnswerUpdated до wei), round = последний виденный + 1. Готовый лог идёт
# в тот же _handle_answer_updated, что и опрос; опрос потом отсекается дедупом по хэшу tx.
_FWD_SEL, _OCR2_SEL = "6fadcf72", "b1dc65a4"
_last_round: dict[str, tuple[int, int]] = {}      # агрегатор → (последний roundId, блок)
_stream_last: dict[str, tuple[int, float]] = {}   # агрегатор → (answer, monotonic) последнего из кадра
_last_round_lock = threading.Lock()
# RG (пролив 24.10 15:16, cbETH): опрос принёс лог раунда 36072 раньше кадра, копия той же tx из потока
# прибавила +1 ещё раз → следующий transmit угадан 36074 (в цепи 36073), on_transmit отбросил 7 прогретых
# целей по round_gap ($2.7k бэкранерам). За день 46/81 transmit cbETH. Tx, раунд которой уже учтён, не считаем.
_counted_tx: dict[str, float] = {}                # хэш transmit-tx → monotonic, когда её раунд учтён
_COUNTED_TX_TTL = 120.0


def _count_tx(tx_hash: str) -> bool:
    """Отметить tx как учтённую в счёте раундов (под _last_round_lock). True — уже была учтена."""
    if not tx_hash:
        return False
    now = time.monotonic()
    if len(_counted_tx) > 512:
        for k in [k for k, t in _counted_tx.items() if now - t > _COUNTED_TX_TTL]:
            _counted_tx.pop(k, None)
    ts = _counted_tx.get(tx_hash)
    _counted_tx[tx_hash] = now
    return ts is not None and now - ts < _COUNTED_TX_TTL


def _note_round(addr: str, round_id: int, blk: int, tx_hash: str = "") -> None:
    with _last_round_lock:
        _count_tx(tx_hash)
        prev = _last_round.get(addr)
        if prev is None or round_id > prev[0]:
            _last_round[addr] = (round_id, blk)


def _raw_tx_to_input(raw_hex: str) -> tuple[str, bytes] | None:
    """Сырая подписанная tx (legacy / type 1 / type 2) → (to, calldata)."""
    import rlp
    b = bytes.fromhex(raw_hex[2:] if raw_hex.startswith("0x") else raw_hex)
    if not b:
        return None
    if b[0] == 0x02:
        f = rlp.decode(b[1:])
        to, data = f[5], f[7]
    elif b[0] == 0x01:
        f = rlp.decode(b[1:])
        to, data = f[4], f[6]
    elif b[0] >= 0xc0:
        f = rlp.decode(b)
        to, data = f[3], f[5]
    else:
        return None                               # deposit (0x7e) и прочие — не transmit
    if len(to) != 20:
        return None
    return "0x" + bytes(to).hex(), bytes(data)


def decode_transmit(to: str, data: bytes) -> tuple[str, int] | None:
    """(агрегатор, медиана) из calldata OCR2 transmit (напрямую или через forward)."""
    from eth_abi import decode
    agg = (to or "").lower()
    if data[:4].hex() == _FWD_SEL:
        target, data = decode(["address", "bytes"], data[4:])
        agg = target.lower()
    if data[:4].hex() != _OCR2_SEL:
        return None
    _, report, _, _, _ = decode(["bytes32[3]", "bytes", "bytes32[]", "bytes32[]", "bytes32"], data[4:])
    _, _, obs, _ = decode(["uint32", "bytes32", "int192[]", "int192"], report)
    if not obs:
        return None
    return agg, int(obs[len(obs) // 2])


def _doorbell_transmit(raw_hex: str, blk: int, agg_map: dict[str, str]) -> bool:
    """Сырая tx кадра → синтетический AnswerUpdated → _handle_answer_updated. True — отдали."""
    if _block_is_stale(blk):
        return False
    parsed = _raw_tx_to_input(raw_hex)
    if parsed is None:
        return False
    dec = decode_transmit(*parsed)
    if dec is None:
        return False
    agg, answer = dec
    now = time.monotonic()
    tx_hash = "0x" + Web3.keccak(hexstr=raw_hex).hex().removeprefix("0x").lower()
    with _last_round_lock:
        if _count_tx(tx_hash):
            # RG: раунд этой tx уже пришёл из лога опроса (или из прошлого кадра) — не угадывать заново
            _bump("ft_seen")
            return False
        last = _last_round.get(agg)
        # Два трансмиттера шлют один отчёт в один флешблок, второй ревертит (живой кадр 15.10,
        # агрегатор 0xe5ec87a3: две tx одной цены в idx 10, вторая status=0). Та же цена того же
        # агрегатора за 4 с — дубль, не новый раунд.
        dup = _stream_last.get(agg)
        if dup is not None and dup[0] == answer and now - dup[1] < 4.0:
            _bump("ft_dup")
            return False
        if last is not None and answer > 0:
            _stream_last[agg] = (answer, now)
            # Угаданный раунд считаем последним: опрос мог не увидеть настоящий лог, и следующий
            # transmit иначе получил бы тот же номер и утонул в дедупе (oracle, addr, round).
            _last_round[agg] = (last[0] + 1, blk)
    if last is None or answer <= 0:
        _bump("ft_no_round")
        return False                              # раунд неизвестен — решит опрос, как было
    # MW-STREAM (23.10): data = updatedAt = block.timestamp блока кадра (OCR2/Dual эмитят его же; в Base
    # ts(b) = GENESIS + 2·b — сверено с логом 52959138; после Denim — services/base_time). Без data Moonwell-хук молча отбрасывал stream-копию,
    # а опросную резал дедуп tx ниже → с 15.10 MW-D не видел ~90% Dual-раундов.
    upd = _base_time.ts(blk)
    log = {"address": agg,
           "topics": [_T_ANSWER_UPDATED, "0x" + answer.to_bytes(32, "big", signed=True).hex(),
                      "0x" + (last[0] + 1).to_bytes(32, "big").hex()],
           "data": "0x" + upd.to_bytes(32, "big").hex(),
           "blockNumber": hex(blk), "transactionHash": tx_hash, "_src": "stream"}
    _handle_answer_updated(log, agg_map)
    _bump("ft_direct")
    try:
        _fx_transmit(agg_map.get(agg, agg[:10]), tx_hash)
    except Exception:
        pass
    return True


# ── FU (15.10): разлок Atlas прямо из кадра потока ──────────────────────────────
# Реплей PR1303-R: раунд cbXRP 02:24 (52620863) — Atlas в своей tx разлока взял одного заёмщика ($18.5k),
# 13 остальных ($7.1k, исполнимо нашим кодом) бэкранеры взяли в 1–5 tx за разлоком. Разлок мы видели опросом
# (40–513 мс после кадра). Метакол Atlas (0x4317ca01) несёт адрес Dual-агрегатора (31/31 метакол дня — ровно
# один, всегда Dual) → тот же on_preconf_unlock, что у опроса, сразу. Кого Atlas возьмёт, из calldata НЕ узнать:
# все 13 добитых cbXRP лежали в первой ставке солвера рядом со взятым — поэтому подписанные выстрелы раунда
# уходят все; взятая Atlas цель = MorphoSkipped (~40k газа ≈ 1–2% приза при ставке от полного газа), а Atlas
# оставляет ~10% денег разлоков (сегодня $7.5k из $78k) — выстрел в плюсе по ожиданию.
_METACALL_SEL = "4317ca01"


def _doorbell_unlock(raw_hex: str, blk: int, agg_map: dict[str, str]) -> int:
    """Сырая tx кадра → разлок Dual-фида(ов) → svr_apply_scheduler.on_preconf_unlock. Число разлоков."""
    if not (getattr(config, "FLASHBLOCKS_SVR_UNLOCK", True) and getattr(config, "FLASHBLOCKS_STREAM_UNLOCK", True)):
        return 0
    if _block_is_stale(blk):
        return 0
    parsed = _raw_tx_to_input(raw_hex)
    if parsed is None or parsed[1][:4].hex() != _METACALL_SEL:
        return 0
    body = parsed[1].hex()
    tx_hash = "0x" + Web3.keccak(hexstr=raw_hex).hex().removeprefix("0x").lower()
    note_metacall(body, tx_hash)           # MR: до on_preconf_unlock — on_unlock читает его сразу
    dual = set(getattr(config, "DUAL_AGGREGATOR_ASSETS", ()) or ())
    n = 0
    for agg, asset in agg_map.items():
        if asset not in dual or agg.lower().removeprefix("0x") not in body:
            continue
        if _is_duplicate(("unlock", agg.lower(), tx_hash)):      # тот же ключ, что у опроса
            continue
        _bump("unlock_marks")
        _bump("fu_direct")
        # FBLAT: печать — после разлока: выстрелы раунда уходят в секвенсер внутри on_preconf_unlock,
        # а print идёт через посимвольный TeeLogger под общим замком (в каскаде его держат десятки строк)
        _t_seen = time.time()
        from workers import svr_apply_scheduler as _sched
        _sched.on_preconf_unlock(asset, blk, tx_hash)
        _mw_dual_unlock(agg, blk)
        print(f"[FLASHBLOCKS] unlock_preconf {asset} blk={blk} tx={tx_hash[:12]} src=stream "
              f"recv→seen={(_t_seen - _frame_recv_t[0]) * 1000 if _frame_recv_t[0] else -1:.1f}ms")
        try:
            _fx_transmit(asset, tx_hash, "unlock")
        except Exception:
            pass
        n += 1
    return n


# FBLAT (18.10): кадр потока — когда пришёл относительно блока и сколько мы его разбирали.
# Сборка блока N идёт в [ts(N)−2; ts(N)]; кадр index 0 (только системные tx) уходит в начале сборки —
# off0 = t_recv − (ts(N) − 2) — верхняя граница доставки кадра до нас. handler — разбор кадра в потоке
# звонка (brotli + json + поиск селекторов + разлок/transmit), recv→direct — от кадра до выстрела в секвенсер.
_frame_recv_t = [0.0]                 # time.time() приёма текущего кадра (поток звонка один)
_frame_stats = {"n": 0, "off0": [], "handler": [], "direct": [], "ts": {}}
_frame_lock = threading.Lock()


def frame_recv_time() -> float:
    """time.time() приёма кадра, который сейчас разбирается (0 — вне разбора)."""
    return _frame_recv_t[0]


def note_direct(t_recv: float, now: float | None = None, tx_hash: str = "") -> None:
    if t_recv > 0:
        with _frame_lock:
            _frame_stats["direct"].append(((now or time.time()) - t_recv) * 1000.0)
    if tx_hash:
        with _frame_lock:
            _fx_own[tx_hash.lower()] = time.monotonic()


# FX (25.10, AERO 0xcEEA5c19 блок 53069199): transmit — хвост кадра k (idx 115), конкурент — голова k+1
# (idx 116, tip 4.61 gwei), наш выстрел — следующий блок idx 4. Кадры k и k+1 легли в журнал с разницей
# 15 мс, а печать идёт через общий замок TeeLogger — кто опоздал (поток или мы), из журнала не понять.
# transmit_frame / unlock_frame (разлок Atlas, Dual): номер кадра и время приёма от начала сборки блока
# (rel; ts(N) = GENESIS + 2·N); lag = rel − обычное rel кадра того же номера (EWMA по всем кадрам потока;
# живой замер 25.10: кадры через 130–185 мс, не 200 — фиксированная сетка врёт); fx_trail: FX_TRAIL
# следующих кадров — приём, число tx, tip головы (ставка, которую надо было перебить) и наше место.
_FX_TRAIL = int(getattr(config, "FLASHBLOCKS_FX_TRAIL", 4))
_FX_ALPHA = 0.05
_fx_base: dict[int, float] = {}       # index кадра → EWMA rel, мс (поток звонка)
# FX3 (25.10 13:08 AERO: кадры 4 и 5 пришли пачкой, 840/841 мс): recv = возврат ws.recv(), а не приход в сокет.
# wait — сколько recv ждал кадр (≈0 — кадр уже лежал в очереди); busy — сколько поток звонка был занят
# прошлым кадром (разбор + выстрел + печать под замком TeeLogger). Опоздание ≈ busy при wait≈0 — тормозим мы;
# busy мал, а кадр всё равно поздно — пачку прислал источник.
_fx_io = [(-1.0, -1.0)]               # (wait, busy) мс текущего кадра
_fx_trail = {"left": 0, "key": (0, -1), "asset": ""}
_fx_own: dict[str, float] = {}        # хэш нашего выстрела → monotonic (note_direct)


def _fx_hms(t: float) -> str:
    return time.strftime("%H:%M:%S", time.gmtime(t)) + f".{int(t * 1000) % 1000:03d}"


def _fx_rel(blk: int, t_recv: float) -> float | None:
    if not blk or t_recv <= 0:
        return None
    return (t_recv - (_base_time.t(blk) - _base_time.step_sec(blk))) * 1000.0


def _fx_base_note(blk: int, idx: int, t_recv: float) -> None:
    """Каждый кадр потока (до разбора следующего): обычное rel кадра этого номера."""
    rel = _fx_rel(blk, t_recv)
    if rel is None or idx < 0 or not (0.0 <= rel <= 4000.0):
        return
    b = _fx_base.get(idx)
    _fx_base[idx] = rel if b is None else b + _FX_ALPHA * (rel - b)


def _fx_timing(blk: int, idx: int, t_recv: float) -> str:
    rel = _fx_rel(blk, t_recv)
    if rel is None:
        return f"recv={_fx_hms(t_recv) if t_recv > 0 else '?'}"
    b = _fx_base.get(idx)
    wait, busy = _fx_io[0]
    return (f"recv={_fx_hms(t_recv)} rel={rel:.0f}ms "
            f"lag={'?' if b is None else f'{rel - b:+.0f}'}ms wait={wait:.0f}ms busy={busy:.0f}ms")


def _fx_transmit(asset: str, tx_hash: str, kind: str = "transmit") -> None:
    """Кадр с transmit / разлоком нашего фида (поток звонка, после выстрела) → строка и хвост кадров."""
    blk, idx, _ts = _frame_meta[0]
    t_recv = _frame_recv_t[0]
    print(f"[FLASHBLOCKS] {kind}_frame {asset} blk={blk} idx={idx} {_fx_timing(blk, idx, t_recv)} "
          f"handled={(time.time() - t_recv) * 1000 if t_recv > 0 else -1:.0f}ms tx={tx_hash[:12]}")
    if _FX_TRAIL > 0:
        _fx_trail.update(left=_FX_TRAIL, key=(blk, idx), asset=asset)


def _fx_head_tip_gwei(raw_hex: str) -> float | None:
    import rlp
    b = bytes.fromhex(raw_hex[2:] if raw_hex.startswith("0x") else raw_hex)
    if not b or b[0] == 0x7e:
        return None                               # deposit — не ставка
    if b[0] == 0x02:
        return int.from_bytes(rlp.decode(b[1:])[2], "big") / 1e9
    if b[0] == 0x01:
        return int.from_bytes(rlp.decode(b[1:])[2], "big") / 1e9
    if b[0] >= 0xc0:
        return int.from_bytes(rlp.decode(b)[1], "big") / 1e9
    return None


def _fx_frame(t_recv: float) -> None:
    """Поток звонка, после разбора кадра: хвост кадров за transmit (не дольше FX_TRAIL кадров)."""
    if _fx_trail["left"] <= 0:
        return
    blk, idx, _ts = _frame_meta[0]
    if (blk, idx) == _fx_trail["key"] or not blk:
        return
    _fx_trail["left"] -= 1
    txs = [tx for tx in (_frame_txs[0] or ()) if isinstance(tx, str)]
    now = time.monotonic()
    with _frame_lock:
        for k in [k for k, t in _fx_own.items() if now - t > 30.0]:
            _fx_own.pop(k, None)
        own = set(_fx_own)
    head, ours = None, []
    for i, tx in enumerate(txs):
        if head is None:
            try:
                head = _fx_head_tip_gwei(tx)
            except Exception:
                pass
        if own and "0x" + Web3.keccak(hexstr=tx).hex().removeprefix("0x").lower() in own:
            ours.append(i)
    print(f"[FLASHBLOCKS] fx_trail {_fx_trail['asset']} blk={blk} idx={idx} {_fx_timing(blk, idx, t_recv)} "
          f"n={len(txs)} head_tip={'—' if head is None else f'{head:.4g}'}gwei ours={ours or '—'}")


def _frame_note(msg_blk: int, idx: int, ts: int | None, t_recv: float, handler_ms: float) -> None:
    with _frame_lock:
        st = _frame_stats
        st["n"] += 1
        st["handler"].append(handler_ms)
        if idx == 0 and ts:
            st["off0"].append((t_recv - (ts - 2.0)) * 1000.0)


def _q(v: list) -> str:
    if not v:
        return "-"
    v = sorted(v)
    return f"p50={v[len(v) // 2]:.0f} p90={v[int(len(v) * 0.9)]:.0f} max={v[-1]:.0f}"


def _frame_report() -> None:
    with _frame_lock:
        st = dict(_frame_stats)
        _frame_stats.update(n=0, off0=[], handler=[], direct=[])
    h = sorted(st["handler"])
    print(f"[FLASHBLOCKS] frames 60s: n={st['n']} off0 {_q(st['off0'])}ms | handler "
          f"p50={h[len(h) // 2] if h else 0:.1f} max={h[-1] if h else 0:.1f}ms | recv→direct {_q(st['direct'])}ms")


def _doorbell_report() -> None:
    with _doorbell_lock:
        lat, _doorbell_lat[:] = sorted(_doorbell_lat), []
    if lat:
        st = get_feed_stats()
        print(f"[FLASHBLOCKS] doorbell 60s: hits={len(lat)} ring→seen p50={lat[len(lat) // 2]:.0f}ms "
              f"max={lat[-1]:.0f}ms | rings={st.get('doorbell_rings', 0)} expired={st.get('doorbell_expired', 0)} "
              f"foreign={st.get('doorbell_foreign', 0)} | transmit из потока: direct={st.get('ft_direct', 0)} "
              f"no_round={st.get('ft_no_round', 0)} err={st.get('ft_errors', 0)} | разлок из потока: "
              f"direct={st.get('fu_direct', 0)} err={st.get('fu_errors', 0)}")


def flashblocks_doorbell_worker() -> None:
    """Поток FD (main.start_workers). Флаг FLASHBLOCKS_DOORBELL=0 — не подключается."""
    url = getattr(config, "FLASHBLOCKS_DOORBELL_URL", "")
    if not (config.FLASHBLOCKS_FEED_ENABLED and getattr(config, "FLASHBLOCKS_DOORBELL", True) and url):
        print("[FLASHBLOCKS_DOORBELL] disabled")
        return
    try:
        import brotli  # noqa: F401
    except Exception:
        print("[FLASHBLOCKS_DOORBELL] disabled: нет модуля brotli (pip install brotli)")
        return
    from websockets.exceptions import ConnectionClosed
    from websockets.sync.client import connect

    print(f"[FLASHBLOCKS_DOORBELL] worker started — {url.split('//')[-1].split('/')[0]}, "
          f"selectors {','.join(_DOORBELL_SELECTORS)}")
    backoff, last_rep, n_err = 0.0, time.monotonic(), 0
    off_said = False
    while not KILL_EVENT.is_set():
        _t_prev = 0.0
        if _denim(takeover=False):                 # С4a: Denim — флешблоков нет, поток не нужен
            if not off_said:
                off_said = True
                print("[FLASHBLOCKS_DOORBELL] Denim включён — поток флешблоков отключён")
            _doorbell_up[0] = 0.0
            KILL_EVENT.wait(timeout=5.0)
            continue
        try:
            with connect(url, open_timeout=8.0, close_timeout=2.0, max_size=2 ** 25) as ws:
                print("[FLASHBLOCKS_DOORBELL] connected")
                backoff = 0.0
                while not KILL_EVENT.is_set():
                    _t_call = time.time()
                    try:
                        raw = ws.recv(timeout=5.0)
                    except TimeoutError:
                        _doorbell_up[0] = 0.0              # 5 с без кадра — поток считаем мёртвым
                        _t_prev = 0.0
                        if _denim(takeover=False):
                            break
                        continue
                    _doorbell_up[0] = time.monotonic()
                    _progress.mark("flashblocks")
                    _frame_recv_t[0] = _t_recv = time.time()
                    # FX3: ожидание в recv и занятость потока прошлым кадром (от его recv до этого вызова)
                    _fx_io[0] = ((_t_recv - _t_call) * 1000.0, (_t_call - _t_prev) * 1000.0 if _t_prev else -1.0)
                    _t_prev = _t_recv
                    _frame_meta[0] = (0, -1, None)
                    _frame_txs[0] = ()
                    _p0 = time.perf_counter()
                    try:
                        _doorbell_frame(raw)
                    except Exception as e:
                        n_err += 1
                        if n_err in (1, 10) or n_err % 1000 == 0:
                            print(f"[FLASHBLOCKS_DOORBELL] frame error #{n_err}: {type(e).__name__}: {str(e)[:100]}")
                    _frame_recv_t[0] = 0.0
                    _frame_note(*_frame_meta[0], _t_recv, (time.perf_counter() - _p0) * 1000.0)
                    try:
                        _fx_frame(_t_recv)
                        _fx_base_note(_frame_meta[0][0], _frame_meta[0][1], _t_recv)
                    except Exception:
                        pass
                    if time.monotonic() - last_rep >= 60.0:
                        last_rep = time.monotonic()
                        _doorbell_report()
                        _frame_report()
        except ConnectionClosed:
            pass
        except Exception as e:
            print(f"[FLASHBLOCKS_DOORBELL] error: {type(e).__name__}: {_mask(e)[:120]}")
        _doorbell_up[0] = 0.0
        if KILL_EVENT.is_set():
            break
        backoff = min(30.0, (backoff or 0.5) * 2)
        KILL_EVENT.wait(timeout=backoff)
