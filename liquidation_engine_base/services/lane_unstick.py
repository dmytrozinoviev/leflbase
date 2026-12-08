"""SNC (09.11): застрявший nonce полосы пула — снять пустой tx себе тем же nonce.

KEY_1 08.11 21:57 → 09.11 07:18: tx nonce 314 (выстрел пролива) осталась в пуле секвенсера — баланс полосы после
пролива (0.0006 ETH) не покрывал её лимит × maxFee, а выкидывать её секвенсер не стал. Каждый новый выстрел полосы
получал `replacement transaction underpriced` (ставка ниже застрявшей), ресинк возвращал nonce на 314 — 9 ч полоса
мертва (MW paid cbBTC $71, reactive $5.5, путь 2 cbETH $54). Снятие руками (scripts/cancel_stuck_nonce.py) — 5 gwei,
за 314 исполнились ждавшие 315–321 (MorphoSkipped, $0.24).

Признак: счётчик цепи полосы стоит ≥ LANE_UNSTICK_MIN_SEC, а за это время ≥ LANE_UNSTICK_HITS выстрелов этой полосы
не легли (timeout / broadcast_fail с nonce ≥ счётчика). Живой выстрел ложится за 0.2–2 с — 60 с стоящего счётчика
при попытках означает пробку, а не гонку. Снятие: перевод 0 себе, 21k газа, maxFee ступенями (отказ секвенсера
бесплатен) в пределах min(баланс, LANE_UNSTICK_MAX_USD). Строки `[UNSTICK] …`. Откат — LANE_UNSTICK_ENABLED=0.
"""
from __future__ import annotations

import threading
import time

import config

_lock = threading.Lock()
_state: dict = {}          # addr.lower() → {"nonce": счётчик цепи, "hits": k, "t0": ts, "busy": bool, "last": ts}


def enabled() -> bool:
    return bool(getattr(config, "LANE_UNSTICK_ENABLED", True))


def note_miss(addr: str, tx_nonce: int, chain: int | None, now: float | None = None) -> bool:
    """Выстрел полосы не лёг (ресинк после timeout/broadcast_fail). True — запущено снятие."""
    if not enabled() or chain is None or tx_nonce < chain:
        return False
    now = time.time() if now is None else now
    a = addr.lower()
    with _lock:
        s = _state.get(a)
        if s is None or s["nonce"] != chain:
            _state[a] = {"nonce": chain, "hits": 1, "t0": now, "busy": False, "last": s["last"] if s else 0.0}
            return False
        s["hits"] += 1
        if (s["busy"] or s["hits"] < int(getattr(config, "LANE_UNSTICK_HITS", 2))
                or now - s["t0"] < float(getattr(config, "LANE_UNSTICK_MIN_SEC", 60.0))
                or now - s["last"] < float(getattr(config, "LANE_UNSTICK_COOLDOWN_SEC", 120.0))):
            return False
        s["busy"], s["last"] = True, now
        hits, since = s["hits"], now - s["t0"]
    print(f"[UNSTICK] {addr[:10]} счётчик цепи {chain} стоит {since:.0f} с, не легли {hits} выстрелов — снимаю nonce {chain}")
    threading.Thread(target=_run, args=(addr, chain), daemon=True, name="lane_unstick").start()
    return True


def fee_steps(bal_wei: int, base_wei: int, eth_usd: float) -> list:
    """Ступени maxFee (wei) для 21k-перевода: LANE_UNSTICK_STEPS_GWEI, не выше баланса и LANE_UNSTICK_MAX_USD."""
    steps = [float(x) for x in str(getattr(config, "LANE_UNSTICK_STEPS_GWEI", "1,3,8,20,50")).split(",") if x.strip()]
    cap = int(bal_wei) // 21_000
    max_usd = float(getattr(config, "LANE_UNSTICK_MAX_USD", 1.0))
    if eth_usd > 0:
        cap = min(cap, int(max_usd / eth_usd * 1e18 / 21_000))
    return [int(g * 1e9) for g in steps if int(g * 1e9) <= cap and int(g * 1e9) > 2 * int(base_wei)]


def _run(addr: str, nonce: int) -> None:
    try:
        _unstick(addr, nonce)
    except Exception as e:  # noqa: BLE001
        print(f"[UNSTICK] {addr[:10]} error: {type(e).__name__}: {str(e)[:140]}")
    finally:
        with _lock:
            s = _state.get(addr.lower())
            if s is not None:
                s["busy"] = False


def _unstick(addr: str, nonce: int) -> None:
    import requests

    from cache import operator_pool as _op_pool
    from cache.price_cache import get_price
    from services import validity_tx as _vt
    acct = next((a for a in _op_pool.list_operators() if a.address.lower() == addr.lower()), None)
    if acct is None:
        print(f"[UNSTICK] {addr[:10]} — полоса не в пуле операторов, снять нечем")
        return
    url = config.RPC_PUBLICNODE or config.RPC_NATIVE
    rpc = lambda m, p: requests.post(url, json={"jsonrpc": "2.0", "id": 1, "method": m, "params": p},  # noqa: E731
                                     timeout=4).json()["result"]
    n_now = _vt.chain_nonce(acct.address)
    if n_now is None or n_now != nonce:
        print(f"[UNSTICK] {addr[:10]} — счётчик цепи {n_now} ≠ {nonce}: пробка ушла сама")
        return
    bal = int(rpc("eth_getBalance", [acct.address, "latest"]), 16)
    base = int(rpc("eth_getBlockByNumber", ["latest", False])["baseFeePerGas"], 16)
    steps = fee_steps(bal, base, float(get_price("WETH") or 0.0))
    if not steps:
        print(f"[UNSTICK] {addr[:10]} — баланс {bal / 1e18:.6f} не держит даже нижнюю ступень — нужна ручная отмена")
        return
    for mf in steps:
        tx = {"to": acct.address, "value": 0, "data": b"", "gas": 21_000, "nonce": nonce, "chainId": config.CHAIN_ID,
              "type": 2, "maxPriorityFeePerGas": mf - 2 * base, "maxFeePerGas": mf}
        raw = "0x" + bytes(acct.sign_transaction(tx).raw_transaction).hex()
        try:
            r = requests.post(_vt.seq_url(), json={"jsonrpc": "2.0", "id": 1, "method": "eth_sendRawTransaction",
                                                    "params": [raw]}, timeout=4).json()
        except Exception as e:  # noqa: BLE001
            r = {"error": {"message": f"{type(e).__name__}: {str(e)[:80]}"}}
        if "error" in r:
            msg = str(r["error"].get("message", r["error"]))[:120]
            print(f"[UNSTICK] {addr[:10]} nonce={nonce} maxFee={mf / 1e9:g} gwei → отказ: {msg}")
            if "nonce too low" in msg:
                return
            continue
        print(f"[UNSTICK] {addr[:10]} nonce={nonce} maxFee={mf / 1e9:g} gwei → принято {r.get('result', '')[:18]}")
        t_end = time.time() + 20
        while time.time() < t_end:
            time.sleep(0.5)
            n2 = _vt.chain_nonce(acct.address)
            if n2 is not None and n2 > nonce:
                _op_pool.sync_chain_by_address(acct.address, n2, idle_sec=float("inf"))
                print(f"[UNSTICK] ✅ {addr[:10]} nonce {nonce} снят, счётчик цепи {n2} (за ним могли лечь ждавшие)")
                return
        print(f"[UNSTICK] {addr[:10]} замена принята, но за 20 с не легла")
        return
    print(f"[UNSTICK] {addr[:10]} все ступени до {steps[-1] / 1e9:g} gwei отвергнуты — нужна ручная отмена "
          f"(scripts/cancel_stuck_nonce.py, сначала пополнить полосу НЕЛЬЗЯ — исполнится застрявшая)")
