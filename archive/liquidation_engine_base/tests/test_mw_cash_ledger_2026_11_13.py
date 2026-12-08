"""MWCL + MWCE (13.11.2026): −$16.8 на трёх ProfitTooLow Moonwell по выбранному кэшу cbETH.

Цепь: mcbETH 0x3bf93770 кэш 0 → 56931956 Mint и чужая ликвидация с redeem одной tx (остаток 0.0495 cbETH ≈$109) →
56931958/59 Redeem конкурентов (остаток 0.00003) → наши 3 tx в 56931961–63 c repay $227 каждая, контракт урезал redeem
до кэша → ProfitTooLow(got 0.067, need 0.563 USDC). Классификатор принял custom error за «сбой RPC».
"""
import threading
from types import SimpleNamespace

import config
from services import receipt_collector as rc
from workers import moonwell_shot as shot
from workers import moonwell_worker as mw

MC = "0x3bf93770f2d4a794c3d9ebefbaebae2a8f09a5e5"     # mcbETH
ML = "0x" + "ed" * 20                                  # mUSDC
E18 = 10 ** 18


def _mk(m, cash, price=2_200 * E18, symbol="cbETH"):
    return SimpleNamespace(m=m, cash=cash, price=price, total_supply=10 ** 12, total_borrows=10 ** 8, symbol=symbol)


class _Book:
    def __init__(self, cash=0, tick=56931950):
        self._lock = threading.Lock()
        self.markets = {MC: _mk(MC, cash), ML: _mk(ML, 10 ** 12, price=10 ** 30, symbol="USDC")}
        self.markets_block = tick
        self.accounts = {}


def _reset():
    mw._cash_ledger.clear()
    shot._cash_claims.clear()


def test_ledger_replays_13_11_cbeth_drain(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_NO_CASH_USD", 1.0)
    _reset()
    book = _Book(cash=0)
    was, dry = mw.apply_cash_event(book, MC, {"cash": int(0.2 * E18)}, 56931956)          # Mint
    assert was and not dry
    mw.apply_cash_event(book, MC, {"cash": -int(0.1505 * E18)}, 56931956)                 # redeem 0x5301 (та же tx)
    assert mw.cash_now(book, MC) == int(0.2 * E18) - int(0.1505 * E18)                    # ≈0.0495, а не весь Mint
    mw.apply_cash_event(book, MC, {"cash": -int(0.04851 * E18)}, 56931958)                # 0x5ac9
    mw.apply_cash_event(book, MC, {"cash": -int(0.00096 * E18)}, 56931959)                # 0x20f6
    assert mw.cash_now(book, MC) < int(0.0001 * E18)
    assert book.markets[MC].cash == mw.cash_now(book, MC)                                 # квота книги видит то же


def test_ledger_reanchors_on_tick():
    _reset()
    book = _Book(cash=100, tick=10)
    mw.apply_cash_event(book, MC, {"cash": 50}, 11)
    mw.apply_cash_event(book, MC, {"cash": -20}, 13)
    assert mw.cash_now(book, MC) == 130
    book.markets_block, book.markets[MC].cash = 12, 140       # тик на 12: Mint 11 уже в цепи (+ чужое +-)
    assert mw.cash_now(book, MC) == 120                       # 140 с цепи + только событие после 12 (−20)
    book.markets_block, book.markets[MC].cash = 14, 7         # тик дальше всех событий — чистая цепь
    assert mw.cash_now(book, MC) == 7


def _pair(repay=227_470_000, redeem=int(0.1 * E18)):
    return {"m_loan": ML, "m_coll": MC, "loan_sym": "USDC", "coll_sym": "cbETH",
            "quote": {"repay": repay, "seize": 10, "ours": 9, "redeem": redeem, "limit": 0},
            "repay_usd": 227.47, "redeem_usd": 243.4, "gross_usd": 15.9, "p_loan": 10 ** 30, "p_coll": 2_200 * E18}


def test_cash_cap_scales_and_shares_cash(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_CASH_GATE", True)
    monkeypatch.setattr(config, "MOONWELL_CASH_GATE_FRAC", 1.0)
    _reset()
    book = _Book(cash=int(0.05 * E18))
    p = shot.cash_cap_pairs([_pair()], book)[0]
    assert p["quote"]["redeem"] == int(0.05 * E18) and p["quote"]["repay"] == 227_470_000 // 2
    assert p.get("cash_capped") and abs(p["repay_usd"] - 227.47 / 2) < 0.01
    shot.claim_cash(MC, int(0.05 * E18))                                                  # первый выстрел занял всё
    assert shot.cash_cap_pairs([_pair()], book) == []                                     # второй — мимо
    same = {**_pair(), "m_coll": ML}
    assert shot.cash_cap_pairs([same], book) == [same]                                    # один рынок — как есть


def test_unclaim_returns_cash(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_CASH_GATE_FRAC", 1.0)
    _reset()
    book = _Book(cash=100)
    tok = shot.claim_cash(MC, 100)
    assert shot.cash_cap_pairs([_pair(redeem=50)], book) == []
    shot.unclaim_cash(tok)
    assert shot.cash_cap_pairs([_pair(redeem=50)], book)[0]["quote"]["redeem"] == 50


def test_cash_gone_before_send(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_CASH_GATE_SEND_FRAC", 0.5)
    _reset()
    book = _Book(cash=int(0.00003 * E18))
    monkeypatch.setattr(mw, "_book", book)
    e = {"pair": _pair(), "plan": {"redeem": int(0.0495 * E18)}}
    assert shot.cash_gone(e)
    book.markets[MC].cash = int(0.05 * E18)
    book.markets_block += 1
    assert not shot.cash_gone(e)
    assert not shot.cash_gone({"pair": {**_pair(), "m_coll": ML}, "plan": {"redeem": 10 ** 30}})


def test_cash_delta_topics():
    w = [1, 2, 3, 4, 5]
    assert mw.cash_delta(mw._T_REDEEM, w[:3]) == {"cash": -2, "supply": -3}
    assert mw.cash_delta(mw._T_BORROW, w[:4]) == {"cash": -2, "total_borrows": 4}
    assert mw.cash_delta(mw._T_MINT, w[:3]) == {"cash": 2, "supply": 3}
    assert mw.cash_delta(mw._T_REPAY_BORROW, w) == {"cash": 3, "total_borrows": 5}
    assert mw.cash_delta("0xdead", w) is None


# ── MWCE: классификатор ──────────────────────────────────────────────────────
PTL_13_11 = ("('0x88215f9c000000000000000000000000000000000000000000000000000000000001068a"
             "00000000000000000000000000000000000000000000000000000000000896d8', "
             "'0x88215f9c000000000000000000000000000000000000000000000000000000000001068a"
             "00000000000000000000000000000000000000000000000000000000000896d8')")


def test_custom_error_tuple_is_contract_answer():
    assert rc._is_contract_answer(RuntimeError(PTL_13_11), PTL_13_11)
    assert not rc._is_contract_answer(RuntimeError("HTTPSConnectionPool timeout"), "HTTPSConnectionPool timeout")
    from web3.exceptions import ContractCustomError
    assert rc._is_contract_answer(ContractCustomError("0xdeadbeef", data="0xdeadbeef"), "x")


def test_replay_once_reads_custom_error(monkeypatch):
    from web3.exceptions import ContractCustomError

    class _Eth:
        def get_transaction(self, h):
            return {"to": "0x" + "11" * 20, "data": "0x", "hash": h}

        def call(self, tx, block_identifier=None):
            raise ContractCustomError(PTL_13_11, data=PTL_13_11)

    verdict, raw = rc._replay_once(SimpleNamespace(eth=_Eth()), "0xab", 1)
    assert verdict == "reverted" and "88215f9c" in raw


def test_profit_too_low_drained_cash_is_race(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_PTL_RACE_FRAC", 0.5)
    cat, why = rc.moonwell_revert(PTL_13_11)
    assert cat == "competitor" and "got=67210 need=562904" in why
    near = "0x88215f9c" + f"{550_000:064x}" + f"{562_904:064x}"
    assert rc.moonwell_revert(near)[0] == "swap_unprofitable"
    assert rc.moonwell_revert("0x7f268b0c" + "0" * 64)[0] == "contract_revert"


# ── MWACK: квитирование убытков Moonwell ─────────────────────────────────────
def test_ack_moonwell_stops_repause(monkeypatch):
    import core.kill_switch as ks
    from core.execution_paths import EXEC_PATH_PROTOCOL_MOONWELL as MWP
    monkeypatch.setattr(config, "KILL_SWITCH_SPLIT_MW", True)
    monkeypatch.setattr(config, "MOONWELL_MAX_DAILY_LOSS_USD", 5.0)
    monkeypatch.setattr(config, "MOONWELL_MAX_DAILY_RACE_LOSS_USD", 5.0)
    monkeypatch.setattr(ks.db, "insert_kill_switch", lambda *a, **k: None)
    monkeypatch.setattr(ks.db, "get_consecutive_reverts", lambda since=0.0, path=None, exclude_path=None: 0)
    monkeypatch.setattr(ks.db, "get_daily_win_usd", lambda path=None, since=0.0: 0.0)
    t_loss = 1000.0

    def loss(exclude_categories=(), path=None, exclude_path=None, since=0.0):
        return 16.77 if since < t_loss else 0.0                  # три реверта 13:32 — до квитирования

    monkeypatch.setattr(ks.db, "get_daily_loss_usd", loss)
    ks.MW_PAUSED_UNTIL, ks.MW_ACK_SINCE = 0.0, 0.0
    sw = ks.KillSwitch()
    sw._check_moonwell(2000.0)
    assert ks.MW_PAUSED_UNTIL > 0                                # без квитирования — пауза
    ks.ack_moonwell(now=t_loss + 1)
    assert ks.MW_PAUSED_UNTIL == 0.0
    sw._check_moonwell(t_loss + 2)
    assert ks.MW_PAUSED_UNTIL == 0.0                             # прошлый лосс не перезапускает паузу
    ks.MW_ACK_SINCE = 0.0


# ── MWV4: граница redeem в старших битах deadline ────────────────────────────
def test_pack_deadline_only_with_v4(monkeypatch):
    monkeypatch.setattr(config, "MOONWELL_CONTRACT_V4", False)
    assert shot.pack_deadline(1794576774, 5 * 10 ** 16) == 1794576774            # V3: как было
    monkeypatch.setattr(config, "MOONWELL_CONTRACT_V4", True)
    d = shot.pack_deadline(1794576774, 5 * 10 ** 16)
    assert d & ((1 << 64) - 1) == 1794576774 and d >> 128 == 5 * 10 ** 16
    assert shot.pack_deadline(1794576774, 0) == 1794576774                       # без границы — чистый ts


def test_floor_and_calldata_carry_floor(monkeypatch):
    from eth_abi import decode
    monkeypatch.setattr(config, "MOONWELL_CONTRACT_V4", True)
    monkeypatch.setattr(config, "MOONWELL_MIN_REDEEM_FRAC", 0.5)
    assert shot.floor_redeem({"redeem": 10 ** 17}) == 5 * 10 ** 16
    cd = shot.encode_liquidate(ML, MC, "0x" + "37" * 20, 227_528_258, 500_122, 1794576774, [], {}, 5 * 10 ** 16)
    assert cd[:4] == shot.LIQUIDATE_SELECTOR                                      # ABI/селектор V3 = V4
    args = decode(["address", "address", "address", "uint256", "uint256", "uint256",
                   "(uint256,(uint8,address,address,bytes)[])[]"], cd[4:])
    assert args[5] >> 128 == 5 * 10 ** 16 and args[5] & ((1 << 64) - 1) == 1794576774
    paid = shot.encode_liquidate_paid(ML, MC, "0x" + "37" * 20, 1, 1, 7, "0x" + "aa" * 20, [], {}, 3)
    pargs = decode(["address", "address", "address", "uint256", "uint256", "uint256", "address",
                    "(uint256,(uint8,address,address,bytes)[])[]"], paid[4:])
    assert pargs[5] == 7 | (3 << 128)


def test_skip_9_is_race():
    assert rc._MW_SKIP_CATEGORY[9][0] == "competitor" and shot.SKIP_NAMES[9] == "shrunk"
