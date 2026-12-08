"""
P1/P2 ревью исполнительного пайплайна (docs/fixes/2026-08-21_LE_BASE_EXECUTION_PIPELINE_REVIEW.md).

Закрывает три дефекта и одно расширение периметра:

  P1-1 (E5) телеметрия — `morpho_gate` пишет каждый скип в `liq_gate_skips` (с market_id и
       АВТОРИТЕТНЫМ ончейн-HF, а не только модельным), а чужие `Morpho.Liquidate` попадают в
       `missed_liquidations` с конкурентом, премией и причиной промаха. До этого таблицы были
       пустые: 0 строк гейта за 9 суток и 3 строки промахов, все от мёртвого Aave-пути.
  P1-2 (E4) базис триггера — модельный HF двигается по КУРСУ коллатераль/лоан от ончейн-якоря
       вместо деления двух USD-фидов (1524 ложных платных подтверждения на LST-рынках), цена
       проверяется НА ВОЗРАСТ ВЫБОРКИ (замершая на 47 минут цена cbXRP проходила как свежая),
       а DEX-spot поллер снят с единственного захардкоженного эндпоинта.
  P2        периметр — cbADA/cbDOGE/KTA (маршруты и цены проверены ончейн 2026-08-21),
       stkWELL/mBASIS сознательно НЕ добавлены: продать их атомарно нечем.
"""

from __future__ import annotations

import asyncio
import queue as _queue_mod
import time
from types import SimpleNamespace

import pytest
from eth_account import Account

import config
from cache import morpho_record_cache as _mrec
from cache.price_cache import update_price, get_price_sample_age_sec
import workers.morpho_gate as mg
import workers.sniper_gates as sg
from services.morpho_positions_fetcher import compute_live_hf_morpho

WETH = "0x4200000000000000000000000000000000000006"
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
CBBTC = "0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf"
ORACLE = "0x0000000000000000000000000000000000000A11"
IRM = "0x0000000000000000000000000000000000000B00"
CONTRACT = "0x605E42692Bf76DEDA59d02B3132cBef07dD6eb70"
LLTV_86 = 860000000000000000
ORACLE_PRICE_3000 = 3 * 10 ** 27
MARKET_ID = "ab" * 32

_OPERATOR = Account.from_key("0x" + "22" * 32)


def _addr(n: int) -> str:
    return "0x" + f"{n:040x}"


class _FakeConfirm:
    def __init__(self, verdict, price, state=None):
        self._v, self._p, self._s = verdict, price, state

    def confirm_liquidatable(self, borrower, record, block_tag=None):
        return (self._v, self._p, self._s)


def _record(*, base_debt_tokens: float = 2600.0, borrow_raw: int = 2600 * 10 ** 6) -> dict:
    return {
        "collateral_symbol": "WETH", "debt_symbol": "USDC",
        "collateral_decimals": 18, "loan_decimals": 6,
        "collateral_tokens": 1.0, "base_debt_tokens": base_debt_tokens,
        "lltv": 0.86, "debt_usd": 2600.0, "liq_bonus": 0.13,
        "market_id": MARKET_ID,
        "market_params": {"loanToken": USDC, "collateralToken": WETH,
                          "oracle": ORACLE, "irm": IRM, "lltv_wad": LLTV_86},
        "oracle_price": ORACLE_PRICE_3000, "collateral_raw": 10 ** 18,
        "borrow_raw": borrow_raw, "collateral_usd": 3000.0, "liq_price": 3020.0,
    }


def _pos() -> SimpleNamespace:
    now = time.time()
    return SimpleNamespace(liq_price=3020.0, liq_price_updated_at=now,
                           onchain_hf=0.0, onchain_hf_at=0.0)


def _drain_gate_skips() -> list:
    out = []
    while True:
        try:
            out.append(sg._gate_skip_queue.get_nowait())
        except _queue_mod.Empty:
            return out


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
    sg._gate_skip_throttle.clear()
    _drain_gate_skips()
    yield
    for b in _mrec.all_borrowers():
        _mrec.remove(b)
    _drain_gate_skips()


def _run(adapter, borrower, pos, hf=0.99):
    return asyncio.run(mg.try_execute_morpho(
        adapter, borrower, pos, "WETH", "USDC", 3000.0, hf,
        time.time(), None, CONTRACT, 0.0, 0.0, operator=_OPERATOR,
    ))


# ── P1-1a: гейт наконец пишет, почему промолчал ───────────────────────────────────
def test_confirm_skip_is_logged_with_market_id_and_onchain_hf(adapter, monkeypatch):
    """Ровно тот случай, который 1524 раза за 9 суток попадал только в journald: модель
    зовёт, ончейн отвечает «здорова». В строке должен быть market_id и ОНЧЕЙН-HF — без них
    нельзя отличить смещение базиса от реального промаха."""
    monkeypatch.setattr(mg, "_get_confirm_fetchers", lambda: [
        ("fake", _FakeConfirm(False, ORACLE_PRICE_3000, {"hf": 1.0052}), None)])
    borrower = _addr(0xf00d1)
    _mrec.put(borrower, _record())
    assert _run(adapter, borrower, _pos()) is False

    rows = _drain_gate_skips()
    assert len(rows) == 1
    row = rows[0]
    assert row["gate"] == "MORPHO_CONFIRM"
    assert row["skip_reason"] == "onchain_hf_ge_1"
    assert row["market_id"] == MARKET_ID
    assert row["onchain_hf"] == pytest.approx(1.0052)
    assert row["coll_symbol"] == "WETH" and row["debt_symbol"] == "USDC"
    assert row["path"] == "protocol_morpho"
    assert row["hf"] < 1.0                      # модельный HF, тот что позвал


def test_confirm_rpc_error_logged_separately(adapter, monkeypatch):
    """Fail-closed по RPC и «позиция здорова» — РАЗНЫЕ причины: первая означает, что мы
    ослепли, вторая — что стрелять было не по чему. Один reason на оба скрыл бы отказ RPC."""
    monkeypatch.setattr(mg, "_get_confirm_fetchers", lambda: [
        ("fake", _FakeConfirm(None, None, None), None)])
    borrower = _addr(0xf00d2)
    _mrec.put(borrower, _record())
    assert _run(adapter, borrower, _pos()) is False
    rows = _drain_gate_skips()
    assert [r["skip_reason"] for r in rows] == ["confirm_rpc_error"]
    assert rows[0]["onchain_hf"] is None


def test_no_swap_route_skip_is_logged(adapter, monkeypatch):
    monkeypatch.setattr(adapter, "has_swap_route", lambda c, l: False)
    borrower = _addr(0xf00d3)
    _mrec.put(borrower, _record())
    assert _run(adapter, borrower, _pos()) is False
    rows = _drain_gate_skips()
    assert [(r["gate"], r["skip_reason"]) for r in rows] == [("MORPHO_ROUTE", "no_swap_route")]


def test_morpho_log_window_is_wider_than_aave(adapter, monkeypatch):
    """Модельный HF Morpho смещён относительно оракула рынка, поэтому near-liq полоса Aave
    (1.008) выбросила бы ровно те строки, ради которых таблица и заводится."""
    assert sg._GATE_LOG_HF_MAX < mg._GATE_LOG_HF_MAX_MORPHO
    sg._log_gs("MORPHO_CONFIRM", "onchain_hf_ge_1", _addr(0xf00d4), "wstETH", "WETH",
               1.02, time.time(), hf_max=mg._GATE_LOG_HF_MAX_MORPHO, onchain_hf=0.998)
    assert len(_drain_gate_skips()) == 1
    sg._gate_skip_throttle.clear()
    sg._log_gs("GATE12_oracle", "oracle_not_ready", _addr(0xf00d4), "wstETH", "WETH",
               1.02, time.time())          # тот же HF по Aave-порогу — не пишется
    assert _drain_gate_skips() == []


def test_gate_skip_row_survives_db_insert_signature():
    """Строка гейта должна пережить реальный INSERT: столбцы market_id/onchain_hf добавлены
    и в CREATE TABLE (свежая установка), и в блок миграций (живая прод-БД)."""
    schema = (config.BASE_DIR / "db" / "schema.sql").read_text() if hasattr(config, "BASE_DIR") \
        else open("db/schema.sql").read()
    assert "market_id       TEXT" in schema
    assert "ALTER TABLE liq_gate_skips ADD COLUMN IF NOT EXISTS market_id" in schema
    assert "ALTER TABLE liq_gate_skips ADD COLUMN IF NOT EXISTS onchain_hf" in schema
    import inspect
    import db.database as db
    src = inspect.getsource(db.insert_liq_gate_skip)
    assert src.count("?") == 17 and 'data.get("market_id")' in src


# ── P1-1b: чужие ликвидации попадают в missed_liquidations ────────────────────────
def _liq_log(mid: str, caller: str, borrower: str, repaid_raw: int, block: int = 100):
    data = (repaid_raw.to_bytes(32, "big") + b"\x00" * 32 * 4)
    return {
        "topics": [b"\x00" * 32, bytes.fromhex(mid),
                   bytes.fromhex("00" * 12 + caller[2:]),
                   bytes.fromhex("00" * 12 + borrower[2:])],
        "data": data, "blockNumber": block,
    }


@pytest.fixture
def missed(monkeypatch):
    import services.morpho_discovery as md
    rows: list = []
    monkeypatch.setattr(md.db, "insert_missed_liquidation", lambda d: rows.append(d))
    monkeypatch.setattr(md, "get_cold_w3", lambda: object())
    monkeypatch.setattr(md, "_our_addresses", lambda: {_addr(0xbeef).lower()})
    md._missed_logged.clear()
    md._mid_params_any.clear()
    md._token_meta.clear()
    return md, rows


def test_competitor_liquidation_written_with_premium(missed, monkeypatch):
    md, rows = missed
    mid = "cd" * 32
    monkeypatch.setattr(md, "_market_params_any", lambda m, w3: {
        "loanToken": USDC, "collateralToken": WETH, "oracle": ORACLE, "irm": IRM,
        "lltv_wad": LLTV_86})
    n = md._record_missed_liquidations(
        [_liq_log(mid, _addr(0xc0ffee), _addr(0x1234), 1_000 * 10 ** 6)])
    assert n == 1 and len(rows) == 1
    row = rows[0]
    assert row["competitor"].lower() == _addr(0xc0ffee)
    assert row["collateral_symbol"] == "WETH" and row["debt_symbol"] == "USDC"
    assert row["debt_usd"] == pytest.approx(1000.0)
    # LIF = min(1.15, 1/(0.3·0.86+0.7)) → премия ≈ 4.4% от repaid, формула самого Morpho
    assert row["estimated_profit_usd"] == pytest.approx(1000.0 * (1 / (0.3 * 0.86 + 0.7) - 1), rel=1e-6)
    assert row["would_be_filtered"] == 0
    assert row["liq_block"] == 100


def test_our_own_fire_is_not_a_miss(missed, monkeypatch):
    """Ликвидация нашим же контрактом/оператором — это executions, а не промах. Иначе
    таблица промахов начнёт считать нашу собственную работу как упущенную."""
    md, rows = missed
    monkeypatch.setattr(md, "_market_params_any", lambda m, w3: {
        "loanToken": USDC, "collateralToken": WETH, "oracle": ORACLE, "irm": IRM,
        "lltv_wad": LLTV_86})
    assert md._record_missed_liquidations(
        [_liq_log("ef" * 32, _addr(0xbeef), _addr(0x1234), 10 ** 9)]) == 0
    assert rows == []


def test_non_whitelisted_collateral_is_recorded_as_filtered(missed, monkeypatch):
    """$1 667 премии за 9.6 суток ушли именно так. Строка должна ПОЯВИТЬСЯ (иначе размер
    упущенного рынка снова придётся мерить внешним скриптом) и назвать причину."""
    md, rows = missed
    exotic = _addr(0xdeadbeef)
    monkeypatch.setattr(md, "_market_params_any", lambda m, w3: {
        "loanToken": USDC, "collateralToken": exotic, "oracle": ORACLE, "irm": IRM,
        "lltv_wad": LLTV_86})
    monkeypatch.setattr(md, "_token_meta_for",
                        lambda a, w3: ("USDC", 6) if a == USDC else ("EXOTIC", 18))
    assert md._record_missed_liquidations(
        [_liq_log("11" * 32, _addr(0xc0ffee), _addr(0x1234), 5_000 * 10 ** 6)]) == 1
    assert rows[0]["would_be_filtered"] == 1
    assert rows[0]["filter_reason"] == "collateral_not_whitelisted"
    assert rows[0]["estimated_profit_usd"] > 0


def test_dust_liquidation_marked_below_min_debt(missed, monkeypatch):
    md, rows = missed
    monkeypatch.setattr(md, "_market_params_any", lambda m, w3: {
        "loanToken": USDC, "collateralToken": WETH, "oracle": ORACLE, "irm": IRM,
        "lltv_wad": LLTV_86})
    # 2026-08-28: порог опущен до MORPHO_MIN_DEBT_USD=$10 (режим верификации движка), и
    # захардкоженные $50 из «пыли» превратились в валидный шанс. Тест смотрит на ПОРОГ, а
    # не на число — иначе он проверяет константу, а не поведение.
    dust_usd = max(config.MORPHO_MIN_DEBT_USD / 2.0, 0.01)
    md._record_missed_liquidations(
        [_liq_log("22" * 32, _addr(0xc0ffee), _addr(0x1235), int(dust_usd * 10 ** 6))])
    assert rows[0]["filter_reason"] == "below_min_debt"


def test_same_liquidation_not_written_twice(missed, monkeypatch):
    md, rows = missed
    monkeypatch.setattr(md, "_market_params_any", lambda m, w3: {
        "loanToken": USDC, "collateralToken": WETH, "oracle": ORACLE, "irm": IRM,
        "lltv_wad": LLTV_86})
    log = _liq_log("33" * 32, _addr(0xc0ffee), _addr(0x1236), 10 ** 9)
    md._record_missed_liquidations([log])
    md._record_missed_liquidations([log])
    assert len(rows) == 1


# ── P1-2a: модельный HF по курсу, а не по двум USD-фидам ──────────────────────────
def _anchored(hf_onchain: float, p_coll: float, p_loan: float, **over) -> dict:
    """Запись с якорем: HF по оракулу РЫНКА + курс наших фидов на тот же момент."""
    rec = {
        "collateral_symbol": "wstETH", "debt_symbol": "WETH",
        "collateral_tokens": 1.0, "base_debt_tokens": 1.0, "lltv": 0.86,
        "hf_anchor": hf_onchain, "anchor_p_coll": p_coll, "anchor_p_loan": p_loan,
        "anchor_at": time.time(),
    }
    rec.update(over)
    return rec


def test_anchored_model_reproduces_onchain_hf_when_prices_stand():
    """Главный регресс E4: у 0x9558B339 ончейн-HF был 1.0052, а модель говорила 0.9766 —
    и звала на платный confirm. При неизменных ценах модель обязана вернуть ровно ончейн."""
    rec = _anchored(1.0052, 3700.0, 3000.0)
    prices = {"wstETH": 3700.0, "WETH": 3000.0}
    assert compute_live_hf_morpho(rec, prices.get) == pytest.approx(1.0052)
    # старая USD-форма на тех же данных: 1.0 × 3700 × 0.86 / 3000 = 1.0607 — другое число
    assert (1.0 * 3700.0 * 0.86) / 3000.0 != pytest.approx(1.0052)


def test_anchored_model_moves_with_the_ratio_not_with_usd():
    """Курс не изменился → HF не изменился, хотя оба USD-фида уехали на 10%. Именно эта
    инвариантность и отличает LST-рынок от рынка независимых активов."""
    rec = _anchored(1.0052, 3700.0, 3000.0)
    both_up = {"wstETH": 4070.0, "WETH": 3300.0}
    assert compute_live_hf_morpho(rec, both_up.get) == pytest.approx(1.0052, rel=1e-9)
    # а вот расхождение курса на 1% вниз обязано опустить HF на тот же 1%
    diverged = {"wstETH": 3663.0, "WETH": 3000.0}
    assert compute_live_hf_morpho(rec, diverged.get) == pytest.approx(1.0052 * 0.99, rel=1e-9)


def test_anchored_model_crosses_one_when_the_ratio_does():
    rec = _anchored(1.0052, 3700.0, 3000.0)
    assert compute_live_hf_morpho(rec, {"wstETH": 3700.0, "WETH": 3000.0}.get) > 1.0
    assert compute_live_hf_morpho(rec, {"wstETH": 3675.0, "WETH": 3000.0}.get) < 1.0


def test_model_falls_back_to_usd_basis_without_anchor():
    """Запись без якоря (старый кэш после рестарта, нулевая цена на момент чтения) должна
    считаться как раньше, а не отказываться считать вовсе."""
    rec = _anchored(0.0, 0.0, 0.0)
    hf = compute_live_hf_morpho(rec, {"wstETH": 3700.0, "WETH": 3000.0}.get)
    assert hf == pytest.approx((1.0 * 3700.0 * 0.86) / 3000.0)


def test_model_still_refuses_to_judge_without_prices():
    rec = _anchored(1.0052, 3700.0, 3000.0)
    assert compute_live_hf_morpho(rec, lambda s: None) is None
    assert compute_live_hf_morpho(rec, {"wstETH": None, "WETH": 3000.0}.get) is None


def test_fetcher_stamps_the_anchor_in_the_same_basis_the_gate_reads():
    """Якорь должен браться ТЕМ ЖЕ аксессором, что и живая цена (oracle-кэш → plain), иначе
    постоянный спред между кэшами модель примет за движение курса."""
    from services.morpho_positions_fetcher import anchor_price_usd
    from cache.price_cache import update_oracle_price
    sym = "ZZZANCHOR"          # свой символ: WETH в oracle-кэше глобален для всего прогона
    update_price(sym, 3000.0)
    update_oracle_price(sym, 3010.0)
    assert anchor_price_usd(sym) == pytest.approx(3010.0)     # oracle-кэш имеет приоритет
    assert mg._engine_price_fn(sym) == pytest.approx(3010.0)  # и гейт читает то же самое
    assert anchor_price_usd("USDC") == 1.0
    assert anchor_price_usd("NOSUCHSYMBOL") == 0.0            # нет цены → якоря не будет


# ── P1-2b: свежесть цены измеряется, а не подразумевается ─────────────────────────
def test_price_is_fresh_rejects_a_frozen_feed(adapter, monkeypatch):
    """cbXRP простоял 47 минут на одном значении ровно во время каскада и проходил гейт как
    свежий. Возраст считается по ВЫБОРКЕ: тихий Chainlink законно повторяет цену, мёртвый
    источник — не выбирается вовсе."""
    update_price("WETH", 3000.0)
    now = time.time()
    assert adapter.price_is_fresh("WETH", now) is True
    monkeypatch.setattr("cache.price_cache.get_price_sample_age_sec",
                        lambda s: adapter._PRICE_MAX_AGE_SEC + 1.0)
    assert adapter.price_is_fresh("WETH", now) is False


def test_dex_spot_symbols_get_a_tighter_freshness_budget(adapter, monkeypatch):
    """Свой поллер раз в 30с по одному пулу — 15-минутный бюджет Chainlink здесь означал бы
    30 подряд незамеченных отказов.

    2026-08-28: тест был написан на cbXRP, у которого теперь ЕСТЬ Chainlink-фид (P1), и
    бюджет ему полагается широкий. Тугой бюджет остаётся у символов, где DEX-спот —
    единственный источник (KTA/USDe: у их рынков нет Chainlink BASE_FEED_1)."""
    assert adapter._DEX_SPOT_MAX_AGE_SEC < adapter._PRICE_MAX_AGE_SEC
    spot_only = [s for s in config.DEX_SPOT_PRICE_FEEDS if s not in config.CHAINLINK_FEEDS]
    assert spot_only, "нет ни одного символа, живущего только на DEX-споте — тест устарел"
    sym = spot_only[0]
    update_price(sym, 1.02)
    now = time.time()
    assert adapter.price_is_fresh(sym, now) is True
    monkeypatch.setattr("cache.price_cache.get_price_sample_age_sec",
                        lambda s: adapter._DEX_SPOT_MAX_AGE_SEC + 1.0)
    assert adapter.price_is_fresh(sym, now) is False
    monkeypatch.setattr("cache.price_cache.get_price_sample_age_sec",
                        lambda s: adapter._DEX_SPOT_MAX_AGE_SEC - 1.0)
    assert adapter.price_is_fresh(sym, now) is True


def test_chainlink_backed_symbol_uses_the_chainlink_budget(adapter, monkeypatch):
    """P1 (2026-08-28): cbADA/cbDOGE/cbXRP/SOL получили НАСТОЯЩИЙ Chainlink-фид и при этом
    остались в DEX_SPOT_PRICE_FEEDS (спот стал фолбэком). Бюджет свежести обязан следовать
    за ОСНОВНЫМ источником — иначе 300-секундная каденция HTTP-поллинга Chainlink была бы
    «мёртвым источником» по тугому DEX-порогу 180с и блокировала бы файры."""
    sym = "cbADA"
    assert sym in config.CHAINLINK_FEEDS and sym in config.DEX_SPOT_PRICE_FEEDS
    update_price(sym, 0.20)
    now = time.time()
    monkeypatch.setattr("cache.price_cache.get_price_sample_age_sec",
                        lambda s: adapter._DEX_SPOT_MAX_AGE_SEC + 1.0)
    assert adapter.price_is_fresh(sym, now) is True
    monkeypatch.setattr("cache.price_cache.get_price_sample_age_sec",
                        lambda s: adapter._PRICE_MAX_AGE_SEC + 1.0)
    assert adapter.price_is_fresh(sym, now) is False


def test_sample_age_tracks_writes_not_changes():
    """Ключевое отличие от _oracle_updated_ts: повтор того же числа — это ЖИВОЙ источник."""
    update_price("cbXRP", 1.0)
    time.sleep(0.01)
    update_price("cbXRP", 1.0)                      # то же значение
    assert get_price_sample_age_sec("cbXRP") < 0.05
    assert get_price_sample_age_sec("NOSUCHSYMBOL") is None


def test_stablecoins_stay_fresh_forever(adapter):
    assert adapter.price_is_fresh("USDC", time.time()) is True


# ── P1-2c: DEX-spot поллер снят с одного захардкоженного эндпоинта ────────────────
def test_spot_pool_rotates_across_endpoints():
    from services import rpc_protocol_pool as pool
    if len(pool._SPOT_URL_CANDIDATES) < 2:
        pytest.skip("нужно ≥2 сконфигурированных эндпоинта")
    first = pool.get_spot_w3()
    second = pool.get_spot_w3(rotate=True)
    assert first is not second
    assert pool.spot_endpoint_name()


def test_spot_candidates_do_not_lead_with_the_demoted_endpoint():
    """base.org уже демотирован в самом пуле за 429 — вести им список поллера значило бы
    вернуть ту же зависимость, только под другим именем."""
    from services import rpc_protocol_pool as pool
    assert pool._SPOT_URL_CANDIDATES
    assert pool._SPOT_URL_CANDIDATES[0] != config.RPC_NATIVE


# ── P2: периметр ──────────────────────────────────────────────────────────────────
NEW_COLLATERAL = ("cbADA", "cbDOGE", "KTA")


@pytest.mark.parametrize("sym", NEW_COLLATERAL)
def test_new_collateral_has_an_executable_route(adapter, sym):
    assert adapter.has_swap_route(sym, "USDC") is True
    cands = config.swap_route_candidates(sym, "USDC")
    assert cands, f"{sym}: whitelist без маршрута = файр, который реверти́тся"
    for c in cands:
        assert c["liquidity_usd"] > 0 and 0 < c["fee_rate"] < 0.05


@pytest.mark.parametrize("sym", ("stkWELL", "mBASIS"))
def test_unsellable_collateral_stays_out(adapter, sym):
    """stkWELL: $8 ликвидности на все venue (стейкинг-обёртка, разстейк с кулдауном);
    mBASIS: RWA без пулов. Обоих видно в missed_liquidations — брать нечем."""
    assert sym not in {i["symbol"] for i in config.COLLATERAL_WHITELIST.values()}
    assert adapter.has_swap_route(sym, "USDC") is False


@pytest.mark.parametrize("sym", NEW_COLLATERAL)
def test_new_collateral_is_priced(sym):
    """У каждого нового коллатераля должен быть ХОТЬ ОДИН источник цены, а если это
    DEX-спот — его decimals обязаны совпадать с теми, что движок считает для токена.

    2026-08-28 (P1): у cbADA/cbDOGE Chainlink-фид появился (ADA/USD, DOGE/USD — те самые,
    которыми оценивает рынок Morpho), у KTA его нет (оракул рынка не Chainlink-совместим).
    Инвариант «символ обязан быть оценён» от этого не меняется, меняется только чем."""
    assert sym in config.CHAINLINK_FEEDS or sym in config.DEX_SPOT_PRICE_FEEDS
    feed = config.DEX_SPOT_PRICE_FEEDS.get(sym)
    if feed is None:
        return
    dec = {i["symbol"]: i["decimals"] for i in config.COLLATERAL_WHITELIST.values()}[sym]
    assert feed["asset_decimals"] == dec
    quote = feed.get("quote_symbol", "USDC")
    assert quote in config.STABLECOINS or quote in config.CHAINLINK_FEEDS


@pytest.mark.parametrize("sym", sorted(config.DEX_SPOT_PRICE_FEEDS))
def test_every_dex_spot_symbol_has_sanity_bounds(sym):
    """Единственный источник цены — один пул. Ошибка в decimals/порядке токенов даст число
    в 100× мимо, и оно всё ещё будет «> 0», то есть дефолтную проверку пройдёт."""
    from core.gates import price_sanity
    assert price_sanity.bounds_for(sym) is not None, f"{sym}: нет границ правдоподобия"


def test_dex_spot_price_converts_through_a_non_stable_quote():
    """Числа — реальные slot0().sqrtPriceX96, снятые с пулов 2026-08-21; ожидания сверены с
    независимой ценой dexpaprika в тот же день. Тест ловит перепутанный порядок токенов и
    неверные decimals — то есть ровно ту ошибку, которая тихо даёт «правдоподобное» число."""
    from workers.price_worker import _dex_spot_price_usd
    update_price("cbBTC", 76_631.0)
    update_price("WETH", 2_373.77)

    cbada = _dex_spot_price_usd(1323021823294699200000000000, True, 6, 8, "cbBTC")
    assert cbada == pytest.approx(0.2130, rel=0.02)      # dexpaprika: $0.21302

    cbdoge = _dex_spot_price_usd(133759938542043871237364752, False, 8, 18, "WETH")
    assert cbdoge == pytest.approx(0.0830, rel=0.02)     # dexpaprika: $0.08301

    kta = _dex_spot_price_usd(13748637414864727050958161227212, False, 18, 18, "WETH")
    assert kta == pytest.approx(0.0796, rel=0.03)        # dexpaprika: $0.07965


def test_slot0_is_read_without_binding_to_a_tuple_shape():
    """Пойман живой проверкой перед деплоем: у Uniswap V3 slot0 возвращает 7 значений, у
    Aerodrome SlipStream — 6 (нет feeProtocol). Декодирование SlipStream-пула ABI Uniswap
    падает на КАЖДОМ опросе, то есть цена cbADA/cbDOGE не приходила бы никогда, а в логе был
    бы только счётчик отказов. sqrtPriceX96 — первое слово в обоих."""
    from workers.price_worker import _slot0_sqrt_price_x96
    sqrt_ = 1323021823294699200000000000

    class _W3:
        def __init__(self, words):
            self._raw = sqrt_.to_bytes(32, "big") + b"\x00" * 32 * words
            self.eth = SimpleNamespace(call=lambda tx: self._raw)

    assert _slot0_sqrt_price_x96(_W3(6), _addr(1)) == sqrt_    # Uniswap V3 shape
    assert _slot0_sqrt_price_x96(_W3(5), _addr(1)) == sqrt_    # SlipStream shape
    short = SimpleNamespace(eth=SimpleNamespace(call=lambda tx: b"\x00" * 8))
    assert _slot0_sqrt_price_x96(short, _addr(1)) == 0


def test_dex_spot_price_is_zero_when_the_quote_is_not_warm(monkeypatch):
    """Половина цены — не цена: без USD-курса quote-токена в кэш не должно попасть ничего."""
    from workers import price_worker as pw
    monkeypatch.setattr(pw, "get_price", lambda s: None)
    assert pw._dex_spot_price_usd(1323021823294699200000000000, True, 6, 8, "cbBTC") == 0.0


def test_usdc_quoted_feeds_keep_their_old_semantics():
    """Три исходных фида квотированы в USDC и обязаны считаться как считались."""
    from workers.price_worker import _dex_spot_price_usd, _dex_spot_price_in_quote
    sqrt_ = 1323021823294699200000000000
    assert _dex_spot_price_usd(sqrt_, True, 6, 6) == pytest.approx(
        _dex_spot_price_in_quote(sqrt_, True, 6, 6))


@pytest.mark.parametrize("pair", [("cbADA", "cbBTC"), ("cbADA", "WETH"), ("cbDOGE", "WETH"),
                                  ("cbDOGE", "cbBTC"), ("KTA", "WETH")])
def test_new_aerodrome_legs_land_in_a_routable_mid(pair):
    """Выход ноги должен быть либо самим loan-токеном, либо иметь проверенный UniV3-хвост —
    иначе контракт исполнить её не сможет, как бы глубок ни был пул."""
    leg = config.AERODROME_LEGS[pair]
    assert leg["tick_spacing"] > 0 and leg["fee_ppm"] > 0 and leg["liquidity_usd"] > 0
    assert leg["pool"].startswith("0x") and len(leg["pool"]) == 42
    assert pair[1] in config._AERO_MID_CANDIDATES
    assert pair[1] == "USDC" or config.has_verified_swap_route(pair[1], "USDC")
