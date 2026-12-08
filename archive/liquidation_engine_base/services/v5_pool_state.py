"""B5b (2026-09-28): живое состояние пулов контракта v5 — вне горячего пути.

Роутер v5 (core/adapters/morpho_v5_router) считает выход свопа как constant product на
ВИРТУАЛЬНЫХ резервах активного диапазона (x = L/√P, y = L·√P) с комиссией fee() пула. На форке
15.09 эта модель дала 88 668.07 USDC против фактических 88 655.69 у победителя (0.014%), но
только на состоянии ТОГО блока: концентрированная ликвидность дрейфует — виртуальная глубина
cbXRP/WETH SlipStream-3 за минуты 28.09 менялась $64M → $5.1M, а fee() у SlipStream-3
динамический (2625 ppm в 15.09 против 525 сейчас). Статический снимок тут врёт, поэтому:

  • воркер раз в MORPHO_V5_POOL_REFRESH_SEC читает slot0 / liquidity / fee / балансы всех пулов
    v5_pools.V5_POOLS одним aggregate3 (1 RPC-вызов, ротация бесключевых узлов);
  • get_state() отдаёт состояние только моложе MORPHO_V5_POOL_STATE_MAX_AGE_SEC — иначе None,
    и пул в маршрут не попадает (fail-closed на сайзинге: без цены пула не стреляем).

BR9c (2026-10-05): за краем активного диапазона одна L врёт — реплей BR9a (блок 51357175, каскад
15.09) дал 16 ProfitTooLow: модель 1.016–1.034× нужного, факт 0.68–0.996×. Поэтому при
MORPHO_V5_TICK_MODEL = shadow|on воркер читает ещё и ТИКИ: tickSpacing() (один раз), слова
tickBitmap в окне ±MORPHO_V5_TICK_WINDOW цены и liquidityNet инициализированных тиков
(read_ticks — та же функция для реплея на блоке). liquidityNet меняется только на mint/burn, а не
на свопах, поэтому полный проход — раз в MORPHO_V5_TICK_REFRESH_SEC; пул, цена которого ушла за
половину окна, перечитывается точечно на ближайшем 20-секундном проходе. Флаг off — тики не
читаются вовсе (как было).
"""
from __future__ import annotations

import threading
import time

from eth_abi import decode, encode
from web3 import Web3

import config
from core.adapters.v5_pools import V5_POOLS
from core.kill_switch import KILL_EVENT

_MULTICALL3 = "0xcA11bde05977b3631167028862bE2a173976CA11"
_AGG3_ABI = [{
    "name": "aggregate3", "type": "function", "stateMutability": "payable",
    "inputs": [{"name": "calls", "type": "tuple[]", "components": [
        {"name": "target", "type": "address"}, {"name": "allowFailure", "type": "bool"},
        {"name": "callData", "type": "bytes"}]}],
    "outputs": [{"name": "", "type": "tuple[]", "components": [
        {"name": "success", "type": "bool"}, {"name": "returnData", "type": "bytes"}]}]}]


def _sel(sig: str) -> bytes:
    return bytes(Web3.keccak(text=sig)[:4])


_SEL_SLOT0, _SEL_LIQ, _SEL_FEE = _sel("slot0()"), _sel("liquidity()"), _sel("fee()")
_SEL_BAL = _sel("balanceOf(address)")
_SEL_SPACING, _SEL_BITMAP, _SEL_TICKS = _sel("tickSpacing()"), _sel("tickBitmap(int16)"), _sel("ticks(int24)")
_LOG_TICK = 0.000099995000333       # ln(1.0001)

_lock = threading.Lock()
_state: dict[str, dict] = {}          # pool (lower) → {L, sqrtP, tick, fee, bal0, bal1, ts}
_ticks: dict[str, dict] = {}          # pool (lower) → {tk, net, lo, hi, center, ts} (BR9c)
_spacing: dict[str, int] = {}         # pool (lower) → tickSpacing (неизменен у пула)
_stats = {"ok": 0, "fail": 0, "last_err": "", "tick_ok": 0, "tick_fail": 0, "tick_calls": 0}

# Бесключевые узлы с multicall (ревизия RPC 27.09); mainnet.base.org — последним: 429 на пачки.
_URLS = [u for u in (config.RPC_PUBLICNODE, config.RPC_BLASTAPI, config.RPC_TENDERLY,
                     config.RPC_DRPC, config.RPC_NATIVE) if u]
_w3 = None
_idx = 0


def _get_w3(rotate: bool = False):
    global _w3, _idx
    if rotate or _w3 is None:
        if rotate:
            _idx = (_idx + 1) % max(1, len(_URLS))
        _w3 = Web3(Web3.HTTPProvider(_URLS[_idx % len(_URLS)], request_kwargs={"timeout": (3.0, 8.0)}))
    return _w3


def _calls() -> list:
    out = []
    for p in V5_POOLS:
        pool = Web3.to_checksum_address(p["pool"])
        out += [(pool, True, _SEL_SLOT0), (pool, True, _SEL_LIQ), (pool, True, _SEL_FEE)]
        for sym in (p["t0"], p["t1"]):
            tok = config.token_address(sym)
            out.append((Web3.to_checksum_address(tok), True, _SEL_BAL + encode(["address"], [pool])))
    return out


def parse_results(results: list, now: float) -> dict[str, dict]:
    """aggregate3 → {pool: state}. Пул с любым неудачным полем пропускается целиком."""
    out: dict[str, dict] = {}
    for i, p in enumerate(V5_POOLS):
        r = results[i * 5:(i + 1) * 5]
        if len(r) < 5 or not all(ok and len(rd) >= 32 for ok, rd in r):
            continue
        out[p["pool"].lower()] = {
            "sqrtP": int.from_bytes(r[0][1][:32], "big"),
            # tick — второе слово slot0 у всех трёх форм (UniV3 7 полей, Pancake 7, SlipStream 6)
            "tick": decode(["int24"], r[0][1][32:64])[0] if len(r[0][1]) >= 64 else None,
            "L": decode(["uint128"], r[1][1][:32])[0],
            "fee": decode(["uint24"], r[2][1][:32])[0],
            "bal0": decode(["uint256"], r[3][1][:32])[0],
            "bal1": decode(["uint256"], r[4][1][:32])[0],
            "ts": now,
        }
    return out


def _agg3(w3, calls: list) -> list:
    """V5E (20.11): aggregate3 одним eth_call с калдатой из calldata_codec (eth_abi напрямую). Через
    ContractFunction.call web3 гонял map_abi_data/ABITypedData по каждому из сотен вызовов — ≈65% CPU потока
    v5_pools и прогрева transmit (проба 20.11: ≈11% CPU бота). Тот же запрос и ответ [(ok, returnData)]."""
    from services.calldata_codec import decode_aggregate3, encode_aggregate3
    data = encode_aggregate3({"target": t, "allowFailure": a, "callData": d} for t, a, d in calls)
    return list(decode_aggregate3(w3.eth.call({"to": _MULTICALL3, "data": data})))


def refresh_once(w3=None) -> int:
    """Один проход. Возвращает число обновлённых пулов; исключение — наружу (ротация у воркера)."""
    w3 = w3 or _get_w3()
    res = _agg3(w3, _calls())
    fresh = parse_results(res, time.time())
    with _lock:
        _state.update(fresh)
    return len(fresh)


def tick_mode() -> str:
    """BR9c: off — модель как была, тики не читаются; shadow — читаются, решает старая модель,
    тиковая считается рядом (тень [V5_TICK]); on — решает тиковая."""
    m = str(getattr(config, "MORPHO_V5_TICK_MODEL", "off") or "off").strip().lower()
    return {"1": "on", "true": "on", "yes": "on", "0": "off", "false": "off", "no": "off"}.get(m, m)


def _window_ticks() -> int:
    import math
    return int(math.log(1.0 + float(getattr(config, "MORPHO_V5_TICK_WINDOW", 0.06))) / _LOG_TICK)


def _agg_chunked(agg, calls: list) -> list:
    n = max(50, int(getattr(config, "MORPHO_V5_TICK_CALLS_PER_BATCH", 500)))
    out: list = []
    for i in range(0, len(calls), n):
        out += list(agg(calls[i:i + n]))
    return out


def read_ticks(agg, states: dict[str, dict], now: float, pools: list[str] | None = None) -> dict[str, dict]:
    """BR9c: тики пулов в окне ±MORPHO_V5_TICK_WINDOW вокруг текущего tick.

    agg(calls) → [(ok, returnData)] — aggregate3 на нужном блоке (воркер — latest, реплей — блок).
    states — результат parse_results (нужен tick). Пул, у которого не прочлось хоть что-то, в ответ
    не попадает: без полной картины тиков тиковая модель его не берёт (fail-closed).
    Возвращает {pool: {"tk": [тики по возрастанию], "net": {тик: liquidityNet}, "lo", "hi",
    "center", "ts"}}; lo/hi — края ПРОЧИТАННОГО окна (за ними ликвидность неизвестна)."""
    want = [p.lower() for p in (pools if pools is not None else [m["pool"] for m in V5_POOLS])]
    want = [p for p in want if p in states and states[p].get("tick") is not None]
    need_sp = [p for p in want if p not in _spacing]
    if need_sp:
        res = _agg_chunked(agg, [(Web3.to_checksum_address(p), True, _SEL_SPACING) for p in need_sp])
        for p, (ok, rd) in zip(need_sp, res):
            if ok and len(rd) >= 32:
                sp = decode(["int24"], rd[:32])[0]
                if sp > 0:
                    _spacing[p] = sp
    R = _window_ticks()
    calls, idx, win = [], [], {}
    for p in want:
        sp = _spacing.get(p)
        if not sp:
            continue
        t = int(states[p]["tick"])
        # компрессированные тики окна: края наружу + один шаг — у редких пулов (шаг 2000 ≈ 22% цены)
        # иначе окно уже заявленного и нога «упирается в край» внутри первого же диапазона
        lo_c, hi_c = (t - R) // sp - 1, -((-(t + R)) // sp) + 1
        win[p] = (lo_c * sp, hi_c * sp, t)
        for w in range(lo_c >> 8, (hi_c >> 8) + 1):
            calls.append((Web3.to_checksum_address(p), True, _SEL_BITMAP + encode(["int16"], [w])))
            idx.append((p, w))
    bm = _agg_chunked(agg, calls)
    bad: set[str] = set()
    init: dict[str, list[int]] = {p: [] for p in win}
    for (p, w), (ok, rd) in zip(idx, bm):
        if not ok or len(rd) < 32:
            bad.add(p)
            continue
        v = int.from_bytes(rd[:32], "big")
        sp, (lo, hi, _t) = _spacing[p], win[p]
        while v:
            b = (v & -v).bit_length() - 1
            v &= v - 1
            tk = ((w << 8) + b) * sp
            if lo <= tk <= hi:
                init[p].append(tk)
    calls, idx = [], []
    for p, tks in init.items():
        if p in bad:
            continue
        for tk in tks:
            calls.append((Web3.to_checksum_address(p), True, _SEL_TICKS + encode(["int24"], [tk])))
            idx.append((p, tk))
    res = _agg_chunked(agg, calls)
    nets: dict[str, dict[int, int]] = {p: {} for p in init if p not in bad}
    for (p, tk), (ok, rd) in zip(idx, res):
        if p in bad:
            continue
        if not ok or len(rd) < 64:          # liquidityNet — второе поле у Uni/Pancake/SlipStream
            bad.add(p)
            nets.pop(p, None)
            continue
        nets[p][tk] = decode(["int128"], rd[32:64])[0]
    _stats["tick_calls"] += len(need_sp) + len(bm) + len(res)
    out = {}
    for p, net in nets.items():
        lo, hi, t = win[p]
        out[p] = {"tk": sorted(net), "net": net, "lo": lo, "hi": hi, "center": t, "ts": now}
    return out


def ticks_stale_pools(now: float) -> list[str]:
    """Пулы, у которых тиков нет или текущий tick ушёл дальше половины окна от центра чтения."""
    half = _window_ticks() // 2
    with _lock:
        out = []
        for p, st in _state.items():
            t = st.get("tick")
            tk = _ticks.get(p)
            if t is None:
                continue
            if tk is None or abs(int(t) - tk["center"]) > half:
                out.append(p)
    return out


def get_ticks(pool: str, now: float | None = None) -> dict | None:
    """Тики пула, если моложе MORPHO_V5_TICK_MAX_AGE_SEC; иначе None (тиковая модель пул не берёт)."""
    now = time.time() if now is None else now
    max_age = float(getattr(config, "MORPHO_V5_TICK_MAX_AGE_SEC", 900.0))
    with _lock:
        tk = _ticks.get(pool.lower())
    if tk is None or now - tk["ts"] > max_age:
        return None
    return tk


def set_ticks(pool: str, tk: dict) -> None:
    """Для тестов и реплеев: положить тики пула (формат read_ticks)."""
    with _lock:
        _ticks[pool.lower()] = dict(tk)


def refresh_ticks_once(w3=None, pools: list[str] | None = None) -> int:
    """Тики по текущим состояниям (все пулы или указанные). Исключение — наружу."""
    w3 = w3 or _get_w3()
    with _lock:
        states = {p: dict(s) for p, s in _state.items()}
    fresh = read_ticks(lambda c: _agg3(w3, c), states, time.time(), pools)
    with _lock:
        _ticks.update(fresh)
    return len(fresh)


def state_age(now: float | None = None) -> float | None:
    """PR2132-A: возраст самого старого пула в снимке (воркер читает все одним aggregate3);
    None — снимка нет."""
    now = time.time() if now is None else now
    with _lock:
        ages = [now - s["ts"] for s in _state.values()]
    return max(ages) if ages else None


def get_state(pool: str, now: float | None = None) -> dict | None:
    """Состояние пула, если оно моложе MORPHO_V5_POOL_STATE_MAX_AGE_SEC; иначе None."""
    now = time.time() if now is None else now
    max_age = float(getattr(config, "MORPHO_V5_POOL_STATE_MAX_AGE_SEC", 120.0))
    with _lock:
        st = _state.get(pool.lower())
    if st is None or now - st["ts"] > max_age:
        return None
    return st


def set_state(pool: str, st: dict) -> None:
    """Для тестов и реплеев: положить состояние пула (ts — внутри st)."""
    with _lock:
        _state[pool.lower()] = dict(st)


def clear() -> None:
    with _lock:
        _state.clear()
        _ticks.clear()


def summary(now: float | None = None) -> str:
    now = time.time() if now is None else now
    max_age = float(getattr(config, "MORPHO_V5_POOL_STATE_MAX_AGE_SEC", 120.0))
    with _lock:
        ages = [now - s["ts"] for s in _state.values()]
    fresh = sum(1 for a in ages if a <= max_age)
    return (f"fresh={fresh}/{len(V5_POOLS)} age_max={max(ages) if ages else -1:.0f}s "
            f"ok={_stats['ok']} fail={_stats['fail']}")


# BR9c: тень/приёмка — каждый план v5 переоценивается второй моделью (morpho_adapter._plan_v5).
_tick_cmp = {"n": 0, "short": 0, "ratios": []}


def note_tick_compare(cp_out: float, tick_out: float, need: float) -> None:
    """Запомнить сравнение моделей на одном плане (выход ног по старой и тиковой модели, raw loan).
    short — план, который по тиковой модели не окупает repaid: при решении старой моделью это
    будущий ProfitTooLow (BR9a: 16 в блоке 51357175)."""
    with _lock:
        _tick_cmp["n"] += 1
        if need > 0 and tick_out < need:
            _tick_cmp["short"] += 1
        if cp_out > 0:
            r = _tick_cmp["ratios"]
            r.append(tick_out / cp_out)
            if len(r) > 500:
                del r[:250]


def tick_summary(now: float | None = None) -> str:
    """Строка [V5_TICK]: одна и та же в shadow и on (правило 2 §6.1)."""
    now = time.time() if now is None else now
    max_age = float(getattr(config, "MORPHO_V5_TICK_MAX_AGE_SEC", 900.0))
    with _lock:
        ages = [now - t["ts"] for t in _ticks.values()]
        n, short = _tick_cmp["n"], _tick_cmp["short"]
        r = sorted(_tick_cmp["ratios"])
        _tick_cmp.update(n=0, short=0, ratios=[])
    fresh = sum(1 for a in ages if a <= max_age)
    q = (f"tick/cp p10={r[len(r) // 10]:.3f} p50={r[len(r) // 2]:.3f} min={r[0]:.3f}" if r else "tick/cp -")
    return (f"mode={tick_mode()} ticks_fresh={fresh}/{len(V5_POOLS)} age_max={max(ages) if ages else -1:.0f}s "
            f"plans={n} tick_short={short} {q} ok={_stats['tick_ok']} fail={_stats['tick_fail']} "
            f"calls={_stats['tick_calls']}")


def v5_pool_state_worker() -> None:
    """Фоновый воркер: обновление раз в MORPHO_V5_POOL_REFRESH_SEC, сводка раз в 5 мин."""
    period = float(getattr(config, "MORPHO_V5_POOL_REFRESH_SEC", 20.0))
    tick_period = float(getattr(config, "MORPHO_V5_TICK_REFRESH_SEC", 300.0))
    last_log = last_ticks = last_tick_log = 0.0
    print(f"[V5_POOLS] worker started: {len(V5_POOLS)} pools, every {period:.0f}s, "
          f"urls={len(_URLS)} tick_model={tick_mode()}")
    while not KILL_EVENT.is_set():
        t0 = time.time()
        try:
            n = refresh_once()
            _stats["ok"] += 1
            if n < len(V5_POOLS):
                _stats["last_err"] = f"partial {n}/{len(V5_POOLS)}"
        except Exception as e:
            _stats["fail"] += 1
            _stats["last_err"] = str(e)[:120]
            print(f"[V5_POOLS] refresh failed ({_URLS[_idx % len(_URLS)][:40]}): {str(e)[:120]}")
            _get_w3(rotate=True)
        if tick_mode() in ("shadow", "on"):
            try:
                full = time.time() - last_ticks >= tick_period
                stale = None if full else ticks_stale_pools(time.time())
                if full or stale:
                    refresh_ticks_once(pools=stale)
                    _stats["tick_ok"] += 1
                    if full:
                        last_ticks = time.time()
            except Exception as e:
                _stats["tick_fail"] += 1
                print(f"[V5_TICK] tick refresh failed: {str(e)[:120]}")
                _get_w3(rotate=True)
            if t0 - last_tick_log >= 60.0:
                last_tick_log = t0
                print(f"[V5_TICK] {tick_summary()}")
        if t0 - last_log >= 300.0:
            last_log = t0
            print(f"[V5_POOLS] {summary()} last_err={_stats['last_err'] or '-'}")
            if getattr(config, "MORPHO_V5_LEG_GAS_RACE", "off") in ("shadow", "on"):
                from core.adapters.morpho_v5_router import leg_gas_summary
                print(f"[V5_LEG_GAS] {leg_gas_summary()}")
        if KILL_EVENT.wait(max(1.0, period - (time.time() - t0))):
            break
