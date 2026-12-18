"""Состояние CL-пулов (Uniswap V3, Aerodrome SlipStream, PancakeSwap V3) — перенос v1 `services/v5_pool_state.py`
без глобалов: объект `Pools` держит состав (адрес, площадка — данные `networks/<сеть>/pools.json`), пары токенов
читает с цепи один раз, а живые √P, L, fee(), резервы и окно тиков — пачкой на одном блоке.

Пул без свежего состояния в маршрут не попадает; пул с дырой в окне тиков — тоже (fail-closed: за краем
прочитанного окна ликвидность неизвестна). tick — второе слово slot0 у всех трёх форм (7, 7 и 6 полей).

Живые пулы (G1, 3а п.2, 16.12): движок ведёт пулы маршрутов своих рынков (`track`) по событиям из общего потока логов —
Swap (√P, L, tick — абсолютные после свопа; резервы += суммы), Mint/Burn (liquidityNet краёв окна; L, если цена в
диапазоне [tickLower, tickUpper)), Collect/CollectFees (резервы −). Темы сверены пробой на цепи 16.12 (`research/
pools_live/topics.py`, 3000 блоков, 128 пулов: чужих тем нет). Чтение пула на блоке B + события после B из буфера —
состояние на последнем событии; событие старше уже применённого (поздний HTTP после WS) — пул «грязный», в маршрут
не идёт до перечитки. Свежесть в живом режиме — не возраст чтения, а целостность потока (`stream_ok`: дочитка логов
отстаёт от головы ≤ `live_lag_blocks`). Плановая перечитка (`dex.refresh_s`) сверяет живое состояние с цепью
(`drift`, `ticks_drift`).
"""
from __future__ import annotations

import bisect
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from eth_abi import encode as abi_encode
from eth_utils import keccak

from chain.multicall import aggregate
from chain.rpc import Pool as RpcPool


def _sel(sig: str) -> bytes:
    return keccak(text=sig)[:4]


S_SLOT0, S_LIQ, S_FEE, S_BAL = _sel("slot0()"), _sel("liquidity()"), _sel("fee()"), _sel("balanceOf(address)")
S_T0, S_T1, S_SPACING = _sel("token0()"), _sel("token1()"), _sel("tickSpacing()")
S_BITMAP, S_TICKS = _sel("tickBitmap(int16)"), _sel("ticks(int24)")


def _topic(sig: str) -> str:
    return "0x" + keccak(text=sig).hex()


T_SWAP = _topic("Swap(address,address,int256,int256,uint160,uint128,int24)")                  # Uniswap V3, SlipStream
T_SWAP_PCS = _topic("Swap(address,address,int256,int256,uint160,uint128,int24,uint128,uint128)")  # PancakeSwap V3
T_MINT = _topic("Mint(address,address,int24,int24,uint128,uint256,uint256)")
T_BURN = _topic("Burn(address,int24,int24,uint128,uint256,uint256)")
T_COLLECT = _topic("Collect(address,address,int24,int24,uint128,uint128)")
T_COLLECT_FEES = _topic("CollectFees(address,uint128,uint128)")   # SlipStream: галочка (recipient indexed, сверено с цепью)
BUF_BLOCKS = 300                   # буфер событий пула (60 с): чтение на блоке B доигрывается событиями после B


def _w(data: bytes, i: int, signed: bool = False) -> int:
    return int.from_bytes(data[32 * i:32 * i + 32], "big", signed=signed)


def _t(topic: str) -> int:
    return int.from_bytes(bytes.fromhex(topic[2:]), "big", signed=True)


def decode_event(lg: dict) -> tuple | None:
    """Лог пула → (ключ (блок, индекс), вид, поля); чужая тема — None."""
    tp = lg.get("topics") or []
    if not tp:
        return None
    t0, d = tp[0].lower(), bytes.fromhex(lg.get("data", "0x")[2:])
    key = (int(lg["blockNumber"], 16), int(lg["logIndex"], 16))
    if t0 in (T_SWAP, T_SWAP_PCS) and len(d) >= 160:
        return key, "swap", (_w(d, 0, True), _w(d, 1, True), _w(d, 2), _w(d, 3), _w(d, 4, True))
    if t0 == T_MINT and len(tp) >= 4 and len(d) >= 128:          # data: sender, amount, amount0, amount1
        return key, "mint", (_t(tp[2]), _t(tp[3]), _w(d, 1), _w(d, 2), _w(d, 3))
    if t0 == T_BURN and len(tp) >= 4 and len(d) >= 96:           # data: amount, amount0, amount1
        return key, "burn", (_t(tp[2]), _t(tp[3]), _w(d, 0), _w(d, 1), _w(d, 2))
    if t0 == T_COLLECT and len(d) >= 96:                          # data: recipient, amount0, amount1
        return key, "collect", (_w(d, 1), _w(d, 2))
    if t0 == T_COLLECT_FEES and len(d) >= 64:                     # recipient — в темах; data: amount0, amount1
        return key, "collect", (_w(d, 0), _w(d, 1))
    return None


def _signed(b: bytes) -> int:
    return int.from_bytes(b[:32], "big", signed=True)


@dataclass
class PoolState:
    addr: str
    venue: str
    gas_k: float = 1.0             # множитель газа пула к модели площадки (pools.json, калибровка GasHop 18.12)
    t0: str = ""
    t1: str = ""
    spacing: int = 0
    sqrt_p: int = 0                # sqrtPriceX96
    tick: int = 0
    liq: int = 0
    fee: int = 0                   # ppm
    bal0: int = 0
    bal1: int = 0
    ts: float = 0.0                # когда прочитано состояние
    ticks: list | None = None      # инициализированные тики окна по возрастанию
    net: dict | None = None        # тик → liquidityNet
    gross: dict | None = None      # тик → liquidityGross (слой 2, 17.12: условие «gross ≥ как сейчас» на тиках зоны)
    lo: int = 0                    # края прочитанного окна
    hi: int = 0
    ticks_ts: float = 0.0
    blk: int = 0                   # живой режим: блок чтения состояния (события ≤ blk в нём уже учтены)
    tblk: int = 0                  # … и окна тиков
    key: tuple = (0, 0)            # последнее применённое событие (блок, индекс)
    dirty: bool = False            # состояние: событие не по порядку, дыра потока, буфер не покрыл — перечитать
    tdirty: bool = False           # окно тиков: то же для Mint/Burn (снимает только удачное чтение окна)
    need_ticks: bool = False       # цена у края окна — дочитать окно
    cut: int = 0                   # последний блок, срезанный из буфера


class Pools:
    def __init__(self, read: RpcPool, multicall3: str, table: list[dict], window_ticks: int = 4000):
        self.read, self.mc = read, multicall3
        self.pools = {p["pool"].lower(): PoolState(p["pool"].lower(), p["venue"], float(p.get("gas_k", 1.0)))
                      for p in table}
        self.banned: set[str] = set()
        self.window = window_ticks
        self.by_pair: dict[tuple[str, str], list[str]] = {}
        self.stats = {"ok": 0, "skipped": 0, "ticks_ok": 0, "ticks_bad": 0, "events": 0, "out_of_order": 0,
                      "drift": 0, "ticks_drift": 0, "stale_read": 0, "checked": 0, "ticks_checked": 0,
                      "bal_drift": 0}
        self.live = False                                   # живой режим (движок): свежесть — по потоку, не по возрасту
        self.stream_ok: Callable[[], bool] = lambda: False  # поток логов цел (движок подставляет проверку курсора)
        self.tracked: set[str] = set()                      # пулы, которые ведутся событиями (маршруты рынков движка)
        self.buf: dict[str, list] = {}                      # пул → [(ключ, вид, поля)] за BUF_BLOCKS
        self.drift_new: list[dict] = []                     # расхождения живого с цепью, ещё не в журнале (≤ 20)

    @classmethod
    def from_file(cls, read: RpcPool, multicall3: str, path: Path, **kw) -> "Pools":
        return cls(read, multicall3, json.loads(path.read_text()), **kw)

    async def load_static(self, block: int) -> int:
        """token0 / token1 / tickSpacing — один раз (неизменны у пула)."""
        todo = [p for p in self.pools.values() if not p.t0]
        res = await aggregate(self.read, self.mc, [(p.addr, s) for p in todo for s in (S_T0, S_T1, S_SPACING)], block)
        for i, p in enumerate(todo):
            a, b, sp = res[3 * i:3 * i + 3]
            if a and b and sp:
                p.t0, p.t1, p.spacing = "0x" + a[12:32].hex(), "0x" + b[12:32].hex(), _signed(sp)
        self.by_pair = {}
        for p in self.pools.values():
            if p.t0:
                self.by_pair.setdefault(tuple(sorted((p.t0, p.t1))), []).append(p.addr)
        return sum(1 for p in todo if p.t0)

    def track(self, pairs: set[tuple[str, str]]) -> set[str]:
        """Пулы пар маршрутов → ведутся событиями; возвращает адреса для подписки на логи."""
        want = {a for pr in pairs for a in self.by_pair.get(tuple(sorted(pr)), ())}
        for a in self.tracked - want:                   # снятый с учёта пул события больше не ведут
            self.buf.pop(a, None)
            p = self.pools[a]
            p.blk = p.tblk = 0
        self.tracked = want
        return want

    def for_pair(self, a: str, b: str) -> list[PoolState]:
        """Пулы пары; пулы в карантине (слой 4: откат через пул — до разбора владельцем) — не в маршрутах."""
        return [self.pools[x] for x in self.by_pair.get(tuple(sorted((a, b))), ()) if x not in self.banned]

    async def refresh(self, block: int, only: list[str] | None = None) -> int:
        """√P, tick, L, fee, резервы. Пул с любым неудачным полем пропускается целиком (прошлое состояние стареет)."""
        ps = [p for p in self.pools.values() if p.t0 and (only is None or p.addr in only)]
        calls = []
        for p in ps:
            calls += [(p.addr, S_SLOT0), (p.addr, S_LIQ), (p.addr, S_FEE),
                      (p.t0, S_BAL + abi_encode(["address"], [p.addr])), (p.t1, S_BAL + abi_encode(["address"], [p.addr]))]
        res = await aggregate(self.read, self.mc, calls, block) if calls else []
        now, n = time.time(), 0
        for i, p in enumerate(ps):
            r = res[5 * i:5 * i + 5]
            if not all(x and len(x) >= 32 for x in r) or len(r[0]) < 64:
                self.stats["skipped"] += 1
                continue
            live = self.live and p.addr in self.tracked
            if live and (p.blk > block or p.cut >= block):   # есть чтение новее, или буфер не покроет (block, сейчас]
                self.stats["stale_read"] += 1
                continue
            before = (p.sqrt_p, p.tick, p.liq) if live and p.blk and not p.dirty else None
            bal = (p.bal0, p.bal1) if before is not None else None
            p.sqrt_p, p.tick = int.from_bytes(r[0][:32], "big"), _signed(r[0][32:64])
            p.liq, p.fee = int.from_bytes(r[1][:32], "big"), int.from_bytes(r[2][:32], "big")
            p.bal0, p.bal1, p.ts = int.from_bytes(r[3][:32], "big"), int.from_bytes(r[4][:32], "big"), now
            if live:
                p.blk, p.dirty, p.key = block, False, (block, 1 << 30)    # события ≤ block — в чтении
                for ev in self.buf.get(p.addr, ()):
                    if ev[0][0] > block:
                        self._state(p, ev)
                        p.key = max(p.key, ev[0])
                # сравнение честное, когда чтение — на блоке курсора дочитки (все события ≤ него получены): тогда и
                # живое состояние, и «чтение + буфер» — это все полученные события
                if before is not None:
                    self.stats["checked"] += 1
                    if before != (p.sqrt_p, p.tick, p.liq):
                        self._drift(p, "state", before, (p.sqrt_p, p.tick, p.liq), block)
                    elif bal != (p.bal0, p.bal1):
                        self.stats["bal_drift"] += 1     # Flash, CollectProtocol, прямые переводы — не ведём
            n += 1
        self.stats["ok"] += n
        return n

    async def refresh_ticks(self, block: int, only: list[str] | None = None) -> int:
        """Инициализированные тики в окне ±window вокруг текущего: битовые карты → liquidityNet."""
        ps = [p for p in self.pools.values() if p.ts and p.spacing > 0 and (only is None or p.addr in only)]
        calls, idx, win = [], [], {}
        for p in ps:
            sp = p.spacing
            lo_c, hi_c = (p.tick - self.window) // sp - 1, -((-(p.tick + self.window)) // sp) + 1
            win[p.addr] = (lo_c * sp, hi_c * sp)
            for w in range(lo_c >> 8, (hi_c >> 8) + 1):
                calls.append((p.addr, S_BITMAP + abi_encode(["int16"], [w])))
                idx.append((p, w))
        bm = await aggregate(self.read, self.mc, calls, block) if calls else []
        bad: set[str] = set()
        init: dict[str, list[int]] = {p.addr: [] for p in ps}
        for (p, w), rd in zip(idx, bm):
            if not rd or len(rd) < 32:
                bad.add(p.addr)
                continue
            v, (lo, hi) = int.from_bytes(rd[:32], "big"), win[p.addr]
            while v:
                b = (v & -v).bit_length() - 1
                v &= v - 1
                tk = ((w << 8) + b) * p.spacing
                if lo <= tk <= hi:
                    init[p.addr].append(tk)
        tc = [(a, tk) for a, tks in init.items() if a not in bad for tk in tks]
        res = await aggregate(self.read, self.mc, [(a, S_TICKS + abi_encode(["int24"], [tk])) for a, tk in tc], block) if tc else []
        nets: dict[str, dict[int, int]] = {a: {} for a in init if a not in bad}
        grs: dict[str, dict[int, int]] = {a: {} for a in nets}
        for (a, tk), rd in zip(tc, res):
            if a in bad:
                continue
            if not rd or len(rd) < 64:                  # liquidityNet — второе поле у всех площадок
                bad.add(a)
                continue
            nets[a][tk] = _signed(rd[32:64])
            grs[a][tk] = int.from_bytes(rd[:32], "big") & ((1 << 128) - 1)    # liquidityGross — первое поле у всех
        now, n = time.time(), 0
        for a, net in nets.items():
            if a in bad:
                continue
            p = self.pools[a]
            live = self.live and a in self.tracked
            if live and (p.tblk > block or p.cut >= block):
                self.stats["stale_read"] += 1
                continue
            old = (dict(p.net), p.lo, p.hi) if live and p.tblk and not p.tdirty and p.net is not None else None
            p.ticks, p.net, p.gross, (p.lo, p.hi), p.ticks_ts = sorted(net), net, grs[a], win[a], now
            if live:
                p.tblk, p.need_ticks, p.tdirty = block, False, False
                for ev in self.buf.get(a, ()):
                    if ev[0][0] > block and ev[1] in ("mint", "burn"):
                        self._ticks(p, ev)
                if old is not None:                     # сверка на пересечении старого и нового окна
                    lo, hi = max(old[1], p.lo), min(old[2], p.hi)
                    was, now_ = _nz(old[0], lo, hi), _nz(p.net, lo, hi)
                    self.stats["ticks_checked"] += 1
                    if was != now_:
                        diff = sorted(set(was.items()) ^ set(now_.items()))[:4]
                        self._drift(p, "ticks", diff, len(now_), block)
            n += 1
        self.stats["ticks_ok"] += n
        self.stats["ticks_bad"] += len(bad)
        return n

    def fresh(self, addr: str, max_age_s: float, now: float | None = None) -> PoolState | None:
        """Пул со свежим состоянием И свежим окном тиков, иначе None. Живой режим: пул ведётся событиями, прочитан,
        не грязный и поток логов цел; без живого режима (реплей, стенды) — по возрасту чтения."""
        p, now = self.pools.get(addr.lower()), now or time.time()
        if p is None or p.ticks is None:
            return None
        if self.live:
            ok = (p.addr in self.tracked and p.blk and p.tblk and not p.dirty and not p.tdirty
                  and self.stream_ok())
            return p if ok else None
        if now - p.ts > max_age_s or now - p.ticks_ts > max_age_s:
            return None
        return p

    # ── живой режим ────────────────────────────────────────────────────────────────────────────────
    def apply_log(self, lg: dict) -> bool:
        """Событие пула из потока логов. True — разобрано (применено или отложено в буфер)."""
        a = lg.get("address", "").lower()
        p = self.pools.get(a)
        if p is None or a not in self.tracked:
            return False
        ev = decode_event(lg)
        if ev is None:
            return False
        self.stats["events"] += 1
        buf = self.buf.setdefault(a, [])
        if not buf or ev[0] > buf[-1][0]:
            buf.append(ev)
        else:
            bisect.insort(buf, ev, key=lambda e: e[0])
        if buf[0][0][0] < ev[0][0] - BUF_BLOCKS:
            cut = bisect.bisect_left(buf, ev[0][0] - BUF_BLOCKS, key=lambda e: e[0][0])
            p.cut = max(p.cut, buf[cut - 1][0][0])     # чтение на блоке < cut доиграть нечем — не принимается
            del buf[:cut]
        st = bool(p.blk) and ev[0][0] > p.blk                       # состояние прочитано раньше события
        tk = p.net is not None and bool(p.tblk) and ev[0][0] > p.tblk and ev[1] in ("mint", "burn")
        if not st and not tk:
            return True                                 # ещё не прочитан, или событие уже в чтении
        if ev[0] < p.key:                               # пришло не по порядку: состояние уже ушло дальше
            self.stats["out_of_order"] += 1
            p.dirty = True
            p.tdirty = p.tdirty or ev[1] in ("mint", "burn")
            return True
        if st:
            self._state(p, ev)
        if tk:
            self._ticks(p, ev)
        p.key = ev[0]
        return True

    def _state(self, p: PoolState, ev: tuple) -> None:
        kind, f = ev[1], ev[2]
        if kind == "swap":
            a0, a1, p.sqrt_p, p.liq, p.tick = f
            p.bal0, p.bal1 = max(0, p.bal0 + a0), max(0, p.bal1 + a1)
            if p.ticks is not None and self.window and (p.tick - p.lo < self.window // 4 or p.hi - p.tick < self.window // 4):
                p.need_ticks = True                     # цена у края окна — дочитать вокруг новой цены
        elif kind in ("mint", "burn"):
            tl, tu, amt, a0, a1 = f
            if tl <= p.tick < tu:
                p.liq = p.liq + amt if kind == "mint" else max(0, p.liq - amt)
            if kind == "mint":
                p.bal0, p.bal1 = p.bal0 + a0, p.bal1 + a1
        elif kind == "collect":
            p.bal0, p.bal1 = max(0, p.bal0 - f[0]), max(0, p.bal1 - f[1])

    def _ticks(self, p: PoolState, ev: tuple) -> None:
        tl, tu, amt = ev[2][:3]
        sign = 1 if ev[1] == "mint" else -1
        for tk, d in ((tl, amt), (tu, -amt)):
            if p.lo <= tk <= p.hi:
                if tk not in p.net:
                    bisect.insort(p.ticks, tk)
                p.net[tk] = p.net.get(tk, 0) + sign * d
                if p.gross is not None:                 # оба края позиции: gross ± amt
                    p.gross[tk] = max(0, p.gross.get(tk, 0) + sign * amt)

    def _drift(self, p: PoolState, what: str, was, now, block: int) -> None:
        self.stats["drift" if what == "state" else "ticks_drift"] += 1
        self.drift_new = [*self.drift_new[-19:], {"pool": p.addr, "venue": p.venue, "what": what, "block": block,
                                                  "live": str(was)[:120], "chain": str(now)[:120]}]

    def take_drift(self) -> list[dict]:
        out, self.drift_new = self.drift_new, []
        return out

    def invalidate(self) -> None:
        """Дыра в потоке логов: события пулов могли потеряться — все ведомые перечитать."""
        for a in self.tracked:
            self.pools[a].dirty = self.pools[a].tdirty = True

    def summary(self, stream_ok: bool) -> dict:
        live = sum(1 for a in self.tracked if (p := self.pools[a]).blk and p.tblk and not p.dirty
                   and not p.tdirty and p.ticks is not None)
        return {**self.stats, "tracked": len(self.tracked), "live": live if stream_ok else 0, "stream_ok": stream_ok}

    def due(self) -> list[str]:
        """Пулы живого режима, которые надо перечитать: не прочитаны, грязные, у края окна тиков."""
        return [a for a in self.tracked if (p := self.pools[a]).t0 and (not p.blk or not p.tblk or p.dirty
                                                                        or p.tdirty or p.need_ticks)]


def _nz(net: dict, lo: int, hi: int) -> dict:
    return {k: v for k, v in net.items() if v and lo <= k <= hi}
