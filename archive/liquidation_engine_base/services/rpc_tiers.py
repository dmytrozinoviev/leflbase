"""KT (02.11): ярусы узлов для холодных пулов — ключи только запасом, запас — по остатку бюджета.

Карта RPC — `.claude/RPC_MAP.md`. Правило владельца: бесплатные ключевые узлы (Infura/dRPC/Chainstack/Zan…)
в холодных путях — ТОЛЬКО когда бесключевые в кулдауне (чтобы не ловить троттлинг и не опаздывать),
но ключ не стоит в голове раскладки и не «прилипает» после сбоя. Горячие пути (отправка, confirm Ankr,
receipt, опрос flashblocks) этот модуль не трогают — у них свои списки.

Ярусы:
  0 — бесключевые (publicnode, blastapi, Tenderly, base.drpc.org…) — голова, раскладка как раньше;
  1 — ключевые (бесплатные с ключом) — запас; выбор по суточной загрузке RPC_BUDGET (used/cap, без
      потолка — used/RPC_KEYS_NOCAP_REF), закрытые потолком пропускаются;
  2 — последний резерв (RPC_TIER_LAST_HOSTS, по умолчанию mainnet.base.org: лимит общий с preconf).

Откат: RPC_KEYS_FALLBACK_ONLY=0 — пулы выбирают как до KT.
"""
from __future__ import annotations

import threading

import config

_KEYED_HOSTS_DEFAULT = (
    "base-mainnet.core.chainstack.com", "base-mainnet.infura.io", "lb.drpc.live",
    "api.zan.top", "rpc.ankr.com", "shared.us-east-1.getblock.io",
)
_cache: dict[str, int] = {}
_cache_lock = threading.Lock()


def enabled() -> bool:
    return bool(getattr(config, "RPC_KEYS_FALLBACK_ONLY", True))


def _host(url: str) -> str:
    return (url or "").split("//")[-1].split("/")[0].split("?")[0].split("@")[-1].lower()


def _hosts(name: str, default: tuple) -> set[str]:
    raw = str(getattr(config, name, "") or "").strip()
    return {h.strip().lower() for h in raw.split(",") if h.strip()} if raw else set(default)


def tier(url: str) -> int:
    t = _cache.get(url)
    if t is not None:
        return t
    h = _host(url)
    if h in _hosts("RPC_TIER_LAST_HOSTS", ("mainnet.base.org",)):
        t = 2
    elif h in _hosts("RPC_KEYED_HOSTS", _KEYED_HOSTS_DEFAULT):
        t = 1
    else:
        t = 0
    with _cache_lock:
        if len(_cache) < 1000:
            _cache[url] = t
    return t


def is_keyed(url: str) -> bool:
    return tier(url) == 1


def key_load(url: str) -> float:
    """Доля суточного бюджета ключа (0 — свободен). Закрытый потолком → 9 (в самый конец)."""
    try:
        from services import rpc_budget as rb
        if rb.is_closed(url):
            return 9.0
        used, cap = rb.usage(url)
    except Exception:
        return 0.0
    ref = float(cap or getattr(config, "RPC_KEYS_NOCAP_REF", 25000) or 25000)
    # Медленный ключ (Zan ~1 с на вызов) почти не тратится — без штрафа он выигрывал бы выбор по остатку
    # и запас стоил бы секунды на каждом вызове (дымовая 02.11). +1: только когда остальные ключи ≥ 100%.
    slow = 1.0 if _host(url) in _hosts("RPC_SLOW_KEYED_HOSTS", ("api.zan.top",)) else 0.0
    return used / ref + slow


def choose(urls: list[str], avail: list[bool], *, spread: int = 1, rr: int = 0,
           rank0=None, after: int | None = None) -> int | None:
    """Индекс узла по ярусам или None (все в кулдауне — решает вызывающий).

    spread/rr — раскладка по первым `spread` живым яруса 0 (как _SPREAD_N протокольного пула);
    rank0(i) — ключ сортировки яруса 0 (больше — лучше; score пула getLogs);
    after — круговой порядок яруса 0 начиная со следующего за `after` (ротация oracle-лупа)."""
    n = len(urls)
    order = list(range(n)) if after is None else [(after + k) % n for k in range(1, n + 1)]
    t0 = [i for i in order if avail[i] and tier(urls[i]) == 0]
    if t0:
        if rank0 is not None:
            return max(t0, key=rank0)
        head = t0[:max(1, spread)]
        return head[rr % len(head)]
    t1 = [i for i in range(n) if avail[i] and tier(urls[i]) == 1]
    if t1:
        loads = {i: key_load(urls[i]) for i in t1}
        open_ = [i for i in t1 if loads[i] < 9.0]
        if open_:
            return min(open_, key=lambda i: (loads[i], i))
    t2 = [i for i in order if avail[i] and tier(urls[i]) == 2]
    if t2:
        return t2[0]
    return None
