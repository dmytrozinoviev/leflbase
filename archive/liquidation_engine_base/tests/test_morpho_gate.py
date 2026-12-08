"""
Sprint S3 (Phase C / C7 + C7a) — Morpho trigger gate chain.

Drives workers.morpho_gate.try_execute_morpho end-to-end in DRY_RUN with the shared hot-path
primitives (nonce alloc, gas, claim, confirm) stubbed, asserting:
  • ORACLE path reaches [DRY_RUN] FIRE morpho when live HF < threshold and every gate passes;
  • SafetyGateFloor parity — a cold/insane collateral price BLOCKS (cold-start guard, §3.1);
  • on-chain confirm is fail-CLOSED — RPC error (None) and HF≥1 (False) both skip (§3.4);
  • exotic collateral with no swap route skips (§3.5);
  • SWEEPER path fires on a fresh on-chain HF<1 while the oracle path is quiet;
  • B2 — the calldata is rebuilt on the confirm's fresh state, and a position that is no
    longer profitable at that state is dropped instead of fired.
No real broadcast, RPC or DB — the confirm fetcher and operator_pool are faked.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from eth_account import Account

import config
from cache import morpho_record_cache as _mrec
from cache.price_cache import update_price
import workers.morpho_gate as mg

WETH = "0x4200000000000000000000000000000000000006"
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
ORACLE = "0x0000000000000000000000000000000000000A11"
IRM = "0x0000000000000000000000000000000000000B00"
CONTRACT = "0x605E42692Bf76DEDA59d02B3132cBef07dD6eb70"
LLTV_86 = 860000000000000000
ORACLE_PRICE_3000 = 3 * 10 ** 27

_OPERATOR = Account.from_key("0x" + "11" * 32)


def _addr(n: int) -> str:
    return "0x" + f"{n:040x}"


class _FakeConfirm:
    """`state` is the confirm's fresh on-chain read; the gate rebuilds the calldata on it (B2).
    None keeps the legacy 2-tuple shape, which the gate must still tolerate."""
    def __init__(self, verdict, price, state=None):
        self._v, self._p, self._s = verdict, price, state

    def confirm_liquidatable(self, borrower, record, block_tag=None):
        return (self._v, self._p) if self._s is None else (self._v, self._p, self._s)


def _record(*, base_debt_tokens: float, borrow_raw: int) -> dict:
    return {
        "collateral_symbol": "WETH", "debt_symbol": "USDC",
        "collateral_decimals": 18, "loan_decimals": 6,
        "collateral_tokens": 1.0, "base_debt_tokens": base_debt_tokens,
        "lltv": 0.86, "debt_usd": 2600.0, "liq_bonus": 0.13,
        "market_params": {"loanToken": USDC, "collateralToken": WETH,
                          "oracle": ORACLE, "irm": IRM, "lltv_wad": LLTV_86},
        "oracle_price": ORACLE_PRICE_3000, "collateral_raw": 10 ** 18,
        "borrow_raw": borrow_raw, "collateral_usd": 3000.0,
    }


def _pos(*, onchain_hf: float = 0.0, onchain_age: float = 0.0) -> SimpleNamespace:
    now = time.time()
    return SimpleNamespace(
        liq_price=3020.0, liq_price_updated_at=now,
        onchain_hf=onchain_hf, onchain_hf_at=(now - onchain_age) if onchain_hf else 0.0,
    )


@pytest.fixture
def adapter():
    from core.adapters.morpho_adapter import MorphoAdapter
    return MorphoAdapter(contract_address=CONTRACT)


@pytest.fixture(autouse=True)
def _wire(monkeypatch):
    """Stub the shared hot-path primitives + a warm sane WETH feed; DRY_RUN on."""
    update_price("WETH", 3000.0)
    monkeypatch.setattr(config, "SNIPER_DRY_RUN", True, raising=False)
    monkeypatch.setattr(mg, "is_executing", lambda b: False)
    monkeypatch.setattr(mg, "try_claim", lambda b: True)
    monkeypatch.setattr(mg, "clear_execution", lambda b: None)
    monkeypatch.setattr(mg, "_get_cooldowns", lambda: {})
    monkeypatch.setattr(mg._op_pool, "allocate_nonce_for", lambda op: 0)
    monkeypatch.setattr(mg._op_pool, "reset_nonce_for", lambda op, n: None)
    monkeypatch.setattr("cache.gas_cache.get_fire_gas_price_wei", lambda m: 100_000_000)
    # default confirm = liquidatable (individual tests override)
    monkeypatch.setattr(mg, "_get_confirm_fetchers",
                        lambda: [("fake", _FakeConfirm(True, ORACLE_PRICE_3000), None)])
    yield
    for b in _mrec.all_borrowers():
        _mrec.remove(b)


def _run(adapter, borrower, pos):
    return asyncio.run(mg.try_execute_morpho(
        adapter, borrower, pos, "WETH", "USDC", 3000.0, 0.99,
        time.time(), None, CONTRACT, 0.0, 0.0, operator=_OPERATOR,
    ))


# ── ORACLE path → DRY_RUN FIRE ────────────────────────────────────────────────────
def test_oracle_path_reaches_dryrun_fire(adapter, capsys):
    borrower = _addr(0xf11)
    _mrec.put(borrower, _record(base_debt_tokens=2600.0, borrow_raw=2600 * 10 ** 6))  # hf≈0.9923
    assert _run(adapter, borrower, _pos()) is True
    out = capsys.readouterr().out
    assert "[DRY_RUN] FIRE morpho" in out
    assert "morpho_oracle" in out
    assert "protocol_morpho" in out


def test_no_record_returns_false(adapter):
    assert _run(adapter, _addr(0xdead0), _pos()) is False


def test_hf_above_threshold_no_fire(adapter):
    borrower = _addr(0x5afe0)
    _mrec.put(borrower, _record(base_debt_tokens=2000.0, borrow_raw=2000 * 10 ** 6))  # hf≈1.29
    assert _run(adapter, borrower, _pos()) is False


# ── SafetyGateFloor parity (cold-start / insane price) ────────────────────────────
def test_safety_floor_blocks_insane_collateral_price(adapter, capsys):
    update_price("WETH", 1.0)  # cold-start: WETH ≈ $1 → insane (band 100..100000)
    borrower = _addr(0xc01d00)
    _mrec.put(borrower, _record(base_debt_tokens=2600.0, borrow_raw=2600 * 10 ** 6))
    assert _run(adapter, borrower, _pos()) is False
    assert "safety floor blocked" in capsys.readouterr().out


# ── on-chain confirm fail-CLOSED (§3.4) ───────────────────────────────────────────
def test_confirm_rpc_error_fails_closed(adapter, monkeypatch, capsys):
    monkeypatch.setattr(mg, "_get_confirm_fetchers", lambda: [("fake", _FakeConfirm(None, None), None)])
    borrower = _addr(0xc0f01)
    _mrec.put(borrower, _record(base_debt_tokens=2600.0, borrow_raw=2600 * 10 ** 6))
    assert _run(adapter, borrower, _pos()) is False
    assert "confirm RPC error" in capsys.readouterr().out


def test_confirm_not_liquidatable_skips(adapter, monkeypatch, capsys):
    monkeypatch.setattr(mg, "_get_confirm_fetchers",
                        lambda: [("fake", _FakeConfirm(False, ORACLE_PRICE_3000), None)])
    borrower = _addr(0xc0f02)
    _mrec.put(borrower, _record(base_debt_tokens=2600.0, borrow_raw=2600 * 10 ** 6))
    assert _run(adapter, borrower, _pos()) is False
    assert "not liquidatable" in capsys.readouterr().out


# ── exotic collateral (§3.5) ──────────────────────────────────────────────────────
def test_exotic_collateral_skips(adapter, capsys):
    # Give the exotic a (sane, unbounded) price so the HF fires and the floor passes → the flow
    # reaches the §3.5 collateral gate, which is what we want to exercise (no swap route → skip).
    update_price("PTsUSDe", 1.0)
    borrower = _addr(0xe0770)
    rec = _record(base_debt_tokens=2600.0, borrow_raw=2600 * 10 ** 6)
    rec["collateral_symbol"] = "PTsUSDe"
    _mrec.put(borrower, rec)
    assert _run(adapter, borrower, _pos()) is False
    assert "no swap route" in capsys.readouterr().out


# ── SWEEPER path ──────────────────────────────────────────────────────────────────
def test_sweeper_path_fires_on_fresh_onchain_hf(adapter, capsys):
    borrower = _addr(0x5ee00)
    # oracle live HF ≈ 1.0039 (quiet: ≥ threshold but < 1.01) → only the sweeper can fire.
    _mrec.put(borrower, _record(base_debt_tokens=2570.0, borrow_raw=2600 * 10 ** 6))
    pos = _pos(onchain_hf=0.99, onchain_age=5.0)
    assert _run(adapter, borrower, pos) is True
    out = capsys.readouterr().out
    assert "[DRY_RUN] FIRE morpho" in out
    assert "morpho_sweeper" in out


def test_sweeper_stale_onchain_hf_no_fire(adapter):
    borrower = _addr(0x5a1e00)
    _mrec.put(borrower, _record(base_debt_tokens=2570.0, borrow_raw=2600 * 10 ** 6))
    pos = _pos(onchain_hf=0.99, onchain_age=120.0)  # older than MORPHO_SWEEPER_MAX_AGE_SEC
    assert _run(adapter, borrower, pos) is False


# ── B2: calldata rebuilt on the CONFIRMED state (fixplan 2026-08-14) ───────────────
def test_calldata_rebuilt_on_confirmed_state(adapter, monkeypatch):
    """The confirm's fresh oracle price + amounts must reach the signed calldata, not the
    up-to-30s-old scan snapshot (which is what the stale pre_calldata below still holds)."""
    from eth_abi import decode
    import analysis.calldata_encoder as ce

    borrower = _addr(0xfe511)
    rec = _record(base_debt_tokens=2600.0, borrow_raw=2600 * 10 ** 6)
    rec["pre_calldata"] = b"\xde\xad\xbe\xef"      # would be reused if the rebuild didn't run
    rec["pre_calldata_at"] = time.time()
    _mrec.put(borrower, rec)

    fresh = {"oracle_price": ORACLE_PRICE_3000 * 9 // 10,   # price dropped 10% since the scan
             "collateral_raw": 10 ** 18, "borrow_raw": 2600 * 10 ** 6}
    monkeypatch.setattr(mg, "_get_confirm_fetchers",
                        lambda: [("fake", _FakeConfirm(True, fresh["oracle_price"], fresh), None)])

    sent = {}
    monkeypatch.setattr(config, "SNIPER_DRY_RUN", False, raising=False)

    async def _fake_fire(raw_tx, *a, **kw):
        sent["raw"] = raw_tx
    monkeypatch.setattr(mg, "_fire_async_coro", _fake_fire)

    assert _run(adapter, borrower, _pos()) is True
    calldata = _rlp_calldata(sent["raw"])
    expected = adapter.plan_liquidation(rec, fresh)
    is_aero = expected["venue"] == "aerodrome"
    assert calldata[:4] == (ce.LIQUIDATE_MORPHO_AERO_SELECTOR if is_aero
                            else ce.LIQUIDATE_MORPHO_SELECTOR)
    dec = decode(ce._MORPHO_AERO_TYPES if is_aero else ce._MORPHO_TYPES, calldata[4:])
    assert dec[2] == expected["seized"]
    assert dec[4] == expected["flash_amount"]


def _rlp_calldata(raw_tx: bytes) -> bytes:
    """Pull the `data` field out of a signed tx.
      type-2 (0x02 ‖ rlp[chainId, nonce, maxPrio, maxFee, gas, to, value, data, accessList, …])
      legacy (rlp[nonce, gasPrice, gas, to, value, data, v, r, s])"""
    import rlp
    if raw_tx[:1] == b"\x02":
        return rlp.decode(raw_tx[1:])[7]
    return rlp.decode(raw_tx)[5]


def _rlp_fields(raw_tx: bytes) -> dict:
    """Fee fields of a signed tx, normalised across both types."""
    import rlp
    if raw_tx[:1] == b"\x02":
        d = rlp.decode(raw_tx[1:])
        return {"type": 2,
                "maxPriorityFeePerGas": int.from_bytes(d[2], "big"),
                "maxFeePerGas": int.from_bytes(d[3], "big")}
    d = rlp.decode(raw_tx)
    return {"type": 0, "gasPrice": int.from_bytes(d[1], "big")}


# ── C1: EIP-1559 type-2 + profit-proportional tip (fixplan 2026-08-14) ────────────
def _fire_and_capture(adapter, monkeypatch, borrower, rec, pos) -> bytes:
    """Run the gate for real (DRY_RUN off) with the broadcast stubbed; return the signed tx."""
    _mrec.put(borrower, rec)
    sent = {}
    monkeypatch.setattr(config, "SNIPER_DRY_RUN", False, raising=False)

    async def _fake_fire(raw_tx, *a, **kw):
        sent["raw"] = raw_tx
    monkeypatch.setattr(mg, "_fire_async_coro", _fake_fire)
    assert _run(adapter, borrower, pos) is True
    return sent["raw"]


def test_fire_is_type2_with_basefee_headroom(adapter, monkeypatch):
    """The signed tx must be EIP-1559: on Base the intra-block order is by priority fee, and a
    legacy tx pays its whole gasPrice — so the old type-0 path could not bid without paying."""
    import cache.gas_cache as gc
    gc.update_base_fee_wei(int(0.01e9))
    raw = _fire_and_capture(adapter, monkeypatch, _addr(0x7ee2),
                            _record(base_debt_tokens=2600.0, borrow_raw=2600 * 10 ** 6), _pos())
    f = _rlp_fields(raw)
    assert f["type"] == 2
    # maxFee carries the baseFee headroom (free under type-2) on top of the tip.
    assert f["maxFeePerGas"] >= int(0.01e9 * config.GAS_BASEFEE_HEADROOM)
    assert f["maxFeePerGas"] > f["maxPriorityFeePerGas"]


def test_tip_scales_with_profit_and_is_capped(monkeypatch):
    """Tip = GAS_TIP_PROFIT_PCT of the estimate spread over gas_limit, clamped floor..cap.

    G5 (пролив 2026-09-02): пропорциональность C1 действует НИЖЕ мягкого капа. Здесь он
    отключён, чтобы проверять именно модель; поведение с капом — тест ниже."""
    import cache.gas_cache as gc
    from cache.price_cache import update_price as _upd
    monkeypatch.setattr(config, "GAS_TIP_SOFT_CAP_WEI", 0, raising=False)
    _upd("WETH", 3000.0)
    gas = 1_400_000

    dust = gc.get_fire_tip_wei(est_profit_usd=3.0, gas_limit=gas)
    fat  = gc.get_fire_tip_wei(est_profit_usd=10_000.0, gas_limit=gas)
    assert dust < fat, "tip must grow with the prize — that is the whole point of C1"
    # BAL (07.11): потолок аварийный (3000 gwei) — $10k приза его не достаёт; при низком потолке — режет.
    assert fat < config.GAS_TIP_MAX_WEI
    monkeypatch.setattr(config, "GAS_TIP_MAX_WEI", 300 * 10 ** 9, raising=False)
    assert gc.get_fire_tip_wei(est_profit_usd=10_000.0, gas_limit=gas) == 300 * 10 ** 9
    assert gc.get_fire_tip_wei(est_profit_usd=0.0, gas_limit=gas) == config.GAS_TIP_FLOOR_WEI
    # No ETH price → floor, never zero and never a crash (fail-safe is DOWN, we still fire).
    _upd("WETH", 0.0)
    assert gc.get_fire_tip_wei(est_profit_usd=500.0, gas_limit=gas) == config.GAS_TIP_FLOOR_WEI
    _upd("WETH", 3000.0)


def test_soft_cap_bounds_the_tip(monkeypatch):
    """G5: мягкий кап ограничивает ставку сверху вне зависимости от размера приза.

    Замер 02.09 (блок 50774917): наша tx 0.2205 gwei → idx 1103 → revert; победитель
    0.0029 gwei → idx 171 → success; Atlas 0.0057 gwei → success. Порядок определяется
    приходом на секвенсер, а не ставкой, поэтому пропорциональный разгон покупал только
    рост резерва `gasLimit × maxFeePerGas` — то есть отказ подписи на тонком кошельке."""
    import cache.gas_cache as gc
    from cache.price_cache import update_price as _upd
    _upd("WETH", 3000.0)
    gas = 1_400_000
    cap = config.GAS_TIP_SOFT_CAP_WEI
    assert cap > 0
    for prize in (3.0, 30.0, 2_362.0, 10_000.0):
        assert gc.get_fire_tip_wei(est_profit_usd=prize, gas_limit=gas) <= cap
    # Пол по-прежнему пол: кап не должен опускать ставку ниже минимальной.
    assert gc.get_fire_tip_wei(est_profit_usd=0.0, gas_limit=gas) == config.GAS_TIP_FLOOR_WEI


def test_legacy_fallback_when_type2_disabled(adapter, monkeypatch):
    """GAS_TX_TYPE_2=0 must restore the exact legacy signing path (one-env rollback)."""
    monkeypatch.setattr(config, "GAS_TX_TYPE_2", False, raising=False)
    raw = _fire_and_capture(adapter, monkeypatch, _addr(0x7ee0),
                            _record(base_debt_tokens=2600.0, borrow_raw=2600 * 10 ** 6), _pos())
    assert _rlp_fields(raw)["type"] == 0


# ── C2: confirm fallback chain + no event-loop blocking (fixplan 2026-08-14) ──────
def test_confirm_falls_back_to_second_endpoint(adapter, monkeypatch, capsys):
    """A 429/timeout on the paid node must not cost us the fire — the chain moves on. Only an
    UNDECIDABLE answer (None) advances it."""
    calls = []

    class _Counting(_FakeConfirm):
        def __init__(self, name, *a):
            super().__init__(*a)
            self._name = name

        def confirm_liquidatable(self, borrower, record, block_tag=None):
            calls.append(self._name)
            return super().confirm_liquidatable(borrower, record, block_tag)

    monkeypatch.setattr(mg, "_get_confirm_fetchers", lambda: [
        ("paid", _Counting("paid", None, None), None),                     # timeout
        ("free", _Counting("free", True, ORACLE_PRICE_3000), None),        # decides
    ])
    borrower = _addr(0xfa11ba)
    _mrec.put(borrower, _record(base_debt_tokens=2600.0, borrow_raw=2600 * 10 ** 6))
    assert _run(adapter, borrower, _pos()) is True
    assert calls == ["paid", "free"]
    assert "[DRY_RUN] FIRE morpho" in capsys.readouterr().out


def test_confirm_healthy_verdict_stops_the_chain(adapter, monkeypatch):
    """A DECIDED verdict is authoritative: "healthy" must not be re-rolled on the next node."""
    calls = []

    class _Counting(_FakeConfirm):
        def __init__(self, name, *a):
            super().__init__(*a)
            self._name = name

        def confirm_liquidatable(self, borrower, record, block_tag=None):
            calls.append(self._name)
            return super().confirm_liquidatable(borrower, record, block_tag)

    monkeypatch.setattr(mg, "_get_confirm_fetchers", lambda: [
        ("paid", _Counting("paid", False, ORACLE_PRICE_3000), None),
        ("free", _Counting("free", True, ORACLE_PRICE_3000), None),
    ])
    # 2026-09-04: цепочка теперь разводит каскад по узлам (MORPHO_CONFIRM_SPREAD_N),
    # поэтому «кто первый» зависит от счётчика ротации. Здесь проверяется ДРУГОЕ
    # свойство — что решённый вердикт не переспрашивается на следующем узле, — так
    # что порядок фиксируем явно.
    monkeypatch.setattr(mg, "_CONFIRM_SPREAD_N", 1)
    mg._rest_rr[0] = 0
    borrower = _addr(0xfa11bb)
    _mrec.put(borrower, _record(base_debt_tokens=2600.0, borrow_raw=2600 * 10 ** 6))
    assert _run(adapter, borrower, _pos()) is False
    assert calls == ["paid"]


def test_confirm_does_not_block_the_event_loop(adapter, monkeypatch):
    """The confirm is a BLOCKING eth_call. Run inline it froze every other coroutine for
    N × timeout on a cascade; it must sit in a worker thread."""
    class _Slow(_FakeConfirm):
        def confirm_liquidatable(self, borrower, record, block_tag=None):
            time.sleep(0.30)
            return super().confirm_liquidatable(borrower, record, block_tag)

    monkeypatch.setattr(mg, "_get_confirm_fetchers",
                        lambda: [("slow", _Slow(True, ORACLE_PRICE_3000), None)])
    borrower = _addr(0xb10c)
    _mrec.put(borrower, _record(base_debt_tokens=2600.0, borrow_raw=2600 * 10 ** 6))

    ticks = 0

    async def _ticker():
        nonlocal ticks
        for _ in range(20):
            await asyncio.sleep(0.01)
            ticks += 1

    async def _both():
        return await asyncio.gather(
            mg.try_execute_morpho(adapter, borrower, _pos(), "WETH", "USDC", 3000.0, 0.99,
                                  time.time(), None, CONTRACT, 0.0, 0.0, operator=_OPERATOR),
            _ticker(),
        )

    fired, _ = asyncio.run(_both())
    assert fired is True
    assert ticks >= 15, f"event loop was blocked during the confirm (only {ticks} ticks)"


def test_unprofitable_on_confirmed_state_skips(adapter, monkeypatch, capsys):
    """A position that shrank between scan and confirm must abort the fire, not push a tx
    that can only revert on the contract's amountOutMinimum."""
    borrower = _addr(0xfe512)
    rec = _record(base_debt_tokens=2600.0, borrow_raw=2600 * 10 ** 6)
    _mrec.put(borrower, rec)
    # The position shrank to dust between scan and confirm → the ~4.4% incentive on it no
    # longer covers gas, let alone MORPHO_MIN_PROFIT_USD.
    fresh = {"oracle_price": ORACLE_PRICE_3000,
             "collateral_raw": 3 * 10 ** 13, "borrow_raw": 80 * 10 ** 3}
    monkeypatch.setattr(mg, "_get_confirm_fetchers",
                        lambda: [("fake", _FakeConfirm(True, fresh["oracle_price"], fresh), None)])
    assert _run(adapter, borrower, _pos()) is False
    assert "unprofitable on confirmed state" in capsys.readouterr().out
