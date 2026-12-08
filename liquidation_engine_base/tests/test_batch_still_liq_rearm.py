"""FIX-BATCH-REARM (2026-07-19): FIX-2.3 re-verify для batch-членов.

Контекст: batch-ветка _process_receipt выходила ДО re-verify — «выстрелили до
oracle» батчем стоил каждому члену полные 15s cooldown (GATE0_cooldown блокирует
и single-fire), пока реально открывшуюся позицию забирал конкурент. Теперь члены
с on-chain HF<1 получают cooldown 2s + sniper_target (симметрия с single FIX-2.3).

Фантомный кейс 2026-07-18 17:27 (WETH $1581.85 от stale-реплики): re-verify видит
реальный HF 1.084/1.096 → re-arm НЕ происходит, 15s cooldown остаётся.
"""
import time

import pytest

from services import receipt_collector as rc


B_PRIMARY = "0x595740acFFC9868a43DA655F8713308137b2dD33"
B_EXTRA   = "0xC0170Fa94b53e83D3542346a1b7a44a48191b3fa"


class _Item:
    collateral_symbol = "WETH"
    debt_symbol = "USDT"

    def __init__(self, extras):
        self.batch_borrowers = list(extras)


@pytest.fixture()
def clean_state():
    saved_cd = dict(rc._cooldowns)
    saved_rearms = {k: list(v) for k, v in rc._still_liq_rearms.items()}
    rc._cooldowns.clear()
    rc._still_liq_rearms.clear()
    yield
    rc._cooldowns.clear()
    rc._cooldowns.update(saved_cd)
    rc._still_liq_rearms.clear()
    rc._still_liq_rearms.update(saved_rearms)


def _set_default_cooldowns():
    """Эмуляция состояния до вызова: primary 15s (batch-ветка), extra 10s
    (_finalize_batch_extras)."""
    now = time.time()
    rc._cooldowns[B_PRIMARY] = now + 15.0
    rc._cooldowns[B_EXTRA] = now + 10.0


def test_phantom_price_members_stay_cooled(clean_state, monkeypatch):
    """Инцидент 2026-07-18: on-chain HF>1 у всех членов → re-arm пуст,
    15s/10s cooldown не трогается."""
    monkeypatch.setattr(rc, "_reverify_onchain_hf",
                        lambda w3, b: {B_PRIMARY: 1.084, B_EXTRA: 1.096}[b])
    _set_default_cooldowns()
    rearmed = rc._batch_still_liq_rearm(None, _Item([B_EXTRA]), B_PRIMARY, "contract_revert")
    assert rearmed == []
    assert rc._cooldowns[B_PRIMARY] > time.time() + 10.0   # 15s остался
    assert rc._cooldowns[B_EXTRA] > time.time() + 5.0      # 10s остался


def test_still_liq_member_rearmed_2s(clean_state, monkeypatch):
    """Батч ревертнул рано, но extra реально открылся (HF=0.997) →
    его cooldown срезан до 2s; здоровый primary остаётся на 15s."""
    monkeypatch.setattr(rc, "_reverify_onchain_hf",
                        lambda w3, b: {B_PRIMARY: 1.02, B_EXTRA: 0.997}[b])
    _set_default_cooldowns()
    rearmed = rc._batch_still_liq_rearm(None, _Item([B_EXTRA]), B_PRIMARY, "not_liquidatable")
    assert rearmed == [B_EXTRA]
    assert rc._cooldowns[B_EXTRA] < time.time() + 2.5      # re-arm 2s
    assert rc._cooldowns[B_PRIMARY] > time.time() + 10.0   # 15s остался


def test_rearm_capped_3_per_60s(clean_state, monkeypatch):
    """Кап _still_liq_rearm_allowed общий с single-путём: 4-й re-arm за 60s
    отклоняется — детерминированный реверт (MustNotLeaveDust) не зациклит."""
    monkeypatch.setattr(rc, "_reverify_onchain_hf", lambda w3, b: 0.99)
    for i in range(3):
        assert rc._batch_still_liq_rearm(None, _Item([]), B_PRIMARY, "contract_revert") == [B_PRIMARY]
    _set_default_cooldowns()
    assert rc._batch_still_liq_rearm(None, _Item([]), B_PRIMARY, "contract_revert") == []
    assert rc._cooldowns[B_PRIMARY] > time.time() + 10.0   # 15s остался


def test_non_reverify_categories_skipped(clean_state, monkeypatch):
    """swap_unprofitable/swap_oog/pool_no_liquidity — детерминированные причины,
    re-verify не запускается вовсе (ни одного eth_call)."""
    calls = []
    monkeypatch.setattr(rc, "_reverify_onchain_hf",
                        lambda w3, b: calls.append(b) or 0.99)
    for cat in ("swap_unprofitable", "swap_oog", "pool_no_liquidity"):
        assert rc._batch_still_liq_rearm(None, _Item([B_EXTRA]), B_PRIMARY, cat) == []
    assert calls == []


def test_rpc_failure_keeps_default_cooldown(clean_state, monkeypatch):
    """RPC недоступен (re-verify → None) → консервативно без re-arm."""
    monkeypatch.setattr(rc, "_reverify_onchain_hf", lambda w3, b: None)
    _set_default_cooldowns()
    assert rc._batch_still_liq_rearm(None, _Item([B_EXTRA]), B_PRIMARY, "contract_revert") == []
    assert rc._cooldowns[B_PRIMARY] > time.time() + 10.0
