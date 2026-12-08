"""
H2-5 (2026-09-15) — делитель процентного бюджета tip'а ≠ потолок газа транзакции.

Замер, на котором стоит правка (блок 51347154, разбор
`docs/fixes/2026-09-15_PROLIV_CBDOGE_ORDERING_AHEAD_OF_ATLAS.md` §8.2):

    tip 158.551360 gwei → idx    1 → премия $2 445.63   ← победитель
    tip   0.001880 gwei → idx   57 → премия   $126.17
    tip   0.001500 gwei → idx   87 → премия     $1.89
    tip   0.001000 gwei → idx 1588 → премия     $1.71

Место в батче покупает ставка ЗА ЕДИНИЦУ ГАЗА, а платим мы `tip × gas_used`. Бюджет
при этом делился на MORPHO_GAS_LIMIT = 1.4M — потолок, взятый с запасом под OOG, а не
ожидаемый расход (наблюдённые ликвидации конкурентов 681k–733k, наш revert-путь ~225k).
Итог: при объявленных GAS_TIP_PROFIT_PCT = 15% фактически отдавалось ≈7.5% приза, и
ровно во столько же раз недобиралась позиция — 108 gwei вместо 190 при победителе
158.55 gwei. Это и есть разница между idx 1 и хвостом.
"""
import pytest

import config
from cache.gas_cache import get_fire_tip_wei, max_signable_profit_usd, _tip_divisor
from cache.price_cache import update_price

GWEI = 1_000_000_000
ETH_USD = 2419.0                 # цена 15.09, на ней считаны все числа разбора
PRIZE_USD = 2445.63              # премия idx 1 в блоке 51347154
WINNER_TIP = 158_551_360_000     # его ставка, wei (158.551360 gwei)
GAS_LIMIT = 1_400_000            # MORPHO_GAS_LIMIT — потолок tx, страховка от OOG


@pytest.fixture(autouse=True)
def _price(monkeypatch):
    update_price("WETH", ETH_USD)
    # мягкий кап и жёсткий потолок здесь не предмет проверки — снимаем, чтобы видеть
    # именно делитель (иначе оба теста упрутся в кап и сравнивать будет нечего).
    monkeypatch.setattr(config, "GAS_TIP_SOFT_CAP_WEI", 0, raising=False)
    monkeypatch.setattr(config, "GAS_TIP_MAX_WEI", 10_000 * GWEI, raising=False)
    monkeypatch.setattr(config, "GAS_TIP_PROFIT_PCT", 0.15, raising=False)


def _tip(gas_limit=GAS_LIMIT, profit=PRIZE_USD) -> int:
    return get_fire_tip_wei(est_profit_usd=profit, gas_limit=gas_limit, multiplier=1.0,
                            race=True)


def test_budget_is_divided_by_expected_gas_not_by_the_tx_cap(monkeypatch):
    """Ставка растёт ровно в gas_limit/expected раз — и ни на сколько больше."""
    monkeypatch.setattr(config, "GAS_TIP_EXPECTED_GAS", 800_000, raising=False)
    with_split = _tip()
    monkeypatch.setattr(config, "GAS_TIP_EXPECTED_GAS", 0, raising=False)
    before = _tip()
    assert with_split == pytest.approx(before * GAS_LIMIT / 800_000, rel=1e-6)


def test_the_measured_case_now_outbids_the_observed_winner(monkeypatch):
    """$2 445.63 при 15%: до правки 108 gwei (проигрыш), после — выше 158.55 gwei."""
    monkeypatch.setattr(config, "GAS_TIP_EXPECTED_GAS", 0, raising=False)
    assert _tip() < WINNER_TIP, "иначе замер разобран неверно и правка не нужна"
    monkeypatch.setattr(config, "GAS_TIP_EXPECTED_GAS", 800_000, raising=False)
    assert _tip() > WINNER_TIP


def test_divisor_never_exceeds_the_gas_limit(monkeypatch):
    """Резерв ноды считается как `gas_limit × maxFee`. Делитель больше gas_limit занижал
    бы ставку и при этом ничего не экономил — такой случай обязан схлопываться в
    прежнее поведение."""
    monkeypatch.setattr(config, "GAS_TIP_EXPECTED_GAS", 800_000, raising=False)
    assert _tip_divisor(232_332) == 232_332
    tight = _tip(gas_limit=232_332)
    monkeypatch.setattr(config, "GAS_TIP_EXPECTED_GAS", 0, raising=False)
    assert tight == _tip(gas_limit=232_332)


def test_knob_off_restores_the_previous_behaviour(monkeypatch):
    """Откат одной env-переменной: GAS_TIP_EXPECTED_GAS=0 → делим на gas_limit."""
    monkeypatch.setattr(config, "GAS_TIP_EXPECTED_GAS", 0, raising=False)
    assert _tip_divisor(GAS_LIMIT) == GAS_LIMIT


def test_hard_cap_still_binds(monkeypatch):
    """Новый делитель не отменяет жёсткий потолок — он страховка от кривой оценки."""
    monkeypatch.setattr(config, "GAS_TIP_EXPECTED_GAS", 800_000, raising=False)
    monkeypatch.setattr(config, "GAS_TIP_MAX_WEI", 5 * GWEI, raising=False)
    assert _tip() == 5 * GWEI


def test_budget_share_is_respected_on_dust(monkeypatch):
    """Инвариант правки: при расходе, равном ожидаемому, отдаём РОВНО объявленные 15%.

    До неё на том же газе уходило ≈7.5% — половина бюджета не доезжала до ставки.
    Пыль на $1.71 (idx 1588 того же блока) остаётся пылью: 0.13 gwei, реверт по такой
    ставке стоит ~$0.07."""
    monkeypatch.setattr(config, "GAS_TIP_EXPECTED_GAS", 800_000, raising=False)
    tip = _tip(profit=1.71)
    spend_usd = tip * 800_000 * ETH_USD / 1e18
    assert spend_usd == pytest.approx(0.15 * 1.71, rel=1e-3)
    assert tip < GWEI, "пыль не имеет права уехать в конкурентный диапазон"


def test_signable_ceiling_stays_the_true_inverse(monkeypatch):
    """`max_signable_profit_usd` — обратная функция к ставке. Если она продолжит делить
    на gas_limit, почасовой алерт по операторам начнёт врать ровно в 1.75 раза."""
    monkeypatch.setattr(config, "GAS_TIP_EXPECTED_GAS", 800_000, raising=False)
    monkeypatch.setattr(config, "GAS_TIP_MAX_WEI", 10_000 * GWEI, raising=False)
    balance = 2 * 10 ** 15                        # 0.002 ETH — реальный порядок операторов
    ceiling = max_signable_profit_usd(balance, GAS_LIMIT)
    assert 0.0 < ceiling < float("inf")
    # приз ровно на потолке подписывается, вдвое больший — уже нет
    at_ceiling = get_fire_tip_wei(est_profit_usd=ceiling, gas_limit=GAS_LIMIT, race=True)
    reserve = at_ceiling * GAS_LIMIT
    assert reserve <= balance, "потолок обязан быть подписуемым этим балансом"
    over = get_fire_tip_wei(est_profit_usd=ceiling * 2, gas_limit=GAS_LIMIT, race=True)
    assert over * GAS_LIMIT > balance
