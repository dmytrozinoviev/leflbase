"""
Chainlink proxy → aggregator resolution — single source of truth for every
consumer of AnswerUpdated logs.

WHY THIS MODULE EXISTS (le-base Phase 6, подсессия 2/2, 2026-08-11)
──────────────────────────────────────────────────────────────────
`AnswerUpdated` is emitted by the *aggregator* contract, never by the
EACAggregatorProxy address that `config.CHAINLINK_FEEDS` stores. Live check on
Base 2026-08-11, 1000-block window (~33 min):

    filter on the 12 proxy addresses  → 0 logs
    filter on the resolved aggregators → 4 logs

Until now each consumer resolved (or failed to resolve) this on its own:
`oracle_tx_worker` resolves correctly at startup; `sniper_oracle.oracle_logs_loop`
used the proxy map as a documented "fallback" and was therefore permanently blind
— it has been polling every 250ms for logs that cannot exist. A third consumer was
about to be added (`services/flashblocks_feed.py`), so the resolution lives here
once instead of three times.

BASE-SPECIFIC GAP, NOT SOLVED HERE
──────────────────────────────────
4 of the 12 whitelist feeds — cbETH, wstETH, weETH, syrupUSDC — are Aave capped /
composite price adapters, not Chainlink proxies: `aggregator()` reverts on them and
they emit no AnswerUpdated at all (verified live 2026-08-11). No log-based oracle
detection is possible for those assets through this path; they are surfaced by
`unresolved_symbols()` rather than silently dropped, so the gap is visible in
`/status` instead of looking like "quiet feeds". Finding a real update signal for
the adapter feeds (their underlying ratio provider) is separate follow-up work —
guessing an adapter ABI here would be exactly the kind of invented mapping the
72%-wrong Arbitrum forwarder→symbol map already cost us
([[feedback-oracle-lag-corr-pairs-fix]] neighbourhood; P1-4 SENTINEL_LAG audit).
"""

import json
import os
import threading
import time

from web3 import Web3

import config

# AnswerUpdated(int256 indexed current, uint256 indexed roundId, uint256 updatedAt)
ANSWER_UPDATED_TOPIC = (
    "0x0559884fd3a460db3073b7fc896cc77986f16e378210ded43186175bf646fc5f"
)

_PROXY_ABI = [{
    "inputs": [], "name": "aggregator",
    "outputs": [{"name": "", "type": "address"}],
    "stateMutability": "view", "type": "function",
}]

_lock = threading.Lock()
_agg_to_symbol: dict[str, str] = {}     # aggregator addr (lower) → feed symbol
_unresolved: dict[str, str] = {}        # feed symbol → reason
_resolved_at: float = 0.0
_resolve_in_progress = False
# С4d (01.11): тёплый старт — карта прошлого процесса с диска. Без неё первые ≈30 с после рестарта (≈27
# последовательных eth_call) AnswerUpdated не сопоставляется с символом ни в опросе, ни в потоке Denim.
# Адреса из файла не считаются «разрешёнными»: resolve_aggregators перепроверяет каждый символ и вытесняет
# устаревший адрес (смена агрегатора Chainlink между рестартами).
_warm: dict[str, str] = {}              # addr (lower) → symbol: из файла, ещё не подтверждён этим процессом
_warm_loaded = False


def _warm_file() -> str:
    return str(getattr(config, "CL_AGGR_WARM_FILE", "") or "")


def _load_warm() -> None:
    """Один раз за процесс: карта с диска + перепроверка в фоне. CL_AGGR_WARM_FILE="" — выкл."""
    global _warm_loaded
    with _lock:
        if _warm_loaded:
            return
        _warm_loaded = True
        path = _warm_file()
        if not path or _agg_to_symbol:
            return
        try:
            with open(path) as f:
                data = json.load(f)
        except FileNotFoundError:
            return
        except Exception as e:
            print(f"[CL_AGGR] warm start {path} unreadable: {type(e).__name__}: {str(e)[:80]}")
            return
        known_syms = set(config.CHAINLINK_FEEDS)
        for addr, sym in (data.items() if isinstance(data, dict) else ()):
            if isinstance(addr, str) and addr.startswith("0x") and sym in known_syms:
                _agg_to_symbol[addr.lower()] = sym
                _warm[addr.lower()] = sym
        n = len(_warm)
    if n:
        print(f"[CL_AGGR] warm start: {n} aggregators from {path} — re-resolving in background")
        threading.Thread(target=resolve_aggregators, name="cl_aggr_warm", daemon=True).start()


def _confirm_locked(resolved: dict[str, str]) -> bool:
    """Под _lock: подтверждённые адреса — из _warm; тёплый адрес того же символа с другим адресом — вон.
    True — карта изменилась (сохранить)."""
    changed = False
    for addr, sym in resolved.items():
        addr = addr.lower()
        _warm.pop(addr, None)
        if _agg_to_symbol.get(addr) != sym:
            changed = True
        for stale in [a for a, s in _warm.items() if s == sym]:
            _warm.pop(stale, None)
            _agg_to_symbol.pop(stale, None)
            changed = True
            print(f"[CL_AGGR] warm start: {sym} aggregator {stale[:10]} → {addr[:10]} (stale entry dropped)")
    return changed


def _save_warm() -> None:
    path = _warm_file()
    if not path:
        return
    with _lock:
        data = dict(_agg_to_symbol)
    if not data:
        return
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=1, sort_keys=True)
        os.replace(tmp, path)
    except Exception as e:
        print(f"[CL_AGGR] warm start save {path} failed: {type(e).__name__}: {str(e)[:80]}")


def register_aggregators(mapping: dict[str, str]) -> None:
    """Merge an externally resolved {aggregator_addr: symbol} map (price_worker
    resolves the same addresses for its WS subscription — no reason to resolve twice).

    Kept signature-compatible with the retired sequencer_feed helper of the same name.
    """
    if not mapping:
        return
    mapping = {a.lower(): s for a, s in mapping.items() if a}
    with _lock:
        changed = _confirm_locked(mapping)
        for addr, sym in mapping.items():
            _agg_to_symbol[addr] = sym
            _unresolved.pop(sym, None)
    if changed:
        _save_warm()


def _rpc_candidates() -> list[str]:
    """Read URLs for resolution, in preference order, skipping unset ones."""
    return [u for u in (
        config.RPC_NATIVE,      # Base public RPC — the cold-pool PRIMARY on Base
        config.RPC_WARM,
        config.RPC_COLD_BACKUP,
        config.RPC_EXEC_PRIMARY,
    ) if u]


# A feed with no `aggregator()` is a structural fact about the contract (an Aave capped
# adapter) and will never resolve. A 429/521/timeout is transport noise and must be
# retried — conflating the two makes /status report "no AnswerUpdated source" for feeds
# that are perfectly normal, which is exactly what the first live run of this module did
# (public base.org rate-limits after ~6 rapid eth_calls, RPC_WARM/llamarpc answers 521).
_STRUCTURAL_MARKERS = (
    "could not transact",       # web3 BadFunctionCallOutput — empty return data
    "execution reverted",
    "returned no data",
    "aggregator() returned 0x0",
)


def _is_structural(err: str) -> bool:
    e = err.lower()
    return any(m in e for m in _STRUCTURAL_MARKERS)


def resolve_aggregators(force: bool = False) -> dict[str, str]:
    """Resolve every CHAINLINK_FEEDS proxy to its aggregator. Cached process-wide.

    Idempotent and cheap after the first call. Only the symbols still missing are
    retried on a later call, so a transient RPC failure at startup self-heals
    instead of leaving that feed blind for the lifetime of the process.
    """
    global _resolved_at, _resolve_in_progress

    with _lock:
        if _resolve_in_progress:
            return dict(_agg_to_symbol)
        known = {s for a, s in _agg_to_symbol.items() if a not in _warm}
        todo = {
            sym: addr for sym, addr in config.CHAINLINK_FEEDS.items()
            if force or sym not in known
        }
        if not todo:
            return dict(_agg_to_symbol)
        _resolve_in_progress = True

    urls = _rpc_candidates()
    # One provider per URL, reused across symbols — a fresh HTTPProvider per eth_call
    # opens a fresh connection and gets rate-limited that much sooner.
    w3_pool = [Web3(Web3.HTTPProvider(u, request_kwargs={"timeout": 10})) for u in urls]
    resolved: dict[str, str] = {}
    failed: dict[str, str] = {}
    try:
        for symbol, proxy_addr in todo.items():
            last_err = "no RPC configured"
            structural = False
            for w3 in w3_pool:
                try:
                    proxy = w3.eth.contract(
                        address=Web3.to_checksum_address(proxy_addr),
                        abi=_PROXY_ABI,
                    )
                    agg = proxy.functions.aggregator().call()
                    if int(agg, 16) == 0:
                        last_err = "aggregator() returned 0x0"
                        structural = True
                        break
                    resolved[agg.lower()] = symbol
                    break
                except Exception as e:
                    last_err = f"{type(e).__name__}: {str(e)[:70]}"
                    if _is_structural(last_err):
                        # The contract has no aggregator() — trying another RPC would
                        # only reproduce the same revert.
                        structural = True
                        break
            else:
                pass
            if symbol not in resolved.values():
                failed[symbol] = ("structural: " if structural else "transport: ") + last_err
            # Public Base RPCs 429 after a handful of rapid eth_calls; this runs once at
            # startup, so pacing it costs nothing and prevents a false "no source" verdict.
            time.sleep(0.15)
    finally:
        with _lock:
            changed = _confirm_locked(resolved)
            _agg_to_symbol.update(resolved)
            for sym in resolved.values():
                _unresolved.pop(sym, None)
            _unresolved.update(failed)
            _resolved_at = time.time()
            _resolve_in_progress = False
    if changed:
        _save_warm()

    if resolved:
        print(f"[CL_AGGR] resolved {len(resolved)} aggregators: "
              + ", ".join(f"{s}={a[:10]}" for a, s in resolved.items()))
    _struct = {s: r for s, r in failed.items() if r.startswith("structural")}
    _trans = {s: r for s, r in failed.items() if not r.startswith("structural")}
    if _struct:
        print(f"[CL_AGGR] no AnswerUpdated source for {len(_struct)} feeds "
              f"(capped/composite adapters, not Chainlink proxies): "
              + ", ".join(sorted(_struct)))
    if _trans:
        print(f"[CL_AGGR] {len(_trans)} feeds unresolved for now (transport — will retry): "
              + ", ".join(f"{s} ({r[:50]})" for s, r in _trans.items()))

    with _lock:
        return dict(_agg_to_symbol)


def get_aggregator_map() -> dict[str, str]:
    """{aggregator addr (lower) → feed symbol}. Empty until resolved/registered (or warm-started)."""
    if not _warm_loaded:
        _load_warm()
    with _lock:
        return dict(_agg_to_symbol)


def get_symbol(addr: str) -> str | None:
    """Feed symbol for an aggregator address, or None if it is not one of ours."""
    if not addr:
        return None
    if not _warm_loaded:
        _load_warm()
    with _lock:
        return _agg_to_symbol.get(addr.lower())


def unresolved_symbols(structural_only: bool = False) -> dict[str, str]:
    """{feed symbol → why it has no aggregator}.

    structural_only=True returns just the permanent gap (capped/composite adapters);
    the rest are transport failures that a later resolve_aggregators() call retries.
    """
    with _lock:
        out = dict(_unresolved)
    if structural_only:
        return {s: r for s, r in out.items() if r.startswith("structural")}
    return out


def stats() -> dict:
    with _lock:
        return {
            "resolved":   len(_agg_to_symbol),
            "unresolved": len(_unresolved),
            "resolved_at": _resolved_at,
        }
