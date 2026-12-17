"""Газ Base: base fee из головы, L1 data fee из GasPriceOracle, бюджет tx против баланса.

Узел принимает tx, только если баланс ≥ gasLimit × maxFee + L1 fee (урок 14: tip под 100% баланса без L1 fee →
insufficient funds). L1 fee берём сверху: `getL1FeeUpperBound(размер)` (Fjord), кэш на `ttl_s` — он меняется медленно.
"""
from __future__ import annotations

import math
import time

from chain.codec import make_call_encoder
from chain.rpc import Pool

GWEI = 10**9
_L1_UPPER = make_call_encoder("getL1FeeUpperBound(uint256)")


class Gas:
    def __init__(self, pool: Pool, oracle: str, ttl_s: float = 30.0):
        self.pool = pool
        self.oracle = oracle
        self.ttl_s = ttl_s
        self.base_wei = 0                 # base fee последней головы (feed → on_head)
        self._l1: dict[int, tuple[float, int]] = {}   # размер (округлён) → (monotonic, wei)

    def on_head(self, base_fee_wei: int) -> None:
        if base_fee_wei > 0:
            self.base_wei = base_fee_wei

    async def l1_fee(self, tx_size: int) -> int | None:
        """Верхняя оценка L1 fee для подписанной tx размера tx_size байт. None — оракул не ответил (не вердикт)."""
        size = (tx_size + 63) // 64 * 64
        hit = self._l1.get(size)
        if hit and time.monotonic() - hit[0] < self.ttl_s:
            return hit[1]
        r = await self.pool.eth_call(self.oracle, _L1_UPPER(size))
        if not r.ok:
            return hit[1] if hit else None
        wei = int.from_bytes(r.value[:32], "big")
        self._l1[size] = (time.monotonic(), wei)
        return wei


def max_fee_wei(base_wei: int, tip_wei: int, mult: float, floor_wei: int = 0) -> int:
    """maxFee условной tx = base × mult + tip (VTF 06.11: tx стоит до 15 с, а в пролив base растёт; платим всё равно
    фактический base — множитель влияет только на проверку баланса). floor — при замене maxFee обязан вырасти."""
    return max(int(base_wei * mult) + int(tip_wei), int(floor_wei))


def fits(balance_wei: int, gas_limit: int, max_fee: int, l1_fee: int, reserve_pct: float) -> bool:
    """Секвенсер проверяет gas × maxFee КАЖДОЙ условной tx против баланса; держим ещё резерв reserve_pct."""
    usable = balance_wei * (1 - reserve_pct / 100)
    return gas_limit * max_fee + l1_fee <= usable


FEE_SLACK_WEI = 1_000              # запас maxFee на газ: замена = max(base·k + tip·bump + 1, maxFee·bump + 1), а maxFee
#                                   несёт +номер переката (G12) — без запаса замена в потолке баланса падала в no_funds (ревью 17.12)


def max_tip_wei(balance_wei: int, gas_limit: int, base_wei: int, mult: float, l1_fee: int,
                reserve_pct: float, headroom: float = 1.0) -> int:
    """Наибольший tip, при котором tx (и её замена ×headroom) проходит проверку баланса. 0 — не помещается."""
    usable = balance_wei * (1 - reserve_pct / 100) - l1_fee
    per_gas = (usable / gas_limit - FEE_SLACK_WEI) / headroom - base_wei * mult
    return max(0, int(per_gas))


def need_balance(gas_limit: int, tip_wei: int, base_wei: int, mult: float, l1_fee: int, reserve_pct: float,
                 headroom: float = 1.0) -> int:
    """Баланс EOA, при котором tx (и её замена ×headroom, как `max_tip_wei` и замена в `vt_lane`) проходит `fits`."""
    return math.ceil((gas_limit * (headroom * (base_wei * mult + tip_wei) + FEE_SLACK_WEI) + l1_fee)
                     / (1 - reserve_pct / 100))
