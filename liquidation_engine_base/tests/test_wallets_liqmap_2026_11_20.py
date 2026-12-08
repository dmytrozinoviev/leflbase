"""WLT/LQM 20.11.2026: /wallets и /liqmap (tg/wallets_liqmap.py)."""
from __future__ import annotations

from types import SimpleNamespace

import config
from tg import wallets_liqmap as wl

K1 = "0x" + "11" * 32
K2 = "0x" + "22" * 32


def _pos(coll_sym, debt_sym, liq, amt, debt, hf=1.1):
    return SimpleNamespace(collateral_symbol=coll_sym, collateral_asset="c_" + coll_sym, debt_symbol=debt_sym,
                           debt_asset="d_" + debt_sym, liq_price=liq, collateral_amount=amt, debt_amount=debt,
                           onchain_hf=hf)


def test_liqmap_buckets_by_quarter_percent_and_skips_non_usd_loans(monkeypatch):
    from cache import morpho_watchlist as mwl
    book = {"cbBTC": {"a": _pos("cbBTC", "USDC", 99_900, 1.0, 80_000),     # −0.10% → шаг 0
                      "b": _pos("cbBTC", "USDC", 99_800, 2.0, 150_000),    # −0.20% → шаг 0
                      "c": _pos("cbBTC", "USDC", 99_000, 0.5, 40_000),     # −1.00% → шаг 4
                      "d": _pos("cbBTC", "WETH", 50_000, 9.0, 1),          # заём WETH — вне карты
                      "e": _pos("cbBTC", "USDC", 100_500, 0.2, 18_000)},   # уже за чертой
            "WETH": {"x": _pos("WETH", "USDC", 2_000, 10, 1)}}
    monkeypatch.setattr(mwl, "snapshot", lambda: book)
    monkeypatch.setattr(wl, "_cache_price", lambda keys: {"cbBTC": 100_000.0, "BTC": 100_000.0}.get(keys[0]))
    pos, now_liq, skipped, no_px = wl._positions("BTC")
    assert skipped == 1 and no_px == 0 and len(now_liq) == 1 and len(pos) == 3
    txt = wl.liqmap_text("BTC")
    assert "$100,000" in txt and "шаг 0.25%" in txt
    assert "− 0.00%" in txt and "3.0000" in txt                   # шаг 0: 2 позиции, 3 BTC
    assert "− 1.00%" in txt and "0.5000" in txt
    assert "уже за чертой: 1 поз" in txt and "исключены: 1" in txt


def test_liqmap_lst_converted_to_eth_units(monkeypatch):
    from cache import morpho_watchlist as mwl
    monkeypatch.setattr(mwl, "snapshot", lambda: {"wstETH": {"a": _pos("wstETH", "USDC", 2_350, 10.0, 1)}})
    monkeypatch.setattr(wl, "_cache_price", lambda keys: {"WETH": 2_000.0, "wstETH": 2_400.0}.get(keys[0]))
    pos, _, _, _ = wl._positions("ETH")
    drop, coins, _, _ = pos[0]
    assert abs(coins - 12.0) < 1e-9 and abs(drop - (1 - 2350 / 2400) * 100) < 1e-9


def test_wallet_roles_from_config(monkeypatch):
    from eth_account import Account
    a1, a2 = Account.from_key(K1).address, Account.from_key(K2).address
    monkeypatch.setenv("MORPHO_OPERATOR_KEY_1", K1)
    monkeypatch.setenv("MORPHO_OPERATOR_KEY_2", K2)
    for n in range(3, 21):
        monkeypatch.delenv(f"MORPHO_OPERATOR_KEY_{n}", raising=False)
    monkeypatch.setattr(config, "PRIVATE_KEY", K2, raising=False)
    monkeypatch.setattr(config, "V6_LANE", a1, raising=False)
    monkeypatch.setattr(config, "VT2_LANE", "", raising=False)
    monkeypatch.setattr(config, "MW_VT_LANE", "", raising=False)
    monkeypatch.setattr(config, "MW_CV_LANE", "", raising=False)
    monkeypatch.setattr(config, "MW_CV_PINNED", "", raising=False)
    monkeypatch.setattr(config, "V6_VT_EXTRA_LANES", (), raising=False)
    monkeypatch.setattr(config, "V6_VT_LEFT_LANE", "", raising=False)
    monkeypatch.setattr(config, "MOONWELL_OWN_LANES", (), raising=False)
    rows = wl.wallet_roles()
    assert rows[0][0] == "owner" and rows[0][1] == a2
    d = {r[0]: r for r in rows}
    assert "V6/VT6" in d["KEY_1"][2] and "резерв" in d["KEY_2"][2]
    monkeypatch.setattr(wl, "_rpc_batch", lambda calls: ["0x" + format(10**17, "x")] * len(calls)
                        if calls[0][0] == "eth_getBalance" else ["0x0"] * len(calls))
    monkeypatch.setattr(wl, "coin_price", lambda c: (2000.0, "тест"))
    t = wl.wallets_text()
    assert "Курс ETH: <b>$2,000.00</b>" in t and "<b>0.1000 ETH</b> ≈ $200 USDT" in t and "Итого: 0.3000 ETH ≈ $600 USDT" in t
    assert K1[2:10] not in t and K2[2:10] not in t                 # ключи не выводятся
