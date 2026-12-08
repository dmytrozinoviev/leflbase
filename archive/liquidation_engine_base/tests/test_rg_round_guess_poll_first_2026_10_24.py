"""RG (пролив 24.10 15:16, cbETH/USDC 0x0ca10126, $2.7k бэкранерам): лог опроса раунда 36072 (блок
53032810) пришёл РАНЬШЕ кадра потока; копия той же tx из кадра прибавила к счёту ещё +1 → transmit блока
53032824 угадан 36074 (в цепи 36073), on_transmit: warm=7 round_gap=7 fire=0. За день 46/81 transmit cbETH.

  RG1 — tx, чей раунд уже учтён логом опроса, кадр не считает заново; следующий transmit — верный номер.
  RG2 — кадр первым, лог опроса той же tx следом — счёт не съезжает (как было).
"""
from unittest.mock import patch

import pytest

import services.flashblocks_feed as fb
from tests.test_proliv_fixes_2026_10_15 import _AGG0, _AGG3, _TX, _clean  # noqa: F401  (фикстура)


def _txh(raw):
    return "0x" + fb.Web3.keccak(hexstr=raw).hex().removeprefix("0x").lower()


def test_poll_first_then_stream_copy_does_not_bump_round():
    fb._note_round(_AGG3, 9781, _TX[1]["blk"], _txh(_TX[1]["raw"]))      # лог опроса раунда 9781
    with patch.object(fb, "_handle_answer_updated") as h, patch.object(fb, "_block_is_stale", lambda b: False):
        assert fb._doorbell_transmit(_TX[1]["raw"], _TX[1]["blk"], {}) is False   # копия из кадра
    h.assert_not_called()
    assert fb._last_round[_AGG3][0] == 9781
    assert fb.get_feed_stats().get("ft_seen", 0) >= 1


def test_next_transmit_after_poll_first_gets_chain_round():
    fb._note_round(_AGG0, 10123, _TX[0]["blk"] - 20, "0x" + "ab" * 32)   # предыдущий раунд — из опроса
    with patch.object(fb, "_handle_answer_updated") as h, patch.object(fb, "_block_is_stale", lambda b: False):
        assert fb._doorbell_transmit(_TX[0]["raw"], _TX[0]["blk"], {}) is True
    assert fb._to_int(h.call_args.args[0]["topics"][2]) == 10124         # сверено: round в цепи 10124


def test_stream_first_then_poll_log_keeps_round():
    fb._note_round(_AGG0, 10123, 1)
    with patch.object(fb, "_handle_answer_updated"), patch.object(fb, "_block_is_stale", lambda b: False):
        assert fb._doorbell_transmit(_TX[0]["raw"], _TX[0]["blk"], {}) is True
    fb._note_round(_AGG0, 10124, _TX[0]["blk"], _txh(_TX[0]["raw"]))     # лог опроса той же tx
    assert fb._last_round[_AGG0][0] == 10124
    with patch.object(fb, "_handle_answer_updated") as h, patch.object(fb, "_block_is_stale", lambda b: False):
        assert fb._doorbell_transmit(_TX[0]["raw"], _TX[0]["blk"], {}) is False   # повтор кадра
    h.assert_not_called()
    assert fb._last_round[_AGG0][0] == 10124


# ── TS (24.10): keep-alive вместо TLS-рукопожатия на каждый вызов ─────────────

def test_svr_shot_session_is_per_thread_and_reused():
    import threading
    from workers import svr_shot
    a, b = svr_shot._http(), svr_shot._http()
    assert a is b
    other = []
    t = threading.Thread(target=lambda: other.append(svr_shot._http()))
    t.start(); t.join()
    assert other[0] is not a


def test_shared_w3_reused_per_url_and_timeout():
    from services import web3_factory as wf
    wf._shared.clear()
    assert wf.shared_w3("http://x", timeout=2.0) is wf.shared_w3("http://x", timeout=2.0)
    assert wf.shared_w3("http://x", timeout=2.0) is not wf.shared_w3("http://y", timeout=2.0)
    wf._shared.clear()
