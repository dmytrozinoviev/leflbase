"""
BR19 (разбор ночи 12→13.10): не-Atlas остатки, которые мы обязаны брать.

  BR19a — рынок cbETH/USDC 0x0ca10126… читает CBETH/USD 0xd7818272… (OCR2, не SVR), а движок
          слушал Aave-адаптер Capped cbETH/ETH/USD 0xB6E9… без aggregator() → transmit'ы рынка
          были не видны (0x2b68 бэкранил transmit idx 1003 → 1005 в блоке 52531717).
  BR19b — разлок Atlas (SecondaryRoundIdUpdated) во флешблоке лента не ловила: scheduler узнал
          о нём по запечатанному блоку через 2.4 с, бэкранер 0xb0E7 взял остаток cbXRP через
          365 мс. Теперь разлок из ленты закрывает окно применения, будит Morpho, а confirm@latest
          (ещё до разлока) двигается на «цена раунда / применённая» — только по состоянию
          из блока СТАРШЕ разлока.
"""

from __future__ import annotations

import time

import pytest

import config
import services.flashblocks_feed as fb
import workers.morpho_gate as mg
import workers.svr_apply_scheduler as sched
from cache import price_cache as pc
from cache import morpho_record_cache as _mrec
from tests.test_proliv_2026_08_31_fixes import (  # noqa: F401  (стенд гейта F1)
    ORACLE_PRICE_3000, _addr, _record, _run, _wire, adapter,
)

AGG_WETH = "0x" + "ab" * 20
UNLOCK_BLK = 101


class _MetaConfirm:
    """Настоящий фетчер отдаёт блок ответа в meta (BR3) — здесь он задаётся явно."""

    def __init__(self, *, hf: float, block: int):
        self.hf, self.block = hf, block

    def _confirm_liquidatable(self):            # маркер «настоящего» фетчера для _ask_confirm
        return None

    def confirm_liquidatable(self, borrower, record, block_tag=None, with_meta=False):
        state = {"oracle_price": ORACLE_PRICE_3000, "collateral_raw": 10 ** 18,
                 "borrow_raw": 2600 * 10 ** 6, "borrow_shares": 2600 * 10 ** 6, "hf": self.hf}
        res = (self.hf < 1.0, ORACLE_PRICE_3000, state)
        return res + ({"block": self.block},) if with_meta else res


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(mg, "_CONFIRM_PRECONF_RATIO", False, raising=False)
    monkeypatch.setattr(mg, "_RATIO_SAFE_LEGS", True, raising=False)
    with pc._applied_oracle_lock:
        pc._svr_unlock_landed.clear()
        pc._svr_unlock.clear()
    pc.clear_apply_window("WETH")
    with fb._seen_lock:
        fb._seen.clear()
    with fb._preconf_liq_lock:
        fb._preconf_liq.clear()
    yield
    with pc._applied_oracle_lock:
        pc._svr_unlock_landed.clear()
        pc._svr_unlock.clear()
    pc.clear_apply_window("WETH")


def _open_window(round_price: float = 2970.0, applied: float = 3000.0) -> None:
    """transmit WETH лёг, оракул рынка отдаёт applied до apply_ts (через 9 с)."""
    pc.set_apply_window("WETH", time.time() + 9.0, round_price, 7756)
    pc.set_applied_oracle_price("WETH", applied)


def _unlock_log(blk: int = UNLOCK_BLK, tx: str = "0x" + "ed" * 32) -> dict:
    return {"address": AGG_WETH, "topics": [fb._T_SECONDARY_ROUND, hex(1720)],
            "blockNumber": hex(blk), "transactionHash": tx}


# ── BR19a ──────────────────────────────────────────────────────────────────────────
def test_cbeth_feed_is_the_morpho_market_feed():
    assert config.CHAINLINK_FEEDS["cbETH"] == "0xd7818272B9e248357d13057AAb0B417aF31E817d"
    # обычный прокси Chainlink: latestRoundData() есть, aggregator() есть
    assert "cbETH" not in config.CHAINLINK_LATEST_ANSWER_ONLY
    # фид не SVR — гейт применённой цены cbETH не держит
    assert "cbETH" not in config.SVR_AFFECTED_ASSETS


def test_non_svr_pending_leg_moves_without_global_flag(monkeypatch):
    monkeypatch.setattr("cache.price_cache.get_oracle_pending_price",
                        lambda a: {"cbETH": 2750.0, "WETH": 2970.0}.get(a))
    monkeypatch.setattr(mg, "_get_oracle_price", lambda a: {"cbETH": 2754.75, "WETH": 3000.0}.get(a))
    monkeypatch.setattr(mg, "_get_price", lambda a: None)
    assert abs(mg.preconf_price_ratio("cbETH", "USDC") - 2750.0 / 2754.75) < 1e-12
    # SVR-нога без общего флага не двигается (довод F1-b от 01.09 в силе)
    assert mg.preconf_price_ratio("WETH", "USDC") is None


# ── BR19b: лента → scheduler ─────────────────────────────────────────────────────────
def test_feed_polls_unlock_topic(monkeypatch):
    seen = {}

    def _fake_rpc(session, method, params):
        if method == "eth_getLogs":
            seen["topics"] = params[0]["topics"]
        return []
    monkeypatch.setattr(fb, "_rpc", _fake_rpc)
    monkeypatch.setattr(fb, "_check_own_tx", lambda s: None)
    fb._poll_once(None, {AGG_WETH: "WETH"})
    assert fb._T_SECONDARY_ROUND in seen["topics"][0]
    assert fb._T_SECONDARY_ROUND == sched._SECONDARY_ROUND      # тот же топик, что у scheduler


def test_preconf_unlock_closes_window_and_records_multiplier(capsys):
    _open_window()
    assert pc.svr_apply_pending("WETH") is not None
    fb._handle_secondary_round(_unlock_log(), {AGG_WETH: "WETH"})
    assert pc.svr_apply_pending("WETH") is None                 # гейт H2-1(a) открыт
    ts, blk, mult = pc.get_svr_unlock_landed("WETH", 12.0)
    assert blk == UNLOCK_BLK and abs(mult - 2970.0 / 3000.0) < 1e-12
    out = capsys.readouterr().out
    assert "unlock_preconf WETH" in out and "UNLOCK(preconf) WETH" in out
    # повтор того же лога (getLogs(pending) отдаёт несколько блоков) — не дублируется
    fb._handle_secondary_round(_unlock_log(), {AGG_WETH: "WETH"})
    assert capsys.readouterr().out.count("UNLOCK(preconf)") == 0


def test_unlock_after_window_closed_has_no_multiplier():
    """Разлок раунда, который уже применён (окно истекло), не должен двигать HF."""
    pc.set_apply_window("WETH", time.time() - 1.0, 2970.0, 7756)
    pc.set_applied_oracle_price("WETH", 2970.0)
    fb._handle_secondary_round(_unlock_log(), {AGG_WETH: "WETH"})
    assert pc.get_svr_unlock_landed("WETH", 12.0)[2] == 0.0
    assert mg.preconf_price_ratio("WETH", "USDC", UNLOCK_BLK - 1) is None


def test_flag_off_keeps_old_behaviour(monkeypatch):
    monkeypatch.setattr(config, "FLASHBLOCKS_SVR_UNLOCK", False, raising=False)
    _open_window()
    fb._handle_secondary_round(_unlock_log(), {AGG_WETH: "WETH"})
    assert pc.svr_apply_pending("WETH") is not None
    assert pc.get_svr_unlock_landed("WETH", 12.0) is None


# ── BR19b: ratio — без двойного счёта ────────────────────────────────────────────────
def test_unlock_ratio_only_for_state_older_than_unlock():
    pc.mark_svr_unlock_landed("WETH", UNLOCK_BLK, 0.99)
    assert abs(mg.preconf_price_ratio("WETH", "USDC", UNLOCK_BLK - 1) - 0.99) < 1e-12
    assert mg.preconf_price_ratio("WETH", "USDC", UNLOCK_BLK) is None   # разлок уже в состоянии
    assert mg.preconf_price_ratio("WETH", "USDC", 0) is None            # блок неизвестен
    # протух (окно гонки прошло) → не двигаем
    pc.mark_svr_unlock_landed("WETH", UNLOCK_BLK, 0.99, ts=time.time() - 60)
    assert mg.preconf_price_ratio("WETH", "USDC", UNLOCK_BLK - 1) is None


def test_tip_is_race_after_unlock_landed():
    rec = _record()
    now = time.time()
    pc.mark_svr_unlock("WETH", now, 27_000_000)                         # разлок из запечатанного блока
    assert mg._tip_mode(rec, now)[0] is False                           # раньше — «зависимая»
    pc.mark_svr_unlock_landed("WETH", UNLOCK_BLK, 0.99, ts=now)
    race, cap, label = mg._tip_mode(rec, now)
    assert race is True and cap is None and "флешблоке" in label


# ── BR19b: гейт целиком ───────────────────────────────────────────────────────────────
def _wire_confirm(monkeypatch, hf: float, block: int):
    monkeypatch.setattr(mg, "_get_confirm_fetchers",
                        lambda: [("latest", _MetaConfirm(hf=hf, block=block), None)])


def test_cbxrp_night_scenario_fires_after_preconf_unlock(adapter, monkeypatch, capsys):
    """13.10 00:51: окно открыто (apply через 9 с), latest = HF 1.0042 (цена старая).
    До разлока — держим; после разлока во флешблоке — стреляем по скорректированному HF."""
    _wire_confirm(monkeypatch, hf=1.0042, block=UNLOCK_BLK - 1)
    _open_window(round_price=2970.0, applied=3000.0)               # 0.99 × 1.0042 = 0.9942
    borrower = _addr(0x19B)
    _mrec.put(borrower, _record())
    assert _run(adapter, borrower) is False
    assert "SVR цена не применена" in capsys.readouterr().out

    fb._handle_secondary_round(_unlock_log(), {AGG_WETH: "WETH"})
    assert _run(adapter, borrower) is True
    out = capsys.readouterr().out
    assert "preconf_ratio" in out
    assert "[DRY_RUN] FIRE morpho" in out


def test_no_fire_when_confirm_state_already_has_unlock(adapter, monkeypatch, capsys):
    """Узел уже отдаёт блок разлока: HF 1.0042 — это ПОСЛЕ разлока, позиция здорова."""
    _wire_confirm(monkeypatch, hf=1.0042, block=UNLOCK_BLK)
    _open_window()
    fb._handle_secondary_round(_unlock_log(), {AGG_WETH: "WETH"})
    borrower = _addr(0x19C)
    _mrec.put(borrower, _record())
    assert _run(adapter, borrower) is False
    out = capsys.readouterr().out
    assert "preconf_ratio" not in out
    assert "[DRY_RUN] FIRE morpho" not in out


def test_atlas_targets_still_skipped_by_br16(adapter, monkeypatch, capsys):
    """Цели, которые взял сам Atlas (их Liquidate в той же ленте), — по-прежнему skip."""
    _wire_confirm(monkeypatch, hf=1.0042, block=UNLOCK_BLK - 1)
    _open_window()
    fb._handle_secondary_round(_unlock_log(), {AGG_WETH: "WETH"})
    borrower = _addr(0x19D)
    _mrec.put(borrower, _record())
    fb._record_preconf_liq(borrower, "morpho")
    assert _run(adapter, borrower) is False
    assert "preconf_liquidated" in capsys.readouterr().out
