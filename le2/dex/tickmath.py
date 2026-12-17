"""Точная TickMath Uniswap V3 (целые, как в контракте) — для согласованного состояния пула в симуляции (слой 1, 17.12).

Подменяем √P пула на порог ворот — тик и активная L должны быть ровно такими, какими их сделал бы своп до этой цены:
иначе своп в симуляции считает пересечения тиков неверно. Float `router.sqrt_at` для этого не годится.
`sqrt_ratio_at_tick` — дословный перенос `TickMath.getSqrtRatioAtTick` (Uniswap V3 core, SlipStream и Pancake — та же
библиотека). `tick_at_sqrt_ratio` — оценка по логарифму и точная подгонка: наибольший tick с ratio(tick) ≤ √P.
"""
from __future__ import annotations

import math

MIN_TICK, MAX_TICK = -887272, 887272
MIN_SQRT, MAX_SQRT = 4295128739, 1461446703485210103287273052203988822378723970342
_K = [(0x2, 0xfff97272373d413259a46990580e213a), (0x4, 0xfff2e50f5f656932ef12357cf3c7fdcc),
      (0x8, 0xffe5caca7e10e4e61c3624eaa0941cd0), (0x10, 0xffcb9843d60f6159c9db58835c926644),
      (0x20, 0xff973b41fa98c081472e6896dfb254c0), (0x40, 0xff2ea16466c96a3843ec78b326b52861),
      (0x80, 0xfe5dee046a99a2a811c461f1969c3053), (0x100, 0xfcbe86c7900a88aedcffc83b479aa3a4),
      (0x200, 0xf987a7253ac413176f2b074cf7815e54), (0x400, 0xf3392b0822b70005940c7a398e4b70f3),
      (0x800, 0xe7159475a2c29b7443b29c7fa6e889d9), (0x1000, 0xd097f3bdfd2022b8845ad8f792aa5825),
      (0x2000, 0xa9f746462d870fdf8a65dc1f90e061e5), (0x4000, 0x70d869a156d2a1b890bb3df62baf32f7),
      (0x8000, 0x31be135f97d08fd981231505542fcfa6), (0x10000, 0x9aa508b5b7a84e1c677de54f3e99bc9),
      (0x20000, 0x5d6af8dedb81196699c329225ee604), (0x40000, 0x2216e584f5fa1ea926041bedfe98),
      (0x80000, 0x48a170391f7dc42444e8fa2)]
_U256 = (1 << 256) - 1


def sqrt_ratio_at_tick(tick: int) -> int:
    a = abs(int(tick))
    if a > MAX_TICK:
        raise ValueError(f"тик {tick} вне диапазона")
    r = 0xfffcb933bd6fad37aa2d162d1a594001 if a & 1 else 1 << 128
    for bit, k in _K:
        if a & bit:
            r = (r * k) >> 128
    if tick > 0:
        r = _U256 // r
    return (r >> 32) + (1 if r & 0xFFFFFFFF else 0)


def tick_at_sqrt_ratio(sqrt_p: int) -> int:
    """Наибольший tick: sqrt_ratio_at_tick(tick) ≤ sqrt_p (как `TickMath.getTickAtSqrtRatio`)."""
    if not MIN_SQRT <= sqrt_p < MAX_SQRT:
        raise ValueError("√P вне диапазона")
    t = max(MIN_TICK, min(MAX_TICK, math.floor(math.log(sqrt_p / 2 ** 96) * 2 / math.log(1.0001))))
    while t > MIN_TICK and sqrt_ratio_at_tick(t) > sqrt_p:
        t -= 1
    while t < MAX_TICK and sqrt_ratio_at_tick(t + 1) <= sqrt_p:
        t += 1
    return t
