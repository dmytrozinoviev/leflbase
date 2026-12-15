"""Золотые векторы времени блока Base после Denim (v1 test_base_time_c4b / c4d, записи VIRGINIA 05.11)."""
import pytest

from chain.base_time import BaseClock

ND = 53556127                       # первый блок Denim mainnet
MS = 1793901600000                  # его timestampMs по цепи (05.11 18:00:00)


def clk() -> BaseClock:
    return BaseClock(ND, ND, MS)


def test_seconds_are_five_blocks():
    c = clk()
    assert c.ts_ms(ND) == MS
    assert c.ts(ND + 4) == 1793901600 and c.ts(ND + 5) == 1793901601      # v1 c4b после якоря
    assert c.ts_ms(ND + 1) - c.ts_ms(ND) == 200


def test_before_denim_refused():
    with pytest.raises(ValueError):
        clk().ts(ND - 1)


def test_first_block_at_is_first_of_second():
    c = clk()
    assert c.first_block_at(1793901601) == ND + 5
    assert c.first_block_at(1793901600.5) == ND + 5          # ts ≥ 600.5 ⇔ ts ≥ 601 (секунды целые)
    assert c.ts(c.first_block_at(1793901700) - 1) == 1793901699


def test_apply_block_strictly_after_cutoff():
    c = clk()
    ev = ND + 3                                             # …600.600, block.timestamp 600
    n = c.apply_block(ev, 2)                                # ts > 602 → первый блок 603.000 (v1 c4b, Sepolia)
    assert c.ts_ms(n) == MS + 3000 and c.ts(n - 1) == 1793901602
    assert c.apply_block(ev, 30) == c.first_block_at(1793901631)   # cutoff Dual 30 с


def test_block_at_ms_and_blocks():
    c = clk()
    assert c.block_at_ms(MS + 199) == ND and c.block_at_ms(MS + 200) == ND + 1
    assert c.blocks(15) == 75 and c.blocks(13) == 65


def test_observe_reanchors_and_alarms_on_rhythm_change():
    c = clk()
    o = c.observe(ND + 1000, MS + 200_000)                 # совпадает
    assert o.drift_ms == 0 and not o.alarm
    o = c.observe(ND + 1001, MS + 200_250)                 # сдвиг 50 мс — уточнение, не тревога
    assert o.drift_ms == 50 and not o.alarm and c.ts_ms(ND + 1001) == MS + 200_250
    o = c.observe(ND + 1002, MS + 200_250 + 1000)          # шаг 1 с — ритм сменился
    assert o.alarm and c.alarms == 1


def test_first_observe_only_anchors():
    """G13: первая сверка после старта снимает сдвиг якоря конфига без тревоги; следующие — как раньше."""
    c = BaseClock(ND, ND, MS)
    o = c.observe(ND + 17_000_000, MS + 200 * 17_000_000 + 1000)   # сдвиг 1 с от запасного якоря
    assert o.drift_ms == 1000 and not o.alarm and o.anchor and c.alarms == 0
    o = c.observe(ND + 17_000_001, MS + 200 * 17_000_001 + 1000 + 1000)
    assert o.alarm and c.alarms == 1
