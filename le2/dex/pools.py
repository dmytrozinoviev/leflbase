"""Состояние CL-пулов (Uniswap V3, Aerodrome SlipStream, PancakeSwap V3) — перенос v1 `services/v5_pool_state.py`
без глобалов: объект `Pools` держит состав (адрес, площадка — данные `networks/<сеть>/pools.json`), пары токенов
читает с цепи один раз, а живые √P, L, fee(), резервы и окно тиков — пачкой на одном блоке.

Пул без свежего состояния в маршрут не попадает; пул с дырой в окне тиков — тоже (fail-closed: за краем
прочитанного окна ликвидность неизвестна). tick — второе слово slot0 у всех трёх форм (7, 7 и 6 полей).
"""
from __future__ import annotations

import json
import time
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


def _signed(b: bytes) -> int:
    return int.from_bytes(b[:32], "big", signed=True)


@dataclass
class PoolState:
    addr: str
    venue: str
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
    lo: int = 0                    # края прочитанного окна
    hi: int = 0
    ticks_ts: float = 0.0


class Pools:
    def __init__(self, read: RpcPool, multicall3: str, table: list[dict], window_ticks: int = 4000):
        self.read, self.mc = read, multicall3
        self.pools = {p["pool"].lower(): PoolState(p["pool"].lower(), p["venue"]) for p in table}
        self.window = window_ticks
        self.by_pair: dict[tuple[str, str], list[str]] = {}
        self.stats = {"ok": 0, "skipped": 0, "ticks_ok": 0, "ticks_bad": 0}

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

    def for_pair(self, a: str, b: str) -> list[PoolState]:
        return [self.pools[x] for x in self.by_pair.get(tuple(sorted((a, b))), ())]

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
            p.sqrt_p, p.tick = int.from_bytes(r[0][:32], "big"), _signed(r[0][32:64])
            p.liq, p.fee = int.from_bytes(r[1][:32], "big"), int.from_bytes(r[2][:32], "big")
            p.bal0, p.bal1, p.ts = int.from_bytes(r[3][:32], "big"), int.from_bytes(r[4][:32], "big"), now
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
        for (a, tk), rd in zip(tc, res):
            if a in bad:
                continue
            if not rd or len(rd) < 64:                  # liquidityNet — второе поле у всех площадок
                bad.add(a)
                continue
            nets[a][tk] = _signed(rd[32:64])
        now, n = time.time(), 0
        for a, net in nets.items():
            if a in bad:
                continue
            p = self.pools[a]
            p.ticks, p.net, (p.lo, p.hi), p.ticks_ts = sorted(net), net, win[a], now
            n += 1
        self.stats["ticks_ok"] += n
        self.stats["ticks_bad"] += len(bad)
        return n

    def fresh(self, addr: str, max_age_s: float, now: float | None = None) -> PoolState | None:
        """Пул со свежим состоянием И свежим окном тиков, иначе None."""
        p, now = self.pools.get(addr.lower()), now or time.time()
        if p is None or p.ticks is None or now - p.ts > max_age_s or now - p.ticks_ts > max_age_s:
            return None
        return p
