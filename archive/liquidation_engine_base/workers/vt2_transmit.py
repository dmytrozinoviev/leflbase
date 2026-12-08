"""VT2 (05.11): путь 2 (transmit OCR2 — cbETH, AERO) через validity tx — пачка V6 в ТОМ ЖЕ блоке, что transmit.

После Denim реакция на лог transmit ложится в N+2 (окно секвенсера). Здесь — стоящая условная tx: пачка V6 по
прогретым позициям одного рынка (svr_shot._warm, HF на цепи) с условием на СЛЕДУЮЩИЙ раунд фида:
    answer(R+1) — младшие 192 бита слота keccak(R+1, 12) агрегатора OCR2 — пересёк порог ликвидации (и ≠ 0)
и `block ≤ cur + VT2_LIFETIME_BLOCKS`. Секвенсер ставит её сразу за transmit (проба VT: 23/23 тот же блок, idx+1
при tip выше). Порог — closed form: HF ∝ ratio^e (svr_shot.round_state) ⇒ ликвидируема при ratio^e < 1/hf.

Цикл на ОДНОЙ полосе VT2_LANE (из пула выстрелов исключена — её nonce держит стоящая tx):
  • нет условной → выбрать рынок (сумма призов позиций в досягаемости VT2_REACH), подписать, отправить;
  • раунд R+1 пришёл (on_transmit), а tx не легла (цена не пересекла) → замена тем же nonce на R+2 (tip ×VT_REPLACE_BUMP);
  • срок вышел → квитанции нет — nonce откат, новый цикл; легла — nonce израсходован.
Одна условная tx на полосе: nonce следующей встал бы за ней. Раскладка слотов проверяется на старте актива
(latestRound()/latestAnswer() против hotVars/слота), не совпало — актив пропускается.
"""
from __future__ import annotations

import threading
import time

import config

U192 = (1 << 192) - 1
OCR2_TX_MAP_SLOT = 12
_SEL_LATEST_ROUND = "0x668a0f02"
_SEL_LATEST_ANSWER = "0x50d25bcd"

_lock = threading.Lock()
_lane_acct = [None]
_lane_lock = threading.Lock()
_layout_ok: dict = {}                 # agg → True/False
_pending: dict = {}                   # {"asset","agg","round","nonce","h","ub","tip","market","n","thr","dir","t"}
_scan_at = [0.0]                      # время последнего скана без цели (VT2_SCAN_SEC)
_stale = threading.Event()            # on_transmit: раунд нашего актива сменился — проверить/заменить
_stats = {"placed": 0, "replaced": 0, "renewed": 0, "landed": 0, "expired": 0, "skips": {}}


def guard_mode() -> bool:
    """VT2G (16.11): одна цель на tx со стражем цели и пулов — проигрыш бесплатный (config, раздел VT2G)."""
    return bool(getattr(config, "VT2G_ENABLED", False))


def _stop_path() -> str:
    import os
    p = str(getattr(config, "VT2G_STOP_FILE", "data/vt2g_stop.json") or "data/vt2g_stop.json")
    return p if os.path.isabs(p) else os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), p)


def g_stopped() -> dict | None:
    """Стоп VT2G после пустой посадки — до ручного снятия (удалить файл + restart не нужен: читается на каждом шаге)."""
    import json
    import os
    p = _stop_path()
    if not os.path.exists(p):
        return None
    try:
        return json.load(open(p)) or {"why": "?"}
    except Exception:
        return {"why": "файл стопа не читается"}


def _g_stop(why: str, extra: dict | None = None) -> None:
    import json
    import os
    d = {"why": why, "t": time.time(), **(extra or {})}
    try:
        os.makedirs(os.path.dirname(_stop_path()), exist_ok=True)
        with open(_stop_path(), "w") as f:
            json.dump(d, f)
    except Exception as e:
        print(f"[VT2G] stop file error: {type(e).__name__}: {str(e)[:100]}")
    print(f"[VT2G] STOP: {why} — снять: rm {_stop_path()}")
    try:
        from tg import notifier
        notifier.send_direct(f"🛑 <b>[MORPHO] VT2G остановлен</b>\n{why}\nСнять: <code>rm {_stop_path()}</code>")
    except Exception:
        pass


def enabled() -> bool:
    if not bool(getattr(config, "VT2_ENABLED", False)) or not (getattr(config, "VT2_LANE", "") or "").strip():
        return False
    if guard_mode() and g_stopped():
        return False
    from workers import v6_batch
    if not v6_batch.contract():
        return False
    try:
        from services import base_time as _bt
        return _bt.denim_on()
    except Exception:
        return False


def _skip(why: str) -> None:
    with _lock:
        _stats["skips"][why] = _stats["skips"].get(why, 0) + 1


_gskip_last: dict = {}


def _gskip(borrower: str, prize: float, why: str) -> None:
    """VSL (20.11, пролив 15:10): отказ VT2G по цели — в журнал (приз ≥ VT2G_SKIP_LOG_MIN_USD, раз в 30 с на цель×причину).
    Было: писались только отказы симуляции — не видно, почему за 12 с до transmit ушли с цели $2.3k на цель $37."""
    _skip(why)
    if prize < float(getattr(config, "VT2G_SKIP_LOG_MIN_USD", 100.0)):
        return
    k, now = (borrower.lower(), why), time.time()
    with _lock:
        if now - _gskip_last.get(k, 0.0) < 30.0:
            return
        _gskip_last[k] = now
        if len(_gskip_last) > 2000:
            _gskip_last.clear()
    print(f"[VT2G] skip {borrower[:10]} приз ${prize:,.0f}: {why}")


def _rpc(method: str, params: list):
    from services import validity_tx as _vt
    url = getattr(config, "RPC_PUBLICNODE", "") or config.RPC_NATIVE
    r = _vt._session.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=4).json()
    if "error" in r:
        raise RuntimeError(str(r["error"])[:120])
    return r["result"]


def tx_slot(round_id: int) -> int:
    from eth_utils import keccak
    return int.from_bytes(keccak(int(round_id).to_bytes(32, "big") + OCR2_TX_MAP_SLOT.to_bytes(32, "big")), "big")


def read_round(agg: str) -> int:
    from services import validity_tx as _vt
    v = int(_rpc("eth_getStorageAt", [agg, hex(_vt.OCR2_HOTVARS_SLOT), "latest"]), 16)
    return (v >> _vt.ROUND_BIT) & _vt.U32


def layout_ok(agg: str) -> bool:
    """hotVars бит 48 == latestRound(), слот keccak(R,12) & U192 == latestAnswer() — иначе условие слепое."""
    if agg in _layout_ok:
        return _layout_ok[agg]
    try:
        r = read_round(agg)
        lr = int(_rpc("eth_call", [{"to": agg, "data": _SEL_LATEST_ROUND}, "latest"]), 16)
        la = int(_rpc("eth_call", [{"to": agg, "data": _SEL_LATEST_ANSWER}, "latest"]), 16)
        s = int(_rpc("eth_getStorageAt", [agg, hex(tx_slot(r)), "latest"]), 16) & U192
        ok = r == lr and s == la and r > 0
    except Exception as e:
        print(f"[VT2] layout {agg[:10]} error: {type(e).__name__}: {str(e)[:80]}")
        return False                      # не кэшируем сбой RPC
    _layout_ok[agg] = ok
    print(f"[VT2] layout {agg[:10]} {'OK' if ok else 'MISMATCH — актив пропускается'} (round {r})")
    return ok


def threshold_ratio(hf: float, e: int) -> float:
    """ratio цены фида, при котором HF позиции = 1: HF ∝ ratio^e."""
    return (1.0 / hf) ** (1.0 / e)


def predicates(agg: str, round_next: int, thr_answer: int, direction: int, ub: int) -> list:
    """direction −1: ликвидируема при падении (answer < thr); +1: при росте (answer > thr). Пустой слот (0) — нет."""
    from services import validity_tx as _vt
    slot = tx_slot(round_next)
    out = [_vt.pred_storage(agg, slot, ">", 0, U192)]
    if direction < 0:
        out.append(_vt.pred_storage(agg, slot, "<", int(thr_answer), U192))
    else:
        out.append(_vt.pred_storage(agg, slot, ">", int(thr_answer), U192))
    out.append(_vt.pred_block("<=", ub))
    return out


def choose(warm: list, reach: float, min_prize: float) -> dict | None:
    """warm: [{asset, record, state, price, round}] → лучший рынок: {asset, market, direction, ratio, recs, prize}.
    ratio — самый «ранний» порог рынка (первая позиция, ставшая ликвидируемой, будит пачку)."""
    from workers.svr_shot import feed_exponent
    groups: dict = {}
    for w in warm:
        rec, st = w["record"], w["state"]
        hf = float(st.get("hf", 0) or 0)
        mid = str(rec.get("market_id") or "")
        if hf <= 1.0 or not mid or not rec.get("market_params"):
            continue
        e = feed_exponent(rec.get("oracle"), [w["asset"]], fetch=False)
        if not e:
            continue
        x = threshold_ratio(hf, e)
        direction = -1 if x < 1.0 else 1
        if abs(x - 1.0) > reach:
            continue
        prize = float(rec.get("debt_usd", 0.0) or 0.0) * float(rec.get("liq_bonus", 0.0) or 0.0)
        g = groups.setdefault((w["asset"], mid, direction), {"asset": w["asset"], "market": mid,
                                                             "direction": direction, "ratio": x, "recs": [],
                                                             "prize": 0.0, "w": w})
        g["recs"].append((w["borrower"], rec))
        g["prize"] += prize
        g["ratio"] = max(g["ratio"], x) if direction < 0 else min(g["ratio"], x)
    best = max(groups.values(), key=lambda g: (g["prize"], -abs(g["ratio"] - 1.0)), default=None)
    if best is None or best["prize"] < min_prize:
        return None
    return best


def _lane():
    if _lane_acct[0] is not None:
        return _lane_acct[0]
    want = (getattr(config, "VT2_LANE", "") or "").strip().lower()
    with _lane_lock:
        if _lane_acct[0] is not None:
            return _lane_acct[0]
        from cache import operator_pool as _op_pool
        from core.adapters.registry import get_adapter
        acct = next((a for a in get_adapter("morpho")._operators if a.address.lower() == want), None)
        if acct is None:
            print(f"[VT2] lane {want[:10]} не среди ключей Morpho — выключено")
            return None
        if not _op_pool.is_registered(acct):
            from services.receipt_collector import chain_pending_nonce
            n = chain_pending_nonce(acct.address)
            if n is None:
                n = int(_rpc("eth_getTransactionCount", [acct.address, "pending"]), 16)
            _op_pool.register(acct, int(n))
            print(f"[VT2] lane {acct.address[:10]} registered nonce={n}")
        _lane_acct[0] = acct
        return acct


def _build(g: dict, ub: int) -> dict | None:
    """Пачка V6 рынка группы: calldata, газ, порог answer."""
    from workers import v6_batch as v6
    w0 = g["w"]
    asset = g["asset"]
    recs = g["recs"][: int(getattr(config, "VT2_MAX_CANDIDATES", 30))]
    rec0 = recs[0][1]
    mp = rec0["market_params"]
    margin = float(getattr(config, "VT2_PRICE_MARGIN_BPS", 10)) / 10_000
    # VT2M (06.11, прод 05.11 23:10:55 cbETH R 38147): запас — В СТОРОНУ ГАРАНТИИ ликвидации. Было ×(1+m) при
    # падении: условие срабатывало ДО HF=1 (цена 2520.56 < порог 2521.04, истинный ≈2518.6) — пачка легла сразу за
    # transmit с BatchSkipped(none), газ и место потрачены.
    ratio = g["ratio"] * (1 - margin) if g["direction"] < 0 else g["ratio"] * (1 + margin)
    scale = float(config.chainlink_scale(asset))
    thr_answer = int(float(w0["price"]) * ratio * scale)
    new_price = v6.predicted_price(rec0, {asset}, ratio) or int(rec0.get("oracle_price", 0) or 0)
    fit = v6.fit_route(recs, rec0, new_price)    # CAP7 (10.11): залог пачки — под ёмкость роутера
    if not fit:
        _skip("no_route")
        return None
    recs, legs, legs_gas = fit["recs"], fit["legs"], fit["legs_gas"]
    n = len(recs)
    gas, _f = v6.plan_gas(n, legs_gas, scaled=False)   # GLS2: ноги × V6_GAS_LEGS_MULT (без масштаба — как было)
    calldata = v6.encode_batch(
        (mp["loanToken"], mp["collateralToken"], mp["oracle"], mp["irm"], int(mp["lltv_wad"])),
        [b for b, _ in recs],
        v6._usd_to_loan_raw(float(getattr(config, "V6_MIN_EACH_USD", 0.05)), rec0),
        v6._usd_to_loan_raw(float(getattr(config, "V6_MIN_GROSS_USD", 0.3)), rec0),
        v6._usd_to_loan_raw(float(getattr(config, "V6_MIN_PROFIT_USD", 0.05)), rec0),
        0, 0, legs, fit["max_seized"])
    return {"calldata": calldata, "gas": gas, "thr": thr_answer, "n": n, "cap_frac": fit["cap_frac"],
            "pair": f"{rec0.get('collateral_symbol')}/{rec0.get('debt_symbol')}",
            "borrowers": [b for b, _ in recs], "usd_raw": v6._usd_to_loan_raw(1.0, rec0)}


def _send(acct, nonce: int, plan: dict, preds: list, tip: int, fee_floor: int = 0) -> tuple[bool, str, int]:
    """(ok, хеш | ошибка, maxFee). fee_floor — при замене живой tx maxFee тоже обязан вырасти."""
    from cache.gas_cache import get_gas_price
    from services import validity_tx as _vt
    from web3 import Web3
    from workers import v6_batch as v6
    base_wei = int(max(float(get_gas_price() or 0.0), 0.001) * 1e9)
    max_fee = _vt.max_fee_wei(base_wei, tip, fee_floor)
    tx = {"to": plan.get("to") or v6.contract(), "data": plan["calldata"],
          "gas": plan["gas"], "nonce": nonce, "chainId": config.CHAIN_ID, "type": 2,
          "maxPriorityFeePerGas": tip, "maxFeePerGas": max_fee}
    raw = bytes(acct.sign_transaction(tx).raw_transaction)
    ok, res = _vt.send(raw, preds)
    if not ok:
        return False, res, 0
    return True, "0x" + Web3.keccak(primitive=raw).hex().removeprefix("0x"), max_fee


def _tip_for(acct, gas: int, want_gwei: float, min_gwei: float | None = None) -> int:
    from cache.gas_cache import get_gas_price
    from workers import v6_batch as v6
    base_wei = int(max(float(get_gas_price() or 0.0), 0.001) * 1e9)
    bal = int(_rpc("eth_getBalance", [acct.address, "latest"]), 16)
    mn = float(getattr(config, "VT2_TIP_MIN_GWEI", 0.1)) if min_gwei is None else float(min_gwei)
    return v6.vt_tip_wei(want_gwei, mn, base_wei, gas, bal, float(getattr(config, "V6_VT_BALANCE_USE", 0.9)))


def _warm_now() -> list:
    from workers import svr_shot
    ttl = float(getattr(config, "SVR_TRANSMIT_WARM_TTL_SEC", 30.0))
    now = time.time()
    assets = set(svr_shot._transmit_assets())
    with svr_shot._lock:
        return [dict(w) for w in svr_shot._warm.values() if w["asset"] in assets and now - w["ts"] <= ttl]


def _agg_of(asset: str) -> str:
    from services.chainlink_aggregators import get_aggregator_map
    return next((a for a, s in get_aggregator_map().items() if s == asset), "")


def _morpho_opp() -> dict | None:
    """Morpho (путь 2): пачка V6 лучшего рынка прогретых позиций."""
    g = choose(_warm_now(), float(getattr(config, "VT2_REACH", 0.03)), float(getattr(config, "VT2_MIN_PRIZE_USD", 1.0)))
    if g is None:
        return None
    agg = _agg_of(g["asset"])
    if not agg:
        return None
    plan = _build(g, 0)
    if plan is None:
        return None
    return {**plan, "src": "v6", "asset": g["asset"], "agg": agg, "direction": g["direction"],
            "value": float(g["prize"]), "market": g["market"], "ratio": g["ratio"],
            "desc": f"V6 {plan['pair']} market={g['market'][:10]} cands={plan['n']}"}


_HIGH128 = ((1 << 256) - 1) ^ ((1 << 128) - 1)
_LOW128 = (1 << 128) - 1


def g_candidates(warm: list, reach: float, min_prize: float) -> list:
    """VT2G: [(prize, ratio, direction, w)] — прогретые цели в досягаемости одного раунда, крупнейшие первыми."""
    from workers.svr_shot import feed_exponent
    out = []
    for w in warm:
        rec, st = w["record"], w["state"]
        hf = float(st.get("hf", 0) or 0)
        if hf <= 1.0 or not rec.get("market_id") or not rec.get("market_params"):
            continue
        e = feed_exponent(rec.get("oracle"), [w["asset"]], fetch=False)
        if not e:
            continue
        x = threshold_ratio(hf, e)
        if abs(x - 1.0) > reach:
            continue
        prize = float(rec.get("debt_usd", 0.0) or 0.0) * float(rec.get("liq_bonus", 0.0) or 0.0)
        if prize < min_prize:
            continue
        out.append((prize, x, -1 if x < 1.0 else 1, w))
    out.sort(key=lambda c: -c[0])
    return out


def guard_preds(market_id: str, borrower: str, slot_val: int) -> list | None:
    """Страж цели по слоту position (borrowShares | collateral): долг не уменьшился (не взяли/не погасили) и залог не
    вырос (не довнесли). None — долга нет."""
    from services import validity_tx as _vt
    from workers import v6_batch as v6
    shares, coll = slot_val & _LOW128, slot_val >> 128
    if shares <= 0:
        return None
    slot = v6.morpho_position_slot(market_id, borrower)
    return [_vt.pred_storage(config.MORPHO_BLUE_ADDRESS, slot, ">=", shares, _LOW128),
            _vt.pred_storage(config.MORPHO_BLUE_ADDRESS, slot, "<=", coll << 128, _HIGH128)]


def g_tip_and_move(p: dict, eth: float, base_wei: int, tol_fn=None) -> tuple:
    """(ставка gwei, допуск сдвига пулов, профит модели $) — как SS3: наибольшая ставка ≤ доли профита, при которой
    допуск пулов ≥ VT2G_MIN_MOVE; условие включения содержит газ по этой ставке → посадка в плюсе по модели.
    (0, 0, профит) — не окупается даже на полу ставки."""
    from workers import v6_batch as v6
    need, got = float(p.get("route_need") or 0.0), float(p.get("route_out") or 0.0)
    ur = float(p.get("usd_raw") or 0)
    if need <= 0 or got <= 0 or ur <= 0 or not p.get("route_hops") or float(p.get("cap_frac", 1.0)) < 1.0:
        return 0.0, 0.0, 0.0
    profit_m = (got - need) / ur
    floor_g = float(getattr(config, "VT2G_TIP_FLOOR_GWEI", 0.5))
    w_pct = v6.value_tip_gwei(profit_m, v6.tip_gas_p(p, "V6_VT_SAFE_TIP_GAS_FRAC"), eth,
                              float(getattr(config, "VT2G_PROFIT_PCT", 0.6)), floor_g,
                              float(getattr(config, "VT2G_TIP_CAP_GWEI", 3000.0)))
    buf = max(0.0, float(getattr(config, "V6_VT_SAFE_MODEL_BUF", 0.01) or 0.0))
    move_mid = max(0.0, float(getattr(config, "V6_VT_SAFE_MID_MOVE", 0.003) or 0.0))
    g_floor = v6.spend_gas_p(p, min(1.0, max(0.3, float(getattr(config, "V6_VT_SAFE_FLOOR_GAS_FRAC", 0.8) or 0.8))))
    min_move = max(0.0, float(getattr(config, "VT2G_MIN_MOVE", 0.01) or 0.0))

    def _tol(wg: float) -> float:
        if tol_fn is not None:
            return tol_fn(wg)
        m_usd = g_floor * (wg * 1e9 + base_wei) / 1e18 * eth * float(getattr(config, "V6_VT_SAFE_GAS_MULT", 1.0)) \
            + float(getattr(config, "V6_VT_SAFE_MIN_NET_USD", 1.0))
        f_out = need + m_usd * ur
        return v6.safe_move(p, f_out * (1.0 + buf), move_mid) if f_out < got else 0.0

    x_lo = _tol(floor_g)
    if x_lo < min_move:
        return 0.0, 0.0, profit_m
    hi_w = max(floor_g, w_pct)
    x_hi = _tol(hi_w)
    if x_hi >= min_move:
        return hi_w, x_hi, profit_m
    lo_w, w, x = floor_g, floor_g, x_lo
    for _ in range(12):
        mid = (lo_w + hi_w) / 2
        xm = _tol(mid)
        if xm >= min_move:
            lo_w, w, x = mid, mid, xm
        else:
            hi_w = mid
    return w, x, profit_m


_T_MORPHO_LIQ = "0xa4946ede"           # Morpho Blue Liquidate(...) — первые 4 байта topic0
_est_neg: dict = {}                    # borrower → до какого времени не пробовать (нет подтверждения газа)


def _oracle_stub(price: int) -> str:
    """Код подмены оракула: на любой селектор возвращает price (uint256)."""
    return "0x7f" + int(price).to_bytes(32, "big").hex() + "60005260206000f3"


def _est_rpc(method: str, params: list) -> tuple:
    """(result, None) | (None, 'revert: …') — ответ ПРО КОНТРАКТ | (None, 'rpc: …') — все узлы сбоили."""
    from services import validity_tx as _vt
    urls = [u.strip() for u in str(getattr(config, "VT2G_GAS_EST_RPCS", "") or "").split(",") if u.strip()]
    last = "нет узлов"
    for u in urls:
        try:
            r = _vt._session.post(u, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                                  timeout=float(getattr(config, "VT2G_GAS_EST_TIMEOUT", 4.0))).json()
        except Exception as e:
            last = f"{type(e).__name__}"
            continue
        if "result" in r:
            return r["result"], None
        err = str(r.get("error"))
        if "revert" in err.lower():
            return None, "revert: " + err[:120]
        last = err[:120]
    return None, "rpc: " + last


def g_gas_limit(p: dict, rec: dict, asset: str, ratio: float, sender: str) -> tuple:
    """VGE: (лимит, est, used) | (None, причина). Состояние — latest, оракул рынка — цена порога (ratio с запасом):
    eth_simulateV1 обязан показать Liquidate Morpho без BatchSkipped, затем eth_estimateGas → лимит est × mult."""
    from web3 import Web3
    from workers import v6_batch as v6
    new_price = v6.predicted_price(rec, {asset}, ratio)
    orc = (rec.get("market_params") or {}).get("oracle")
    if new_price <= 0 or not orc:
        return None, "no_price"
    cap = int(getattr(config, "V6_GAS_CAP", 8_000_000))
    to = p.get("to") or v6.contract()
    data = p["calldata"]
    data = data if isinstance(data, str) else "0x" + bytes(data).hex()
    tx = {"from": sender, "to": to, "data": data}
    ov = {orc: {"code": _oracle_stub(new_price)}, sender: {"balance": hex(10 ** 18)}}
    sim, err = _est_rpc("eth_simulateV1", [{"blockStateCalls": [{"stateOverrides": ov,
                                                                  "calls": [{**tx, "gas": hex(cap)}]}],
                                            "validation": False}, "latest"])
    if err:
        return None, err
    try:
        c = sim[0]["calls"][0]
        logs = c.get("logs") or []
        t_skip = "0x" + Web3.keccak(text=v6._T_SKIP).hex().removeprefix("0x")
        n_liq = sum(1 for lg in logs if str(lg.get("address", "")).lower() == config.MORPHO_BLUE_ADDRESS.lower()
                    and str((lg.get("topics") or [""])[0]).startswith(_T_MORPHO_LIQ))
        skipped = any(str(lg.get("address", "")).lower() == str(to).lower()
                      and (lg.get("topics") or [""])[0] == t_skip for lg in logs)
        status, used = int(str(c.get("status", "0x0")), 16), int(str(c.get("gasUsed", "0x0")), 16)
    except Exception as e:
        return None, f"rpc: simulate разбор {type(e).__name__}"
    if status != 1:
        return None, "revert: simulate status 0"
    if skipped or n_liq < 1:
        return None, "revert: нет Liquidate" + (" (BatchSkipped)" if skipped else "")
    est, err = _est_rpc("eth_estimateGas", [tx, "latest", ov])
    if err:
        return None, err
    est = int(est, 16)
    if est < used:                       # узел вернул бессмыслицу — не доверяем
        return None, f"rpc: est {est} < used {used}"
    limit = min(cap, int(est * max(1.0, float(getattr(config, "VT2G_GAS_EST_MULT", 1.2)))))
    if limit < est:
        return None, f"cap: est {est} > V6_GAS_CAP"
    return limit, est, used


def _route_venues(route_hops) -> set:
    from workers import v6_batch as v6
    out = set()
    for leg in route_hops or []:
        for hop in leg:
            m = v6._pool_meta(str(hop[0]))
            out.add(str((m or {}).get("venue", "?")))
    return out


def _g_plan(prize: float, x: float, direction: int, w: dict, eth: float) -> dict | None:
    from workers import v6_batch as v6
    asset, rec, b = w["asset"], w["record"], w["borrower"]
    # VSP (20.11, пролив 15:10): x = threshold_ratio(hf прогрева) — HF посчитан при цене оракула ИЗ ТОГО ЖЕ чтения
    # цепи (state["oracle_price"]); план и симуляция брали rec["oracle_price"] вотчлиста — в обвале он отстаёт вверх →
    # заглушка «старая цена × x» оставляла HF ≥ 1 → BatchSkipped + 60 с отказа у живых целей (0x02009c1D $7.4k не
    # поставлен ни разу). Цена — из состояния прогрева.
    op_state = int((w.get("state") or {}).get("oracle_price", 0) or 0)
    if op_state > 0 and op_state != int(rec.get("oracle_price", 0) or 0):
        rec = {**rec, "oracle_price": op_state}
        with _lock:
            _stats["g_price_from_state"] = _stats.get("g_price_from_state", 0) + 1
    mid = str(rec.get("market_id") or "")
    if time.time() < _est_neg.get(b, 0.0):
        _gskip(b, prize, "g_gas_wait")
        return None
    agg = _agg_of(asset)
    if not agg:
        _gskip(b, prize, "g_no_agg")
        return None
    margin = float(getattr(config, "VT2G_PRICE_MARGIN_BPS", 20)) / 10_000
    ratio = x * (1 - margin) if direction < 0 else x * (1 + margin)     # VT2M: запас в сторону гарантии
    thr = int(float(w["price"]) * ratio * float(config.chainlink_scale(asset)))
    # VRP (20.11): ноги маршрута — под ставку VT2G (доля VT2G_PROFIT_PCT 0.6; победители cbETH 15:10 отдали 53–68%),
    # а не под общую V6_ROUTE_RACE_PCT 0.35 → роутер дробил продажу на 3 ноги (641–750k газа против 143–218k).
    v6._race_tl.pct = float(getattr(config, "VT2G_ROUTE_RACE_PCT", 0.0) or 0.0) or float(
        getattr(config, "VT2G_PROFIT_PCT", 0.6))
    v6._race_tl.cap = float(getattr(config, "VT2G_TIP_CAP_GWEI", 3000.0))   # победители cbETH 1.9–5.3k gwei
    try:
        ps = v6._build_plans(asset, "vt2g", {mid: [(b, rec)]}, {asset}, ratio, 0, left=True)
    finally:
        v6._race_tl.pct = v6._race_tl.cap = None
    if not ps:
        _gskip(b, prize, "g_route")
        return None
    p = ps[0]
    est_on = bool(getattr(config, "VT2G_GAS_EST", True))
    if not est_on:
        avoid = {v.strip().lower() for v in str(getattr(config, "VT2G_AVOID_VENUES", "") or "").split(",") if v.strip()}
        if avoid & {v.lower() for v in _route_venues(p.get("route_hops"))}:
            _gskip(b, prize, "g_avoid_venue")
            return None
    tip_g, move, profit_m = g_tip_and_move(p, eth, v6._base_wei())
    if tip_g <= 0:
        _gskip(b, prize, "g_payback")
        return None
    pool_preds = v6.safe_pool_preds(p["route_hops"], move, max(0.0, float(getattr(config, "V6_VT_SAFE_MID_MOVE", 0.003))))
    if not pool_preds:
        _gskip(b, prize, "g_pool_preds")
        return None
    try:
        sv = int(_rpc("eth_getStorageAt", [config.MORPHO_BLUE_ADDRESS, hex(v6.morpho_position_slot(mid, b)), "latest"]), 16)
    except Exception:
        _gskip(b, prize, "g_slot_read")
        return None
    gp = guard_preds(mid, b, sv)
    if not gp:
        _gskip(b, prize, "g_no_debt")
        return None
    gas, gas_note = int(p["gas"]), "формула"
    if est_on:
        lane = _lane()
        if lane is None:
            _gskip(b, prize, "g_gas_lane")
            return None
        r = g_gas_limit(p, rec, asset, ratio, lane.address)
        if r[0] is None:
            why = str(r[1])
            _skip("g_gas_revert" if why.startswith("revert") else "g_gas_rpc" if why.startswith("rpc") else "g_gas_other")
            _est_neg[b] = time.time() + float(getattr(config, "VT2G_GAS_EST_NEG_TTL", 60.0))
            print(f"[VT2G] gas est {b[:10]} {p.get('pair', '')}: {why} — цель пропущена")
            return None
        gas, est, used = r
        gas_note = f"est {est // 1000}k used {used // 1000}k формула {int(p['gas']) // 1000}k"
    return {"calldata": p["calldata"], "gas": gas, "thr": thr, "n": 1, "pair": p.get("pair", ""),
            **({"to": p["to"], "lite": True, "lite_exp": p.get("lite_exp", 0)} if p.get("to") else {}),
            "borrowers": [b], "usd_raw": int(p.get("usd_raw") or 0), "src": "vt2g", "path": "vt2g",
            "asset": asset, "agg": agg, "direction": direction, "value": float(profit_m), "prize": prize,
            "market": mid, "ratio": x, "tip_gwei": tip_g, "move": move, "extra_preds": gp + pool_preds,
            "desc": f"VT2G {p.get('pair', '')} {b[:10]} приз ${prize:,.0f} модель ${profit_m:,.0f} x={x:.4f} "
                    f"пулы ±{move:.3f} ({len(pool_preds)}) газ {gas // 1000}k ({gas_note})"}


def _morpho_opp_guarded() -> dict | None:
    """VT2G: крупнейшая из прогретых целей, для которой строится маршрут, окупается ставка и все стражи."""
    from cache.price_cache import get_price
    eth = float(get_price("WETH") or 0.0)
    if eth <= 0:
        return None
    cands = g_candidates(_warm_now(), float(getattr(config, "VT2_REACH", 0.03)),
                        float(getattr(config, "VT2G_MIN_PRIZE_USD", 30.0)))
    for prize, x, direction, w in cands[: max(1, int(getattr(config, "VT2G_TRY", 4)))]:
        try:
            o = _g_plan(prize, x, direction, w, eth)
        except Exception as e:
            print(f"[VT2G] plan error {w.get('borrower', '')[:10]}: {type(e).__name__}: {str(e)[:120]}")
            o = None
        if o:
            return o
    return None


def _opportunities() -> list:
    out = []
    srcs = (_morpho_opp_guarded,) if guard_mode() else (_morpho_opp, _mw_opp)
    for src in srcs:
        t0 = time.perf_counter()
        try:
            o = src()
        except Exception as e:
            print(f"[VT2] {src.__name__} error: {type(e).__name__}: {str(e)[:120]}")
            o = None
        with _lock:
            _stats[f"scan_ms_{src.__name__}"] = round((time.perf_counter() - t0) * 1000.0, 1)
        if o:
            out.append(o)
    return sorted(out, key=lambda o: -float(o.get("value", 0.0)))


def place(replace: dict | None = None, why: str = "replace") -> bool:
    """Новая условная tx (или замена `replace` тем же nonce: следующий раунд / продление до истечения) — лучшая
    из Morpho V6 и Moonwell."""
    import core.kill_switch as _ks
    from cache import operator_pool as _op_pool
    from services import base_time as _bt
    if _ks.KILL_EVENT.is_set() or time.time() < _ks.EXEC_PAUSED_UNTIL:
        _skip("kill_switch")
        return False
    acct = _lane()
    if acct is None:
        return False
    opps = [o for o in _opportunities() if layout_ok(o["agg"])]
    if not opps:
        if replace is None:
            _skip("no_target")
        return False
    o = opps[0]
    agg = o["agg"]
    try:
        r = read_round(agg)
    except Exception:
        _skip("read_round")
        return False
    cur = _bt.first_block_at(time.time())
    g = o.get("src") == "vt2g"
    if g and replace is not None:          # VT2G: замен нет (ставка ×1.2 вышла бы за долю профита) — истечёт
        _skip("g_no_replace")
        return False
    ub = cur + int(getattr(config, "VT2G_LIFETIME_BLOCKS" if g else "VT2_LIFETIME_BLOCKS", 30 if g else 65))
    from cache.price_cache import get_price
    from workers import v6_batch as _v6
    if g:
        want = float(o["tip_gwei"])        # от модельного профита, газ по ней уже в условии пулов
    else:
        want = _v6.value_tip_gwei(float(o.get("value", 0.0) or 0.0), int(o["gas"]), float(get_price("WETH") or 0.0),
                                  float(getattr(config, "VT2_TIP_PCT", 0.02)),
                                  float(getattr(config, "VT2_TIP_FLOOR_GWEI", 1.0)),
                                  float(getattr(config, "VT2_TIP_GWEI", 20.0)))   # VTV: от ценности цели
    tip0 = int(want * 1e9) if replace is None else int(replace.get("tip0") or replace["tip"])
    if replace is not None:
        want = max(want, replace["tip"] / 1e9 * float(getattr(config, "VT_REPLACE_BUMP", 1.2)))
    tip = _tip_for(acct, o["gas"], want, float(getattr(config, "VT2G_TIP_MIN_GWEI", 0.5))) if g \
        else _tip_for(acct, o["gas"], want)
    if tip <= 0 or (replace is not None and tip <= replace["tip"]):
        _skip("balance")
        return False
    if g:
        tip = min(tip, int(want * 1e9))    # снап к круглому шагу не поднимает ставку выше той, что в условии пулов
    if replace is not None and why == "renew" and \
            tip > tip0 * float(getattr(config, "VT_RENEW_MAX_MULT", 3.0)):
        _skip("renew_cap")                 # дальше не растим — истечёт и встанет заново по исходной
        return False
    preds = predicates(agg, r + 1, o["thr"], o["direction"], ub) + list(o.get("extra_preds") or [])
    nonce = replace["nonce"] if replace is not None else _op_pool.allocate_nonce_for(acct)
    if nonce < 0:
        _skip("no_nonce")
        return False
    if config.SNIPER_DRY_RUN:
        if replace is None:
            _op_pool.reset_nonce_for(acct, nonce)
        print(f"[DRY_RUN] VT2 {o['asset']} {o['desc']} R+1={r + 1} thr={o['thr']}")
        return False
    floor = int(int(replace.get("max_fee", 0)) * float(getattr(config, "VT_REPLACE_BUMP", 1.2))) + 1 \
        if replace is not None else 0
    ok, res, max_fee = _send(acct, nonce, o, preds, tip, floor)
    if not ok:
        # VNR (20.11): «nonce too low: next nonce N» — nonce полосы израсходован извне (перевод, чужая tx);
        # раньше reset возвращал тот же nonce → каждый шаг падал так же до NONCE_SYNC. Счётчик → N, как в V6.
        from workers import v6_batch as _v6r
        if not _v6r._vt_nonce_resync(acct, nonce, res, "vt2") and replace is None:
            _op_pool.reset_nonce_for(acct, nonce)
        _skip("send")
        print(f"[VT2] send error {o['asset']} nonce={nonce}: {res}")
        return False
    with _lock:
        _pending.clear()
        _pending.update({"asset": o["asset"], "agg": agg, "round": r + 1, "nonce": nonce, "h": res, "ub": ub,
                         "tip": tip, "tip0": tip0 if replace is not None else tip, "max_fee": max_fee,
                         "src": o["src"], "thr": o["thr"], "dir": o["direction"],
                         "t": time.time(), "hs": (replace or {}).get("hs", []) + [res],
                         "borrowers": list(o.get("borrowers") or []), "usd_raw": int(o.get("usd_raw") or 0),
                         "pair": o.get("pair", ""), "desc": o.get("desc", ""), "path": o.get("path", "vt2"),
                         "n_preds": len(preds)})
        _stats["renewed" if why == "renew" and replace is not None else
               "replaced" if replace is not None else "placed"] += 1
    print(f"[VT2] {why if replace is not None else 'placed'} {o['asset']} {o['desc']} ≈${o['value']:,.0f} "
          f"R+1={r + 1} {'<' if o['direction'] < 0 else '>'} {o['thr']} ub={ub} tip={tip / 1e9:.3f}gwei "
          f"nonce={nonce} gas={o['gas']} (кандидатов {len(opps)})")
    return True


# ── Moonwell (путь 2 MW, платный разлок) ───────────────────────────────────

def _bisect_ratio(f, lo: float, hi: float, iters: int = 24) -> float:
    """f(x) — HF при цене ×x; монотонно растёт по x. Возвращает x, где HF пересекает 1 (между lo и hi)."""
    for _ in range(iters):
        mid = (lo + hi) / 2
        if f(mid) < 1.0:
            lo = mid
        else:
            hi = mid
    return hi


def _mw_opp() -> dict | None:
    """Moonwell: позиция, уходящая в shortfall при падении цены залога на OCR2-обёртке в пределах VT2_REACH →
    liquidatePaid (контракт V3 сам платит обёртке за досрочное применение цены раунда; здорова — Skipped).
    Порог — бисекция HF книги по ожидающей цене агрегатора (без RPC)."""
    if not bool(getattr(config, "VT2_MOONWELL", True)) or config.moonwell_mode() != "live":
        return None
    if not getattr(config, "MOONWELL_PAID_UNLOCK", False) or not getattr(config, "MOONWELL_CONTRACT_ADDRESS", ""):
        return None
    from analysis.moonwell_hf import hf
    from services import hot_prep as _hot_prep
    from workers import moonwell_shot as shot
    from workers import moonwell_worker as mw
    book, feeds = mw.get_book(), mw.get_feeds()
    if book is None or feeds is None:
        return None
    reach = float(getattr(config, "VT2_REACH", 0.03))
    margin = float(getattr(config, "VT2_PRICE_MARGIN_BPS", 10)) / 10_000
    accounts, markets, cf, li = mw._snapshot(book)
    ts = int(time.time()) + 2
    accrued = {m: mk.accrued(ts) for m, mk in markets.items()}
    best = None
    for agg in feeds.ocr2_aggregators():
        fis = [fi for fi in feeds.markets_of(agg) if fi.klass == "ocr2_wrapper" and fi.feed]
        if not fis:
            continue
        fi0 = fis[0]
        mk0 = markets.get(fi0.m)
        if mk0 is None or not mk0.price:
            continue
        a0 = int(mk0.price) // 10 ** (18 - fi0.token_decimals) // 10 ** (18 - fi0.feed_decimals)
        if a0 <= 0:
            continue
        wr = {fi.m.lower(): fi.feed for fi in fis}
        mset = {fi.m for fi in fis}

        def hf_at(acc, x):
            return hf(acc, accrued, prices=feeds.pending_prices(agg, int(a0 * x)))
        for i, (borrower, acc) in enumerate(accounts.items()):
            if not i & 127:
                _hot_prep.wait_if_hot(bg=True)
            if not acc.borrow or not mset.intersection(acc.assets_in):
                continue
            if not any(m in acc.m_balance and acc.m_balance[m] for m in mset):
                continue                  # залог не на этой обёртке — платный путь не применим
            try:
                h0 = hf(acc, accrued)
                if h0 < 1.0 or h0 > 1.0 + 2 * reach:
                    continue
                if hf_at(acc, 1.0 - reach) >= 1.0:
                    continue
                x = _bisect_ratio(lambda v: hf_at(acc, v), 1.0 - reach, 1.0)
                prices = feeds.pending_prices(agg, int(a0 * x * (1 - margin)))
                ranked = shot.rank_pairs(acc, markets, close_factor=cf, liquidation_incentive=li, ts=ts, prices=prices)
                pairs = [shot.paid_pair(p) for p in ranked if p["m_coll"].lower() in wr]
                if not pairs:
                    continue
                pl, pair, _err = shot.best_plan(pairs, markets)
            except (KeyError, ValueError, ZeroDivisionError):
                continue
            if pl is None or pl["est_usd"] < float(getattr(config, "MOONWELL_PAID_MIN_USD", 5.0)):
                continue
            if best is not None and pl["est_usd"] <= best["value"]:
                continue
            min_profit_raw = int(float(config.MOONWELL_MIN_PROFIT_ONCHAIN_USD) / (pair["p_loan"] / 1e36)) \
                if pair["p_loan"] else 0
            calldata = shot.encode_liquidate_paid(pair["m_loan"], pair["m_coll"], borrower, pl["repay"],
                                                  min_profit_raw, 0, wr[pair["m_coll"].lower()], pl["legs"], markets,
                                                  shot.floor_redeem(pl), shot.floor_debt(pair))
            best = {"src": "mw", "asset": fi0.symbol, "agg": agg, "direction": -1,
                    "thr": int(a0 * x * (1 - margin)), "value": float(pl["est_usd"]),   # VT2M: за порогом
                    "to": config.MOONWELL_CONTRACT_ADDRESS, "calldata": calldata,
                    "borrowers": [borrower], "usd_raw": int(1e36 / pair["p_loan"]) if pair["p_loan"] else 0,
                    "gas": min(int(config.MOONWELL_GAS_LIMIT_MAX), int(pl["gas"] * 1.3)), "n": 1,
                    "pair": f"{pair['coll_sym']}/{pair['loan_sym']}",
                    "desc": f"MW paid {pair['coll_sym']}/{pair['loan_sym']} {borrower[:10]} hf={h0:.4f} x={x:.5f}"}
    return best


def _receipt(hs: list):
    """Квитанция для строки (не вердикт: «легла» решает счётчик nonce цепи)."""
    for h in hs:
        try:
            rc = _rpc("eth_getTransactionReceipt", [h])
        except Exception:
            rc = None
        if rc:
            return rc
    return None


_MW_SKIP = {1: "позиция не в shortfall по новой цене (здорова / уже взята)", 2: "долга уже нет — взял другой",
            3: "залога нет", 4: "срок вышел", 5: "в рынке залога нет кэша", 6: "seize на паузе",
            7: "ошибка comptroller", 8: "платный разлок не прошёл (здорова по новой цене / уже взята)",
            9: "размер ниже нашей границы — кэш/залог выбраны", 10: "долг ниже границы — заёмщика уже взяли (V5)"}


def _decode_result(rc: dict, p: dict) -> dict:
    """Квитанция условной tx → {ok, n, profit_usd, skip}. V6: BatchLiquidated/BatchSkipped; MW V3: Moonwell*."""
    from web3 import Web3
    k = lambda t: "0x" + Web3.keccak(text=t).hex().removeprefix("0x")
    t_bl, t_bs = k("BatchLiquidated(bytes32,uint256,uint256,uint256,uint256,uint256)"), \
        k("BatchSkipped(bytes32,uint8,uint256,uint256,uint256)")
    t_ml, t_ms = k("MoonwellLiquidated(address,address,address,uint256,uint256,uint256,uint256)"), \
        k("MoonwellSkipped(address,address,address,uint8)")
    out = {"ok": False, "n": 0, "profit_usd": 0.0, "skip": ""}
    ur = int(p.get("usd_raw") or 0)
    for lg in rc.get("logs") or []:
        t0 = lg["topics"][0].lower()
        d = bytes.fromhex(lg["data"][2:])
        if t0 == t_bl and len(d) >= 160:
            out["ok"] = True
            out["n"] += int.from_bytes(d[32:64], "big")
            out["profit_usd"] += int.from_bytes(d[128:160], "big") / ur if ur else 0.0
        elif t0 == t_ml and len(d) >= 128:
            out["ok"] = True
            out["n"] += 1
            out["profit_usd"] += int.from_bytes(d[96:128], "big") / ur if ur else 0.0
        elif t0 == t_bs and len(d) >= 32:
            r = int.from_bytes(d[0:32], "big")
            out["skip"] = {1: "none", 2: "min_gross", 3: "expired", 4: "price_gate"}.get(r, str(r))
        elif t0 == t_ms and len(d) >= 32:
            out["skip"] = _MW_SKIP.get(int.from_bytes(d[0:32], "big"), "skip")
    return out


def _on_landed(p: dict) -> None:
    """LTG (06.11): посадка условной tx → «✅ Ликвидация исполнена» или «↩️ Не взяли» с причиной (было «🎯 легла»
    без разбора — 05.11 23:10 cbETH легла вхолостую, а пуш выглядел как успех)."""
    rc = _receipt(p["hs"])
    with _lock:
        _pending.clear()
        _stats["landed"] += 1
    blk = int(rc["blockNumber"], 16) if rc else 0
    idx = int(rc["transactionIndex"], 16) if rc else -1
    st = rc.get("status") if rc else "?"
    print(f"[VT2] landed {p['asset']} src={p.get('src')} R+1={p['round']} blk={blk} idx={idx} status={st} "
          f"nonce={p['nonce']} tx={(rc or {}).get('transactionHash', p['h'])[:12]}")
    try:
        _tg_landed(p, rc, blk, idx)
    except Exception as e:
        print(f"[VT2] tg error: {type(e).__name__}: {str(e)[:120]}")
        if p.get("src") == "vt2g":         # исход не разобран — не продолжаем вслепую
            _g_stop(f"разбор посадки упал ({type(e).__name__}) — проверить tx {(rc or {}).get('transactionHash', p['h'])}")


def _tg_landed(p: dict, rc: dict | None, blk: int, idx: int) -> None:
    from cache.price_cache import get_price
    from services import liq_attribution as la
    from tg import notifier
    proto = "MOONWELL" if p.get("src") == "mw" else "MORPHO"
    head = f"{p['asset']} {p.get('pair', '')} раунд {p['round']}"
    if not rc:
        notifier.send_direct(f"⚠️ <b>[{proto}] VT2: nonce израсходован, квитанция не прочитана</b>\n{head}\n"
                             f"nonce {p['nonce']} — исход проверить вручную")
        if p.get("src") == "vt2g":
            _g_stop(f"nonce {p['nonce']} израсходован, квитанция не прочитана — исход не проверен")
        return
    gas_usd = (int(rc.get("gasUsed", "0x0"), 16) * int(rc.get("effectiveGasPrice", "0x0"), 16)
               + int(rc.get("l1Fee", "0x0") or "0x0", 16)) / 1e18 * float(get_price("WETH") or 0.0)
    tr_idx = None
    try:                                   # где transmit фида в этом блоке
        b = _rpc("eth_getBlockByNumber", [hex(blk), True]) or {}
        agg = (p.get("agg") or "").lower()
        tr_idx = next((int(t["transactionIndex"], 16) for t in b.get("transactions") or []
                       if (t.get("to") or "").lower() == agg), None)
    except Exception:
        pass
    our_tip = (la.tx_info(rc["transactionHash"]) or {}).get("tip_gwei")
    where = f"блок {blk} idx {idx}" + (f" (transmit idx {tr_idx})" if tr_idx is not None else "") + \
        (f", tip {our_tip:.2f} gwei" if isinstance(our_tip, (int, float)) else "")
    path = la.path_label(p.get("path") or "vt2")
    rec = {"protocol": proto.lower(), "path": p.get("path") or "vt2", "asset": p.get("asset"), "round_id": p.get("round"),
           "gas_usd": gas_usd, "tx_hash": rc.get("transactionHash"), "block": blk, "tx_index": idx,
           "tip_gwei": our_tip}
    if rc.get("status") != "0x1":
        _record_result(rec, ok=False, note="ревёрт")
        if p.get("src") == "vt2g":
            _g_stop(f"ревёрт посадки {head}, газ ${gas_usd:,.2f}", {"tx": rc.get("transactionHash")})
        notifier.send_direct(f"❌ <b>[{proto}] Не взяли — ревёрт</b> ({path})\n\n{head}\n{where}, газ ${gas_usd:,.2f}\n"
                             f"Tx: basescan.org/tx/{rc['transactionHash']}")
        return
    r = _decode_result(rc, p)
    if r["ok"]:
        _record_result(rec, ok=True, n_liq=r["n"], profit_usd=r.get("profit_usd", 0.0))
        if r.get("profit_usd", 0) > 0:     # PSW2: профит owner → полосы сразу
            from services import owner_sweep_trigger
            owner_sweep_trigger.kick(f"VT2 {proto} ${r['profit_usd']:,.2f}")
        notifier.send_direct(f"✅ <b>[{proto}] Ликвидация исполнена</b>\n\nПуть: {path}\n{head}: ликвидаций {r['n']}, "
                             f"профит ≈${r['profit_usd']:,.2f}, газ ${gas_usd:,.2f}\nМесто: {where}\n"
                             f"Tx: basescan.org/tx/{rc['transactionHash']}")
        return
    text = f"↩️ <b>[{proto}] Не взяли</b> ({path})\n\n{head}: tx легла пустой — {where}, газ ${gas_usd:,.2f}\n"
    takers = la.morpho_takers(p.get("borrowers") or [], blk - 75, blk) if proto == "MORPHO" else {}
    if takers:
        text += "Цели взяли:\n" + "\n".join(la.takers_lines(takers, blk, idx, our_tip)) + "\n"
    if proto == "MOONWELL":
        text += f"Причина (контракт): {r['skip'] or 'skip'}"
    elif takers is None:
        text += "Кто взял — не установлено (сбой RPC)."
    elif len(takers) < len(p.get("borrowers") or []):
        text += (f"• никто не взял: {len(p.get('borrowers') or []) - len(takers)} поз. — цена раунда пересекла "
                 f"порог условия, но HF не ушёл ниже 1 (skip {r['skip'] or 'none'}): ошибка порога модели")
    note = "; ".join(la.takers_lines(takers, blk, idx, our_tip)) if takers else ""
    _record_result(rec, ok=False, note=(note or f"skip {r['skip'] or 'none'}"))
    if p.get("src") == "vt2g":
        _g_stop(f"пустая посадка {head} (skip {r['skip'] or 'none'}), газ ${gas_usd:,.2f}",
                {"tx": rc.get("transactionHash")})
    notifier.send_direct(text)


def _record_result(rec: dict, ok: bool, n_liq: int = 0, profit_usd: float = 0.0, note: str = "") -> None:
    """TGR (06.11): итог посадки VT2 — в batch_results для /status и /vt (не executions: kill switch)."""
    try:
        import db.database as db
        db.insert_batch_result(dict(rec, ok=ok, n_liq=n_liq, profit_usd=profit_usd, note=note))
    except Exception as e:
        print(f"[VT2] batch_results error: {type(e).__name__}: {str(e)[:120]}")


def tick() -> None:
    """Шаг цикла (поток vt2): легла / раунд сменился / скоро истечёт / истекла / нет условной.
    «Легла» — по счётчику nonce цепи (квитанция только для строки); сбой RPC — ничего не решаем на этом шаге."""
    from cache import operator_pool as _op_pool
    from services import base_time as _bt
    from services import validity_tx as _vt
    with _lock:
        p = dict(_pending)
    if not p:
        # скан книги Moonwell (~2100 счетов × агрегаторы) и прогрева — не чаще VT2_SCAN_SEC (burst-кредиты CPU)
        if time.time() - _scan_at[0] < float(getattr(config, "VT2_SCAN_SEC", 10.0)):
            return
        _scan_at[0] = time.time()
        place()
        return
    acct = _lane()
    cur = _bt.first_block_at(time.time())
    expired = cur > p["ub"] + 2
    lead = int(getattr(config, "VT2_RENEW_LEAD_BLOCKS", 15))
    renew_due = p["ub"] - lead <= cur <= p["ub"]
    _stale.clear()                         # хуки ленты — только будильник; раунд — с цепи (у stream-копии
    try:                                   # Moonwell номер раунда угадан, а хук Morpho по символу её не видит)
        stale = read_round(p["agg"]) >= int(p["round"])
    except Exception:
        stale = False
    if not (stale or expired or renew_due):
        return
    n = _vt.chain_nonce(acct.address) if acct is not None else None
    if n is None:
        _skip("nonce_read")                # не вердикт — следующий шаг
        return
    if n > int(p["nonce"]):
        _on_landed(p)
        return
    if expired:
        try:
            head = int(_rpc("eth_blockNumber", []), 16)
        except Exception:
            return
        if head <= p["ub"]:
            return
        _op_pool.reset_nonce_for(acct, p["nonce"])
        with _lock:
            _pending.clear()
            _stats["expired"] += 1
        _scan_at[0] = time.time()
        place()                            # сразу, без ожидания VT2_SCAN_SEC — окно без tx минимально
        return
    if p.get("src") == "vt2g":             # VT2G: без замен/продлений — короткое окно истечёт, встанет заново
        return
    if stale:                              # R+1 пришёл, наша не легла — ставим на R+2 (замена тем же nonce)
        if not place(replace=p):
            print(f"[VT2] замена {p['asset']} не удалась — ждём истечения ub={p['ub']}")
        return
    if renew_due and not p.get("renew_blocked"):
        if not place(replace=p, why="renew"):   # ставка упёрлась / нет цели — пусть истечёт, встанет заново
            with _lock:
                if _pending.get("nonce") == p["nonce"]:
                    _pending["renew_blocked"] = True


def on_transmit(asset: str, round_id: int) -> None:
    """svr_shot.on_transmit / лента: AnswerUpdated фида. Наш актив — условие на R+1 израсходовано."""
    with _lock:
        mine = _pending.get("asset") == asset and int(round_id) >= int(_pending.get("round", 1 << 40))
    if mine:
        _stale.set()


def on_round_agg(agg: str) -> None:
    """Хук по адресу агрегатора (moonwell_worker.on_preconf_answer): у Moonwell символ ≠ символ ленты Morpho, номер
    раунда stream-копии угадан — только будим цикл, раунд он прочитает с цепи."""
    with _lock:
        mine = (_pending.get("agg") or "").lower() == (agg or "").lower()
    if mine:
        _stale.set()


_status_at = [0.0]


def status_line() -> str:
    with _lock:
        st = dict(_stats)
        p = dict(_pending)
    scans = " ".join(f"{k[8:]}={v}ms" for k, v in st.items() if k.startswith("scan_ms_"))
    mode = ("VT2G" + (" STOP" if g_stopped() else "")) if guard_mode() else "VT2"
    return (f"[VT2] status placed={st['placed']} replaced={st['replaced']} renewed={st['renewed']} "
            f"landed={st['landed']} "
            f"expired={st['expired']} skips={st['skips']} scan[{scans}] "
            f"pending={(p.get('src'), p.get('asset'), p.get('round'), p.get('thr')) if p else '—'} mode={mode}")


def _next_wait() -> float:
    """VGW (20.11, пролив 15:10): VT2G стоит 30 блоков (≈6 с), а истечение ловилось шагом VT2_TICK_SEC (2 с) →
    разрыв p50 ≈2 с на цикл ≈8 с, ≈29% времени без стоящей tx. Шаг до момента истечения (ub + 3 блока)."""
    tick = float(getattr(config, "VT2_TICK_SEC", 2.0))
    with _lock:
        ub = int(_pending.get("ub", 0) or 0) if _pending else 0
    if ub <= 0:
        return tick
    try:
        from services import base_time as _bt
        left = _bt.t(ub + 3) - time.time()
    except Exception:
        return tick
    return min(tick, max(0.05, left))


def worker() -> None:
    from core.kill_switch import KILL_EVENT
    while not KILL_EVENT.is_set():
        if enabled():
            try:
                tick()
            except Exception as e:
                print(f"[VT2] tick error: {type(e).__name__}: {str(e)[:140]}")
            if time.time() - _status_at[0] >= float(getattr(config, "VT2_STATUS_SEC", 600.0)):
                _status_at[0] = time.time()
                print(status_line())       # в обоих состояниях: «целей нет» ≠ «скан сломан»
            _stale.wait(_next_wait())
        else:
            KILL_EVENT.wait(30.0)


def stats() -> dict:
    with _lock:
        return dict(_stats, pending=dict(_pending))
