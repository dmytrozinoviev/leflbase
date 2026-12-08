"""Тесты BUG-CORR-REVERSE (2026-06-11): false positive fires WETH/wstETH и weETH/WETH.

FIX-1 (FIX-REVERSE-ONCHAIN, sniper_gates.py): debt-side on-chain guard для reverse
    корреляционных пар (coll=WETH/WBTC, debt=LST). _get_onchain_ratio("WETH") = None,
    поэтому используем инвертированный ratio долга: (1/stEthPerToken)/corr_ratio_liq = HF.
FIX-2 (FIX-CORR-RATIO-INVARIANT, price_worker.py): corr_ratio_liq из on-chain ratio
    и onchain_hf вместо stale liq_price / live anchor — WETH-инвариантно.

Док: docs/fixes/2026-06-11_BUG_CORR_REVERSE_FALSE_POSITIVE.md
"""
import os
import sys
import time
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(__file__))
from conftest import (
    make_position, gates_open, run,
    BORROWER, ACCOUNT, CONTRACT_ADDR,
)


# ── FIX-1: debt-side on-chain guard для reverse пар ──────────────────────────

class TestReverseOnchainGuard:
    """WETH/wstETH: _get_onchain_ratio("WETH")=None → старый guard молчал.

    Новый guard: (1/stEthPerToken) / corr_ratio_liq = HF_onchain →
    блокирует при HF >= 1.0, пропускает genuine liquidation (HF < 1.0).
    """

    def _run_reverse(self, pos, prices: dict, onchain: dict):
        from workers.sniper_gates import _try_execute_aio

        async def _inner():
            # ws_lead=0.0 → HTTP confirmed → проходим corr_ws_prefire_block
            with gates_open(ws_lead_ms=0.0) as mocks:
                mocks["get_oracle_price"].side_effect = lambda s: prices.get(s)
                mocks["get_price"].side_effect = lambda s: prices.get(s)
                mocks["get_last_http_confirmed_oracle_price"].side_effect = \
                    lambda s: prices.get(s) or 0.0
                with patch("workers.sniper_gates._get_onchain_ratio",
                           side_effect=lambda s: onchain.get(s)):
                    return await _try_execute_aio(
                        BORROWER, pos, "WETH", "wstETH",
                        prices["WETH"], 0.999, time.time(),
                        ACCOUNT, CONTRACT_ADDR, 0.0,
                    )
        return run(_inner())

    def test_blocked_when_onchain_hf_above_1(self):
        """Сценарий бага: on-chain HF=1.004, Chainlink wstETH отстаёт от
        stEthPerToken → наш ratio_hf < 1.0 → раньше TX → ревёрт.
        Теперь debt-side guard блокирует: (1/1.195)/corr_ratio_liq = 1.004 >= 1.0."""
        from workers import sniper_gates as sg
        now = time.time()
        crl = 1.0 / (1.195 * 1.004)  # ≈ 0.8335 (HF_onchain=1.004)
        pos = make_position(
            collateral_symbol="WETH", debt_symbol="wstETH",
            liq_price=3000.0, corr_ratio_liq=crl,
        )
        # oracle ratio занижен (Chainlink lag) → _ratio_hf = 0.992 < 1.0,
        # ниже CORR_BORDERLINE_RATIO_MIN (0.995) → borderline-ветка не мешает.
        oracle_ratio = 0.992 * crl
        prices = {"WETH": 3000.0, "wstETH": 3000.0 / oracle_ratio}
        onchain = {"WETH": None, "wstETH": (1.195, now)}  # stEthPerToken
        assert self._run_reverse(pos, prices, onchain) is False
        assert sg._skip_counts.get("corr_onchain_not_liq_reverse", 0) >= 1, \
            "FIX-1: reverse-пара с on-chain HF>=1.0 должна блокироваться debt-side guard"

    def test_fires_on_genuine_liquidation(self):
        """Genuine liquidation: stEthPerToken вырос, HF_onchain=0.998 < 1.0 →
        (1/1.196)/corr_ratio_liq = 0.998 < 1.0 → reverse guard не блокирует.
        FIX-CORR-DEEP-VERIFY (2026-06-12): deep corr-fire требует независимого
        on-chain HF; задаём свежий onchain_hf=0.998<1.0 (Aave подтвердил) → fire."""
        from workers import sniper_gates as sg
        now = time.time()
        crl = 1.0 / (1.196 * 0.998)  # HF_onchain=0.998
        pos = make_position(
            collateral_symbol="WETH", debt_symbol="wstETH",
            liq_price=3000.0, corr_ratio_liq=crl,
        )
        pos.onchain_hf = 0.998          # свежее Aave-подтверждение HF<1
        pos.onchain_hf_at = now
        oracle_ratio = 0.992 * crl
        prices = {"WETH": 3000.0, "wstETH": 3000.0 / oracle_ratio}
        onchain = {"WETH": None, "wstETH": (1.196, now)}
        assert self._run_reverse(pos, prices, onchain) is True, \
            "FIX-1: genuine liquidation (HF<1.0) не должна блокироваться"
        assert sg._skip_counts.get("corr_onchain_not_liq_reverse", 0) == 0

    def test_no_onchain_data_guard_inert(self):
        """Нет on-chain ratio ни для coll, ни для debt → reverse guard молчит
        (corr_onchain_not_liq_reverse НЕ срабатывает — что и проверяем).

        FIX-REVERSE-GUARD-BYPASS (2026-06-25): но без единого on-chain guard'а
        свежий onchain_hf<1 больше НЕ даёт fire — оба защитных слоя молчат →
        deep-verify обязателен (corr_deep_unverified). Кейс cache_drift 06-25:
        _on_r=None + _on_r_d=None + stale onchain_hf → был фантомный выстрел."""
        from workers import sniper_gates as sg
        now = time.time()
        crl = 1.0 / (1.196 * 0.998)
        pos = make_position(
            collateral_symbol="WETH", debt_symbol="wstETH",
            liq_price=3000.0, corr_ratio_liq=crl,
        )
        pos.onchain_hf = 0.998
        pos.onchain_hf_at = now
        oracle_ratio = 0.992 * crl
        prices = {"WETH": 3000.0, "wstETH": 3000.0 / oracle_ratio}
        onchain = {"WETH": None, "wstETH": None}
        sg._corr_borderline_hf_cache.pop(BORROWER, None)
        with patch("workers.sniper_gates._submit_corr_borderline_check_aio",
                   return_value=None):
            assert self._run_reverse(pos, prices, onchain) is False
        assert sg._skip_counts.get("corr_onchain_not_liq_reverse", 0) == 0
        assert sg._skip_counts.get("corr_deep_unverified", 0) >= 1

    def test_deep_reverse_without_onchain_hf_requires_verify(self):
        """FIX-CORR-DEEP-VERIFY: reverse deep-fire БЕЗ свежего onchain_hf и без
        ratio-данных → блок до getUserAccountData (corr_deep_unverified) —
        закрывает зазор 03:44 (ratio-подтверждение наследует ошибку corr_ratio_liq)."""
        from workers import sniper_gates as sg
        now = time.time()
        crl = 1.0 / (1.196 * 0.998)
        pos = make_position(
            collateral_symbol="WETH", debt_symbol="wstETH",
            liq_price=3000.0, corr_ratio_liq=crl,
        )
        # onchain_hf НЕ задан (stale) — независимого подтверждения нет
        oracle_ratio = 0.992 * crl
        prices = {"WETH": 3000.0, "wstETH": 3000.0 / oracle_ratio}
        onchain = {"WETH": None, "wstETH": None}
        with patch("workers.sniper_gates._submit_corr_borderline_check_aio", return_value=None):
            assert self._run_reverse(pos, prices, onchain) is False
        assert sg._skip_counts.get("corr_deep_unverified", 0) >= 1


# ── FIX-2: ratio-invariant corr_ratio_liq ─────────────────────────────────────

class TestCorrRatioInvariant:
    """weETH/WETH: _update_corr_ratio_liq_watchlist на тике WETH писал
    stale_liq_price / new_anchor → inflated corr_ratio_liq → false fire.

    Теперь при свежем onchain_hf (<30s): corr_ratio_liq = LST_ETH_onchain / HF_onchain
    — не зависит от WETH/USD."""

    def _run_update(self, pos, weth_price: float, weeth_ratio: tuple | None):
        import workers.price_worker as pw
        ratios = {"weETH": weeth_ratio} if weeth_ratio else {}
        with patch("cache.watchlist_cache.get_positions",
                   side_effect=lambda sym: {BORROWER: pos} if sym == "weETH" else {}), \
             patch("cache.price_cache.get_oracle_price",
                   side_effect=lambda s: weth_price if s == "WETH" else None), \
             patch.dict(pw._onchain_ratios, ratios, clear=True):
            pw._update_corr_ratio_liq_watchlist("WETH")

    def _make_weeth_pos(self, hf_onchain: float = 1.002, hf_age: float = 5.0):
        pos = make_position(
            collateral_symbol="weETH", debt_symbol="WETH",
            liq_price=3173.65, corr_ratio_liq=0.0,
        )
        now = time.time()
        pos.onchain_hf = hf_onchain
        pos.onchain_hf_at = now - hf_age
        return pos

    def test_uses_onchain_ratio_when_hf_fresh(self):
        """t0 (док): weETH_ETH=1.058, HF=1.002 → corr_ratio_liq = 1.058/1.002."""
        pos = self._make_weeth_pos(hf_onchain=1.002, hf_age=5.0)
        self._run_update(pos, weth_price=3000.0, weeth_ratio=(1.058, time.time()))
        assert abs(pos.corr_ratio_liq - 1.058 / 1.002) < 0.0001

    def test_weth_invariant_on_drop(self):
        """t1 (док): WETH падает −0.3%, weETH_ETH и onchain_hf не менялись →
        corr_ratio_liq НЕ меняется (раньше: inflated на величину падения)."""
        pos = self._make_weeth_pos(hf_onchain=1.002, hf_age=5.0)
        self._run_update(pos, weth_price=3000.0, weeth_ratio=(1.058, time.time()))
        v_t0 = pos.corr_ratio_liq
        self._run_update(pos, weth_price=2991.0, weeth_ratio=(1.058, time.time()))
        assert abs(pos.corr_ratio_liq - v_t0) < 0.0001, \
            "FIX-2: corr_ratio_liq должен быть WETH-инвариантным"
        # _ratio_hf с новыми ценами: (1.058*2991/2991) / (1.058/1.002) = 1.002 > 1.0
        ratio_hf = 1.058 / pos.corr_ratio_liq
        assert ratio_hf > 1.0, "после фикса _ratio_hf = HF_real → гейт блокирует"

    def test_fallback_when_onchain_hf_stale(self):
        """onchain_hf старше 30s → старая формула liq_price / anchor_p."""
        pos = self._make_weeth_pos(hf_onchain=1.002, hf_age=60.0)
        self._run_update(pos, weth_price=2994.0, weeth_ratio=(1.058, time.time()))
        assert abs(pos.corr_ratio_liq - 3173.65 / 2994.0) < 0.0001

    def test_fallback_when_no_onchain_ratio(self):
        """Нет on-chain ratio (rETH-кейс / ранний старт) → fallback формула."""
        pos = self._make_weeth_pos(hf_onchain=1.002, hf_age=5.0)
        self._run_update(pos, weth_price=2994.0, weeth_ratio=None)
        assert abs(pos.corr_ratio_liq - 3173.65 / 2994.0) < 0.0001

    def test_ratio_path_works_with_stale_liq_price(self):
        """FIX-RATIO-SOURCE (2026-06-11): ratio-инвариантный путь не зависит от
        liq_price → age-guard FIX-3-A не должен его глушить. Боевой кейс 12:32:
        liq_age=33s на момент файра, refresh не отработал ни разу за 40 минут."""
        from conftest import make_position
        pos = make_position(
            collateral_symbol="weETH", debt_symbol="WETH",
            liq_price=3173.65, corr_ratio_liq=0.0,
            liq_price_updated_at=time.time() - 33.0,  # stale (>= 15s)
        )
        now = time.time()
        pos.onchain_hf = 1.002
        pos.onchain_hf_at = now - 5.0
        self._run_update(pos, weth_price=2994.0, weeth_ratio=(1.058, now))
        assert abs(pos.corr_ratio_liq - 1.058 / 1.002) < 0.0001, \
            "ratio-путь должен обновлять corr_ratio_liq даже при stale liq_price"

    def test_fallback_blocked_with_stale_liq_price(self):
        """FIX-3-A остаётся в силе для fallback: stale liq_price + stale onchain_hf
        → corr_ratio_liq НЕ трогаем (иначе systematic ratio error)."""
        from conftest import make_position
        pos = make_position(
            collateral_symbol="weETH", debt_symbol="WETH",
            liq_price=3173.65, corr_ratio_liq=1.0559,
            liq_price_updated_at=time.time() - 33.0,
        )
        pos.onchain_hf = 1.002
        pos.onchain_hf_at = time.time() - 60.0  # stale hf → ratio-путь недоступен
        self._run_update(pos, weth_price=2994.0, weeth_ratio=(1.058, time.time()))
        assert abs(pos.corr_ratio_liq - 1.0559) < 1e-9, \
            "fallback при stale liq_price должен быть пропущен (значение не меняется)"


# ── Gap 2: venue-aware calldata — liquidateAerodrome вместо удалённого Residual ─

class TestVenueCalldataResidual:
    """FIX-VENUE-RESIDUAL (2026-06-11): liquidateCamelotResidual удалён из v19 (никогда
    не переносился в Aerodrome-редизайн Phase 7, 2026-08-12 — тот же вывод остаётся в
    силе под новым именем). venue=aerodrome debt==WETH → liquidateAerodrome с пустым
    tail (не residual)."""

    @staticmethod
    def _weeth_weth_path():
        from web3 import Web3
        from config import WETH_ADDRESS
        WEETH = "0x04C0599Ae5A44757c0af6F9eC3b93da8976c150A"
        # single-hop weETH→WETH: 20 + 3 + 20 = 43 байта → tail пустой
        return (bytes.fromhex(WEETH[2:]) + (3000).to_bytes(3, "big")
                + bytes.fromhex(WETH_ADDRESS[2:])), WEETH, WETH_ADDRESS

    def test_aerodrome_weth_uses_liquidate_aerodrome_not_residual(self):
        from web3 import Web3
        from eth_abi import decode as _abi_decode
        from workers.decision_worker import _build_liq_calldata
        path, weeth, weth = self._weeth_weth_path()
        sel_aerodrome = Web3.keccak(
            text="liquidateAerodrome(address,address,address,uint256,int24,bytes,uint256,uint256)")[:4]
        sel_residual = Web3.keccak(
            text="liquidateCamelotResidual(address,address,uint256,uint256,uint256)")[:4]
        cd, _ = _build_liq_calldata(
            {"swap_venue": "aerodrome"}, BORROWER, weeth, weth,
            10**18, path, 10**17, "weETH", deadline=0,
        )
        assert cd[:4] == sel_aerodrome, "должен быть liquidateAerodrome"
        assert cd[:4] != sel_residual, "residual удалён из v19 — не использовать"
        _types = ["address", "address", "address", "uint256", "int24", "bytes", "uint256", "uint256"]
        dec = _abi_decode(_types, cd[4:])
        assert dec[4] == 1, "tickSpacing=1 для weETH/WETH (config.AERODROME_TICK_SPACING)"
        assert dec[5] == b"", "tail пустой при debt==WETH (контракт пропускает WETH→debt hop)"
        assert dec[7] == 0, "deadline=0 для presign-пути (без экспирации)"

    def test_aerodrome_default_deadline_nonzero(self):
        from eth_abi import decode as _abi_decode
        from workers.decision_worker import _build_liq_calldata
        path, weeth, weth = self._weeth_weth_path()
        cd, _ = _build_liq_calldata(
            {"swap_venue": "aerodrome"}, BORROWER, weeth, weth,
            10**18, path, 10**17, "weETH",  # deadline=None → _tx_deadline()
        )
        _types = ["address", "address", "address", "uint256", "int24", "bytes", "uint256", "uint256"]
        dec = _abi_decode(_types, cd[4:])
        assert dec[7] > 0, "decision-путь (deadline=None) → now+30, ненулевой"


# ── Gap 1: breakdown собирает pre_calldata venue-aware (не плоский liquidate) ──

class TestBreakdownVenueCalldata:
    """FIX-VENUE-PRECALLDATA (2026-06-11): position_breakdown_worker строит
    pre_calldata тем же venue-aware билдером — партиал реально идёт split/aerodrome/
    fluid, а не одним UniV3-свопом, под который он не сайзился."""

    def test_breakdown_uses_build_liq_calldata(self):
        # A1 (2026-06-17): breakdown строит pre_calldata через venue-aware адаптер —
        # get_adapter_for(position).build_calldata(...) делегирует в тот же
        # _build_liq_calldata, так что venue-aware поведение сохранено, меняется
        # только диспатч. Проверяем роутинг через адаптер + deadline=0.
        import inspect
        import workers.position_breakdown_worker as bw
        src = inspect.getsource(bw)
        assert "build_calldata" in src and "get_adapter_for" in src, \
            "breakdown должен строить pre_calldata через venue-aware адаптер (get_adapter_for(...).build_calldata)"
        assert "deadline=0" in src, \
            "pre_calldata должен иметь deadline=0 (пресайн стреляет позже)"

    def test_split_venue_falls_back_to_plain_liquidate(self):
        # Fluid venue disabled 2026-08-12 (§7-R P0) — profit_simulator never emits
        # swap_venue="split"/"fluid" anymore. If a stale caller still passes one,
        # _build_liq_calldata must fall through to plain encode_liquidate() rather
        # than building venue-specific (now-unreachable-by-design) calldata.
        from web3 import Web3
        from workers.decision_worker import _build_liq_calldata
        from analysis.calldata_encoder import LIQUIDATE_SELECTOR
        from config import WETH_ADDRESS
        WEETH = "0x04C0599Ae5A44757c0af6F9eC3b93da8976c150A"
        path = (bytes.fromhex(WEETH[2:]) + (3000).to_bytes(3, "big")
                + bytes.fromhex(WETH_ADDRESS[2:]))
        cd, atoken = _build_liq_calldata(
            {"swap_venue": "split", "aero_max_usd": 50000.0},
            BORROWER, WEETH, WETH_ADDRESS, 10**18, path, 10**17, "weETH", deadline=0,
        )
        assert cd[:4] == LIQUIDATE_SELECTOR, "stale venue=split → plain liquidate(), not liquidateSplit"
        assert atoken is None
