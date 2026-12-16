"""Агрегаторы Chainlink на Base: фид (прокси) → агрегатор, слоты, разлок Dual, разбор событий и transmit.

Перенос v1: `services/chainlink_aggregators.py`, `validity_tx.py` (слоты), `workers/vt2_transmit.py`, `mw_vt.py`
(раскладка и предикаты), `flashblocks_feed.decode_transmit`, lec `override.py`.

Что здесь знание (prestateTracer + архив 05.11.2026, деньги 06–14.11):
  • `AnswerUpdated` эмитит АГРЕГАТОР, не прокси (фильтр по прокси давал 0 логов);
  • hotVars: uint32 latestAggregatorRoundId на бите 48 — OCR2 слот 0xB, Dual/SVR слот 0xD;
  • Dual: uint32 latestSecondaryRoundId на бите 80 слота 0xD — его пишет разлок Atlas (`SecondaryRoundIdUpdated`);
    сверено по цепи: блок 53551146 (11943 → 11974);
  • цена раунда R — младшие 192 бита слота keccak(R, p): OCR2 p = 12, Dual p = 17.
Раскладка не верится на слово: `check_layout` сверяет её с `latestRound()` / `latestAnswer()` на одном блоке, и фид с
несовпавшей раскладкой для условных tx не используется (предикат был бы слепым). Сбой RPC — не вердикт (None).

Агрегатор с контролем доступа читается только прямым eth_call (из Multicall3 msg.sender ≠ tx.origin → «No access»);
прокси читаются пачкой.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from eth_utils import keccak

from chain.codec import decode
from chain.multicall import aggregate
from chain.rpc import NEG, Pool
from exec.validity import pred_storage

U192 = (1 << 192) - 1
U32 = 0xFFFFFFFF
ROUND_BIT, SECONDARY_BIT = 48, 80
LAYOUTS = {"ocr2": (0xB, 12), "dual": (0xD, 17)}           # вид → (слот hotVars, слот карты transmissions)
ZERO = "0x" + "0" * 40


def _topic(sig: str) -> str:
    return "0x" + keccak(text=sig).hex()


def _sel(sig: str) -> bytes:
    return keccak(text=sig)[:4]


T_ANSWER_UPDATED = _topic("AnswerUpdated(int256,uint256,uint256)")
T_SECONDARY = _topic("SecondaryRoundIdUpdated(uint32)")
T_CUTOFF_SET = "0xb24a681ce3399a408a89fd0c2b59dfc24bdad592b1c7ec7671cf060596c1c4d1"   # CutoffTimeSet(uint32), v1
S_AGGREGATOR, S_DECIMALS, S_DESCRIPTION = _sel("aggregator()"), _sel("decimals()"), _sel("description()")
S_LATEST_ROUND_DATA, S_LATEST_ANSWER, S_LATEST_ROUND = (_sel("latestRoundData()"), _sel("latestAnswer()"),
                                                        _sel("latestRound()"))
S_TYPE = _sel("typeAndVersion()")
SEL_TRANSMIT, SEL_FORWARD = bytes.fromhex("b1dc65a4"), bytes.fromhex("6fadcf72")


# ── слоты и предикаты ────────────────────────────────────────────────────────────────────────────
def tx_slot(round_id: int, p: int) -> int:
    """Слот записи раунда: keccak(R, p); цена — младшие 192 бита."""
    return int.from_bytes(keccak(int(round_id).to_bytes(32, "big") + int(p).to_bytes(32, "big")), "big")


def hot_rounds(word: int) -> tuple[int, int]:
    """Слово hotVars → (latestAggregatorRoundId, latestSecondaryRoundId; у OCR2 второе не имеет смысла)."""
    return (word >> ROUND_BIT) & U32, (word >> SECONDARY_BIT) & U32


def unlock_predicate(agg: str, round_id: int) -> dict:
    """Dual: latestSecondaryRoundId ≥ R — раунд R (или более поздний) разлочен Atlas. Так строился VT6."""
    return pred_storage(agg, LAYOUTS["dual"][0], ">=", (int(round_id) & U32) << SECONDARY_BIT, U32 << SECONDARY_BIT)


def latest_le_predicate(agg: str, round_id: int, kind: str = "dual") -> dict:
    """latestAggregatorRoundId ≤ R — новее R transmit не было (hotVars: Dual — слот 0xD, OCR2 — 0xB, бит 48).
    Dual: привязка плана к раунду (M1) — без неё «разлок ≥ R» истинно и после разлока R+1 с другой ценой, когда цель
    могла стать здоровой (ревёрт в Morpho, газ платим). Второй фид рынка: его цена не сменилась с размера (16.12, (а))."""
    return pred_storage(agg, LAYOUTS[kind][0], "<=", (int(round_id) & U32) << ROUND_BIT, U32 << ROUND_BIT)


def answer_predicates(agg: str, p: int, round_next: int, threshold: int, direction: int) -> list[dict]:
    """answer(R+1) записан (≠ 0) и пересёк порог: direction −1 — упал ниже, +1 — вырос выше (VT2G, MVT).
    Границу по блоку добавляет исполнитель."""
    slot = tx_slot(round_next, p)
    return [pred_storage(agg, slot, ">", 0, U192),
            pred_storage(agg, slot, "<" if direction < 0 else ">", int(threshold), U192)]


# ── события и calldata ───────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Round:
    agg: str
    round_id: int
    answer: int
    updated_at: int
    block: int
    tx: str
    tx_idx: int
    kind: str = "round"            # round — AnswerUpdated; unlock — SecondaryRoundIdUpdated (answer = 0)


def _i(v, default: int = 0) -> int:
    return int(v, 16) if isinstance(v, str) else (default if v is None else int(v))


def decode_log(lg: dict) -> Round | None:
    """Лог агрегатора → Round (AnswerUpdated) или Round(kind='unlock'); чужой лог — None."""
    topics = lg.get("topics") or []
    if not topics:
        return None
    t0 = topics[0].lower()
    base = dict(agg=lg.get("address", "").lower(), block=_i(lg.get("blockNumber")),
                tx=lg.get("transactionHash", ""), tx_idx=_i(lg.get("transactionIndex")))
    data = lg.get("data") or "0x"
    if t0 == T_ANSWER_UPDATED and len(topics) >= 3:
        ans = int(topics[1], 16)
        if ans >= 1 << 255:
            ans -= 1 << 256
        return Round(round_id=int(topics[2], 16), answer=ans,
                     updated_at=int(data[2:66], 16) if len(data) >= 66 else 0, **base)
    if t0 == T_SECONDARY:
        raw = topics[1] if len(topics) > 1 else (data if len(data) >= 66 else "0x0")
        return Round(round_id=int(raw, 16) & U32, answer=0, updated_at=0, kind="unlock", **base)
    return None


def decode_transmit(to: str, data: bytes) -> tuple[str, int] | None:
    """(агрегатор, медиана) из calldata OCR2 transmit — напрямую или через forward(address,bytes)."""
    agg = (to or "").lower()
    try:
        if data[:4] == SEL_FORWARD:
            target, data = decode(["address", "bytes"], data[4:])
            agg = target.lower()
        if data[:4] != SEL_TRANSMIT:
            return None
        _, report, _, _, _ = decode(["bytes32[3]", "bytes", "bytes32[]", "bytes32[]", "bytes32"], data[4:])
        _, _, obs, _ = decode(["uint32", "bytes32", "int192[]", "int192"], report)
    except Exception:                               # noqa: BLE001 — чужая calldata
        return None
    return (agg, int(obs[len(obs) // 2])) if obs else None


def fake_feed(answer: int, ts: int) -> str:
    """Байткод подмены фида (lec override.py): latestRoundData() → (1, answer, ts, ts, 1), любой другой селектор →
    answer. Ставится на адрес ПРОКСИ, который читает оракул рынка (ему нужен только latestRoundData)."""
    w = lambda x: int(x).to_bytes(32, "big", signed=True).hex()   # noqa: E731
    head = "60003560e01c" "8063feaf968c14603957"
    ret = "7f" + w(answer) + "60005260206000f3"
    code = (head + ret + "5b" "6001600052" "7f" + w(answer) + "602052" "7f" + w(ts) + "604052" "7f" + w(ts) +
            "606052" "6001608052" "60a06000f3")
    assert len(head + ret) == 0x39 * 2
    return "0x" + code


def override_state(answers: dict[str, int], ts: int) -> dict[str, dict]:
    """{прокси: answer} → state override для eth_call."""
    return {proxy: {"code": fake_feed(ans, ts)} for proxy, ans in answers.items()}


# ── реестр фидов ─────────────────────────────────────────────────────────────────────────────────
@dataclass
class Feed:
    proxy: str
    agg: str = ""
    kind: str = "other"            # ocr2 | dual | other (адаптер без aggregator(), композит)
    decimals: int = 8
    desc: str = ""
    answer: int = 0                # что отдаёт прокси (у Dual — применённый раунд)
    layout_ok: bool | None = None  # None — не проверяли или сбой RPC; False — раскладка не совпала
    round: int = 0                 # последний раунд агрегатора (AnswerUpdated)
    secondary: int = 0             # последний разлоченный раунд (Dual)
    pending: dict[int, int] = field(default_factory=dict)   # раунд → answer, ещё не разлочен (Dual)

    @property
    def slots(self) -> tuple[int, int] | None:
        return LAYOUTS.get(self.kind)


class Feeds:
    """Фиды, которые читают рынки (прокси), и их агрегаторы. Потребители (книги) регистрируют прокси через `want`."""

    def __init__(self, read: Pool, multicall3: str):
        self.read, self.mc = read, multicall3
        self.by_proxy: dict[str, Feed] = {}
        self.by_agg: dict[str, list[Feed]] = {}
        self._want: set[str] = set()
        self.stats = {"resolved": 0, "structural": 0, "layout_bad": 0, "agg_changed": 0}

    def want(self, proxies) -> bool:
        new = {p.lower() for p in proxies if p and p.lower() != ZERO} - self._want
        self._want |= new
        return bool(new)

    def aggregators(self) -> list[str]:
        return sorted(self.by_agg)

    async def resolve(self, block: int) -> dict:
        """Прокси → агрегатор, decimals, описание, текущий ответ — одной пачкой на блоке; затем вид агрегатора и
        раскладка слотов прямыми вызовами. Прокси без aggregator() — «other» (структурный факт, не сбой)."""
        proxies = sorted(self._want)
        if not proxies:
            return self.stats
        sels = (S_AGGREGATOR, S_DECIMALS, S_DESCRIPTION, S_LATEST_ANSWER)
        res = await aggregate(self.read, self.mc, [(p, s) for p in proxies for s in sels], block)
        for i, p in enumerate(proxies):
            a, d, ds, la = res[4 * i:4 * i + 4]
            f = self.by_proxy.get(p) or Feed(proxy=p)
            agg = ("0x" + a[12:32].hex()) if a and len(a) >= 32 else ""
            if agg and agg != ZERO and f.agg and agg != f.agg:
                self.stats["agg_changed"] += 1            # Chainlink сменил агрегатор: раскладку проверить заново
                f.layout_ok, f.kind = None, "other"
            f.agg = agg if agg != ZERO else ""
            f.decimals = int.from_bytes(d[:32], "big") if d else f.decimals
            if ds:
                try:
                    f.desc = decode(["string"], ds)[0]
                except Exception:                           # noqa: BLE001
                    pass
            f.answer = int.from_bytes(la[:32], "big", signed=True) if la else f.answer
            self.by_proxy[p] = f
        await asyncio.gather(*(self._classify(f, block) for f in self.by_proxy.values()
                               if f.agg and f.layout_ok is None))
        self.by_agg = {}
        for f in self.by_proxy.values():
            if f.agg:
                self.by_agg.setdefault(f.agg, []).append(f)
        self.stats.update(resolved=sum(1 for f in self.by_proxy.values() if f.agg),
                          structural=sum(1 for f in self.by_proxy.values() if not f.agg),
                          layout_bad=sum(1 for f in self.by_proxy.values() if f.layout_ok is False))
        return self.stats

    async def _classify(self, f: Feed, block: int) -> None:
        tv = await self.read.eth_call(f.agg, S_TYPE, block)
        if tv.ok:
            try:
                name = decode(["string"], tv.value)[0]
            except Exception:                               # noqa: BLE001
                name = ""
            f.kind = "dual" if name.startswith("DualAggregator") else ("ocr2" if "Aggregator" in name else "other")
        elif tv.status == NEG:
            f.kind = "other"
        if f.slots:
            f.layout_ok = await check_layout(self.read, f.agg, f.kind, block)
            if f.layout_ok:
                w = await self.read.storage(f.agg, f.slots[0], block)
                if w.ok:
                    f.round, f.secondary = hot_rounds(w.value)

    def on_log(self, lg: dict) -> Round | None:
        """Лог агрегатора → Round; состояние фидов обновляется (раунд, разлок, ожидающие ответы Dual)."""
        r = decode_log(lg)
        if r is None or r.agg not in self.by_agg:
            return None
        for f in self.by_agg[r.agg]:
            if r.kind == "round":
                f.round = max(f.round, r.round_id)
                if f.kind == "dual":
                    f.pending[r.round_id] = r.answer
                    for old in [k for k in f.pending if k < r.round_id - 50]:
                        del f.pending[old]
                else:
                    f.answer = r.answer
            else:
                f.secondary = max(f.secondary, r.round_id)
                if r.round_id in f.pending:
                    f.answer = f.pending[r.round_id]
                for old in [k for k in f.pending if k <= r.round_id]:
                    del f.pending[old]
        return r

    def summary(self) -> dict:
        kinds: dict[str, int] = {}
        for f in self.by_proxy.values():
            kinds[f.kind] = kinds.get(f.kind, 0) + 1
        return {**self.stats, "kinds": kinds, "aggregators": len(self.by_agg)}


async def check_layout(pool: Pool, agg: str, kind: str, block: int) -> bool | None:
    """hotVars бит 48 == latestRound() и слот keccak(R, p) & U192 == latestAnswer() на одном блоке.
    True / False — вердикт по цепи; None — узел не ответил (повторить позже, не кэшировать)."""
    hot, p = LAYOUTS[kind]
    lr, la, w = await asyncio.gather(pool.eth_call(agg, S_LATEST_ROUND, block), pool.eth_call(agg, S_LATEST_ANSWER, block),
                                     pool.storage(agg, hot, block))
    if not (lr.ok and la.ok and w.ok):
        return None
    r = hot_rounds(w.value)[0]
    if r <= 0 or r != int.from_bytes(lr.value[:32], "big"):
        return False
    s = await pool.storage(agg, tx_slot(r, p), block)
    if not s.ok:
        return None
    return (s.value & U192) == int.from_bytes(la.value[:32], "big")


async def read_cutoff(logs: Pool, agg: str, head: int, lookback: int = 200_000, chunk: int = 1000) -> int | None:
    """Последний CutoffTimeSet агрегатора Dual за lookback блоков → секунды; нет события — None (действует значение
    по умолчанию, его меряют по цепи: 04.11 cutoff вырос 10 → 30 с БЕЗ события — см. audit: delay_blocks раундов)."""
    for hi in range(head, max(0, head - lookback), -chunk):
        r = await logs.call("eth_getLogs", [{"fromBlock": hex(max(0, hi - chunk + 1)), "toBlock": hex(hi),
                                              "address": agg, "topics": [T_CUTOFF_SET]}])
        if not r.ok:
            return None
        if r.value:
            return int(r.value[-1]["data"], 16)
    return None
