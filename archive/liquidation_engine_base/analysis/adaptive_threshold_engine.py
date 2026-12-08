"""
Adaptive Threshold Engine — динамически снижает пороги прибыли во время каскадных событий.

Во время market crash (высокое давление ликвидаций) фиксированные MIN_PROFIT_USD / MIN_PGR
отрезают прибыльные возможности: позиции ликвидируются быстро, конкуренция высокая,
но объём компенсирует меньший profit per trade.

Режимы:
  Normal market:   MIN_PROFIT_USD = config.MIN_PROFIT_USD (0.0 — без порога на Arbitrum)
                   MIN_PGR        = config.MIN_PGR (1.05)

  Cascade event:   MIN_PROFIT_USD = CASCADE_MIN_PROFIT_USD ($2)
                   MIN_PGR        = CASCADE_MIN_PGR (1.0)

  Примечание: cascade mode ПОВЫШАЕТ MIN_PROFIT_USD с $0 до $2, а не понижает.
  Смысл: во время каскада отсеиваем микро-сделки (<$2) — в конкурентный момент
  они проигрываются другим ботам, лучше сэкономить gas.

Переход в cascade mode:
  total_debt_usd (из pressure_worker) >= CASCADE_PRESSURE_TRIGGER ($1M)

Выход из cascade mode:
  Автоматически через PRESSURE_DECAY_SEC (120s) без нового update.
  Или если total_debt_usd упадёт ниже порога.

Thread-safe: используется из decision_worker + pressure_worker в разных потоках.
"""

import threading
import time

from config import MIN_PROFIT_USD, MIN_PGR

# Порог общего давления (total_debt_usd) для входа в cascade mode
CASCADE_PRESSURE_TRIGGER: float = 1_000_000  # $1M

# BUG-CASCADE fix (Arbitrum): original $2.00 blocked $1.10-$1.37 positions during cascade.
# On Arbitrum gas ~$0.05 — any profit above $0.75 is worthwhile.
# 3 confirmed losses during 2026-06-05 cascade: $1.10, $1.26, $1.37 (each net > $1.00).
#
# ⚠️ НЕ ПЕРЕВЕРИФИЦИРОВАНО под Base (Phase 5, 2026-08-05): "Base тоже дешёвый" может
# не выполняться из-за находки в config.py (GAS_FIRE_HEADROOM) — движок шлёт legacy tx,
# на Base overpay НЕ бесплатен, а GAS_FIRE_FLOOR_WEI (0.125 gwei) пинит РЕАЛЬНУЮ оплату
# каждой tx (не только во время спайков). Execution-only оценка: 1_200_000 gas ×
# 0.125 gwei ≈ 1.5e-4 ETH ≈ $0.45 при ETH~$3000 — уже 60% от текущего порога $0.75, а
# отдельная Base L1 data fee (стоимость постинга calldata на Ethereum L1, есть у
# OP-stack и у Arbitrum считается отдельно от L2 gas) сюда ещё не включена и не
# исследована. Порог мог случайно остаться верным, а мог оказаться заниженным —
# не угадано, требует отдельной проверки прежде чем полагаться на cascade-режим на Base.
CASCADE_MIN_PROFIT_USD: float = 0.75
CASCADE_MIN_PGR: float = 1.0

# Сколько секунд держим cascade mode без новых pressure updates
PRESSURE_DECAY_SEC: float = 120.0

# ── State ──────────────────────────────────────────────────────────────────────
_lock = threading.Lock()

# Per-asset tracking: asset → (total_debt_usd, last_update_ts)
_asset_pressure: dict[str, tuple[float, float]] = {}


def set_pressure(asset: str, total_debt_usd: float) -> None:
    """
    Обновляет давление для актива.
    Вызывается из pressure_worker при каждом PRESSURE_ALERT.
    """
    with _lock:
        _asset_pressure[asset] = (total_debt_usd, time.time())


def _total_active_pressure() -> float:
    """
    Суммирует pressure по всем активам, у которых не истёк decay.
    Внутренняя функция — вызывать под _lock.
    """
    now = time.time()
    total = 0.0
    for _, (debt_usd, updated_at) in _asset_pressure.items():
        if now - updated_at <= PRESSURE_DECAY_SEC:
            total += debt_usd
    return total


def get_thresholds() -> dict:
    """
    Возвращает текущие эффективные пороги.

    Returns:
        min_profit_usd  — эффективный порог прибыли (нормальный или cascade)
        min_pgr         — эффективный порог PGR
        cascade_mode    — True если активен cascade mode
        pressure_usd    — суммарное активное давление по всем активам
    """
    with _lock:
        pressure = _total_active_pressure()

    cascade_mode = pressure >= CASCADE_PRESSURE_TRIGGER

    if cascade_mode:
        return {
            "min_profit_usd": CASCADE_MIN_PROFIT_USD,
            "min_pgr":        CASCADE_MIN_PGR,
            "cascade_mode":   True,
            "pressure_usd":   pressure,
        }

    return {
        "min_profit_usd": MIN_PROFIT_USD,
        "min_pgr":        MIN_PGR,
        "cascade_mode":   False,
        "pressure_usd":   pressure,
    }


def get_pressure_state() -> dict:
    """
    Возвращает детальное состояние по каждому активу.
    Используется в TG /adaptive команде.
    """
    now = time.time()
    with _lock:
        assets = []
        for asset, (debt_usd, updated_at) in sorted(_asset_pressure.items()):
            age = now - updated_at
            active = age <= PRESSURE_DECAY_SEC
            assets.append({
                "asset":      asset,
                "debt_usd":   debt_usd,
                "age_sec":    age,
                "active":     active,
            })
        total = _total_active_pressure()

    return {
        "assets":       assets,
        "total_usd":    total,
        "cascade_mode": total >= CASCADE_PRESSURE_TRIGGER,
        "trigger_usd":  CASCADE_PRESSURE_TRIGGER,
    }
