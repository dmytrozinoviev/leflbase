"""Слой 1 защиты от откатов (17.12 вечер, аудит §9.1): симуляция плана на цепи в худшей точке, которую пропустят его
условия, — до постановки validity tx.

Откат с газом по ставке возможен, только когда tx исполняется при истинных условиях и всё же падает: ошиблась модель
(газ пула, выход, размер долей) или чего-то нет на цепи (оператор, разрешение на токен займа). Модель проверяем там, где
ей хуже всего: каждое поле слота из условий ставится на свою границу (дальнюю от нынешнего значения — разлок ровно на R,
answer ровно за порогом, доли цели ровно на пороге стража, √P пулов ровно на пороге ворот), пулы — согласованно с тиком
и активной L (`dex.gates.worst_fields`), остальное состояние — как на цепи. Вторая точка — те же условия, но пулы как
сейчас (свой своп идёт из другой точки и пересекает другие тики). План ставится, только если обе симуляции прошли и
прибыль в худшей точке покрывает газ симуляции по ставке после замены, L1 и запас.

`eth_simulateV1` (вызовы подряд, у каждого статус, газ, возврат, логи; проверено 17.12 на publicnode, mainnet.base.org,
drpc, sentio — 40–120 мс). Тень (Lite V3 не развёрнут): в той же симуляции контракт разворачивается от виртуального
владельца (он же оператор), `approveMorpho(токен займа)` и выстрел — тень меряет то же, что бой. Бой: один вызов от
полосы на живой Lite V3 — заодно ловит «нет оператора / нет разрешения» (R8).
Прибыль — по логу Transfer токена займа от Lite (прибыль уходит владельцу в том же выстреле).
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from pathlib import Path

from eth_utils import keccak

from chain.rpc import Pool

U256 = (1 << 256) - 1
LOW128 = (1 << 128) - 1
L_MAX = LOW128
VOWNER = "0x00000000000000000000000000000000001e2517"          # виртуальный владелец Lite V3 в симуляции тени
VREADER = "0x00000000000000000000000000000000001e2518"         # чтение price() в симуляции: свой nonce (учения №4 — от
#                                                               VOWNER сдвигал nonce, Lite разворачивался по другому адресу)
T_TRANSFER = "0x" + keccak(b"Transfer(address,address,uint256)").hex()
SEL_APPROVE_MORPHO = keccak(b"approveMorpho(address,bool)")[:4]
SEL_TICKS = keccak(b"ticks(int24)")[:4]
SEL_PRICE = keccak(b"price()")[:4]                      # оракул Morpho: цена в худшей точке (M1-11)                 # SlipStream: (gross, net, stakedNet, …) — третье слово
_ERRS = ["ProfitTooLow(uint256,uint256)", "NotOperator()", "NotOwner()", "BadCallback()", "BadHop()",
         "TokenCallFailed()", "EthSendFailed()"]
ERR_NAMES = {keccak(e.encode())[:4].hex(): e.split("(")[0] for e in _ERRS}
CREATION = Path(__file__).resolve().parent.parent / "contracts" / "bin" / "MorphoLiteLiquidatorV3.creation.hex"


def create_address(sender: str, nonce: int = 0) -> str:
    """Адрес CREATE для nonce < 128: keccak(rlp([sender, nonce]))[12:]."""
    if not 0 <= nonce < 128:
        raise ValueError("nonce < 128")
    n = b"\x80" if nonce == 0 else bytes([nonce])
    return "0x" + keccak(b"\xd6\x94" + bytes.fromhex(sender[2:]) + n)[12:].hex()


def _holds(x: int, op: str, v: int) -> bool:
    return {"=": x == v, "!=": x != v, "<": x < v, "<=": x <= v, ">": x > v, ">=": x >= v}[op]


def _fields(preds: list[dict]) -> dict[tuple[str, int, int], list[tuple[str, int]]]:
    """Условия на хранилище → {(адрес, слот, маска): [(op, значение)]}."""
    out: dict[tuple[str, int, int], list[tuple[str, int]]] = {}
    for p in preds:
        if p.get("type") != "storage":
            continue
        q = p["params"]
        k = (q["address"].lower(), int(q["slot"], 16), int(q.get("mask", hex(U256)), 16))
        out.setdefault(k, []).append((q["op"], int(q["value"], 16)))
    return out


def boundary(cur: int, mask: int, cons: list[tuple[str, int]]) -> int | None:
    """Худшее значение поля (уже под маской), которое пропустят условия. Проверки «записано» (> 0, ≥ 0) границей не
    считаются. Поле ограничено с одной стороны — ровно на этой границе (answer — за порогом, доли — на пороге стража,
    разлок / последний раунд — ровно R); с двух сторон (залог: ≤ нынешнего и ≥ изъятия) — как на цепи (ревью 17.12:
    «дальняя» граница при записанном answer давала цену ≈ 0, а залог = изъятию — ветку плохого долга); иначе
    ближайшая допустимая граница. None — условия несовместны."""
    step = mask & -mask                                   # младший бит поля: строгие сравнения — на шаг поля
    real = [(op, v) for op, v in cons if not (op in (">", ">=") and v == 0)]
    lo = [(op, v) for op, v in real if op in (">", ">=")]
    hi = [(op, v) for op, v in real if op in ("<", "<=")]
    eq = [v for op, v in real if op == "="]

    def ok(b: int) -> bool:
        return 0 <= b and b & ~mask == 0 and all(_holds(b, o, w) for o, w in cons)
    if eq:
        return eq[0] if ok(eq[0]) else None
    if lo and not hi:
        b = max(v + (step if op == ">" else 0) for op, v in lo)
        return b if ok(b) else None
    if hi and not lo:
        b = min(v - (step if op == "<" else 0) for op, v in hi)
        return b if ok(b) else None
    if ok(cur):
        return cur
    cands = [b for op, v in real if ok(b := {">=": v, ">": v + step, "<=": v, "<": v - step}.get(op, -1))]
    return min(cands, key=lambda b: abs(b - cur)) if cands else None


def worst_words(preds: list[dict], extra: list[tuple[str, int, int, int]], cur: dict[tuple[str, int], int],
                skip: set[str] = frozenset()) -> dict[tuple[str, int], int] | None:
    """Слова хранилища худшей точки: поля условий — на границе (`boundary`), поля `extra` (пулы: √P, тик, L) — как
    заданы; адреса `skip` — как на цепи (вторая точка: пулы как сейчас). None — условия несовместны."""
    words: dict[tuple[str, int], int] = {}
    for (a, s, m), cons in _fields(preds).items():
        if a in skip:
            continue
        w = words.get((a, s), cur[(a, s)])
        v = boundary(cur[(a, s)] & m, m, cons)
        if v is None:
            return None
        words[(a, s)] = (w & ~m & U256) | v
    for a, s, m, v in extra:
        if a in skip:
            continue
        w = words.get((a, s), cur[(a, s)])
        words[(a, s)] = (w & ~m & U256) | (v & m)
    for (a, s, m), cons in _fields(preds).items():          # сверка: все условия истинны на подменённых словах
        if a not in skip and not all(_holds(words[(a, s)] & m, op, v) for op, v in cons):
            return None
    return words


def slots_of(preds: list[dict], extra: list[tuple[str, int, int, int]]) -> list[tuple[str, int]]:
    out = {(a, s) for a, s, _m in _fields(preds)} | {(a, s) for a, s, _m, _v in extra}
    return sorted(out)


@dataclass
class SimOut:
    ok: bool
    why: str = ""
    gas: int = 0                   # худший газ выстрела из двух точек
    gas_worst: int = 0
    gas_cur: int = 0
    profit: int = 0                # прибыль в худшей точке, сырые единицы токена займа
    profit_cur: int = 0
    price_worst: int = 0           # price() оракула рынка в худшей точке (M1-11); 0 — не читали
    ms: float = 0.0
    node: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def node_err(self) -> bool:
        """Провал от узла (таймаут, 429, чтение), а не от плана — не вердикт (ревью 17.12 п.4)."""
        return not self.ok and _node_why(self.why)


class Preflight:
    def __init__(self, sim: Pool, read: Pool, morpho: str, lite: str = "", timeout_s: float = 2.0):
        """lite — адрес живого Lite V3 (бой); пусто — тень: Lite разворачивается в симуляции. timeout_s — потолок всей
        проверки (чтение + две симуляции): дольше — план не ставим (fail-closed, ревью 17.12)."""
        self.sim, self.read, self.morpho, self.lite = sim, read, morpho.lower(), lite.lower()
        self.timeout = timeout_s
        self.owner = VOWNER if not self.lite else ""   # бой: owner() Lite с цепи (прибыль уходит ему)
        self.vlite = create_address(VOWNER, 0)
        self._creation: bytes | None = None
        self.stats = {"ok": 0, "fail": 0, "err": 0}

    def creation(self) -> bytes:
        if self._creation is None:
            code = bytes.fromhex(CREATION.read_text().strip())
            self._creation = code + bytes.fromhex(self.morpho[2:]).rjust(32, b"\0")
        return self._creation

    def _calls(self, data: bytes, frm: str, loan: str, oracle: str = "") -> tuple[list[dict], str]:
        """Вызовы симуляции; первым — price() оракула рынка (M1-11: цена в той же точке, что и выстрел)."""
        pre = [{"from": VREADER, "to": oracle, "data": "0x" + SEL_PRICE.hex()}] if oracle else []
        if self.lite:
            return pre + [{"from": frm, "to": self.lite, "data": "0x" + data.hex()}], self.lite
        appr = SEL_APPROVE_MORPHO + bytes.fromhex(loan[2:]).rjust(32, b"\0") + (1).to_bytes(32, "big")
        return pre + [{"from": VOWNER, "data": "0x" + self.creation().hex()},
                {"from": VOWNER, "to": self.vlite, "data": "0x" + appr.hex()},
                {"from": VOWNER, "to": self.vlite, "data": "0x" + data.hex()}], self.vlite

    async def _owner(self) -> str:
        if not self.owner:
            r = await self.read.eth_call(self.lite, keccak(b"owner()")[:4])
            if r.ok and len(r.value) >= 32:
                self.owner = "0x" + r.value[12:32].hex()
        return self.owner

    async def _run(self, words: dict[tuple[str, int], int], calls: list[dict], lite: str, loan: str) -> tuple:
        """(ok, why, газ выстрела, прибыль, узел, мс, цена оракула | 0 — если первым шёл price())."""
        over: dict[str, dict] = {}
        for (a, s), w in words.items():
            over.setdefault(a, {"stateDiff": {}})["stateDiff"]["0x" + s.to_bytes(32, "big").hex()] = \
                "0x" + w.to_bytes(32, "big").hex()
        r = await self.sim.call("eth_simulateV1", [{"blockStateCalls": [{"stateOverrides": over, "calls": calls}],
                                                    "validation": False}, "latest"], self.timeout / 2)   # узел — ½ потолка: успеть к следующему
        if not r.ok:
            return False, f"узел: {r.error[:120]}", 0, 0, r.node, r.ms, 0
        try:
            res = r.value[0]["calls"]
        except (TypeError, KeyError, IndexError):
            return False, "ответ без calls", 0, 0, r.node, r.ms, 0
        if not isinstance(res, list) or len(res) != len(calls):
            return False, f"ответ: вызовов {len(res) if isinstance(res, list) else '?'} из {len(calls)}", 0, 0, r.node, r.ms, 0
        for c in res[:-1]:
            if int(c.get("status", "0x0"), 16) != 1:
                return False, f"подготовка симуляции: {_err(c)}", 0, 0, r.node, r.ms, 0
        px = 0
        if calls[0].get("data") == "0x" + SEL_PRICE.hex():
            rd = res[0].get("returnData") or "0x"
            px = int(rd[2:66], 16) if len(rd) >= 66 else 0
        last = res[-1]
        gas = int(last.get("gasUsed", "0x0"), 16)
        if int(last.get("status", "0x0"), 16) != 1:
            e = last.get("error") or {}
            raw = (e.get("data") or last.get("returnData") or "")[:74]
            return False, f"откат: {_err(last)}" + (f" [{raw}]" if raw and raw != "0x" else ""), gas, 0, r.node, r.ms, px
        # прибыль — перевод токена займа от Lite ВЛАДЕЛЬЦУ; Lite → Morpho — погашение долга (ревью 17.12: суммировали
        # оба — окупаемость проходила всегда)
        frm_topic, to_topic = ("0x" + a[2:].lower().rjust(64, "0") for a in (lite, self.owner))
        profit = sum(int(lg["data"], 16) for lg in last.get("logs", [])
                     if lg.get("address", "").lower() == loan and len(lg.get("topics", [])) == 3
                     and lg["topics"][0] == T_TRANSFER and lg["topics"][1].lower() == frm_topic
                     and lg["topics"][2].lower() == to_topic)
        return True, "", gas, profit, r.node, r.ms, px

    async def _staked(self, staked: list, cur: dict[tuple[str, int], int]) -> list[tuple[str, int, int, int]] | str:
        """SlipStream: stakedLiquidity на пороге = нынешний ∓ stakedLiquidityNet пересечённых тиков (как своп)."""
        out = []
        reads = await asyncio.gather(*(asyncio.gather(*(self.read.eth_call(addr, SEL_TICKS + (t & U256).to_bytes(32, "big"))
                                                        for t in crossed)) for addr, _s, crossed, *_r in staked))
        for (addr, slot, _crossed, down, L, ls), rs in zip(staked, reads):   # пулы — параллельно (ревью 17.12)
            if not all(r.ok and len(r.value) >= 96 for r in rs):
                return "узел: чтение тиков SlipStream"
            nets = [int.from_bytes(r.value[64:96], "big", signed=True) for r in rs]
            v = (cur[(addr, slot)] & LOW128) + (-sum(nets) if down else sum(nets))
            if not 0 <= v <= L_MAX:
                return f"stakedLiquidity на пороге {v} вне [0, 2^128)"
            out.append((addr, slot, LOW128, v))
            if v > L:                          # слой 2: вывод уносит только незастейканную ликвидность — L ≥ staked
                out.append((addr, ls, LOW128, v))
        return out

    async def check(self, preds: list[dict], worst: dict, data: bytes, frm: str, loan: str, oracle: str = "") -> SimOut:
        """Симуляция в худшей точке и при нынешних пулах. worst — `dex.gates.worst_fields`. Решение «окупается ли» — у
        вызывающего (ставка, L1). Вся проверка — не дольше timeout_s, иначе отказ (план не ставим)."""
        t0 = time.perf_counter()
        try:
            return await asyncio.wait_for(self._check(t0, preds, worst, data, frm, loan, oracle), self.timeout)
        except asyncio.TimeoutError:
            self.stats["err"] += 1
            return SimOut(False, f"узел: проверка дольше {self.timeout} с", ms=_ms(t0))

    async def _check(self, t0: float, preds: list[dict], worst: dict, data: bytes, frm: str, loan: str,
                     oracle: str = "") -> SimOut:
        loan = loan.lower()
        extra = list(worst.get("fields", []))
        keys = sorted(set(slots_of(preds, extra)) | {(a, s) for a, s, *_ in worst.get("staked", [])})
        rs = await asyncio.gather(*(self.read.storage(a, s) for a, s in keys))
        if not all(r.ok for r in rs):
            self.stats["err"] += 1
            bad = next(r for r in rs if not r.ok)
            return SimOut(False, f"чтение слотов: {bad.error[:100]}", ms=_ms(t0))
        cur = {k: int(r.value) for k, r in zip(keys, rs)}
        st = await self._staked(worst.get("staked", []), cur)
        if isinstance(st, str):
            self.stats["err" if st.startswith("узел") else "fail"] += 1
            return SimOut(False, st, ms=_ms(t0))
        if self.lite and not await self._owner():
            self.stats["err"] += 1
            return SimOut(False, "узел: owner() Lite не прочитан", ms=_ms(t0))
        extra += st
        # условия «=» (слой 2: net тиков и карта тиков зоны; сверка слотов на цепи) должны совпадать с цепью сейчас —
        # иначе tx мертва с постановки (или слот посчитан неверно)
        for (a, sl, mk), cons in _fields(preds).items():
            if any(op == "=" and (cur[(a, sl)] & mk) != v for op, v in cons):
                self.stats["fail"] += 1
                return SimOut(False, f"условие «=» не совпало с цепью: {a[:10]} слот {hex(sl)[:12]}", ms=_ms(t0))
        pools = {a for a, _s, _m, _v in extra}
        w_worst = worst_words(preds, extra, cur)
        w_cur = worst_words(preds, extra, cur, skip=pools)
        if w_worst is None or w_cur is None:
            self.stats["fail"] += 1
            return SimOut(False, "условия несовместны", ms=_ms(t0))
        calls, lite = self._calls(data, frm, loan, oracle.lower())
        (ok1, why1, g1, p1, node, _, px1), (ok2, why2, g2, p2, _n, _, _px) = await asyncio.gather(
            self._run(w_worst, calls, lite, loan), self._run(w_cur, calls, lite, loan))
        ws = [w for w in (why1 and f"худшая точка — {why1}", why2 and f"пулы как сейчас — {why2}") if w]
        ws.sort(key=_node_why)                       # 3-е ревью: вердикт по плану в одной точке важнее сбоя узла в другой
        out = SimOut(ok1 and ok2, ws[0] if ws else "",
                     gas=max(g1, g2), gas_worst=g1, gas_cur=g2, profit=p1, profit_cur=p2, price_worst=px1, ms=_ms(t0),
                     node=node)
        if out.node_err:
            self.stats["err"] += 1
        else:
            self.stats["ok" if out.ok else "fail"] += 1
        return out


def _err(c: dict) -> str:
    e = c.get("error") or {}
    data = (e.get("data") or c.get("returnData") or "0x")[2:]
    name = ERR_NAMES.get(data[:8])
    if name:
        return name
    if data[:8] == "08c379a0" and len(data) >= 136:              # Error(string)
        try:
            n = int(data[72:136], 16)
            return bytes.fromhex(data[136:136 + 2 * n]).decode(errors="replace")[:80]
        except ValueError:
            pass
    return (e.get("message") or data[:8] or "?")[:80]


def _node_why(w: str) -> bool:
    """Причина отказа — от узла (таймаут, 429, чтение, неполный ответ), а не от плана."""
    w = w.split(" — ", 1)[1] if w.startswith(("худшая точка — ", "пулы как сейчас — ")) else w
    return w.startswith(("узел", "чтение слотов", "ответ без calls", "ответ: вызовов"))


def _ms(t0: float) -> float:
    return round((time.perf_counter() - t0) * 1000, 1)
