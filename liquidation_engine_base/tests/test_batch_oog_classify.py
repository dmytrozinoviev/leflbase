"""FIX-BATCH-OOG-DEAD-DECODE (2026-06-12): swap_oog порог по размеру батча.

Корень: ratio-based OOG-фикс декодил raw_tx через eth_account.Account.decode_transaction,
которого НЕТ в eth_account 0.13.7 → AttributeError → fallback 900k → ВСЕ батч-ревёрты
x3-x5 (gas 0.83-1.29M штатно) ложно swap_oog → 24h блок.

Сценарии — фактические значения из логов ночи 06-12.
См. docs/fixes/2026-06-11_BUG_CORR_REVERSE_FALSE_POSITIVE.md.
"""
from services.receipt_collector import _oog_threshold_for_batch


class TestBatchOogThreshold:
    def test_batch_x3_real_revert_not_oog(self):
        """Ночь: batch x3 gas=932904 — лимит 1.6M, 90%=1.44M → НЕ swap_oog (retryable)."""
        thr = _oog_threshold_for_batch(3)
        assert thr == 1_440_000
        assert 932_904 < thr   # не блокируется 24h

    def test_batch_x4_real_revert_not_oog(self):
        """Ночь: batch x4 gas=1058324 — лимит 2.1M, 90%=1.89M → НЕ swap_oog."""
        thr = _oog_threshold_for_batch(4)
        assert thr == 1_890_000
        assert 1_058_324 < thr

    def test_batch_x5_real_revert_not_oog(self):
        """Ночь: batch x5 gas=1289969 — лимит 2.6M, 90%=2.34M → НЕ swap_oog."""
        thr = _oog_threshold_for_batch(5)
        assert thr == 2_340_000
        assert 1_289_969 < thr

    def test_batch_x5_genuine_oog_caught(self):
        """Реальный OOG x5 (gas у лимита ~2.6M) ≥ 2.34M → swap_oog корректно."""
        assert 2_400_000 >= _oog_threshold_for_batch(5)

    def test_single_oog_preserved(self):
        """Single OOG (gas ~1.1M у лимита 1.2M) ≥ 1.08M → swap_oog сохранён."""
        thr = _oog_threshold_for_batch(1)
        assert thr == 1_080_000
        assert 1_100_000 >= thr

    def test_single_mid_gas_revert_retryable(self):
        """Single revert 950k (между 900k и 1.08M) → НЕ swap_oog → retryable
        (раньше мёртвый decode → fallback 900k → ложно swap_oog)."""
        assert 950_000 < _oog_threshold_for_batch(1)

    def test_floor_900k(self):
        """Порог не опускается ниже 900k (нижняя граница OOG-сигнала)."""
        assert _oog_threshold_for_batch(1) >= 900_000
        assert _oog_threshold_for_batch(2) >= 900_000
