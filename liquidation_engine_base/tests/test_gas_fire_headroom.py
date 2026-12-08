"""Регрессии gas_cache.get_fire_gas_price_wei — FIX-S5c (Arbitrum, аудит пролива 06-05, S5-c).

Проблема (Arbitrum, исходный инцидент): presigned TX (живёт до 25s) подписывается
gasPrice ≈ base×1.52 на момент последнего 5s-poll. Вертикальный спайк base fee >52% за
<5s (14:04–14:06 на проливе) → 23 отказа sequencer "max fee per gas less than block base
fee", включая liq $3,067.

Фикс (перенесён на Base, значения пересчитаны 2026-08-05 под BASE_MIN_GAS_PRICE_WEI):
floor/cap-механика та же, но абсолютные gwei-числа ниже теста откалиброваны под Base
(0.005 gwei floor вместо Arbitrum 0.02 gwei) — держим ту же пропорцию:
  • GAS_FIRE_HEADROOM 1.30→2.0 (не изменено);
  • GAS_FIRE_FLOOR_WEI (0.125 gwei = 25× BASE_MIN_GAS_PRICE_WEI) — абсолютный пол;
  • GAS_FIRE_MAX_WEI (0.75 gwei = 150× BASE_MIN_GAS_PRICE_WEI) — абсолютный потолок.

⚠️ На Base "overpay бесплатен" НЕ выполняется (legacy tx type 0, платится gasPrice
целиком — см. предупреждение в config.py у GAS_FIRE_HEADROOM) — floor/cap ниже теперь
реальные расходы на каждой tx, не бесплатная страховка от редкого спайка.

Док: docs/fixesfromdashboard/2026-06-15_VERIFICATION_PROLIV_FIXES_OFFLINE_REPLAY.md (S5-c)
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
import cache.gas_cache as gc

pytestmark = pytest.mark.regression

GWEI = 1e9


@pytest.fixture(autouse=True)
def _restore_gas():
    saved = gc.get_gas_price()
    yield
    gc.update_gas_price(saved)


def _set_base_cache(base_gwei: float):
    """Эмулирует sniper_loop: кэш = base × 1.15."""
    gc.update_gas_price(base_gwei * 1.15)


class TestFireGasFloorCap:
    def test_floor_applied_at_low_base(self):
        # Реальный Base floor 0.005 gwei (eth_feeHistory, verified 2026-08-05) →
        # пропорционально ~0.0117 gwei, но пол 0.125 gwei
        _set_base_cache(0.005)
        signed = gc.get_fire_gas_price_wei(config.GAS_MULTIPLIER_ATTACK)
        assert signed == config.GAS_FIRE_FLOOR_WEI, \
            "при низком base подписанный потолок должен пиниться на GAS_FIRE_FLOOR_WEI"

    def test_survives_10x_vertical_spike_from_floor(self):
        # Пролив-сценарий (перенесён с Arbitrum): подписали при base-floor, base прыгнул
        # в 10× — floor должен покрыть даже такой спайк.
        _set_base_cache(0.005)
        signed = gc.get_fire_gas_price_wei(config.GAS_MULTIPLIER_ATTACK)
        spiked_base_wei = int(0.005 * 10 * GWEI)
        assert signed >= spiked_base_wei, \
            "подписанный потолок должен пережить вертикальный спайк base fee ×10"

    def test_scales_proportionally_at_high_base(self):
        # Genuinely высокий base 0.1 gwei (20× floor) → проп. потолок
        # 0.1×1.15×1.02×2.0 ≈ 0.235 gwei, между полом (0.125) и потолком (0.75)
        _set_base_cache(0.1)
        signed = gc.get_fire_gas_price_wei(config.GAS_MULTIPLIER_ATTACK)
        assert signed > config.GAS_FIRE_FLOOR_WEI
        expected = int(0.1 * 1.15 * config.GAS_MULTIPLIER_ATTACK * config.GAS_FIRE_HEADROOM * GWEI)
        assert abs(signed - expected) <= GWEI * 0.001

    def test_capped_at_max_on_degenerate_base(self):
        # Degenerate base 1.0 gwei (200× floor) → проп. 1.0×1.15×2.0 ≈ 2.3 gwei, но потолок 0.75 gwei
        _set_base_cache(1.0)
        signed = gc.get_fire_gas_price_wei(config.GAS_MULTIPLIER_ATTACK)
        assert signed == config.GAS_FIRE_MAX_WEI, \
            "при degenerate base потолок подписи ограничен GAS_FIRE_MAX_WEI"

    def test_floor_below_cap_invariant(self):
        assert config.GAS_FIRE_FLOOR_WEI < config.GAS_FIRE_MAX_WEI
        assert config.GAS_FIRE_FLOOR_WEI >= config.BASE_MIN_GAS_PRICE_WEI

    def test_presign_key_stable_under_base_jitter(self):
        # Пол пинит gas_price_wei → ключ presign-кэша не прыгает на мелких колебаниях base
        _set_base_cache(0.005)
        a = gc.get_fire_gas_price_wei(config.GAS_MULTIPLIER_ATTACK)
        _set_base_cache(0.02)   # base подрос, но всё ещё ниже пола после headroom
        b = gc.get_fire_gas_price_wei(config.GAS_MULTIPLIER_ATTACK)
        assert a == b == config.GAS_FIRE_FLOOR_WEI, \
            "пока проп. потолок ниже пола, gas_price_wei стабилен → presign-кэш не инвалидируется"


# ── P0-3 (ревью исполнений le-base, 2026-08-21) ───────────────────────────────────
class TestMaxSignableProfit:
    """`max_signable_profit_usd` — обратная функция к get_fire_fee_params_wei.

    Под EIP-1559 нода резервирует gasLimit × maxFeePerGas целиком, поэтому баланс
    оператора — это ЖЁСТКИЙ потолок прибыли, которую вообще можно подписать. На проде
    Base 9 суток стояли операторы по 0.0004 ETH: всё дороже нескольких долларов
    отклонялось по insufficient funds на всех путях broadcast'а, и алерт при этом
    молчал (0.0004 > OPERATOR_LOW_ETH=0.0002).
    """

    @pytest.fixture(autouse=True)
    def _seed(self, monkeypatch):
        import cache.price_cache as pc
        pc.update_price("WETH", 4000.0)
        gc.update_base_fee_wei(int(0.005 * GWEI))
        yield

    def test_ceiling_is_monotonic_in_balance(self, monkeypatch):
        """Без мягкого капа (поведение до G5) потолок строго растёт с балансом."""
        monkeypatch.setattr(config, "GAS_TIP_SOFT_CAP_WEI", 0, raising=False)
        gl = config.MORPHO_GAS_LIMIT
        prev = -1.0
        for eth in (0.0004, 0.0012, 0.01, 0.05):
            cur = gc.max_signable_profit_usd(int(eth * 1e18), gl)
            assert cur > prev
            prev = cur

    def test_thin_operator_cannot_sign_a_meaningful_fire(self, monkeypatch):
        """0.0004 ETH — это десятки долларов потолка, а не «полный кошелёк».
        Верно ровно до тех пор, пока ставка растёт вместе с призом (кап выключен)."""
        monkeypatch.setattr(config, "GAS_TIP_SOFT_CAP_WEI", 0, raising=False)
        ceil_usd = gc.max_signable_profit_usd(int(0.0004 * 1e18), config.MORPHO_GAS_LIMIT)
        assert 0.0 < ceil_usd < 50.0
        assert ceil_usd < config.OPERATOR_TARGET_PROFIT_USD

    def test_recommended_reserve_covers_target_shot(self, monkeypatch):
        """Рекомендованный резерв обязан покрывать таргет.

        H2-5 (2026-09-15): 0.0125 → 0.0135 ETH. Делитель бюджета tip'а стал ОЖИДАЕМЫМ
        расходом (GAS_TIP_EXPECTED_GAS), а резерв ноды по-прежнему считается от
        gas_limit — значит один и тот же приз резервирует в gas_limit/expected раз
        больше. Это не регрессия, а цена ставки: она выросла ровно во столько же."""
        monkeypatch.setattr(config, "GAS_TIP_SOFT_CAP_WEI", 0, raising=False)
        ceil_usd = gc.max_signable_profit_usd(int(0.0135 * 1e18), config.MORPHO_GAS_LIMIT)
        assert ceil_usd >= config.OPERATOR_TARGET_PROFIT_USD

    def test_ceiling_matches_signed_fee_params(self, monkeypatch):
        """Потолок согласован с тем, что реально подписывается: файр ровно на потолок
        резервирует не больше баланса, а вдвое дороже — больше."""
        monkeypatch.setattr(config, "GAS_TIP_SOFT_CAP_WEI", 0, raising=False)
        gl = config.MORPHO_GAS_LIMIT
        bal = int(0.01 * 1e18)
        ceil_usd = gc.max_signable_profit_usd(bal, gl)
        fee = gc.get_fire_fee_params_wei(est_profit_usd=ceil_usd, gas_limit=gl)
        assert fee["maxFeePerGas"] * gl <= bal * 1.001
        fee2 = gc.get_fire_fee_params_wei(est_profit_usd=ceil_usd * 2, gas_limit=gl)
        assert fee2["maxFeePerGas"] * gl > bal

    def test_zero_when_balance_cannot_cover_floor_tip(self):
        assert gc.max_signable_profit_usd(1, config.MORPHO_GAS_LIMIT) == 0.0

    # ── G5 (пролив 2026-09-02): мягкий кап снимает потолок прибыли ────────────────
    def test_soft_cap_makes_thin_operator_able_to_sign_anything(self):
        """Замер 02.09: наши 0.2205 gwei дали idx 1103, победитель с 0.0029 gwei — idx
        171. Ставка позиции в блоке не покупает, зато через резерв gasLimit×maxFeePerGas
        упирает потолок сделки: tx на $29.68 не подписалась вовсе. С капом 0.05 gwei
        резерв фиксирован, и тот же кошелёк на 0.0004 ETH подписывает любой приз."""
        assert config.GAS_TIP_SOFT_CAP_WEI > 0, "дефолтный кап должен быть включён"
        gl = config.MORPHO_GAS_LIMIT
        assert gc.max_signable_profit_usd(int(0.0004 * 1e18), gl) == float("inf")
        fee = gc.get_fire_fee_params_wei(est_profit_usd=2362.0, gas_limit=gl)
        assert fee["maxPriorityFeePerGas"] <= config.GAS_TIP_SOFT_CAP_WEI
        assert fee["maxFeePerGas"] * gl <= int(0.0004 * 1e18)

    def test_soft_cap_still_above_observed_competitors(self):
        """Кап не должен опускать нас ниже наблюдаемых ставок: победитель 02.09 платил
        0.0029 gwei, Atlas — 0.0057 gwei."""
        assert config.GAS_TIP_SOFT_CAP_WEI >= int(0.0057e9) * 5

    def test_unknown_eth_price_returns_minus_one(self, monkeypatch):
        import cache.price_cache as pc
        monkeypatch.setattr(pc, "get_price", lambda *_a, **_k: 0.0)
        assert gc.max_signable_profit_usd(int(0.01 * 1e18), config.MORPHO_GAS_LIMIT) == -1.0
