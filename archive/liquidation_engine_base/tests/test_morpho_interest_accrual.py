"""Readiness №9 (fixplan 2026-08-14) — HF в pre-fire confirm'е считается на НАЧИСЛЕННЫХ процентах.

`Morpho.liquidate` первым делом делает `_accrueInterest`, а `market(id)` отдаёт СОХРАНЁННЫЕ
`totalBorrowAssets`. Считая на них, мы занижали долг и завышали HF: направление безопасное
(скорее не выстрелим), но конкурент, начисляющий проценты сам, видит пограничную позицию
ликвидируемой РАНЬШЕ нас. Начисление уехало в тот же Multicall3 (IRM.borrowRateView —
view-функция), поэтому дополнительного round-trip'а на hot-path нет.

Формула сверена с on-chain реализацией (MathLib.wTaylorCompounded — три члена ряда, а не
exp()) и проверена вживую на рынке cbBTC/USDC Base 2026-08-14: borrowRateView вернул
1478436502 wad/s (APR 4.66%).
"""

from __future__ import annotations

from eth_abi import decode, encode

import services.morpho_positions_fetcher as mpf

WAD = 10 ** 18
MARKET_ID = "9103c3b4e834476c9a62ea009ba2c884ee42e94e6e314a26f04d312434191836"
BORROWER = "0x1111111111111111111111111111111111111111"
LOAN = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"     # USDC (Base)
COLL = "0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf"     # cbBTC (Base)
ORACLE = "0x663BeCd10daE6C4A3Dcd89F1d76c1174199639B9"
IRM = "0x46415998764C29aB2a25CbeA6254146D50D22687"

RATE_WAD = 1_478_436_502          # ≈4.66% APR, снято с Base 2026-08-14
LLTV = 860000000000000000


# ── чистая арифметика ────────────────────────────────────────────────────────────

def test_taylor_series_matches_the_onchain_three_terms():
    """wTaylorCompounded = rate·t + (rate·t)²/2 + (rate·t)³/6, целочисленно, вниз."""
    total, rate, elapsed = 1_000_000 * 10 ** 6, 10 ** 10, 3600
    first = rate * elapsed
    second = first * first // (2 * WAD)
    third = second * first // (3 * WAD)
    expected = total + total * (first + second + third) // WAD
    assert mpf.accrue_borrow_assets(total, rate, elapsed) == expected


def test_accrual_only_grows_the_debt():
    base = 1_284_394_588_030_948
    grown = mpf.accrue_borrow_assets(base, RATE_WAD, 3600)
    assert grown > base
    # 4.66% APR за час — порядка 0.5 б.п., а не проценты.
    assert 0.0 < (grown / base - 1) * 1e4 < 1.0


def test_degenerate_inputs_are_no_ops():
    for args in ((0, RATE_WAD, 60), (10 ** 6, 0, 60), (10 ** 6, RATE_WAD, 0),
                 (10 ** 6, RATE_WAD, -5)):
        assert mpf.accrue_borrow_assets(*args) == args[0]


def test_absurd_elapsed_is_clamped():
    """Битый lastUpdate не должен превращаться в начисление «за годы»."""
    base = 10 ** 12
    a = mpf.accrue_borrow_assets(base, RATE_WAD, 10 ** 9)
    b = mpf.accrue_borrow_assets(base, RATE_WAD, mpf._MAX_ACCRUAL_ELAPSED_SEC)
    assert a == b


# ── confirm целиком ──────────────────────────────────────────────────────────────

class _FakeW3:
    """Отвечает на aggregate3 заранее заданными результатами в порядке саб-вызовов."""

    def __init__(self, results: list, capture: dict):
        outer = self

        class _Eth:
            def call(self, tx, block_identifier=None):
                capture["calls"] = decode(["(address,bool,bytes)[]"], tx["data"][4:])[0]
                return encode(["(bool,bytes)[]"], [outer.results])

        self.results = results
        self.eth = _Eth()


def _market(total_borrow_assets: int, last_update: int) -> bytes:
    return encode(mpf._MARKET_OUT,
                  [2 * total_borrow_assets, 2 * total_borrow_assets,
                   total_borrow_assets, total_borrow_assets, last_update, 0])


def _record() -> dict:
    return {
        "market_id": MARKET_ID,
        "market_params": {"loanToken": LOAN, "collateralToken": COLL,
                          "oracle": ORACLE, "irm": IRM, "lltv_wad": LLTV},
        "market_struct": (2 * 10 ** 12, 2 * 10 ** 12, 10 ** 12, 10 ** 12, 1_786_717_000, 0),
    }


def _confirm(*, with_accrual: bool, elapsed: int = 3600, borrow_shares: int = 10 ** 11):
    capture: dict = {}
    total_borrow_assets, last_update = 10 ** 12, 1_786_717_000
    results = [
        (True, _market(total_borrow_assets, last_update)),
        (True, encode(["uint256"], [10 ** 36])),                       # oracle.price()
        (True, encode(mpf._POSITION_OUT, [0, borrow_shares, 10 ** 12])),  # position()
    ]
    if with_accrual:
        results += [(True, encode(["uint256"], [RATE_WAD])),
                    (True, encode(["uint256"], [last_update + elapsed]))]
    else:
        results += [(False, b""), (False, b"")]

    fetcher = mpf.MorphoPositionsFetcher.__new__(mpf.MorphoPositionsFetcher)
    fetcher.w3 = _FakeW3(results, capture)
    fetcher.skip_throttle = True
    fetcher.morpho_address = ORACLE          # адрес цели здесь роли не играет
    fetcher.multicall_address = ORACLE
    out = fetcher.confirm_liquidatable(BORROWER, _record())
    return out, capture


def test_confirm_asks_the_irm_and_the_chain_clock():
    (_verdict, _price, state), capture = _confirm(with_accrual=True)
    assert len(capture["calls"]) == 6, "начисление обязано ехать в ТОМ ЖЕ multicall'е"   # +1 BR3: getBlockNumber
    assert state["accrued_market_assets"] > 0


def test_accrual_raises_the_debt_and_lowers_the_hf():
    (_v, _p, accrued_state), _ = _confirm(with_accrual=True)
    (_v2, _p2, plain_state), _ = _confirm(with_accrual=False)
    assert accrued_state["borrow_raw"] > plain_state["borrow_raw"]
    assert accrued_state["hf"] < plain_state["hf"]


def test_irm_failure_falls_back_to_the_previous_behaviour():
    """Best-effort: не ответил IRM — считаем как раньше, а не отказываемся от вердикта."""
    (verdict, price, state), _ = _confirm(with_accrual=False)
    assert verdict is not None and price == 10 ** 36
    assert state["accrued_market_assets"] == 0


def test_no_market_struct_means_no_extra_calls():
    """Запись из старого кэша (без снимка Market) не должна ломать confirm."""
    capture: dict = {}
    results = [
        (True, _market(10 ** 12, 1_786_717_000)),
        (True, encode(["uint256"], [10 ** 36])),
        (True, encode(mpf._POSITION_OUT, [0, 10 ** 11, 10 ** 12])),
    ]
    fetcher = mpf.MorphoPositionsFetcher.__new__(mpf.MorphoPositionsFetcher)
    fetcher.w3 = _FakeW3(results, capture)
    fetcher.skip_throttle = True
    fetcher.morpho_address = ORACLE
    fetcher.multicall_address = ORACLE
    rec = _record()
    rec.pop("market_struct")
    verdict, _price, state = fetcher.confirm_liquidatable(BORROWER, rec)
    assert len(capture["calls"]) == 4          # market, oracle, position + BR3 getBlockNumber
    assert verdict is not None and state["accrued_market_assets"] == 0
