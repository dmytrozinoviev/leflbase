"""
B7a (ревью le-base 27.09 §4.6) — упаковка position() через рынки.

Было: батч position() собирался ВНУТРИ рынка (≤50 адресов), плюс aggregate3 состояния ВСЕХ
рынков реестра на каждый скан. Скан 400 заёмщиков по ~100 рынкам = ~100 запросов по 2–5
подвызовов; на проде `refreshed=400 … rpc=149 in 50s` при лимите пула 3 req/s.
Стало (флаг MORPHO_POS_PACK): пары (рынок, заёмщик) всех рынков — в aggregate3 по
MORPHO_POS_PACK_CALLS подвызовов; состояние — только у затронутых рынков.

Фейковый узел декодирует входящий aggregate3 и отвечает по каждому подвызову, поэтому один
сценарий гоняется при флаге off и on: результат обязан совпасть, число запросов — упасть.
"""

from __future__ import annotations

import random

import pytest
from eth_abi import decode as abi_decode, encode as abi_encode
from web3 import Web3

import config
import services.morpho_positions_fetcher as mf
from services.morpho_positions_fetcher import (
    MorphoPositionsFetcher, clear_markets, register_markets,
)

WETH = "0x4200000000000000000000000000000000000006"
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
IRM = "0x0000000000000000000000000000000000000B00"
LLTV_86 = 860000000000000000
PRICE = 2000 * 10**24                       # 1 WETH = 2000 USDC (oracle 1e36 scale)

_SEL_MARKET = Web3.keccak(text="market(bytes32)")[:4]
_SEL_POSITION = Web3.keccak(text="position(bytes32,address)")[:4]
_SEL_PRICE = Web3.keccak(text="price()")[:4]


def _mid(tag: str) -> str:
    return Web3.keccak(text=tag).hex().removeprefix("0x")


def _addr(i: int) -> str:
    return Web3.to_checksum_address("0x" + f"{i:040x}")


class _Chain:
    """Фейковый узел: aggregate3 → ответ по каждому подвызову.
    positions: {(mid_hex, checksum): (borrow_shares, collateral)}; неизвестная пара = нули.
    bad_oracles: оракулы, чей price() ревертит; fail_calls: номера eth_call (с 0), которые
    падают исключением; truncate: номера eth_call, в ответе которых срезан последний результат."""

    def __init__(self, positions, bad_oracles=(), fail_calls=(), truncate=()):
        self.positions = positions
        self.bad_oracles = {o.lower() for o in bad_oracles}
        self.fail_calls = set(fail_calls)
        self.truncate = set(truncate)
        self.log = []                      # [(kind, n_subcalls)] kind: state|position|mixed
        self.eth = self

    def call(self, tx):
        i = len(self.log)
        data = tx["data"]
        (subcalls,) = abi_decode(["(address,bool,bytes)[]"], bytes(data)[4:])
        kinds = set()
        out = []
        for target, _allow, cd in subcalls:
            sel, args = cd[:4], cd[4:]
            if sel == _SEL_MARKET:
                kinds.add("state")
                out.append((True, abi_encode(["uint128"] * 6, [0, 0, 10**12, 10**12, 0, 0])))
            elif sel == _SEL_PRICE:
                kinds.add("state")
                if target.lower() in self.bad_oracles:
                    out.append((False, b""))
                else:
                    out.append((True, abi_encode(["uint256"], [PRICE])))
            elif sel == _SEL_POSITION:
                kinds.add("position")
                mid_b, who = abi_decode(["bytes32", "address"], args)
                bs, coll = self.positions.get((mid_b.hex(), Web3.to_checksum_address(who)), (0, 0))
                out.append((True, abi_encode(["uint256", "uint128", "uint128"], [0, bs, coll])))
            else:
                raise AssertionError(f"unexpected selector {sel.hex()}")
        self.log.append(("mixed" if len(kinds) > 1 else kinds.pop(), len(subcalls)))
        if i in self.fail_calls:
            raise RuntimeError("429 too many requests")
        if i in self.truncate:
            out = out[:-1]
        return abi_encode(["(bool,bytes)[]"], [out])

    def n(self, kind):
        return sum(1 for k, _ in self.log if k == kind)

    def subcalls(self, kind):
        return [n for k, n in self.log if k == kind]


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    clear_markets()
    monkeypatch.setattr(mf, "get_price", lambda s: {"WETH": 2000.0, "USDC": 1.0}.get(s, 0.0))
    monkeypatch.setattr(mf, "acquire_cold_slot", lambda: None)
    monkeypatch.setattr(mf, "on_cold_429", lambda e, w3: None)
    monkeypatch.setattr(config, "MORPHO_POS_PACK", False, raising=False)
    monkeypatch.setattr(config, "MORPHO_POS_PACK_CALLS", 400, raising=False)
    mf.pos_rpc_stats(reset=True)
    yield
    clear_markets()


def _market_set(n_markets: int, n_untouched: int = 0):
    """n_markets рынков WETH/USDC со своими оракулами (+ n_untouched рынков без наших заёмщиков)."""
    mids = {}
    for k in range(n_markets + n_untouched):
        mid = _mid(f"m{k}")
        mids[mid] = {"loanToken": USDC, "collateralToken": WETH,
                     "oracle": _addr(0xA000 + k), "irm": IRM, "lltv_wad": LLTV_86}
    register_markets(mids)
    return list(mids)[:n_markets], list(mids)[n_markets:]


def _scenario(n_markets=3, per_market=2, n_untouched=1):
    """Заёмщики по рынкам: чётные — ликвидируемые (HF≈0.905), нечётные — здоровые (HF≈5.7)."""
    touched, untouched = _market_set(n_markets, n_untouched)
    positions, scoped, addrs = {}, {}, []
    i = 1
    for mid in touched:
        for _ in range(per_market):
            a = _addr(i)
            bs = 1900 * 10**6 if i % 2 == 0 else 300 * 10**6
            positions[(mid, a)] = (bs, 10**18)
            scoped.setdefault(mid, []).append(a)
            addrs.append(a)
            i += 1
    return touched, untouched, positions, scoped, addrs


def _run(positions, scoped, addrs, packed, pack_calls=400, **chain_kw):
    config.MORPHO_POS_PACK = packed
    config.MORPHO_POS_PACK_CALLS = pack_calls
    chain = _Chain(positions, **chain_kw)
    f = MorphoPositionsFetcher(chain, skip_throttle=False)
    best, unread = f.fetch_multi_user_positions_ex(addrs, market_borrowers=scoped)
    return chain, best, unread


def _summary(best):
    return {a: (round(r[0]["health_factor"], 9), r[0]["market_id"]) if r else None
            for a, r in best.items()}


# ── 1. Флаг off — как было: состояние всего реестра + запрос на каждый рынок ────────────────
def test_flag_off_is_per_market_as_before():
    touched, untouched, positions, scoped, addrs = _scenario(n_markets=3, per_market=2, n_untouched=1)
    chain, best, unread = _run(positions, scoped, addrs, packed=False)
    assert chain.n("state") == 1
    assert chain.subcalls("state") == [2 * 4]          # все 4 рынка реестра, включая незатронутый
    assert chain.subcalls("position") == [2, 2, 2]     # по запросу на рынок
    assert unread == set()
    assert sum(1 for r in best.values() if r) == 3     # чётные адреса — ликвидируемые


# ── 2. Флаг on — тот же результат, один позиционный запрос, состояние только затронутых ─────
def test_flag_on_same_result_fewer_calls():
    _t, _u, positions, scoped, addrs = _scenario(n_markets=3, per_market=2, n_untouched=5)
    off_chain, off_best, off_unread = _run(positions, scoped, addrs, packed=False)
    on_chain, on_best, on_unread = _run(positions, scoped, addrs, packed=True)

    assert _summary(on_best) == _summary(off_best)
    assert on_unread == off_unread == set()
    assert on_chain.subcalls("position") == [6]
    assert on_chain.subcalls("state") == [2 * 3]       # 5 незатронутых рынков не читаются
    assert off_chain.subcalls("state") == [2 * 8]


# ── 3. Кап пакета режет на несколько запросов, результат не меняется ────────────────────────
def test_pack_cap_splits_into_chunks():
    _t, _u, positions, scoped, addrs = _scenario(n_markets=3, per_market=3)
    _c, off_best, _ = _run(positions, scoped, addrs, packed=False)
    chain, best, unread = _run(positions, scoped, addrs, packed=True, pack_calls=4)
    assert chain.subcalls("position") == [4, 4, 1]
    assert _summary(best) == _summary(off_best)
    assert unread == set()


# ── 4. Обрезанный ответ (результатов меньше подвызовов) — сбой пакета, а не «позиции пусты» ──
def test_truncated_pack_raises_not_silent_empty():
    _t, _u, positions, scoped, addrs = _scenario(n_markets=2, per_market=2)
    with pytest.raises(ValueError, match="results"):
        _run(positions, scoped, addrs, packed=True, truncate={1})   # 0 = состояние, 1 = пакет


# ── 5. RPC-сбой пакета пробрасывается (вызывающий ротирует узел), как у _batch_positions ─────
def test_rpc_failure_propagates():
    _t, _u, positions, scoped, addrs = _scenario(n_markets=2, per_market=2)
    with pytest.raises(RuntimeError):
        _run(positions, scoped, addrs, packed=True, fail_calls={1})


# ── 6. Нечитаемый рынок: его заёмщики unread, position() по нему даже не спрашиваем ─────────
def test_unreadable_market_in_pack():
    touched, _u, positions, scoped, addrs = _scenario(n_markets=2, per_market=2)
    bad_oracle = _addr(0xA000)                          # оракул первого рынка
    chain, best, unread = _run(positions, scoped, addrs, packed=True, bad_oracles={bad_oracle})
    assert unread == set(scoped[touched[0]])
    assert chain.subcalls("position") == [2]            # только второй рынок
    assert all(best[a] == [] for a in scoped[touched[0]])


# ── 7. Сбойный подвызов position() — unread ровно этот адрес ────────────────────────────────
def test_failed_subcall_marks_only_that_pair():
    touched, _u, positions, scoped, addrs = _scenario(n_markets=2, per_market=2)
    victim = scoped[touched[1]][1]

    class _Chain1(_Chain):
        def call(self, tx):
            raw = super().call(tx)
            if self.log[-1][0] != "position":
                return raw
            (res,) = abi_decode(["(bool,bytes)[]"], bytes(raw))
            res = list(res)
            res[3] = (False, b"")                         # 4-я пара пакета = victim
            return abi_encode(["(bool,bytes)[]"], [res])

    config.MORPHO_POS_PACK = True
    chain = _Chain1(positions)
    best, unread = MorphoPositionsFetcher(chain, skip_throttle=True) \
        .fetch_multi_user_positions_ex(addrs, market_borrowers=scoped)
    assert unread == {victim}


# ── 8. active_pairs_ex (census): упакован, best-effort, ключи рынков — как у вызывающего ─────
def test_active_pairs_packed_matches_off_and_is_best_effort():
    touched, _u, positions, scoped, _addrs = _scenario(n_markets=3, per_market=2)
    # у половины долг погашен
    for k in list(positions)[::2]:
        positions[k] = (0, positions[k][1])
    mb = {"0x" + mid: set(a) for mid, a in scoped.items()}   # вызывающий передаёт 0x-ключи

    config.MORPHO_POS_PACK = False
    off = MorphoPositionsFetcher(_Chain(positions), skip_throttle=True).active_pairs_ex(mb)
    config.MORPHO_POS_PACK = True
    on_chain = _Chain(positions)
    on = MorphoPositionsFetcher(on_chain, skip_throttle=True).active_pairs_ex(mb)
    assert on == off
    assert set(on[0]) <= set(mb)                         # ключи — исходные, с 0x
    assert on_chain.subcalls("position") == [6]

    # упал первый из двух пакетов → его пары unread, второй пакет живой
    config.MORPHO_POS_PACK_CALLS = 3
    by_market, unread = MorphoPositionsFetcher(
        _Chain(positions, fail_calls={0}), skip_throttle=True).active_pairs_ex(mb)
    assert len(unread) == 3
    assert sum(len(s) for s in by_market.values()) == \
        sum(1 for (m, a), (bs, _c) in positions.items() if bs > 0 and a not in unread)


# ── 9. Счётчик «позиций на запрос» — в обоих состояниях, только троттлинговый путь ─────────
def test_pos_rpc_stats_both_states_and_skip_throttle():
    _t, _u, positions, scoped, addrs = _scenario(n_markets=4, per_market=3)
    mf.pos_rpc_stats(reset=True)
    _run(positions, scoped, addrs, packed=False)
    assert mf.pos_rpc_stats(reset=True) == {"calls": 4, "subcalls": 12}
    _run(positions, scoped, addrs, packed=True)
    assert mf.pos_rpc_stats(reset=True) == {"calls": 1, "subcalls": 12}
    config.MORPHO_POS_PACK = True
    MorphoPositionsFetcher(_Chain(positions), skip_throttle=True) \
        .fetch_multi_user_positions_ex(addrs, market_borrowers=scoped)
    assert mf.pos_rpc_stats() == {"calls": 0, "subcalls": 0}   # attack-путь не в счёт пула


# ── 10. Реплей формы прода: проход шедулера 400 due + 300 допуска по ~100/150 рынкам ────────
def test_scheduler_pass_request_count_replay():
    """Heartbeat 15.09: `refreshed=400 … rpc=149 in 50s, loop=17.0s` — ~50 запросов на проход
    при лимите 3 req/s. Здесь та же форма: 343 рынка в реестре, due 400 по 100 рынкам,
    допуск 300 по 150 рынкам. Флаг off → 2 + 100 + 150 запросов; on → 2 + 1 + 1."""
    rng = random.Random(15_09)
    touched, _u = _market_set(250, n_untouched=93)
    positions, due_scoped, adm_scoped = {}, {}, {}
    for i in range(400):
        mid = touched[i % 100]
        a = _addr(10_000 + i)
        positions[(mid, a)] = (rng.choice([300, 1900]) * 10**6, 10**18)
        due_scoped.setdefault(mid, []).append(a)
    for i in range(300):
        mid = touched[100 + i % 150]
        a = _addr(20_000 + i)
        positions[(mid, a)] = (rng.choice([300, 1900]) * 10**6, 10**18)
        adm_scoped.setdefault(mid, []).append(a)

    counts, results = {}, {}
    for packed in (False, True):
        config.MORPHO_POS_PACK = packed
        chain = _Chain(positions)
        f = MorphoPositionsFetcher(chain, skip_throttle=True)
        r1 = f.fetch_multi_user_positions_ex(
            [a for v in due_scoped.values() for a in v], market_borrowers=due_scoped)
        r2 = f.fetch_multi_user_positions_ex(
            [a for v in adm_scoped.values() for a in v], market_borrowers=adm_scoped)
        counts[packed] = (len(chain.log), sum(n for _k, n in chain.log))
        results[packed] = (_summary(r1[0]), r1[1], _summary(r2[0]), r2[1])

    assert results[True] == results[False]
    assert counts[False][0] == 2 + 100 + 150
    assert counts[True][0] == 2 + 1 + 1
    # и подвызовов меньше: состояние 250 затронутых рынков вместо 2 × 343
    assert counts[True][1] < counts[False][1]


# ── 11. Размеры проходов — из config (дефолты = прежние константы) ──────────────────────────
def test_scheduler_sizes_from_config():
    import workers.morpho_scan_worker as sw
    assert sw._ADMISSION_BATCH == int(config.MORPHO_ADMISSION_BATCH)
    assert sw._REFRESH_CAP == int(config.MORPHO_REFRESH_CAP)
    import os
    if "MORPHO_ADMISSION_BATCH" not in os.environ:
        assert sw._ADMISSION_BATCH == 300
    if "MORPHO_REFRESH_CAP" not in os.environ:
        assert sw._REFRESH_CAP == 400
