"""
H2 — фиксы разбора 2026-09-15
(`docs/fixes/2026-09-15_PROLIV_CBDOGE_ORDERING_AHEAD_OF_ATLAS.md`).

Шесть файров, ноль успехов, $118.54 заявленной прибыли мимо. Причина не в скорости —
она была отличная (send 19–64 мс, total 101–253 мс), — а в том, ЧТО и КОГДА мы считали
основанием для выстрела.

Замеры, на которых стоят все четыре фикса (проверены ончейн, не по логу):

  • cbDOGE/USDC, market `0x73527ddd…`, оракул `0xA9D36600…`:
      AnswerUpdated на агрегаторе `0x243d5582…` — блок 51347148, ts 1789483643;
      цена оракула рынка сменилась РОВНО в блоке 51347154, ts 1789483655;
      `SecondaryRoundIdUpdated` в окне 51347148–51347156 — НИ ОДНОГО.
    → cutoff = 10 с, применение по ВРЕМЕНИ, Atlas в этом каскаде не участвовал.
      Мы выстрелили в 51347149 — за 5 блоков до того, как цена появилась.

  • Блок 51347154 (тот самый apply-блок), ликвидации Morpho Blue:
      tip 158.551360 gwei → idx    1 → премия $2 445.63
      tip   0.001880 gwei → idx   57 → премия   $126.17
      tip   0.001500 gwei → idx   87 → премия     $1.89
      tip   0.001000 gwei → idx 1588 → премия     $1.71
    → в ЧЕСТНОЙ гонке место внутри батча покупается ставкой, и наш кап 0.05 gwei
      ниже ставки победителя в 3 171 раз.

  • Блок 51346909, батч [180..207] (разлок ВНУТРИ tx Atlas):
      наша  0.050000 gwei → idx 180 (1-я в батче) → revert `position is healthy`
      Atlas 0.009666 gwei → idx 182 (3-я)         → разлок + 4 × Liquidate
    → в ЗАВИСИМОЙ гонке та же ставка ставит нас ВПЕРЁД разлока и убивает сделку.

  • Лог 15.09, 14:47:21-24, заёмщик `0x2289A5C8`: шесть эндпоинтов сказали «здорова»
    (hf_onchain=1.0009), `preconf3@pending` сказал «ликвидируема» — и цепочка confirm'а,
    возвращающаяся по первому решённому вердикту, выстрелила по одному узлу.

  • Heartbeat 15.09: `armed=8, recheck=24, fired=0, exp=6` — TTL armed-очереди (6 с)
    был короче cutoff'а (10 с), и кандидат протухал раньше, чем становился исполнимым.

Здесь проверяется каждый из четырёх фиксов:
  H2-1 — гейт применённой цены + preconf не авторитетен на SVR-паре;
  H2-2 — дедлайн armed-очереди перекрывает окно применения;
  H2-3 — ставка зависит от того, в какой гонке идёт файр;
  H2-4 — строка в `executions` появляется на ПЕРВОМ реверте, а не после ретраев.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from eth_account import Account

import config
from cache import morpho_record_cache as _mrec
from cache import price_cache as _pc
from cache.price_cache import update_price
import workers.morpho_gate as mg
from workers import morpho_armed as _armed

WETH = "0x4200000000000000000000000000000000000006"
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
ORACLE = "0x0000000000000000000000000000000000000A11"
IRM = "0x0000000000000000000000000000000000000B00"
CONTRACT = "0x605E42692Bf76DEDA59d02B3132cBef07dD6eb70"
LLTV_86 = 860000000000000000
ORACLE_PRICE_3000 = 3 * 10 ** 27

_OPERATOR = Account.from_key("0x" + "11" * 32)

GWEI = 10 ** 9
# Ставки из замера блока 51346909 — используются как есть, чтобы тест ломался вместе
# с реальностью, а не вместе с придуманными круглыми числами.
ATLAS_UNLOCK_TIP = 9_666_000        # 0.009666 gwei
OUR_TIP_THAT_KILLED_US = 50_000_000  # 0.050000 gwei = GAS_TIP_SOFT_CAP_WEI


def _addr(n: int) -> str:
    return "0x" + f"{n:040x}"


def _record() -> dict:
    return {
        "collateral_symbol": "WETH", "debt_symbol": "USDC",
        "collateral_decimals": 18, "loan_decimals": 6,
        "collateral_tokens": 1.0, "base_debt_tokens": 2600.0,
        "lltv": 0.86, "debt_usd": 2600.0, "liq_bonus": 0.13,
        "market_params": {"loanToken": USDC, "collateralToken": WETH,
                          "oracle": ORACLE, "irm": IRM, "lltv_wad": LLTV_86},
        "oracle_price": ORACLE_PRICE_3000, "collateral_raw": 10 ** 18,
        "borrow_raw": 2600 * 10 ** 6, "collateral_usd": 3000.0,
        "market_id": "d4a903dc6d" + "0" * 54,
    }


def _pos() -> SimpleNamespace:
    now = time.time()
    return SimpleNamespace(liq_price=3020.0, liq_price_updated_at=now,
                           onchain_hf=0.0, onchain_hf_at=0.0, debt_symbol="USDC")


class _Confirm:
    """Всегда «ликвидируема» на любом теге — чтобы тест проверял ИМЕННО гейт, а не confirm."""

    def __init__(self, hf: float = 0.996):
        self.hf, self.seen = hf, []

    def confirm_liquidatable(self, borrower, record, block_tag=None):
        self.seen.append(block_tag)
        state = {"oracle_price": ORACLE_PRICE_3000, "collateral_raw": 10 ** 18,
                 "borrow_raw": 2600 * 10 ** 6, "borrow_shares": 2600 * 10 ** 6, "hf": self.hf}
        return (self.hf < 1.0, ORACLE_PRICE_3000, state)


@pytest.fixture
def adapter():
    from core.adapters.morpho_adapter import MorphoAdapter
    return MorphoAdapter(contract_address=CONTRACT)


@pytest.fixture(autouse=True)
def _wire(monkeypatch):
    update_price("WETH", 3000.0)
    monkeypatch.setattr(config, "SNIPER_DRY_RUN", True, raising=False)
    monkeypatch.setattr(mg, "is_executing", lambda b: False)
    monkeypatch.setattr(mg, "try_claim", lambda b: True)
    monkeypatch.setattr(mg, "clear_execution", lambda b: None)
    monkeypatch.setattr(mg, "_get_cooldowns", lambda: {})
    monkeypatch.setattr(mg._op_pool, "allocate_nonce_for", lambda op: 0)
    monkeypatch.setattr(mg._op_pool, "reset_nonce_for", lambda op, n: None)
    monkeypatch.setattr(mg._op_pool, "get_balance_wei", lambda a: 10 ** 18)
    monkeypatch.setattr("cache.gas_cache.get_fire_gas_price_wei", lambda m: 100_000_000)
    monkeypatch.setattr(config, "SVR_AFFECTED_ASSETS", frozenset({"WETH"}), raising=False)
    _armed.reset()
    for sym in ("WETH", "USDC"):
        _pc.clear_apply_window(sym)
        _pc.mark_svr_unlock(sym, 0.0, 0)
    yield
    _armed.reset()
    for sym in ("WETH", "USDC"):
        _pc.clear_apply_window(sym)
        _pc.mark_svr_unlock(sym, 0.0, 0)
    for b in _mrec.all_borrowers():
        _mrec.remove(b)


def _run(adapter, borrower, **kw):
    return asyncio.run(mg.try_execute_morpho(
        adapter, borrower, _pos(), "WETH", "USDC", 3000.0, 0.99,
        time.time(), None, CONTRACT, 0.0, 0.0, operator=_OPERATOR, **kw,
    ))


# ── H2-1(a) — Gate 12s для Morpho ────────────────────────────────────────────────
def test_h2_open_apply_window_blocks_the_fire(adapter, monkeypatch, capsys):
    """Окно применения открыто (transmit приземлился, cutoff ещё идёт) → файра нет.

    Это блок 51347149 из разбора: цены, по которой мы стреляли, ончейн ещё не
    существовало, и она не появилась бы ещё 5 блоков."""
    monkeypatch.setattr(mg, "_get_confirm_fetchers",
                        lambda: [("preconf", _Confirm(), "pending"),
                                 ("sealed", _Confirm(), None)])
    borrower = _addr(0x0A01)
    _mrec.put(borrower, _record())
    _pc.set_apply_window("WETH", time.time() + 8.0, 2950.0, 12345)
    assert _run(adapter, borrower) is False
    out = capsys.readouterr().out
    assert "SVR цена не применена" in out
    assert "[DRY_RUN] FIRE morpho" not in out


def test_h2_blocked_candidate_is_armed_not_dropped(adapter, monkeypatch):
    """Кандидат не выбрасывается: apply_ts детерминирован, и очередь доводит его до
    честной гонки в apply-блоке. Выброшенный кандидат = $2 445.63, ушедшие 15.09."""
    monkeypatch.setattr(mg, "_get_confirm_fetchers",
                        lambda: [("preconf", _Confirm(), "pending")])
    borrower = _addr(0x0A02)
    _mrec.put(borrower, _record())
    _pc.set_apply_window("WETH", time.time() + 8.0, 2950.0, 12345)
    assert _run(adapter, borrower) is False
    assert _armed.count() == 1, "взведённого кандидата нет — он потерян навсегда"


def test_h2_armed_recheck_is_still_blocked_inside_the_window(adapter, monkeypatch):
    """`from_armed` НЕ обходит гейт: перепроверка каждые 400 мс не делает цену применённой."""
    monkeypatch.setattr(mg, "_get_confirm_fetchers",
                        lambda: [("preconf", _Confirm(), "pending")])
    borrower = _addr(0x0A03)
    _mrec.put(borrower, _record())
    _pc.set_apply_window("WETH", time.time() + 8.0, 2950.0, 12345)
    assert _run(adapter, borrower, from_armed=True) is False


def test_h2_elapsed_apply_window_lets_the_fire_through(adapter, monkeypatch, capsys):
    """apply_ts прошёл → цена применена → гейт молчит. Фикс не запирает дверь насовсем,
    он переносит выстрел на 10 секунд вперёд, в блок, где сделка исполнима."""
    monkeypatch.setattr(mg, "_get_confirm_fetchers",
                        lambda: [("preconf", _Confirm(), "pending"),
                                 ("sealed", _Confirm(), None)])
    borrower = _addr(0x0A04)
    _mrec.put(borrower, _record())
    _pc.set_apply_window("WETH", time.time() - 0.2, 2950.0, 12345)
    assert _run(adapter, borrower) is True
    assert "[DRY_RUN] FIRE morpho" in capsys.readouterr().out


def test_h2_debt_leg_window_also_blocks(adapter, monkeypatch):
    """Гейт смотрит ОБЕ ноги пары, а не только коллатеральную."""
    monkeypatch.setattr(config, "SVR_AFFECTED_ASSETS", frozenset({"USDC"}), raising=False)
    monkeypatch.setattr(mg, "_get_confirm_fetchers",
                        lambda: [("preconf", _Confirm(), "pending")])
    borrower = _addr(0x0A05)
    _mrec.put(borrower, _record())
    _pc.set_apply_window("USDC", time.time() + 5.0, 1.0, 7)
    assert _run(adapter, borrower) is False


def test_h2_non_svr_pair_is_untouched(adapter, monkeypatch, capsys):
    """Не-SVR фид гейт не трогает: появится на Base обычный агрегатор — он работает как
    работал. Список берётся из конфига именно ради этого."""
    monkeypatch.setattr(config, "SVR_AFFECTED_ASSETS", frozenset(), raising=False)
    monkeypatch.setattr(config, "DUAL_AGGREGATOR_ASSETS", frozenset(), raising=False)
    monkeypatch.setattr(mg, "_get_confirm_fetchers",
                        lambda: [("preconf", _Confirm(), "pending")])
    borrower = _addr(0x0A06)
    _mrec.put(borrower, _record())
    _pc.set_apply_window("WETH", time.time() + 8.0, 2950.0, 12345)
    assert _run(adapter, borrower) is True
    assert "[DRY_RUN] FIRE morpho" in capsys.readouterr().out


def test_h2_svr_apply_pending_helper_semantics():
    """`svr_apply_pending` возвращает окно ТОЛЬКО пока оно не открылось."""
    _pc.clear_apply_window("WETH")
    assert _pc.svr_apply_pending("WETH") is None, "окна нет → судить обычным путём"
    t = time.time()
    _pc.set_apply_window("WETH", t + 5.0, 2950.0, 1)
    assert _pc.svr_apply_pending("WETH", t) is not None
    assert _pc.svr_apply_pending("WETH", t + 5.1) is None, "apply_ts прошёл → не блокируем"
    _pc.clear_apply_window("WETH")


# ── H2-2 — дедлайн armed-очереди перекрывает окно применения ────────────────────
def test_h2_armed_base_ttl_outlives_the_cutoff():
    """🔴 TTL 6 с был короче cutoff'а 10 с — кандидат протухал за 4 с ДО исполнимости."""
    assert config.MORPHO_ARMED_TTL_SEC > config.SVR_DEFAULT_CUTOFF_SEC, (
        f"TTL {config.MORPHO_ARMED_TTL_SEC}s не переживает cutoff "
        f"{config.SVR_DEFAULT_CUTOFF_SEC}s — ровно баг 15.09 (armed=8, fired=0, exp=6)"
    )


def test_h2_armed_deadline_stretches_to_apply_ts():
    """Когда scheduler знает точный apply_ts, дедлайн тянется до него плюс grace."""
    _armed.reset()
    now = time.time()
    _pc.set_apply_window("WETH", now + 30.0, 2950.0, 1)   # заведомо дальше базового TTL
    try:
        assert _armed.arm(_addr(0x0B01), "WETH", _pos(), 0.99, now=now)
        entry = _armed.due(now=now)[0][1]
        assert entry["expires_at"] >= now + 30.0, "дедлайн не дотянут до apply_ts"
        assert entry["expires_at"] <= now + 30.0 + config.MORPHO_ARMED_APPLY_GRACE_SEC + 0.01, \
            "дедлайн растянут дальше apply_ts + grace — кандидат станет бессмертным"
    finally:
        _pc.clear_apply_window("WETH")
        _armed.reset()


def test_h2_armed_deadline_only_moves_forward():
    """Продление — только ВПЕРЁД: иначе появившееся близкое окно укоротило бы дедлайн."""
    _armed.reset()
    now = time.time()
    try:
        _armed.arm(_addr(0x0B02), "WETH", _pos(), 0.99, now=now)
        first = _armed.due(now=now)[0][1]["expires_at"]
        _pc.set_apply_window("WETH", now + 0.1, 2950.0, 1)   # окно ближе базового TTL
        _armed.arm(_addr(0x0B02), "WETH", _pos(), 0.99, now=now)
        assert _armed.due(now=now)[0][1]["expires_at"] >= first
    finally:
        _pc.clear_apply_window("WETH")
        _armed.reset()


def test_h2_armed_without_window_keeps_base_ttl():
    """Окна нет → поведение прежнее, базовый TTL."""
    _armed.reset()
    now = time.time()
    try:
        _armed.arm(_addr(0x0B03), "WETH", _pos(), 0.99, now=now)
        entry = _armed.due(now=now)[0][1]
        assert abs(entry["expires_at"] - (now + config.MORPHO_ARMED_TTL_SEC)) < 0.01
    finally:
        _armed.reset()


# ── H2-3 — ставка зависит от гонки ──────────────────────────────────────────────
def _tip(**kw) -> int:
    from cache.gas_cache import get_fire_tip_wei
    return get_fire_tip_wei(est_profit_usd=2445.63, gas_limit=232_332,
                            multiplier=1.0, **kw)


def test_h2_race_fire_is_not_capped(monkeypatch):
    """Честная гонка (apply по cutoff, чужой транзакции за ценой нет) → мягкий кап снят.

    С капом 0.05 gwei первым в блоке 51347154 стать было нельзя ни при какой прибыли:
    победитель отдал 158.55 gwei."""
    monkeypatch.setattr(config, "GAS_TIP_SOFT_CAP_WEI", OUR_TIP_THAT_KILLED_US, raising=False)
    monkeypatch.setattr(config, "GAS_TIP_RACE_UNCAPPED", True, raising=False)
    assert _tip(race=False) == OUR_TIP_THAT_KILLED_US, "кап по умолчанию должен работать"
    assert _tip(race=True) > OUR_TIP_THAT_KILLED_US, "в честной гонке кап обязан сниматься"


def test_h2_race_fire_still_respects_the_hard_cap(monkeypatch):
    """Снятие МЯГКОГО капа не снимает жёсткий: GAS_TIP_MAX_WEI остаётся на месте."""
    monkeypatch.setattr(config, "GAS_TIP_SOFT_CAP_WEI", OUR_TIP_THAT_KILLED_US, raising=False)
    monkeypatch.setattr(config, "GAS_TIP_MAX_WEI", 5 * GWEI, raising=False)
    assert _tip(race=True) == 5 * GWEI


def test_h2_race_uncapping_can_be_switched_off(monkeypatch):
    """Ручка отката одной env-переменной: GAS_TIP_RACE_UNCAPPED=0 → прежнее поведение."""
    monkeypatch.setattr(config, "GAS_TIP_SOFT_CAP_WEI", OUR_TIP_THAT_KILLED_US, raising=False)
    monkeypatch.setattr(config, "GAS_TIP_RACE_UNCAPPED", False, raising=False)
    assert _tip(race=True) == OUR_TIP_THAT_KILLED_US


def test_h2_dependent_fire_bids_below_the_unlock(monkeypatch):
    """Зависимый файр: ставка СТРОГО ниже ставки транзакции, оплатившей разлок.

    Блок 51346909: наши 0.05 gwei против 0.009666 gwei Atlas'а → idx 180 против 182,
    то есть ВПЕРЕДИ разлока → `position is healthy`."""
    monkeypatch.setattr(config, "GAS_TIP_SOFT_CAP_WEI", OUR_TIP_THAT_KILLED_US, raising=False)
    cap = int(ATLAS_UNLOCK_TIP * config.GAS_TIP_DEPENDENT_FRACTION)
    tip = _tip(race=False, tip_cap_wei=cap)
    assert tip < ATLAS_UNLOCK_TIP, "ставка не ниже разлока — мы снова встанем перед ним"
    assert tip == cap


def test_h2_dependent_cap_beats_the_tip_floor(monkeypatch):
    """Жёсткий потолок важнее пола: чужая ставка нам не подконтрольна и может быть ниже
    GAS_TIP_FLOOR_WEI. `max(floor, …)` не имеет права её перебить."""
    monkeypatch.setattr(config, "GAS_TIP_FLOOR_WEI", 2_000_000, raising=False)  # 0.002 gwei
    assert _tip(race=False, tip_cap_wei=500_000) == 500_000


def test_h2_balance_clamp_does_not_lift_the_dependent_cap(monkeypatch):
    """Подрезка под баланс оператора тоже не имеет права поднять ставку выше потолка —
    в ней есть свой `max(floor, …)`, и он бы это сделал."""
    from cache.gas_cache import clamp_fee_to_balance
    monkeypatch.setattr(config, "GAS_TIP_FLOOR_WEI", 2_000_000, raising=False)
    out = clamp_fee_to_balance({"maxFeePerGas": 10 ** 12, "maxPriorityFeePerGas": 400_000},
                               gas_limit=232_332, balance_wei=10 ** 16,
                               tip_cap_wei=400_000)
    assert out["maxPriorityFeePerGas"] <= 400_000


def test_h2_tip_mode_reads_dependency_from_the_unlock_stamp(monkeypatch):
    """`_tip_mode` — единственное место, где решается «в какой мы гонке»."""
    rec = _record()
    now = time.time()
    _pc.mark_svr_unlock("WETH", now - 0.3, ATLAS_UNLOCK_TIP)
    try:
        race, cap, why = mg._tip_mode(rec, now)
        assert race is False and cap is not None and cap < ATLAS_UNLOCK_TIP
        assert "dependent" in why
    finally:
        _pc.mark_svr_unlock("WETH", 0.0, 0)


def test_h2_tip_mode_dependency_expires(monkeypatch):
    """Разлок отъехал дальше окна одного блока → зависимости больше нет, гонка честная."""
    rec = _record()
    now = time.time()
    _pc.mark_svr_unlock("WETH", now - 60.0, ATLAS_UNLOCK_TIP)
    try:
        race, cap, why = mg._tip_mode(rec, now)
        assert race is True and cap is None and why == "race"
    finally:
        _pc.mark_svr_unlock("WETH", 0.0, 0)


def test_h2_tip_mode_unknown_unlock_tip_falls_back_to_floor():
    """Ставку разлока прочитать не удалось → берём пол, а не оптимистичный кап.
    Fail-closed здесь означает «встать позади», а не «рискнуть и встать впереди»."""
    rec = _record()
    now = time.time()
    _pc.mark_svr_unlock("WETH", now - 0.3, 0)
    try:
        race, cap, _ = mg._tip_mode(rec, now)
        assert race is False and cap == config.GAS_TIP_FLOOR_WEI
    finally:
        _pc.mark_svr_unlock("WETH", 0.0, 0)


def test_h2_hard_cap_outbids_the_measured_winner():
    """Жёсткий потолок обязан ПЕРЕКРЫВАТЬ наблюдаемого победителя, иначе снятие мягкого
    капа не доводит дела до конца. 15.09 победитель отдал 158.551360 gwei."""
    assert config.GAS_TIP_MAX_WEI > 158_551_360, (
        f"GAS_TIP_MAX_WEI {config.GAS_TIP_MAX_WEI / 1e9:.1f} gwei не перекрывает "
        f"измеренную ставку победителя 158.551360 gwei — крупный приз структурно наш не будет"
    )


def test_h2_big_prize_can_outbid_the_measured_winner(monkeypatch):
    """Сквозная проверка на реальных числах блока 51347154: приз $2 445.63, газ 232 332."""
    monkeypatch.setattr(config, "GAS_TIP_SOFT_CAP_WEI", OUR_TIP_THAT_KILLED_US, raising=False)
    monkeypatch.setattr(config, "GAS_TIP_RACE_UNCAPPED", True, raising=False)
    assert _tip(race=True) > 158_551_360


def test_h2_tip_signature_is_backward_compatible():
    """Старые вызовы без новых аргументов ведут себя ровно как раньше."""
    from cache.gas_cache import get_fire_tip_wei, get_fire_fee_params_wei
    assert get_fire_tip_wei(0.0, 0, 1.0) == config.GAS_TIP_FLOOR_WEI
    assert "maxPriorityFeePerGas" in get_fire_fee_params_wei(1.0, 10.0, 232_332, 10 ** 18)


# ── H2-4 — телеметрия: строка в `executions` на первом реверте ───────────────────
def _pending_tx():
    from services.receipt_collector import PendingTx
    return PendingTx(
        tx_hash="0x" + "ab" * 32, borrower=_addr(0x0C01),
        collateral_symbol="cbDOGE", debt_symbol="USDC",
        expected_profit=53.50, hf=0.9958, sent_at=time.time() - 1.0,
        raw_tx=b"", attempt_id=4242,
    )


def test_h2_first_revert_writes_an_executions_row(monkeypatch):
    """🔴 До фикса `insert_execution` жил ТОЛЬКО после исчерпания ретраев, и шесть файров
    15.09 не оставили в таблице ни строки — kill switch не знал, что мы стреляли."""
    import services.receipt_collector as rc
    rows: list = []
    monkeypatch.setattr(rc.db, "insert_execution", lambda d: rows.append(d) or 1)
    monkeypatch.setattr(rc.db, "update_execution_attempt_by_id", lambda *a, **k: None)
    monkeypatch.setattr(rc, "_maybe_detect_competitor", lambda *a, **k: None)

    rc._cold_finalize_revert_retry(
        _pending_tx(), "0x" + "ab" * 32, _addr(0x0C01), 232_332, 0.006, 0.03,
        51347149, 120.0, 300.0, time.time(), "not_liquidatable",
        "position is healthy", 0, None,
    )
    assert len(rows) == 1, "первый реверт по-прежнему не оставляет следа"
    assert rows[0]["revert_category"] == "not_liquidatable"
    assert rows[0]["success"] is False
    assert rows[0]["tx_hash"] == "0x" + "ab" * 32


def test_h2_competitor_keys_are_mapped_not_merged(monkeypatch):
    """Ключи форензики доменные (`liquidator`), колонки — `competitor_*`. Слепой merge
    положил бы ЧУЖОЙ tx_hash в нашу колонку."""
    import services.receipt_collector as rc
    rows: list = []
    monkeypatch.setattr(rc.db, "insert_execution", lambda d: rows.append(d) or 1)
    monkeypatch.setattr(rc.db, "update_execution_attempt_by_id", lambda *a, **k: None)
    monkeypatch.setattr(rc, "_maybe_detect_competitor", lambda *a, **k: {
        "liquidator": "0x759915f8", "tx_hash": "0x" + "ff" * 32,
        "block_diff": 5, "ahead_ms": 10_000.0,
    })
    rc._cold_finalize_revert_retry(
        _pending_tx(), "0x" + "ab" * 32, _addr(0x0C01), 232_332, 0.006, 0.03,
        51347149, 120.0, 300.0, time.time(), "not_liquidatable",
        "position is healthy", 0, None,
    )
    assert rows[0]["competitor_address"] == "0x759915f8"
    assert rows[0]["competitor_block_diff"] == 5
    assert rows[0]["tx_hash"] == "0x" + "ab" * 32, "в колонку нашей tx попала чужая"


def test_h2_receipt_timeout_row_carries_no_revert_category(monkeypatch):
    """Таймаут receipt'а = исход НЕИЗВЕСТЕН. Строка нужна (дыра в телеметрии), но
    непустая категория считалась бы ревертом в get_consecutive_reverts и двигала бы
    kill switch по нашему незнанию."""
    import services.receipt_collector as rc
    rows: list = []
    monkeypatch.setattr(rc.db, "insert_execution", lambda d: rows.append(d) or 1)
    monkeypatch.setattr(rc.db, "update_execution_attempt_by_id", lambda *a, **k: None)

    rc._cold_finalize_timeout(_pending_tx(), time.time())
    assert len(rows) == 1
    assert rows[0].get("revert_category") is None
    assert rows[0]["error"] == "receipt_timeout"
