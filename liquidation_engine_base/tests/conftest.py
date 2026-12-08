"""
Shared fixtures и helpers для всех sniper тестов.

Принцип: unit-тесты не трогают сеть, DB, не импортируют workers напрямую на уровне
модуля. Каждый тест явно патчит только то что ему нужно.
"""

import asyncio
import os
import sys
import time
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

# ── Обязательные env vars ДО любых импортов ──────────────────────────────────
# le-base RPC audit (2026-08-12): base.llamarpc.com is DEAD (Cloudflare 521, see
# docs/RPC_MAP_BASE.md §0/§5) — was a stale default from before that map existed, and
# silently made every network-marked test skip with "unreachable" instead of running
# against a live endpoint. base.lava.build matches the documented live RPC_WARM value
# (same as .env) and is confirmed reachable.
os.environ.setdefault("RPC_WARM", "https://base.lava.build")
os.environ.setdefault("PRIVATE_KEY", "0x" + "a" * 64)
os.environ.setdefault("CONTRACT_ADDRESS", "0x4bb56F8D05fF653c630838505BCB093f06be853d")
# PSW2 (06.11): автоперевод профита запускает scripts/owner_profit_sweep.py --go с настоящим .env — в тестах НИКОГДА
os.environ["SWEEP_ON_PROFIT"] = "0"
# GLS (09.11): старые тесты V6 считают газ по формуле без масштаба; новый масштаб — свои тесты (test_nfx_gls_2026_11_09)
os.environ.setdefault("V6_GAS_LIMIT_SCALE", "1.0")
# DSF (16.11): суточный стоп VT6 с худшим случаем цепочек в пуле — свои тесты (test_ls1_pour_review_2026_11_16);
# в старых тестах выкл. (иначе зависит от цепочек, оставленных соседними тестами в _vt_active)
os.environ.setdefault("V6_VT_EMPTY_WORST_GAS", "0")

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from cache.position_cache import Position


# ── Константы для тестов ──────────────────────────────────────────────────────
BORROWER    = "0x" + "1" * 40          # dummy borrower address
COLL_SYMBOL = "WETH"
DEBT_SYMBOL = "USDC"
LIQ_PRICE   = 1800.0                   # position liquidatable when WETH < 1800
ORACLE_PRICE = 1799.0                  # just below liq_price → should fire
CONTRACT_ADDR = "0x4bb56F8D05fF653c630838505BCB093f06be853d"

# Dummy account (deterministic, same key as PRIVATE_KEY env)
from eth_account import Account as _Account
ACCOUNT = _Account.from_key("0x" + "a" * 64)


# ── Position factory ──────────────────────────────────────────────────────────

def make_position(
    collateral_symbol: str = COLL_SYMBOL,
    debt_symbol: str = DEBT_SYMBOL,
    liq_price: float = LIQ_PRICE,
    debt_amount: float = 10_000.0,
    pre_profit: float = 50.0,
    pre_computed_at: float | None = None,
    liq_price_updated_at: float | None = None,
    pre_debt_price: float = 0.0,
    liq_bonus: float = 0.05,
    pre_calldata: bytes | None = b"\x00" * 64,
    debt_liq_price: float = 0.0,
    corr_ratio_liq: float = 0.0,
) -> Position:
    """Создать Position готовую к fire (проходит все default гейты).

    По умолчанию:
    - pre_profit = $50 (проходит min_profit)
    - pre_computed_at = now (не stale)
    - liq_price_updated_at = now (не stale)
    - liq_price = 1800 (ORACLE_PRICE=1799 < liq_price → liquidatable)
    """
    pos = Position(
        collateral_amount=5.0,
        debt_amount=debt_amount,
        liq_price=liq_price,
        collateral_symbol=collateral_symbol,
        debt_symbol=debt_symbol,
        liq_bonus=liq_bonus,
        debt_liq_price=debt_liq_price,
    )
    now = time.time()
    pos.pre_profit             = pre_profit
    pos.pre_computed_at        = now if pre_computed_at is None else pre_computed_at
    pos.liq_price_updated_at   = now if liq_price_updated_at is None else liq_price_updated_at
    pos.liq_price_breakdown_at = pos.liq_price_updated_at
    pos.pre_calldata           = pre_calldata
    pos.pre_debt_price         = pre_debt_price
    pos.debt_price_at_breakdown = pre_debt_price
    pos.corr_ratio_liq         = corr_ratio_liq
    pos.pre_trigger_price      = liq_price * 1.001
    return pos


@pytest.fixture
def pos():
    return make_position()


@pytest.fixture
def borrower():
    return BORROWER


# ── Mock presign cache ────────────────────────────────────────────────────────

class _FakePresignCache:
    """Возвращает dummy bytes как presigned TX — пропускает ECDSA signing."""
    def get(self, borrower, nonce, gas_price_wei):
        return b"\x02" + b"\x00" * 99  # EIP-1559 dummy

    def has_any(self, borrower):
        return True

    def evict_stale(self):
        return 0

    def get_age(self, borrower):
        return 0.0


FAKE_PRESIGN_CACHE = _FakePresignCache()


# ── Gates "all open" context manager ─────────────────────────────────────────

class _GatesMocked:
    """Context manager: патчит все внешние зависимости sniper_gates.

    Использование:
        with gates_open() as mocks:
            result = await _try_execute_aio(...)
            assert result is True
            assert mocks["_fire_async_coro"].called

    По умолчанию все гейты открыты (проходят). Каждый тест переопределяет
    только тот гейт который тестирует.
    """
    def __init__(
        self,
        oracle_price: float = ORACLE_PRICE,
        is_executing_val: bool = False,
        is_revert_blocked_val: bool = False,
        cooldowns: dict | None = None,
        pool_exhausted: dict | None = None,
        oracle_pending: bool = False,
        oracle_update_age_ms: float = 5000.0,
        ws_lead_ms: float | None = None,
        # FIX-SVR-APPLY: применённая AaveOracle-цена для Dual-фидов (WETH в тестах).
        # Дефолт = oracle_price (цена применена) — гейт svr_price_not_applied открыт.
        applied_price: float | None = None,
        # FIX-2.2 (доктрина «подтверждённый выстрел»): дефолт «все гейты открыты»
        # включает HTTP-подтверждённую oracle-цену ниже liq_price. Незасеянная
        # confirmed-цена (0.0) теперь БЛОКИРУЕТ fire (oracle_price_unconfirmed).
        last_http_confirmed_price: float = ORACLE_PRICE,
        claim_result: bool = True,
        nonce: int = 42,
        dry_run: bool = True,
    ):
        self._patches_kwargs = dict(
            oracle_price=oracle_price,
            is_executing_val=is_executing_val,
            is_revert_blocked_val=is_revert_blocked_val,
            cooldowns=cooldowns or {},
            pool_exhausted=pool_exhausted or {},
            oracle_pending=oracle_pending,
            oracle_update_age_ms=oracle_update_age_ms,
            ws_lead_ms=ws_lead_ms,
            applied_price=applied_price if applied_price is not None else oracle_price,
            last_http_confirmed_price=last_http_confirmed_price,
            claim_result=claim_result,
            nonce=nonce,
            dry_run=dry_run,
        )
        self._stack = None
        self.mocks = {}

    def __enter__(self):
        kw = self._patches_kwargs
        fire_coro_m = AsyncMock(return_value=None)

        self._stack = ExitStack()
        ns = "workers.sniper_gates"

        self.mocks = {
            "is_executing":     self._stack.enter_context(patch(f"{ns}.is_executing",     side_effect=lambda b: kw["is_executing_val"])),
            "is_revert_blocked": self._stack.enter_context(patch(f"{ns}.is_contract_revert_blocked", side_effect=lambda b: kw["is_revert_blocked_val"])),
            "_get_cooldowns":   self._stack.enter_context(patch(f"{ns}._get_cooldowns",   return_value=kw["cooldowns"])),
            "_get_pool_exhausted": self._stack.enter_context(patch(f"{ns}._get_asset_pool_exhausted", return_value=kw["pool_exhausted"])),
            "get_oracle_price": self._stack.enter_context(patch(f"{ns}.get_oracle_price", side_effect=lambda s: kw["oracle_price"])),
            "get_price":        self._stack.enter_context(patch(f"{ns}.get_price",        side_effect=lambda s: kw["oracle_price"])),
            "is_oracle_pending": self._stack.enter_context(patch(f"{ns}.is_oracle_pending", side_effect=lambda s: kw["oracle_pending"])),
            "get_oracle_update_age_ms": self._stack.enter_context(patch(f"{ns}.get_oracle_update_age_ms", side_effect=lambda s: kw["oracle_update_age_ms"])),
            "get_ws_lead_ms":   self._stack.enter_context(patch(f"{ns}.get_ws_lead_ms",  side_effect=lambda s: kw["ws_lead_ms"])),
            # FIX-SVR-APPLY: applied-цена детерминирована, фоновый fetch — no-op.
            "_get_applied_price": self._stack.enter_context(patch(f"{ns}._get_applied_price", side_effect=lambda s: kw["applied_price"])),
            "_submit_applied_price_check_aio": self._stack.enter_context(patch(f"{ns}._submit_applied_price_check_aio", side_effect=lambda s: None)),
            "get_last_http_confirmed_oracle_price": self._stack.enter_context(patch(f"{ns}.get_last_http_confirmed_oracle_price", side_effect=lambda s: kw["last_http_confirmed_price"])),
            "try_claim":        self._stack.enter_context(patch(f"{ns}.try_claim",        side_effect=lambda b: kw["claim_result"])),
            "allocate_nonce":   self._stack.enter_context(patch(f"{ns}.allocate_nonce",   side_effect=lambda n: kw["nonce"])),
            "_presign_cache":   self._stack.enter_context(patch(f"{ns}._presign_cache",   FAKE_PRESIGN_CACHE)),
            "_fire_async_coro": self._stack.enter_context(patch(f"{ns}._fire_async_coro", fire_coro_m)),
            # Config gates
            "avail_gate":       self._stack.enter_context(patch.object(__import__("config"), "AVAILABILITY_GATE_ENABLED", False)),
            "dust_gate":        self._stack.enter_context(patch.object(__import__("config"), "DUST_FILTER_ENABLED", False)),
            "exec_simplified":  self._stack.enter_context(patch.object(__import__("config"), "EXECUTION_PATHS_SIMPLIFIED", True)),
            "dry_run":          self._stack.enter_context(patch.object(__import__("config"), "SNIPER_DRY_RUN", kw["dry_run"])),
        }
        return self.mocks

    def __exit__(self, *args):
        self._stack.close()


def gates_open(**kwargs) -> _GatesMocked:
    """Convenience factory для _GatesMocked."""
    return _GatesMocked(**kwargs)


# ── Skip counts reset ─────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def reset_skip_counts():
    """Автоматически сбрасывает _skip_counts перед каждым тестом."""
    import importlib
    try:
        import workers.sniper_gates as sg
        sg._skip_counts.clear()
        sg._debt_no_liq_warned.clear()
    except Exception:
        pass
    yield
    try:
        sg._skip_counts.clear()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _mw_taken_reset():
    """MTK (04.11): метки чужих взятий Moonwell и кулдауны пула чтения — на тест (глобальные модуля)."""
    from workers import moonwell_shot as _s
    _s._taken.clear()
    try:
        from workers import sniper_oracle as _so
        _so._read_url_slow_until.clear()
    except Exception:
        pass
    yield
    _s._taken.clear()


# ── asyncio helper ────────────────────────────────────────────────────────────

def run(coro):
    """Запустить async coroutine в новом event loop (без pytest-asyncio)."""
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _pre_denim(monkeypatch):
    """С4c (31.10): тесты старого пути (флешблоки, preconf, «зависимая» ставка) живут до метки Denim и после
    05.11 по стенным часам. Тесты Denim ставят метку сами (их фикстуры идут позже)."""
    import config as _cfg
    monkeypatch.setattr(_cfg, "DENIM_ACTIVATION_TS", 4_000_000_000, raising=False)
    monkeypatch.setattr(_cfg, "CL_AGGR_WARM_FILE", "", raising=False)    # С4d: не писать data/ репозитория
    from services import base_time as _bt
    _bt.reset()                                                           # С4d: состояние Denim — на тест


@pytest.fixture(autouse=True)
def _warm_start_tmp_dir(tmp_path, monkeypatch):
    """WS (15.10): снимки тёплого старта в тестах — только во временный каталог, не в data/ репозитория."""
    import config as _cfg
    monkeypatch.setattr(_cfg, "MORPHO_WARM_START_DIR", str(tmp_path / "ws"), raising=False)


@pytest.fixture(autouse=True)
def _ofs_unknown_feeds_legacy(monkeypatch):
    """OFS (09.11): старые тесты перебора строят рынки без фидов оракула в кэше — для них прежнее поведение
    (неизвестный оракул читает фид раунда). Новое (fail-closed) — в test_review_fixes_2026_11_09."""
    import config
    from workers import svr_shot
    monkeypatch.setattr(config, "SVR_SHOT_UNKNOWN_FEEDS_SKIP", False, raising=False)
    monkeypatch.setattr(svr_shot, "_feeds_loaded", [True])          # снимок с диска в тестах не читаем
    monkeypatch.setattr(svr_shot, "_save_feeds_snapshot", lambda force=False: None)


@pytest.fixture(autouse=True)
def _vt_tip_snap_off(monkeypatch):
    """SNAP (14.11): старые тесты цепочки сверяют ставки до wei — для них без подъёма к круглому шагу.
    Новое поведение — в test_v6_route_race_2026_11_14 (ставит долю сам)."""
    import config as _cfg
    monkeypatch.setattr(_cfg, "V6_VT_TIP_SNAP_PCT", 0.0, raising=False)
