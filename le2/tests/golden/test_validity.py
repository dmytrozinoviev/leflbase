"""Золотые векторы validity tx (v1 test_v6_vt_2026_11_05, test_mw_fp_mvt; раскладка слотов — prestateTracer 05.11)."""
import pytest

from chain.gas import fits, max_fee_wei, max_tip_wei
from exec.validity import classify, pred_block, pred_storage, upper_bound

AGG = "0x05c84a58fe042275b37db038baacd15f410c7bb0"


def test_storage_predicate_format_dual_unlock():
    # разлок Dual: latestSecondaryRoundId (uint32, бит 80 слота 0xd) ≥ R — так строился VT6 (деньги 06–14.11)
    mask = 0xFFFFFFFF << 80
    p = pred_storage(AGG, 0xD, ">=", 11974 << 80, mask)
    assert p == {"type": "storage", "params": {"address": AGG, "slot": "0x" + "00" * 31 + "0d", "op": ">=",
                                               "value": hex(11974 << 80), "mask": hex(mask)}}
    before = (11943 << 80) | (11974 << 48) | 0x74330103      # цепь до/после разлока 53551146
    after = (11974 << 80) | (11974 << 48) | 0x74330103
    assert (before & mask) < (11974 << 80) <= (after & mask)


def test_block_predicate_and_upper_bound():
    assert pred_block("<=", 1132) == {"type": "block_number", "params": {"op": "<=", "value": hex(1132)}}
    assert upper_bound([pred_block(">=", 10), pred_block("<=", 75)]) == 75
    assert upper_bound([pred_block("<", 75)]) == 74
    assert upper_bound([pred_block(">=", 10)]) is None
    with pytest.raises(ValueError):
        pred_storage(AGG, 1, "~", 0)


def test_classify_sequencer_errors():
    assert classify("replacement transaction underpriced") == "underpriced"
    assert classify("already known") == "known"
    assert classify("nonce too low: next nonce 5") == "nonce_low"
    assert classify("block-number predicate exceeds the maximum validity window of 15 seconds") == "window"
    assert classify("insufficient funds for gas * price + value") == "funds"
    assert classify("boom") == "other"


def test_fee_math():
    gwei = 10**9
    assert max_fee_wei(10 * gwei // 1000, 2 * gwei, 4.0) == 40 * gwei // 1000 + 2 * gwei
    assert max_fee_wei(1, 1, 4.0, floor_wei=10**12) == 10**12
    bal = 5 * 10**17                                         # 0.5 ETH
    # победитель вне Atlas: 0.5 ETH ÷ 464k газа ≈ 1077 gwei (ревью §0, п. 3)
    tip = max_tip_wei(bal, 464_000, 0, 4.0, 0, 0.0)
    assert 1070 * gwei < tip < 1080 * gwei
    assert fits(bal, 464_000, tip, 0, 0.0) and not fits(bal, 464_000, tip + gwei, 0, 0.0)
    # резерв 5% и L1 fee уменьшают потолок; запас под замену ×1.2
    assert max_tip_wei(bal, 464_000, 0, 4.0, 10**15, 5.0, headroom=1.2) < tip / 1.2
