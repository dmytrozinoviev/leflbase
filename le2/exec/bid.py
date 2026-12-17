"""Ставка по классу (G5): tip = доля × ожидаемая маржа ÷ газ, сверху — потолок класса и баланс EOA, снизу — пол G10.

Основа — v1 `workers/v6_batch.py` `value_tip_gwei` (VTV 06.11: ставка от ценности цели, а не фикс) и SS3 (≤ 60%
модельного профита). Маржа — котировка выхода ног по модели роутера минус погашение Morpho, в wei ETH (пересчёт —
у стратегии). Доля делится на лимит газа tx (или на модель расхода `gas_spend`, если её передаст стратегия: у Lite лимит
= расход × 1.35); баланс проверяется по лимиту — секвенсер сверяет лимит × maxFee.

Классы — из разбора пролива 03–06.12 (§0 п.3 плана сессий, ставка по деньгам p50): b0 ≈ 862 gwei, хвост +1..10 ≈ 176.
Потолок класса — около медианы денег класса, не выше (§6). Выбор класса — у стратегии: b0, если ворота открыты уже
по модели блока metacall, иначе хвост. Числа уточняет сессия 2.

Пол G10 ставку не поднимает: ниже пола tx не встанет в пул (R0 15.12), а поднять — переплатить за мелкую цель. Такой
план не ставится (tip = 0, причина в `why`). Аварийных потолков gwei и «snap» к круглым числам здесь нет.
17.12 (решение владельца, аудит §9): план M1 ставится только после симуляции в худшей точке (слои 1–3) — потолки
классов сняты (`cap_gwei` = 0), сверху только баланс полосы.
"""
from __future__ import annotations

from dataclasses import dataclass

from chain.gas import GWEI, max_tip_wei


@dataclass(frozen=True)
class BidClass:
    share: float                   # доля ожидаемой маржи в ставку
    cap_gwei: float                # потолок класса (≈ p50 ставок по деньгам); 0 — без потолка


@dataclass(frozen=True)
class Bid:
    tip_wei: int                   # 0 — не ставим
    want_wei: int                  # доля маржи на газ, до потолков
    why: str                       # "" | "нет маржи" | "ниже пола" | "баланс"
    capped: str = ""               # что срезало: "" | "класс" | "баланс"


def bid(edge_wei: int, gas_limit: int, cls: BidClass, *, floor_wei: int, balance_wei: int, base_wei: int,
        l1_fee_wei: int, basefee_mult: float, reserve_pct: float, headroom: float = 1.0, gas_spend: int = 0) -> Bid:
    """Ставка tx. headroom — запас баланса под замену тем же nonce (×replace_bump), если план её допускает."""
    if edge_wei <= 0 or gas_limit <= 0:
        return Bid(0, 0, "нет маржи")
    want = int(cls.share * edge_wei / (gas_spend if 0 < gas_spend <= gas_limit else gas_limit))
    tip, capped = want, ""
    cap = int(cls.cap_gwei * GWEI)
    if cap > 0 and tip > cap:                      # 0 — без потолка класса (17.12: сверху только баланс полосы)
        tip, capped = cap, "класс"
    room = max_tip_wei(balance_wei, gas_limit, base_wei, basefee_mult, l1_fee_wei, reserve_pct, headroom)
    if tip > room:
        tip, capped = room, "баланс"
    if tip < floor_wei:
        return Bid(0, want, "баланс" if capped == "баланс" and want >= floor_wei else "ниже пола", capped)
    return Bid(tip, want, "", capped)


def classes(c) -> dict[str, BidClass]:
    """Классы из раздела конфига [bid]."""
    return {"b0": BidClass(c.b0_share, c.b0_cap_gwei), "tail": BidClass(c.tail_share, c.tail_cap_gwei)}
