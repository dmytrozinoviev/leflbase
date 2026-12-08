"""С4d (01.11): Denim в base_time — по факту цепи (соседние заголовки), не по метке.

Метка 05.11 18:00 наступит и при переносе хардфорка: тогда старая формула для всех n, а не 200 мс с 53556127.
Sepolia — реальные заголовки у метки 21.10 (те же, что в С4b): …655 → 598, …656 → 600.000, …657 → 600.200.
"""
import pytest

import config
from services import base_time as bt

MAIN_G = 1686789347
MAIN_ACT = 1793901600
ND = 53556127                                     # плановый первый блок Denim mainnet
SEP_G = 1792605598 - 2 * 48418655
SEP_ACT = 1792605600


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    bt.reset()
    monkeypatch.setattr(config, "BASE_GENESIS_TS", MAIN_G, raising=False)
    monkeypatch.setattr(config, "BASE_BLOCK_TIME_SEC", 2, raising=False)
    monkeypatch.setattr(config, "DENIM_ACTIVATION_TS", MAIN_ACT, raising=False)
    monkeypatch.setattr(config, "BASE_DENIM_BLOCK_MS", 200, raising=False)
    yield
    bt.reset()


def _old_ms(n):
    return (MAIN_G + 2 * n) * 1000


def test_planned_until_chain_decides():
    assert bt.denim_state() == "planned" and not bt.denim_on()
    assert bt.denim_block() == ND and bt.ts_ms(ND + 5) == 1793901602000      # план, как С4b
    assert bt.step_at(MAIN_ACT - 1) == 2.0 and bt.step_at(MAIN_ACT) == 0.2
    for n in range(ND - 5, ND):                                               # 2-с блоки до метки
        assert bt.observe_head(n, _old_ms(n)) is None
    assert bt.denim_state() == "planned"


def test_postponed_two_late_2s_steps():
    for n in range(ND - 3, ND):
        bt.observe_head(n, _old_ms(n))
    assert bt.observe_head(ND, _old_ms(ND)) is None            # первый блок Denim тоже через 2 с — одного мало
    assert bt.denim_state() == "planned"
    assert bt.observe_head(ND + 1, _old_ms(ND + 1)) == "postponed"
    assert not bt.denim_on()
    for n in (ND, ND + 1, ND + 500, ND + 10 ** 6):             # старая формула везде
        assert bt.ts_ms(n) == _old_ms(n)
    assert bt.step_sec(ND + 10) == 2.0 and bt.step_at(MAIN_ACT + 100) == 2.0
    assert bt.apply_block(ND + 10, 10) == ND + 10 + 6
    assert bt.first_block_at(MAIN_ACT + 101) == ND + 50       # (ts ≥ …701) — 2-с шаг
    assert bt.observe_head(ND + 2, _old_ms(ND + 2)) is None    # повторно не сообщает


def test_confirmed_on_time_transitional_step():
    """mainnet: генезис нечётный, метка чётная — первый блок …599 → 600.x (шаг 0.2–2 с) — он сам первый."""
    bt.observe_head(ND - 1, _old_ms(ND - 1))                   # …599
    assert bt.observe_head(ND, 1793901600400) == "confirmed"
    assert bt.denim_on() and bt.denim_block() == ND
    assert bt.ts_ms(ND) == 1793901600400 and bt.ts_ms(ND + 3) == 1793901601000
    assert bt.ts(ND - 1) == 1793901599
    assert bt.step_at(0) == 0.2                                # состояние, не часы


def test_confirmed_on_time_parent_step():
    """Как Sepolia: первый блок через 2 с от родителя, дальше 200 мс — первый Denim = родитель."""
    bt.observe_head(ND - 1, _old_ms(ND - 1))
    assert bt.observe_head(ND, 1793901601000) is None          # шаг 2 с, ≥ метки — late 1
    assert bt.observe_head(ND + 1, 1793901601200) == "confirmed"
    assert bt.denim_block() == ND and bt.ts_ms(ND) == 1793901601000 and bt.ts_ms(ND + 5) == 1793901602000


def test_confirmed_late_block_anchor_from_chain():
    """Denim пришёл на 1000 блоков позже плана — якорь из цепи, не из метки (после postponed)."""
    late = ND + 1000
    for n in range(ND - 2, late):
        bt.observe_head(n, _old_ms(n))
    assert bt.denim_state() == "postponed"
    assert bt.observe_head(late, _old_ms(late)) is None        # 2-с шаг переходного блока
    assert bt.observe_head(late + 1, _old_ms(late) + 200) == "confirmed"
    assert bt.denim_block() == late
    assert bt.ts_ms(late - 1) == _old_ms(late - 1)
    assert bt.ts_ms(late + 10) == _old_ms(late) + 2000


def test_gap_and_duplicates_do_not_decide():
    bt.observe_head(ND - 1, _old_ms(ND - 1))
    assert bt.observe_head(ND + 3, 1793901601600) is None      # пропуск номеров — шага нет
    assert bt.observe_head(ND + 3, 1793901601600) is None      # дубль
    assert bt.observe_head(ND + 2, 1793901601400) is None      # откат (реорг/второй источник)
    assert bt.denim_state() == "planned"
    assert bt.observe_head(ND + 4, 1793901601800) == "confirmed"
    assert bt.denim_block() == ND and bt.ts_ms(ND) == 1793901601000      # из заголовка, не «первый увиденный»


def test_seconds_only_headers_then_exact_refines():
    bt.observe_head(ND - 1, 1793901599 * 1000, exact=False)
    assert bt.observe_head(ND, 1793901600 * 1000, exact=False) == "confirmed"   # 599 → 600: шаг 1 с
    assert bt.denim_block() == ND and bt.ts_ms(ND) == 1793901600000
    bt.observe_head(ND + 1, 1793901601 * 1000, exact=False)    # секунды якорь не трогают
    assert bt.ts_ms(ND) == 1793901600000
    bt.observe_head(ND + 2, 1793901600800)                     # точный: первый был на …600.400
    assert bt.ts_ms(ND) == 1793901600400


def test_seconds_only_parent_step_zero():
    bt.observe_head(ND, 1793901601 * 1000, exact=False)
    assert bt.observe_head(ND + 1, 1793901601 * 1000, exact=False) == "confirmed"  # 5 блоков на секунду
    assert bt.denim_block() == ND


def test_sepolia_real_headers(monkeypatch):
    monkeypatch.setattr(config, "BASE_GENESIS_TS", SEP_G)
    monkeypatch.setattr(config, "DENIM_ACTIVATION_TS", SEP_ACT)
    bt.observe_head(48418654, 1792605596000)
    bt.observe_head(48418655, 1792605598000)
    assert bt.observe_head(48418656, 1792605600000) is None
    assert bt.observe_head(48418657, 1792605600200) == "confirmed"
    assert bt.denim_block() == 48418656
    assert bt.ts(48418661) == 1792605601 and bt.ts_ms(48418667) == 1792605602200


def test_pre_mark_2s_steps_never_postpone():
    for n in range(ND - 200, ND):
        bt.observe_head(n, _old_ms(n))
    assert bt.denim_state() == "planned"


def test_restart_mid_denim_keeps_earlier_blocks_on_200ms(monkeypatch):
    """Смоук 31.10 (Sepolia, старт посреди Denim): первая пара заголовков — блок 52642800, а не 48418656.
    Якорь обязан остаться на настоящем первом блоке — иначе ts(n) недавних блоков (ev раунда, eta) по 2 с."""
    monkeypatch.setattr(config, "BASE_GENESIS_TS", SEP_G)
    monkeypatch.setattr(config, "DENIM_ACTIVATION_TS", SEP_ACT)
    n = 52642800
    ms = 1792605600000 + 200 * (n - 48418656)
    bt.observe_head(n - 1, ms - 200)
    assert bt.observe_head(n, ms) == "confirmed"
    assert bt.denim_block() == 48418656 and bt.ts_ms(48418656) == 1792605600000
    assert bt.ts_ms(n - 1000) == ms - 200 * 1000
    assert bt.ts(48418655) == 1792605598


def test_restart_mid_denim_on_late_fork():
    """Denim пришёл на 1000 блоков позже плана, движок рестартовал ещё через 10⁵ блоков."""
    late = ND + 1000
    base = _old_ms(late - 1) + 2000                          # первый блок: родитель + 2 с
    n = late + 100_000
    bt.observe_head(n - 1, base + 200 * (n - 1 - late))
    assert bt.observe_head(n, base + 200 * (n - late)) == "confirmed"
    assert bt.denim_block() == late and bt.ts_ms(late) == base
    assert bt.ts_ms(late - 1) == _old_ms(late - 1)


def test_inconsistent_genesis_keeps_anchor_and_warns_once(capsys):
    """Смоук 31.10 с генезисом mainnet на Sepolia: решение «nd > n» — якорь по плану, одна строка, без дрожи."""
    n = 52645264                                             # блок Sepolia, генезис — mainnet
    ms = 1793450921600
    bt.observe_head(n - 1, ms - 200)
    assert bt.observe_head(n, ms) == "confirmed"
    for k in range(1, 20):
        bt.observe_head(n + k, ms + 200 * k)
    out = capsys.readouterr().out
    assert out.count("не согласуется") == 1 and "уточнён" not in out
    assert bt.denim_block() == ND                            # план
