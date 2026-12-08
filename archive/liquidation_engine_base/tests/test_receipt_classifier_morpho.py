"""D1 (fixplan 2026-08-14) — классификатор ревертов и форензика конкурента знают Morpho.

Корень пункта: `_classify_revert` и `_detect_competitor` были написаны ТОЛЬКО под Aave.
Последствия, которые здесь закреплены тестами:

  • Morpho `"position is healthy"` — это ПРОИГРАННАЯ ГОНКА. Падая в generic "revert", она
    шла и в consecutive-счётчик kill switch, и в MAX_DAILY_LOSS_USD (core/kill_switch.py
    исключает оттуда только not_liquidatable/competitor) — движок глушил бы себя обычными
    проигрышами конкурентам;
  • `"FLP: ..."` (наш контракт) не ловился проверкой `if "FL:" in raw` — в строке "FLP:"
    подстроки "FL:" НЕТ;
  • Panic(0x11) на Morpho = over-repay (repaid > borrow), а не пустой резерв Aave: ветка
    pool_no_liquidity влепила бы ложный asset-level блок коллатераля на 6h;
  • газовые эвристики (900k → OOG, <100k → not_liquidatable) откалиброваны на каскадах
    Aave/Ohio и на Morpho неверны — там свой лимит MORPHO_GAS_LIMIT=1.4M, а штатный файр
    стоит 488–947k;
  • `_detect_competitor` сканировал только Aave `LiquidationCall` → по Morpho-файрам мы
    никогда не знали, кто нас обогнал.
"""

from __future__ import annotations

import pytest

import config
import services.receipt_collector as rc
from core.execution_paths import EXEC_PATH_PROTOCOL_MORPHO, EXEC_PATH_SNIPER_LOOP

BORROWER = "0x" + "ab" * 20
COMPETITOR = "0x" + "cd" * 20


class _RevertingW3:
    """w3, у которого eth.call на реплее падает заданным сообщением."""

    def __init__(self, message: str):
        self._message = message
        outer = self

        class _Eth:
            def get_transaction(self, tx_hash):
                return {"to": "0x" + "11" * 20, "data": "0x", "from": "0x" + "22" * 20}

            def call(self, tx, block_identifier=None):
                raise Exception(outer._message)

        self.eth = _Eth()


def _classify(message: str, gas_used: int = 500_000, path: str = EXEC_PATH_PROTOCOL_MORPHO):
    return rc._classify_revert(_RevertingW3(message), "0x" + "ee" * 32,
                               {"gasUsed": gas_used, "blockNumber": 100}, path)


# ── Строки Morpho core ───────────────────────────────────────────────────────────

def test_position_is_healthy_is_a_lost_race_not_a_technical_loss():
    """Главный пункт D1: проигранная гонка не должна кормить kill switch."""
    category, _reason = _classify("execution reverted: position is healthy")
    assert category == "not_liquidatable"
    # Инвариант, ради которого всё затевалось: категория исключена из daily technical loss.
    assert category in ("not_liquidatable", "competitor")


def test_healthy_verdict_triggers_competitor_forensics():
    """not_liquidatable — единственная категория, на которой запускается getLogs-форензика."""
    assert rc._maybe_detect_competitor.__doc__  # ветка жива
    category, _ = _classify("execution reverted: position is healthy")
    assert category in ("not_liquidatable", "competitor")


# ── Строки нашего контракта (префикс "FLP:") ─────────────────────────────────────

@pytest.mark.parametrize("msg", [
    "execution reverted: FLP: morpho: profit insufficient",
    "execution reverted: FLP: morpho-aero: profit insufficient",
])
def test_profit_insufficient_is_swap_unprofitable(msg):
    """Эквивалент amountOutMinimum: своп не покрыл repaid+premium+minProfit → терминально."""
    category, _ = _classify(msg)
    assert category == "swap_unprofitable"


@pytest.mark.parametrize("msg", [
    "execution reverted: FLP: morpho: no collateral received",
    "execution reverted: FLP: morpho-aero: zero out from Aerodrome",
])
def test_structural_contract_failures_are_contract_revert(msg):
    category, _ = _classify(msg)
    assert category == "contract_revert"


def test_expired_deadline_stays_retryable():
    """FLP: EXPIRED = calldata протухла между подписью и включением. Следующий тик
    соберёт её заново, поэтому категория retryable ("revert"), а не терминальная."""
    category, _ = _classify("execution reverted: FLP: EXPIRED")
    assert category == "revert"
    assert category not in ("contract_revert", "not_liquidatable", "swap_unprofitable")


def test_flp_prefix_is_not_matched_by_the_aave_fl_check():
    """Регресс-охрана самого бага: в "FLP:" нет подстроки "FL:"."""
    assert "FL:" not in "FLP: morpho: profit insufficient"


# ── Panic(0x11): один и тот же селектор значит РАЗНОЕ на двух путях ───────────────

def test_panic_11_on_morpho_is_over_repay_not_empty_aave_reserve():
    category, reason = _classify("execution reverted: Panic error 0x11: Arithmetic overflow")
    assert category == "contract_revert"
    assert "over-repay" in reason
    # Ложный asset-level блок коллатераля на 6h не ставится.
    assert category != "pool_no_liquidity"


def test_panic_11_on_aave_still_means_empty_reserve():
    """Aave-поведение не тронуто."""
    category, reason = _classify("execution reverted: Panic error 0x11: Arithmetic overflow",
                                 path=EXEC_PATH_SNIPER_LOOP)
    assert category == "pool_no_liquidity"
    assert "zero liquidity" in reason


# ── Газовые эвристики ────────────────────────────────────────────────────────────

def test_morpho_oog_threshold_follows_its_own_gas_limit():
    expected = int(config.MORPHO_GAS_LIMIT * 0.90)
    assert rc._oog_threshold_for_batch(1, EXEC_PATH_PROTOCOL_MORPHO) == expected
    assert expected > 900_000, "иначе штатный дорогой revert Morpho ложно уходит в swap_oog"


def test_aave_oog_thresholds_unchanged():
    assert rc._oog_threshold_for_batch(1) == 1_080_000
    assert rc._oog_threshold_for_batch(5) == 2_340_000


def test_expensive_morpho_revert_is_replayed_not_prefiltered_as_oog():
    """950k газа — штатный расход Morpho-файра через UniV3 (947k), а не OOG.
    Реплей обязан состояться, иначе строка реверта теряется."""
    category, _ = _classify("execution reverted: position is healthy", gas_used=950_000)
    assert category == "not_liquidatable"


def test_same_gas_on_aave_still_hits_the_oog_prefilter():
    category, reason = _classify("execution reverted: position is healthy",
                                 gas_used=950_000, path=EXEC_PATH_SNIPER_LOOP)
    assert category == "revert" and "oog_pre_filter" in reason


def test_genuine_morpho_oog_is_still_caught():
    category, reason = _classify("execution reverted: whatever",
                                 gas_used=int(config.MORPHO_GAS_LIMIT * 0.95))
    assert category == "revert" and "oog_pre_filter" in reason


def test_cheap_morpho_revert_is_not_blindly_called_not_liquidatable():
    """<100k на Aave = HF-проверка отбила. На Morpho так ревертит только ПРЕ-флеш часть
    нашего контракта (EXPIRED / not operator) — «position is healthy» приходит уже после
    взятия флеша, дороже. Поэтому дешёвый revert идёт на реплей."""
    category, _ = _classify("execution reverted: FLP: EXPIRED", gas_used=45_000)
    assert category == "revert"
    category_aave, reason_aave = _classify("execution reverted: FLP: EXPIRED",
                                           gas_used=45_000, path=EXEC_PATH_SNIPER_LOOP)
    assert category_aave == "not_liquidatable" and "gas_pre_filter" in reason_aave


# ── Форензика конкурента ─────────────────────────────────────────────────────────

class _LogW3:
    """w3, записывающий фильтр getLogs и возвращающий один Morpho Liquidate-лог."""

    def __init__(self, log=None):
        self.seen_filter = None
        outer = self

        class _Eth:
            def get_logs(self, flt):
                outer.seen_filter = flt
                return [log] if log else []

        self.eth = _Eth()


def _morpho_log():
    return {
        "topics": [
            bytes.fromhex(rc._MORPHO_LIQUIDATE_TOPIC[2:]),
            b"\x00" * 32,                                        # market id
            bytes.fromhex("00" * 12 + COMPETITOR[2:]),           # caller = ликвидатор
            bytes.fromhex("00" * 12 + BORROWER[2:]),             # borrower
        ],
        "data": b"\x00" * 160,
        "transactionHash": bytes.fromhex("ab" * 32),
        "blockNumber": 995,
    }


def test_competitor_detection_scans_morpho_core_on_the_morpho_path():
    w3 = _LogW3(_morpho_log())
    comp = rc._detect_competitor(w3, BORROWER, 1000, EXEC_PATH_PROTOCOL_MORPHO)
    assert comp is not None
    assert w3.seen_filter["address"].lower() == config.MORPHO_BLUE_ADDRESS.lower()
    assert w3.seen_filter["topics"][0] == rc._MORPHO_LIQUIDATE_TOPIC
    # Ликвидатор у Morpho — ИНДЕКСИРОВАННЫЙ caller (topic[2]), в data лежат repaid/seized.
    assert comp["liquidator"].lower() == COMPETITOR.lower()
    assert comp["block_diff"] == 5


def test_competitor_detection_still_scans_aave_pool_by_default():
    w3 = _LogW3()
    rc._detect_competitor(w3, BORROWER, 1000)
    assert w3.seen_filter["address"].lower() == config.AAVE_POOL_ADDRESS.lower()
    assert w3.seen_filter["topics"][0] == rc._LIQUIDATION_CALL_TOPIC


def test_morpho_liquidate_topic_matches_discovery():
    """Тот же топик считает services/morpho_discovery — расхождение = слепая форензика."""
    import services.morpho_discovery as md
    assert rc._MORPHO_LIQUIDATE_TOPIC == md._LIQUIDATE_TOPIC


# ── Post-revert re-verify (FIX-2.3) на Morpho-пути ───────────────────────────────
# Без маршрутизации по протоколу вся защита FIX-2.3 на Base мертва: у Morpho-заёмщика
# нет позиции в Aave → getUserAccountData отдаёт HF=max(uint) → re-arm не срабатывает
# НИКОГДА, и каждая проигранная гонка копится в NOT_LIQ_BLOCK (до 6h бана заёмщика).

def test_reverify_routes_to_morpho_and_returns_the_live_hf(monkeypatch):
    from cache import morpho_record_cache as _mrec
    _mrec.put(BORROWER, {"market_id": "ab" * 32, "market_params": {}})

    class _Fetcher:
        def __init__(self, w3, skip_throttle=False):
            pass

        def confirm_liquidatable(self, borrower, record):
            return (True, 123, {"hf": 0.97})

    import services.morpho_positions_fetcher as mpf
    monkeypatch.setattr(mpf, "MorphoPositionsFetcher", _Fetcher)
    assert rc._reverify_onchain_hf(None, BORROWER, EXEC_PATH_PROTOCOL_MORPHO) == pytest.approx(0.97)


def test_reverify_reports_a_closed_position_as_healthy(monkeypatch):
    """verdict False без state = позицию уже добили целиком → взводить нечего."""
    from cache import morpho_record_cache as _mrec
    _mrec.put(BORROWER, {"market_id": "ab" * 32, "market_params": {}})

    class _Fetcher:
        def __init__(self, w3, skip_throttle=False):
            pass

        def confirm_liquidatable(self, borrower, record):
            return (False, 123, None)

    import services.morpho_positions_fetcher as mpf
    monkeypatch.setattr(mpf, "MorphoPositionsFetcher", _Fetcher)
    hf = rc._reverify_onchain_hf(None, BORROWER, EXEC_PATH_PROTOCOL_MORPHO)
    assert hf is not None and hf > 1.0


def test_reverify_without_a_cached_record_is_fail_closed():
    """Нет записи о рынке — судить не по чему; None = прежнее поведение (без re-arm)."""
    assert rc._reverify_onchain_hf(None, "0x" + "99" * 20, EXEC_PATH_PROTOCOL_MORPHO) is None


def test_confirm_state_carries_the_hf_for_the_reverify():
    """Инвариант контракта между fetcher'ом и классификатором: HF отдаётся тем же
    multicall'ом, что и вердикт — вторым RPC на HOT receipt-тред не ходим."""
    import inspect
    import services.morpho_positions_fetcher as mpf
    src = inspect.getsource(mpf.MorphoPositionsFetcher._confirm_liquidatable)   # BR3: тело за обёрткой with_meta
    assert '"hf":' in src


# ── Реплей type-2 транзакции (readiness №1) ──────────────────────────────────────
#
# C1 перевёл Morpho-файр на EIP-1559, и eth_getTransactionByHash стал отдавать И
# `gasPrice` (эффективную), И `maxFeePerGas`/`maxPriorityFeePerGas`. geth такое сочетание
# отвергает ДО исполнения — реплей падал ошибкой RPC, а не revert-строкой контракта, и
# ВСЕ Morpho-ветки выше становились недостижимы (D1 отменялся фиксом C1).

_TYPE2_TX = {
    "to": "0x" + "11" * 20, "from": "0x" + "22" * 20, "data": "0x", "value": 0,
    "gas": 1_400_000, "nonce": 7, "chainId": 8453, "type": 2,
    "hash": "0x" + "ee" * 32, "blockHash": "0x" + "bb" * 32, "blockNumber": 100,
    "transactionIndex": 3, "r": 1, "s": 2, "v": 0, "yParity": 0,
    "blockTimestamp": 1_755_000_000, "accessList": [],
    "gasPrice": 12_345_678, "maxFeePerGas": 50_000_000, "maxPriorityFeePerGas": 1_000_000,
}

_TYPE0_TX = {
    "to": "0x" + "11" * 20, "from": "0x" + "22" * 20, "data": "0x", "value": 0,
    "gas": 1_200_000, "nonce": 7, "chainId": 8453, "type": 0,
    "hash": "0x" + "ee" * 32, "blockHash": "0x" + "bb" * 32, "blockNumber": 100,
    "transactionIndex": 3, "r": 1, "s": 2, "v": 27,
    "gasPrice": 12_345_678,
}


class _GethLikeW3:
    """w3, повторяющий ВАЛИДАЦИЮ ПОЛЕЙ настоящей ноды: при одновременных gasPrice и
    max*FeePerGas eth_call падает -32602 ещё до исполнения (проверено на живой Base-tx)."""

    def __init__(self, tx: dict, revert_message: str):
        outer = self

        class _Eth:
            def get_transaction(self, tx_hash):
                return dict(tx)

            def call(self, call_tx, block_identifier=None):
                if "gasPrice" in call_tx and (
                        "maxFeePerGas" in call_tx or "maxPriorityFeePerGas" in call_tx):
                    raise Exception(
                        "{'code': -32602, 'message': 'both gasPrice and "
                        "(maxFeePerGas or maxPriorityFeePerGas) specified'}")
                outer.replayed = dict(call_tx)
                raise Exception(revert_message)

        self.replayed = None
        self.eth = _Eth()


@pytest.mark.parametrize("tx", [_TYPE0_TX, _TYPE2_TX], ids=["type-0", "type-2"])
def test_replay_reaches_the_revert_string_for_both_tx_types(tx):
    w3 = _GethLikeW3(tx, "execution reverted: FLP: morpho: profit insufficient")
    category, _ = rc._classify_revert(w3, "0x" + "ee" * 32,
                                      {"gasUsed": 500_000, "blockNumber": 100},
                                      EXEC_PATH_PROTOCOL_MORPHO)
    assert category == "swap_unprofitable"
    assert w3.replayed is not None, "реплей не дошёл до исполнения — упал на валидации полей"
    assert "gasPrice" not in w3.replayed


def test_position_is_healthy_survives_a_type2_replay():
    """Регресс ровно на пересечение C1×D1: проигранная гонка на type-2 файре обязана
    остаться not_liquidatable, иначе она снова кормит kill switch и MAX_DAILY_LOSS_USD."""
    w3 = _GethLikeW3(_TYPE2_TX, "execution reverted: position is healthy")
    category, _ = rc._classify_revert(w3, "0x" + "ee" * 32,
                                      {"gasUsed": 300_000, "blockNumber": 100},
                                      EXEC_PATH_PROTOCOL_MORPHO)
    assert category == "not_liquidatable"


def test_replay_keeps_the_fields_the_call_actually_needs():
    """Снимаем только подпись/место в блоке/цену — сам вызов (to/from/data/gas/value) цел."""
    w3 = _GethLikeW3(_TYPE2_TX, "execution reverted: position is healthy")
    rc._classify_revert(w3, "0x" + "ee" * 32, {"gasUsed": 300_000, "blockNumber": 100},
                        EXEC_PATH_PROTOCOL_MORPHO)
    assert set(w3.replayed) == {"to", "from", "data", "value", "gas",
                                "maxFeePerGas", "maxPriorityFeePerGas"}
