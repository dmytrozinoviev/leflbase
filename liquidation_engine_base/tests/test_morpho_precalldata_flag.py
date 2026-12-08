"""Readiness №6 (fixplan 2026-08-14) — мёртвый предрасчёт calldata больше не жжёт цикл.

`_publish` считал `pre_calldata` для КАЖДОЙ из ≤400 позиций каждого цикла, и при
`MORPHO_ONCHAIN_CONFIRM=True` этот результат не использовался никогда: гейт пересобирает
calldata на состоянии из confirm'а (B2), а фолбэк недостижим — `confirm_liquidatable`
отдаёт `state` во всех случаях, когда вердикт True. С B3в работа подорожала (скоринг
venue-кандидатов + select_best_route + ABI-энкод на позицию), а цикл рефреша и так идёт
16–20s вместо 5s на throttled-инстансе (C4).

Ключевое требование пункта: выключать ФЛАГОМ, симметричным confirm'у, а не удалением —
при выключенном confirm'е `pre_calldata` остаётся единственным путём.
"""

from __future__ import annotations

import config
import workers.morpho_scan_worker as msw


class _Adapter:
    def __init__(self):
        self.calls = 0

    def build_liquidation(self, record, borrower):
        self.calls += 1
        return b"\xde\xad\xbe\xef"


def _record() -> dict:
    return {
        "collateral_symbol": "cbBTC", "debt_symbol": "USDC",
        "collateral_asset": "0x" + "11" * 20, "debt_asset": "0x" + "22" * 20,
        "health_factor": 1.05, "liq_price": 50_000.0, "collateral_tokens": 1.0,
        "debt_usd": 40_000.0, "market_id": "0x" + "33" * 32, "oracle_price": 10 ** 36,
    }


def _publish_with(monkeypatch, *, enabled: bool) -> tuple[_Adapter, dict]:
    adapter = _Adapter()
    monkeypatch.setattr(msw._adapters, "get_adapter", lambda name: adapter)
    monkeypatch.setattr(msw, "_PRECALLDATA_ENABLED", enabled)
    rec = _record()
    borrower = "0x" + "ab" * 20
    try:
        msw._publish(rec, borrower)
    finally:
        msw._evict(borrower)
    return adapter, rec


def test_precalldata_is_not_computed_when_the_confirm_owns_the_calldata(monkeypatch):
    adapter, rec = _publish_with(monkeypatch, enabled=False)
    assert adapter.calls == 0, "предрасчёт всё ещё жжёт CPU на результат, который выбросят"
    assert rec["pre_calldata"] is None


def test_precalldata_is_still_computed_when_it_is_the_only_path(monkeypatch):
    """Симметрия флага: выключенный confirm → предрасчёт обязан работать как раньше."""
    adapter, rec = _publish_with(monkeypatch, enabled=True)
    assert adapter.calls == 1
    assert rec["pre_calldata"] == b"\xde\xad\xbe\xef"
    assert rec["pre_calldata_at"] > 0


def test_default_follows_the_confirm_flag():
    """Дефолт не независимая настройка, а зеркало MORPHO_ONCHAIN_CONFIRM."""
    assert config.MORPHO_PRECALLDATA_ENABLED is (not config.MORPHO_ONCHAIN_CONFIRM)


def test_gate_still_has_a_build_path_without_precalldata():
    """Страховка: без pre_calldata гейт обязан собрать calldata сам, а не пропустить файр."""
    import inspect
    import workers.morpho_gate as mg
    src = inspect.getsource(mg._try_execute_morpho_impl)  # LV: тело гейта за обёрткой сторожа
    assert "adapter.build_liquidation(record, borrower)" in src
