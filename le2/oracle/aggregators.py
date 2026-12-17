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
from exec.validity import pred_block, pred_storage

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


def secondary_le_predicate(agg: str, round_id: int) -> dict:
    """Dual: latestSecondaryRoundId ≤ R — разлока новее R не было (R11 17.12: второй фид рынка с ожидающим разлоком —
    разлок сменил бы цену без нового раунда, «последний ≤ R» его не видит)."""
    return pred_storage(agg, LAYOUTS["dual"][0], "<=", (int(round_id) & U32) << SECONDARY_BIT, U32 << SECONDARY_BIT)


def answer_predicates(agg: str, p: int, round_next: int, threshold: int, direction: int) -> list[dict]:
    """answer(R+1) записан (≠ 0) и пересёк порог: direction −1 — упал ниже, +1 — вырос выше (VT2G, MVT).
    Границу по блоку добавляет исполнитель."""
    slot = tx_slot(round_next, p)
    return [pred_storage(agg, slot, ">", 0, U192),
            pred_storage(agg, slot, "<" if direction < 0 else ">", int(threshold), U192)]


# ── второй фид рынка: цена во время стояния (R11) ────────────────────────────────────────────────
DUAL_CUTOFF_BLOCKS = 150        # cutoff Dual 30 с (с 04.11) × 5 блоков/с: раунд вступает без разлока (`base_time`)
CUTOFF_EDGE = 3                 # блоков у границы cutoff: вступил ли раунд — не знаем, фид непроверяемый
CAP_MIN_LEFT = 10               # граница блока ближе — tx встанет мёртвой (ревью 17.12): как «не знаем»


def dual_view(f: "Feed", head: int) -> tuple[int, bool, int] | None:
    """Dual: (ответ, который прокси отдаёт сейчас; нужен ли запрет разлока; блок, до которого ни один ожидающий раунд не
    вступит по cutoff — 0, если ждать нечего). Вступает раунд по разлоку или через cutoff от своего transmit; действует
    старший из вступивших (`research/pour_0306_s2` eff_round). None — не знаем: блок transmit ожидающего раунда неизвестен
    (рестарт) или голова у границы cutoff."""
    if f.secondary >= f.round:
        return f.answer, False, 0
    ans, eff, cap = f.answer, f.secondary, 0
    for r in range(f.secondary + 1, f.round + 1):
        b = f.pending_blk.get(r)
        if b is None or r not in f.pending:
            return None
        cut = b + DUAL_CUTOFF_BLOCKS
        if head > cut + CUTOFF_EDGE:
            ans, eff = f.pending[r], r
        elif head >= cut - CUTOFF_EDGE:
            return None
        else:
            cap = min(cap or cut, cut)
    return ans, eff < f.round, (cap - CUTOFF_EDGE if cap else 0)


def other_feeds(feeds: "Feeds", m_feeds, dual: "Feed", head: int) -> tuple[list[dict] | None, dict, dict[str, int], bool]:
    """Прочие фиды оракула рынка (не агрегатор раунда `dual`): (условия «их цена не сменится, пока tx стоит»;
    закрепление {агрегатор: (раунд, разлок | −1, граница блока | 0)}; ответы {прокси: что прокси отдаёт сейчас};
    есть ли непроверяемый). Проверяемый — OCR2/Dual со сверенной раскладкой и известным раундом. Dual с ожидающим
    разлоком (R11, 17.12) — «разлок ≤ нынешнего» и block ≤ cutoff ожидающего раунда; Dual, у которого не знаем, что
    отдаёт прокси (рестарт без блока transmit, голова у границы cutoff, граница ближе CAP_MIN_LEFT), — условия None:
    закрепить нельзя, план не ставится; ответ — с учётом раундов,
    вступивших по cutoff (прокси отдаёт их без лога разлока). Непроверяемый — адаптеры, RedStone, композиты."""
    preds, pinned, live, blind = [], {}, {}, False
    for px, _e in m_feeds:
        f = feeds.by_proxy.get(px)
        if px == dual.proxy or (f is not None and f.agg and f.agg == dual.agg):
            continue
        v = dual_view(f, head) if f is not None and f.kind == "dual" and f.round > 0 else None
        if f is None or not f.slots or f.layout_ok is not True or f.round <= 0 or f.answer <= 0:
            blind = True
            continue
        if f.kind == "dual" and v is None and _pre_start(f, head):
            # 2-е ревью п.2: после рестарта блока transmit у старых раундов нет, но через cutoff от старта они уже
            # вступили (ответ прокси на цепи — без нашего лога) — дальше прокси сменят только новые раунды и разлок:
            # закрепить оба, кусок урезан как у непроверяемого; ответ — на цепи (слой 1 и M1-11 сверяют цену)
            if f.agg not in pinned:
                pinned[f.agg] = (f.round, f.secondary, 0)
                preds += [latest_le_predicate(f.agg, f.round, f.kind), secondary_le_predicate(f.agg, f.secondary)]
            blind = True
            continue
        if f.kind == "dual" and (v is None or (v[2] and v[2] - head < CAP_MIN_LEFT)):
            return None, {}, live, True             # ревью 17.12 п.1: Dual в состоянии «не знаем» — не планировать
        ans, unl, cap = v if v is not None else (f.answer, False, 0)
        live[px] = ans
        if f.agg in pinned:
            continue
        pinned[f.agg] = (f.round, f.secondary if unl else -1, cap)
        preds.append(latest_le_predicate(f.agg, f.round, f.kind))
        if unl:
            preds.append(secondary_le_predicate(f.agg, f.secondary))
        if cap:
            preds.append(pred_block("<=", cap))
    return preds, pinned, live, blind


def _pre_start(f: "Feed", head: int, start: int = 0) -> bool:
    """Все ожидающие раунды Dual — без блока transmit (прочитаны из hotVars при классификации фида — рестарт, новый рынок,
    смена агрегатора — или обрезаны), и с чтения прошёл cutoff: каждый из них уже вступил (3-е ревью: отсчёт — от
    чтения этого фида, не от старта процесса). Блок чтения неизвестен — с первого вопроса (позже — строже)."""
    if not f.seen_blk:
        f.seen_blk = head
    return (head > f.seen_blk + DUAL_CUTOFF_BLOCKS + CUTOFF_EDGE
            and all(f.pending_blk.get(r) is None for r in range(f.secondary + 1, f.round + 1)))


def pin_moved(feeds: "Feeds", pinned: dict, head: int) -> bool:
    """Закреплённый второй фид сменил раунд или разлок, либо прошла граница cutoff — условие tx ложно навсегда."""
    for a, (rnd, sec, cap) in pinned.items():
        fs = feeds.by_agg.get(a, [])
        if max((f.round for f in fs), default=0) != rnd or (sec >= 0 and max((f.secondary for f in fs), default=0) != sec):
            return True
        if cap and head > cap:
            return True
    return False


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
    pending_blk: dict[int, int] = field(default_factory=dict)   # раунд → блок transmit (cutoff, R11)
    seen_blk: int = 0              # блок чтения hotVars (`_classify`): раунды без блока transmit — не позже него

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
                    f.seen_blk = block if isinstance(block, int) else 0   # раунды без лога — до этого блока (R11)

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
                    f.pending_blk[r.round_id] = r.block
                    for old in [k for k in f.pending if k < r.round_id - 50]:
                        del f.pending[old]
                        f.pending_blk.pop(old, None)
                else:
                    f.answer = r.answer
            else:
                f.secondary = max(f.secondary, r.round_id)
                if r.round_id in f.pending:
                    f.answer = f.pending[r.round_id]
                for old in [k for k in f.pending if k <= r.round_id]:
                    del f.pending[old]
                    f.pending_blk.pop(old, None)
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
