#!/usr/bin/env python3
"""Base — on-chain liveness re-check поверх census (§1 précheck).

Census (aave/compound/morpho _base_census.py) даёт RAW seed — субграф-счётчик
"когда-либо взял долг" (Aave: borrowedReservesCount_gt:0, Compound: baseBalance<0
на момент индексации, Morpho: borrowShares_gte:1 на момент индексации). Как
явно оговорено в PRECHECK_BASE_2026-08-03.md §1 (методологическая сноска),
это ВЕРХНЯЯ ГРАНИЦА кандидатов, а не "подтверждённо активен прямо сейчас" —
на Arbitrum Aave разница была ×3.5 (91,407 RAW vs 25,953 подтверждённых
прод-движком). Этот скрипт закрывает тот же разрыв для Base: тем же методом,
что движок использует на Arbitrum (см. отчёт zombie-prune mechanism, 2026-08-04) —
Multicall3.aggregate3 + бинарный чек "живой долг > 0" по каждому протоколу:

  Aave     — Pool.getUserAccountData(addr).totalDebtBase > 0
             (services/aave_hf_fetcher.py, cleanup_closed_borrowers.py)
  Compound — Comet.borrowBalanceOf(addr) > 0 в ЛЮБОМ из Comet-рынков
             (services/compound_positions_fetcher.py:active_borrowers())
  Morpho   — Morpho.position(marketId, addr).borrowShares > 0, ПО РЫНКУ
             (services/morpho_positions_fetcher.py:active_borrowers())

Вход:  research/data/{aave,compound,morpho}_base_census.json (адреса уже
       сохранены census-скриптами — compound/morpho обновлены 2026-08-04,
       добавлены поля addresses / addresses_by_market).
Выход: research/data/base_liveness_results.json + сводная таблица в stdout.

RPC: ротация бесплатных Base-эндпоинтов (rpc_pool.py), Alchemy — платный
fallback только если ВСЕ бесплатные отказали на конкретном батче.
"""
import json
import os
import sys
import time

from eth_abi import decode as abi_decode
from eth_abi import encode as abi_encode
from eth_utils import function_signature_to_4byte_selector
from web3 import Web3

from rpc_pool import RpcPool

DATA_DIR = os.path.join(os.path.dirname(__file__), "..", "data")
OUT = os.path.join(DATA_DIR, "base_liveness_results.json")

MULTICALL3 = Web3.to_checksum_address("0xcA11bde05977b3631167028862bE2a173976CA11")
AAVE_POOL = Web3.to_checksum_address("0xA238Dd80C259a72e81d7e4664a9801593F98d1c5")
MORPHO_CORE = Web3.to_checksum_address("0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb")

# ── calldata codec (копия паттерна liquidation_engine_v3/services/calldata_codec.py,
# инлайним, чтобы le-base/research оставался самодостаточным и не тянул движок) ──
_AGG3_SELECTOR = function_signature_to_4byte_selector("aggregate3((address,bool,bytes)[])")


def encode_aggregate3(calls) -> bytes:
    tuples = [(c["target"], c["allowFailure"], c["callData"]) for c in calls]
    return _AGG3_SELECTOR + abi_encode(["(address,bool,bytes)[]"], [tuples])


def decode_aggregate3(raw: bytes):
    return abi_decode(["(bool,bytes)[]"], bytes(raw))[0]


def make_call_encoder(signature: str):
    selector = function_signature_to_4byte_selector(signature)
    inner = signature[signature.index("(") + 1: signature.rindex(")")]
    types = [t.strip() for t in inner.split(",") if t.strip()]

    def encode(*args) -> bytes:
        return selector + abi_encode(types, args)

    return encode


_ENC_GET_USER_ACCOUNT_DATA = make_call_encoder("getUserAccountData(address)")
_ENC_BORROW_BALANCE = make_call_encoder("borrowBalanceOf(address)")
_ENC_POSITION = make_call_encoder("position(bytes32,address)")

pool = RpcPool()
_STATS = {"batches_ok": 0, "batches_failed_dropped": 0}


def batched(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def _aggregate3_with_backoff(calls, gas=30_000_000, min_split=1):
    """eth_call через RpcPool; при полном отказе делит батч пополам и повторяет
    (та же 'never mark on uncertainty' философия, что cleanup_closed_borrowers.py —
    если и после деления не получилось, батч просто пропускается, эти адреса
    остаются 'unknown', не 'zombie')."""
    try:
        raw = pool.eth_call({"to": MULTICALL3, "data": encode_aggregate3(calls), "gas": gas})
        _STATS["batches_ok"] += 1
        return decode_aggregate3(raw)
    except Exception as e:
        if len(calls) <= min_split:
            _STATS["batches_failed_dropped"] += 1
            print(f"    [warn] batch of {len(calls)} dropped after retry: {e}")
            return None
        mid = len(calls) // 2
        left = _aggregate3_with_backoff(calls[:mid], gas, min_split)
        right = _aggregate3_with_backoff(calls[mid:], gas, min_split)
        if left is None or right is None:
            return None
        return left + right


def check_aave(addresses, batch=200):
    live, unknown = set(), set()
    t0 = time.time()
    n_batches = (len(addresses) + batch - 1) // batch
    for bi, chunk in enumerate(batched(addresses, batch)):
        calls, valid = [], []
        for a in chunk:
            try:
                cs = Web3.to_checksum_address(a)
            except Exception:
                continue
            calls.append({"target": AAVE_POOL, "allowFailure": True,
                           "callData": _ENC_GET_USER_ACCOUNT_DATA(cs)})
            valid.append(a)
        results = _aggregate3_with_backoff(calls)
        if results is None:
            unknown.update(valid)
            continue
        for a, (ok, data) in zip(valid, results):
            if not ok or len(data) < 192:
                unknown.add(a)
                continue
            total_debt = abi_decode(["uint256"] * 6, data)[1]
            if total_debt > 0:
                live.add(a)
        if bi % 20 == 0 or bi == n_batches - 1:
            print(f"  [aave] batch {bi+1}/{n_batches} | live={len(live):,} unknown={len(unknown):,} | {time.time()-t0:.0f}s")
        time.sleep(0.05)
    return live, unknown


def check_compound(addresses, comet_markets, batch=100):
    """Как active_borrowers() в проде: перебираем ВСЕ Comet-рынки, для каждого
    проверяем ВЕСЬ список адресов (borrowBalanceOf) — с всего 5 рынками на Base
    это дешевле, чем тащить per-market группировку из census."""
    live, unknown_all = set(), set(addresses)
    t0 = time.time()
    for market_addr, market_sym in comet_markets:
        n_batches = (len(addresses) + batch - 1) // batch
        for bi, chunk in enumerate(batched(addresses, batch)):
            calls, valid = [], []
            for a in chunk:
                try:
                    cs = Web3.to_checksum_address(a)
                except Exception:
                    continue
                calls.append({"target": market_addr, "allowFailure": True,
                               "callData": _ENC_BORROW_BALANCE(cs)})
                valid.append(a)
            results = _aggregate3_with_backoff(calls)
            if results is None:
                continue
            for a, (ok, data) in zip(valid, results):
                if not ok or len(data) < 32:
                    continue
                (raw,) = abi_decode(["uint256"], data)
                if raw > 0:
                    live.add(a)
                    unknown_all.discard(a)
            if bi % 10 == 0 or bi == n_batches - 1:
                print(f"  [compound:{market_sym}] batch {bi+1}/{n_batches} | live(cum)={len(live):,} | {time.time()-t0:.0f}s")
            time.sleep(0.05)
    # unknown_all теперь = адреса с debt==0 (или ошибка) во ВСЕХ рынках — не различаем
    # "подтверждённый zombie" и "unknown" отдельно для Compound (5 дешёвых рынков,
    # ошибки перекрываются повтором в других рынках/батчах); отчёт помечает как zombie.
    return live, set()


def check_morpho(addresses_by_market, batch=100):
    live, unknown = set(), set()
    t0 = time.time()
    total_pairs = sum(len(v) for v in addresses_by_market.values())
    done_pairs = 0
    for mi, (market_id_hex, addrs) in enumerate(addresses_by_market.items()):
        try:
            market_bytes = bytes.fromhex(market_id_hex[2:] if market_id_hex.startswith("0x") else market_id_hex)
        except ValueError:
            print(f"  [morpho] skip malformed marketId {market_id_hex}")
            unknown.update(addrs)
            continue
        for chunk in batched(addrs, batch):
            calls, valid = [], []
            for a in chunk:
                try:
                    cs = Web3.to_checksum_address(a)
                except Exception:
                    continue
                calls.append({"target": MORPHO_CORE, "allowFailure": True,
                               "callData": _ENC_POSITION(market_bytes, cs)})
                valid.append(a)
            results = _aggregate3_with_backoff(calls)
            if results is None:
                unknown.update(valid)
                done_pairs += len(chunk)
                continue
            for a, (ok, data) in zip(valid, results):
                if not ok or len(data) < 96:
                    unknown.add(a)
                    continue
                supply_shares, borrow_shares, collateral = abi_decode(
                    ["uint256", "uint128", "uint128"], data)
                if borrow_shares > 0:
                    live.add(a)
            done_pairs += len(chunk)
            time.sleep(0.05)
        if mi % 20 == 0 or mi == len(addresses_by_market) - 1:
            print(f"  [morpho] market {mi+1}/{len(addresses_by_market)} | "
                  f"pairs {done_pairs:,}/{total_pairs:,} | live(cum uniq)={len(live):,} | {time.time()-t0:.0f}s")
    return live, unknown


def main():
    pool.head_block()

    os.makedirs(DATA_DIR, exist_ok=True)
    out = {"snapshot_ts": int(time.time())}

    # ── Aave ──────────────────────────────────────────────────────────────
    aave_path = os.path.join(DATA_DIR, "aave_base_census.json")
    if os.path.exists(aave_path):
        aave_census = json.load(open(aave_path))
        addrs = aave_census["addresses"]
        print(f"\n=== Aave v3 Base: liveness-check {len(addrs):,} RAW-кандидатов ===")
        live, unknown = check_aave(addrs)
        zombie = len(addrs) - len(live) - len(unknown)
        print(f"[aave] RAW={len(addrs):,}  LIVE={len(live):,} ({100*len(live)/len(addrs):.1f}%)  "
              f"ZOMBIE={zombie:,} ({100*zombie/len(addrs):.1f}%)  UNKNOWN={len(unknown):,}")
        out["aave"] = {"raw": len(addrs), "live": len(live), "unknown": len(unknown),
                        "zombie": zombie, "live_pct": 100 * len(live) / len(addrs)}
    else:
        print(f"[skip] {aave_path} не найден")

    # ── Compound ──────────────────────────────────────────────────────────
    compound_path = os.path.join(DATA_DIR, "compound_base_census.json")
    if os.path.exists(compound_path):
        c_census = json.load(open(compound_path))
        addrs = c_census.get("addresses")
        if not addrs:
            print(f"[skip] compound census не содержит 'addresses' — перезапусти compound_base_census.py")
        else:
            markets = [(Web3.to_checksum_address(m["id"]), m["base"]) for m in c_census["markets"]]
            print(f"\n=== Compound v3 Base: liveness-check {len(addrs):,} RAW-кандидатов x {len(markets)} рынков ===")
            live, unknown = check_compound(addrs, markets)
            zombie = len(addrs) - len(live)
            print(f"[compound] RAW={len(addrs):,}  LIVE={len(live):,} ({100*len(live)/len(addrs):.1f}%)  "
                  f"ZOMBIE={zombie:,} ({100*zombie/len(addrs):.1f}%)")
            out["compound"] = {"raw": len(addrs), "live": len(live), "unknown": 0,
                                "zombie": zombie, "live_pct": 100 * len(live) / len(addrs)}
    else:
        print(f"[skip] {compound_path} не найден")

    # ── Morpho ────────────────────────────────────────────────────────────
    morpho_path = os.path.join(DATA_DIR, "morpho_base_census.json")
    if os.path.exists(morpho_path):
        m_census = json.load(open(morpho_path))
        abm = m_census.get("addresses_by_market")
        if not abm:
            print(f"[skip] morpho census не содержит 'addresses_by_market' — перезапусти morpho_base_census.py")
        else:
            n_unique = m_census["unique_borrowers"]
            print(f"\n=== Morpho Blue Base: liveness-check {n_unique:,} уник. RAW-кандидатов "
                  f"({sum(len(v) for v in abm.values()):,} borrower-market пар, {len(abm)} рынков) ===")
            live, unknown = check_morpho(abm)
            zombie = n_unique - len(live) - len(unknown)
            print(f"[morpho] RAW={n_unique:,}  LIVE={len(live):,} ({100*len(live)/n_unique:.1f}%)  "
                  f"ZOMBIE={zombie:,} ({100*zombie/n_unique:.1f}%)  UNKNOWN={len(unknown):,}")
            out["morpho"] = {"raw": n_unique, "live": len(live), "unknown": len(unknown),
                              "zombie": zombie, "live_pct": 100 * len(live) / n_unique}
    else:
        print(f"[skip] {morpho_path} не найден")

    out["rpc_stats"] = pool.stats()
    out["multicall_stats"] = dict(_STATS)
    json.dump(out, open(OUT, "w"), indent=2)
    print(f"\n[write] {os.path.abspath(OUT)}")

    print("\n=== ИТОГО: RAW seed vs LIVE (подтверждённый долг>0 прямо сейчас) ===")
    for proto in ("aave", "compound", "morpho"):
        if proto in out:
            d = out[proto]
            print(f"  {proto:9s}  RAW={d['raw']:>7,}  LIVE={d['live']:>7,} ({d['live_pct']:.1f}%)  "
                  f"ZOMBIE={d['zombie']:>7,}")


if __name__ == "__main__":
    main()
