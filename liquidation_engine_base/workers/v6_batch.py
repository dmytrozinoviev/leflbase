"""V6 (30.10): пачка MorphoBatchLiquidatorV6 по раунду SVR — хвост после разлока Atlas.

Разбор 30.10 18:53 (cbBTC, блок 53298519): Atlas в своём metacall взял 33 позиции, оставшиеся 50
($63 премии) забрали 0x4Da50cDa (две пачки в ТОМ ЖЕ кадре, что metacall — знает о разлоке заранее) и
0x20f63594. Наш план того раунда: would_fire=83, top=12 подписаны v5, 71 отрезаны — хвост мы даже не
пытались взять. Здесь — эти отрезанные цели одной tx контракта V6 (отбор на цепи, флеш-займ Morpho,
общая продажа залога):

  • «стоящие» выстрелы (V6_STANDING_ENABLED): от плана раунда до N* — по одной tx в каждый кадр потока
    флешблоков со ставкой V6_STANDING_TIP_GWEI (ниже metacall Atlas: запись кадров 18.10 — до metacall
    в его кадре ни одной tx с меньшей ставкой, после — 270 меньших / 4 больших-опоздавших). Tx в пуле
    встаёт сразу за metacall, раньше пачки 0x4da50, пришедшей позже. До разлока оракул отдаёт старую
    цену → maxPrice-порог контракта: выход после одного price() (≈44k газа, форк 30.10).
    ⚠ 02.11: в блоках пролива 30.10 (53258521/53258745/53265189) metacall — ПОСЛЕДНЯЯ tx своей серии,
    за ним сразу голова k+1; «сразу за metacall» в проливе не подтверждено → строка `[V6] place`
    (idx metacall vs наши в блоке разлока, verdict after_meta / before_meta_only / not_in_block) — приёмка;
  • VS (02.11): V6_SKIP_TOP=0 — пачка по ВСЕМУ раунду (что взял Atlas, отсеет контракт), а не только
    за top-12 v5: реактивный путь 1 (места 8–19) ложится в k+2 при любой задержке (SP1);
  • после разлока (поток / опрос) — ещё V6_POST_UNLOCK_SHOTS выстрелов со ставкой гонки
    V6_RACE_TIP_GWEI; без «стоящих» — только они (реактивная пачка).

Полоса — одна выделенная (V6_LANE): из pool_operators она исключена (base.ProtocolAdapter), nonce —
общий распределитель operator_pool, регистрирует её этот модуль. Суточный потолок V6_DAILY_CAP_USD — по
убыли баланса полосы (на ней ничего, кроме V6). Строки: `[V6] plan` (раунд), `[V6] summary` (события
контракта после N*), `[V6] budget` — в обоих состояниях флагов печатается plan (как было бы).
"""
from __future__ import annotations

import math
import threading
import time

import config

_lock = threading.Lock()
_rounds: dict = {}                     # (asset, round) → state
_frame = threading.Event()             # кадр потока пришёл (flashblocks_feed._doorbell_frame)
_lane_acct = [None]
_day = {"date": "", "start_wei": 0, "spent_wei": 0, "capped": False}
_planned_blocks: dict = {}   # SAL: (asset, round, ev_block) → syms — один план на transmit агрегатора
_stats = {"rounds": 0, "planned": 0, "sent": 0, "standing": 0, "race": 0, "skips": {}}

_BATCH_SIG = ("batch((address,address,address,address,uint256),address[],uint256,uint256,uint256,"
              "uint256,uint256,(uint256,(uint8,address,address,bytes)[])[])")
# CAP7 (10.11): V7 — тот же batch + uint256 maxSeized в конце (minGross на том же смещении, _MIN_GROSS_OFF)
_BATCH_SIG_V7 = _BATCH_SIG[:-1] + ",uint256)"
_T_LIQ = "BatchLiquidated(bytes32,uint256,uint256,uint256,uint256,uint256)"
_T_SKIP = "BatchSkipped(bytes32,uint8,uint256,uint256,uint256)"
_SKIP_NAMES = {1: "none", 2: "min_gross", 3: "expired", 4: "price_gate"}
ORACLE_PRICE_SCALE = 10 ** 36
_WAD = 10 ** 18


def contract() -> str:
    return (getattr(config, "MORPHO_V6_CONTRACT_ADDRESS", "") or "").strip()


def enabled() -> bool:
    return bool(getattr(config, "V6_BATCH_ENABLED", False)) and bool(contract())


def capped() -> bool:
    """CAP7: контракт пачки — V7 (batch(…, maxSeized), частичная цель на границе потолка)."""
    return bool(getattr(config, "MORPHO_V6_CONTRACT_CAPPED", False))


def standing_enabled() -> bool:
    return enabled() and bool(getattr(config, "V6_STANDING_ENABLED", False))


def _skip(why: str) -> None:
    with _lock:
        _stats["skips"][why] = _stats["skips"].get(why, 0) + 1


# ── calldata ────────────────────────────────────────────────────────────────

def encode_batch(mp: tuple, borrowers: list, min_each: int, min_gross: int, min_profit: int,
                 deadline: int, max_price: int, legs: list, max_seized: int = 0) -> bytes:
    """legs: [(bps, [(kind, pool, token_out, data)])] — bps доли изъятого залога, 0 = остаток.
    max_seized — потолок изъятого залога пачки (только V7, capped()); 0 — без потолка."""
    from eth_abi import encode
    from web3 import Web3
    v7 = capped()
    sel = Web3.keccak(text=_BATCH_SIG_V7 if v7 else _BATCH_SIG)[:4]
    types = ["(address,address,address,address,uint256)", "address[]", "uint256", "uint256", "uint256",
             "uint256", "uint256", "(uint256,(uint8,address,address,bytes)[])[]"]
    vals = [mp, [Web3.to_checksum_address(b) for b in borrowers], int(min_each), int(min_gross),
            int(min_profit), int(deadline), int(max_price),
            [(int(bps), [(int(k), Web3.to_checksum_address(p), Web3.to_checksum_address(t), d)
                         for k, p, t, d in hops]) for bps, hops in legs]]
    if v7:
        types.append("uint256")
        vals.append(max(0, int(max_seized)))
    return bytes(sel) + encode(types, vals)


_MIN_GROSS_OFF = 4 + 32 * 7     # batch(): MarketParams — 5 слов, borrowers — смещение, minEach, minGross


def plan_gas(n: int, legs_gas: int, scaled: bool = True) -> tuple[int, int]:
    """GLS2 (10.11, форк cbXRP 2398): (лимит, формула). Лимит = масштаб × (база + n × цель) + V6_GAS_LEGS_MULT × ноги —
    газ ног роутер недооценивает (крупный свап: 1 нога 1.30M при ×0.8-лимите 1.17M). scaled=False — без GLS (VT2)."""
    # VSL2 (20.11): одиночка V7 — своя база (форк: V7 1 цель 331–451k, 2 хопа с потолком 957k; база пачки 500k
    # раздувала лимит и срезала ставку от баланса полосы)
    base = int(getattr(config, "V6_GAS_BASE_SINGLE", 0) or 0) if int(n) == 1 else 0
    core = (base or int(getattr(config, "V6_GAS_BASE", 500_000))) + int(n) * int(getattr(config, "V6_GAS_PER_ITEM", 60_000))
    mult = max(1.0, min(3.0, float(getattr(config, "V6_GAS_LEGS_MULT", 1.3) or 1.0)))
    gas = int((gas_scale() if scaled else 1.0) * core + mult * int(legs_gas))
    return min(int(getattr(config, "V6_GAS_CAP", 8_000_000)), gas), core + int(legs_gas)


def eff_gas(plan: dict) -> int:
    """GLS2: лимит «как до GLS2» (масштаб × формула) — для «ожидаемого расхода» (лимит × доля / gas_scale(), доли
    калиброваны на нём). Запас на ноги в лимите не завышает ожидаемый газ ставки/окупаемости."""
    f = int(plan.get("gas_formula", 0) or 0)
    return int(gas_scale() * f) if f > 0 else int(plan.get("gas", 0) or 0)


def lite_contract() -> str:
    return (getattr(config, "MORPHO_LITE_CONTRACT_ADDRESS", "") or "").strip()


def lite_stop_path() -> str:
    import os
    p = str(getattr(config, "V6_LITE_STOP_FILE", "data/v6_lite_stop.json") or "data/v6_lite_stop.json")
    return p if os.path.isabs(p) else os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), p)


def lite_stopped() -> dict | None:
    """Стоп лайта из TG (/lite_stop) — файл, переживает рестарт; снять — /lite_start (удаляет файл)."""
    import json
    import os
    p = lite_stop_path()
    if not os.path.exists(p):
        return None
    try:
        return json.load(open(p)) or {"why": "?"}
    except Exception:
        return {"why": "файл стопа не читается"}


def lite_set_stop(why: str | None) -> None:
    """why — поставить стоп (одиночные снова идут на V7); None — снять."""
    import json
    import os
    p = lite_stop_path()
    if why is None:
        try:
            os.remove(p)
        except FileNotFoundError:
            pass
        return
    os.makedirs(os.path.dirname(p), exist_ok=True)
    json.dump({"why": why, "ts": time.time()}, open(p, "w"))


def lite_on() -> bool:
    """LITE (17.11): одиночные tx — на MorphoLiteLiquidator (без флеш-займа, профит owner'у в той же tx)."""
    return bool(getattr(config, "V6_LITE_ENABLED", False)) and bool(lite_contract()) and lite_stopped() is None


def tx_to(plan: dict) -> str:
    """Адрес tx плана: лайт-план несёт свой `to`, остальные — V7."""
    return str(plan.get("to") or "") or contract()


def our_contracts() -> list:
    """Контракты, чьи BatchLiquidated/BatchSkipped — наши (V7 + лайт)."""
    return [a for a in (contract(), lite_contract()) if a]


def tip_gas_p(plan: dict, frac_key: str = "V6_VT_TIP_GAS_FRAC") -> int:
    """Газ, на который делится доля приза в ставке. LITE: модель расхода лайт-tx (база + ноги) — её лимит не завышен
    вдвое, как у V7, и доли V6_VT_*_TIP_GAS_FRAC (калиброваны на лимите V7) к нему неприменимы. Остальные — _tip_gas."""
    exp = int(plan.get("lite_exp", 0) or 0)
    return exp if exp > 0 else _tip_gas(eff_gas(plan), frac_key)


def spend_gas_p(plan: dict, frac: float) -> int:
    """Ожидаемый газ взятой tx (окупаемость, потолок трат, CB): LITE — модель, V7 — лимит × доля."""
    exp = int(plan.get("lite_exp", 0) or 0)
    return exp if exp > 0 else int(eff_gas(plan) * frac)


def pack_route(legs: list) -> bytes:
    """LITE: ноги [(bps, [(kind, pool, token_out, data)])] → упакованный маршрут контракта:
    [uint16 bps][uint8 nHops][nHops × (pool 20 байт, tokenOut 20 байт)]. bps 0 = остаток (последняя нога)."""
    out = b""
    for bps, hops in legs:
        out += int(bps).to_bytes(2, "big") + len(hops).to_bytes(1, "big")
        for _k, pool, tok, _d in hops:
            out += bytes.fromhex(str(pool).lower().removeprefix("0x")) + bytes.fromhex(str(tok).lower().removeprefix("0x"))
    return out


_LITE_SIG = "liquidate((address,address,address,address,uint256),address,uint256,bytes)"


def encode_lite(mp: tuple, borrower: str, min_profit: int, legs: list) -> bytes:
    from eth_abi import encode
    from web3 import Web3
    return bytes(Web3.keccak(text=_LITE_SIG)[:4]) + encode(
        ["(address,address,address,address,uint256)", "address", "uint256", "bytes"],
        [mp, Web3.to_checksum_address(borrower), int(min_profit), pack_route(legs)])


def lite_hops_gas(venues: list | None, n_hops: int, legs_gas: int) -> int:
    """LG2 (21.11): газ хопов лайта. Uniswap V3 — V6_LITE_GAS_PER_HOP (форк 19326/19329: лайт 1 нога × 2 хопа Uni
    = 306–336k всего, т.е. ≈60–75k хоп против 90k модели); прочие площадки — модель роутера (SlipStream 200k: TWAP
    observe() внутри пула, замера лайта нет). Площадки неизвестны / PER_HOP 0 — газ ног роутера (как было)."""
    per = int(getattr(config, "V6_LITE_GAS_PER_HOP", 0) or 0)
    if per <= 0 or not venues or len(venues) != n_hops:
        return max(0, int(legs_gas))
    from core.adapters.v5_pools import V5_GAS_PER_HOP
    return sum(per if v == "uniswap" else int(V5_GAS_PER_HOP.get(v, 200_000)) for v in venues)


def lite_plan(mp: tuple, borrower: str, min_profit: int, legs: list, legs_gas: int, max_seized: int,
              venues: list | None = None) -> dict | None:
    """LITE: {to, calldata, gas, lite_exp} одиночной tx на лайт-контракт или None (выключено / потолок maxSeized —
    только V7 / хоп не V3 / хопов больше V6_LITE_MAX_HOPS / нет ног)."""
    if not lite_on() or int(max_seized or 0) > 0 or not legs:
        return None
    hops = [h for _b, hs in legs for h in hs]
    if not hops or any(int(h[0]) != 0 for h in hops) or len(hops) > int(getattr(config, "V6_LITE_MAX_HOPS", 4) or 0):
        return None
    if any(int(b) == 0 for b, _h in legs[:-1]) or int(legs[-1][0]) != 0:
        return None                        # остаток — только последняя нога (как в V7)
    exp = int(getattr(config, "V6_LITE_GAS_BASE", 185_000)) + lite_hops_gas(venues, len(hops), legs_gas)
    mult = max(1.0, min(3.0, float(getattr(config, "V6_LITE_GAS_LIMIT_MULT", 1.35) or 1.0)))
    return {"to": lite_contract(), "calldata": encode_lite(mp, borrower, min_profit, legs),
            "gas": min(int(getattr(config, "V6_GAS_CAP", 8_000_000)), int(exp * mult)), "lite_exp": exp}


def gas_scale() -> float:
    """GLS (09.11): лимит газа пачки = формула × V6_GAS_LIMIT_SCALE. Взятые пачки V6 (11 шт., 30.10–08.11) тратили
    0.32–0.62 лимита формулы, а баланс полосы узел держит под весь лимит → потолок ставки занижен. 1.0 — как было."""
    return min(1.0, max(0.3, float(getattr(config, "V6_GAS_LIMIT_SCALE", 1.0) or 1.0)))


def gas_frac(key: str, default: float) -> float:
    """Доля лимита = ожидаемый расход. Доли калиброваны на лимите формулы — при ужатом лимите (GLS) пересчёт,
    иначе «хочу», потолок трат и окупаемость сдвинулись бы на 1/scale."""
    frac = float(getattr(config, key, None) or default)
    return min(1.0, frac / gas_scale())


def gas_floor_usd(plan: dict, tip_wei: int, base_wei: int, eth_usd: float) -> float:
    """GF (07.11, cbXRP 2322): газ ВЗЯТОЙ пачки в $ при этой ставке × V6_MIN_GROSS_GAS_MULT. Ожидаемый расход —
    лимит × V6_VT_PAYBACK_GAS_FRAC (как VTP). 0 — выключено / нет цены ETH."""
    mult = float(getattr(config, "V6_MIN_GROSS_GAS_MULT", 0.0) or 0.0)
    if mult <= 0 or eth_usd <= 0 or plan.get("lite"):
        return 0.0
    frac = gas_frac("V6_VT_PAYBACK_GAS_FRAC", 0.5)
    return mult * eff_gas(plan) * frac * (int(base_wei) + int(tip_wei)) / 1e18 * float(eth_usd)


def with_gas_floor(plan: dict, tip_wei: int, base_wei: int, eth_usd: float | None = None) -> bytes:
    """calldata пачки с minGross ≥ газа взятой tx при ЭТОЙ ставке. Контракт сверяет премию целей на цепи в момент
    исполнения ДО флеш-займа: не дотянула — BatchSkipped(min_gross) за ≈90k газа вместо продажи залога (≈1M+).
    VTP режет по ожидаемому призу до отправки; GF — по факту в блоке (цели забрал Atlas/чужой — дорогой пачки нет).
    minGross только поднимается (конфиг V6_MIN_GROSS_USD остаётся полом)."""
    cd = plan["calldata"]
    if plan.get("lite"):                   # LITE: у лайт-контракта нет minGross (свой расчёт HF на цепи, пропуск ≈40k)
        return cd
    if eth_usd is None:
        from cache.price_cache import get_price
        eth_usd = float(get_price("WETH") or 0.0)
    floor_usd = gas_floor_usd(plan, tip_wei, base_wei, eth_usd)
    usd_raw = int(plan.get("usd_raw") or 0)
    if floor_usd <= 0 or usd_raw <= 0 or len(cd) < _MIN_GROSS_OFF + 32:
        return cd
    cur = int.from_bytes(cd[_MIN_GROSS_OFF:_MIN_GROSS_OFF + 32], "big")
    want = int(floor_usd * usd_raw)
    plan["gross_floor_usd"] = round(max(cur, want) / usd_raw, 2)
    if want <= cur:
        return cd
    return cd[:_MIN_GROSS_OFF] + want.to_bytes(32, "big") + cd[_MIN_GROSS_OFF + 32:]


# ── план раунда ─────────────────────────────────────────────────────────────

def _inv_lif(lltv_wad: int) -> int:
    lif = min(int(1.15e18), (_WAD * _WAD) // (_WAD - (int(0.3e18) * (_WAD - lltv_wad)) // _WAD))
    return (_WAD * _WAD) // lif


def predicted_price(rec: dict, syms: set, mult: float) -> int:
    """Цена оракула рынка после применения раунда: залог — актив раунда → ×mult; заём — ÷mult."""
    old = int(rec.get("oracle_price", 0) or 0)
    if old <= 0 or mult <= 0:
        return 0
    if rec.get("collateral_symbol") in syms:
        return int(old * mult)
    if rec.get("debt_symbol") in syms:
        return int(old / mult)
    return old


def gate_price(new_price: int, old_price: int) -> int:
    """maxPrice контракта: цена раунда + V6_GATE_BPS. 0 — раунд цену рынка не роняет (стоящим не стрелять:
    до разлока каждый выстрел дошёл бы до полного отбора, 414k газа)."""
    if new_price <= 0 or old_price <= 0:
        return 0
    gate = new_price + new_price * int(getattr(config, "V6_GATE_BPS", 5)) // 10_000
    return gate if gate < old_price else 0


def select(cands: list, skip_top: int, max_n: int) -> dict:
    """{market_id: [(borrower, rec)]} — цели раунда без первых skip_top (их подписывает v5)."""
    out: dict = {}
    for b, rec, _hf_now, _hf_round, _prize in cands[skip_top:]:
        mid = str(rec.get("market_id") or "")
        if not mid or not rec.get("market_params"):
            continue
        lst = out.setdefault(mid, [])
        if len(lst) < max_n:
            lst.append((b, rec))
    return out


def _usd_to_loan_raw(usd: float, rec: dict) -> int:
    from cache.price_cache import get_price
    sym = rec.get("debt_symbol", "")
    px = 1.0 if sym in config.STABLECOINS else float(get_price(sym) or 0.0)
    if px <= 0:
        return 0
    return int(usd / px * 10 ** int(rec.get("loan_decimals", 18)))


def tip_prize(p: dict) -> float:
    """RE (14.11, форк cbBTC 16195): ценность tx для ставки и окупаемости = min(приз по оракулу, оценка маршрута:
    выход ног − возврат Morpho на долю этой пачки). Приз 0x362ff740 по оракулу $704, реально через Uni 0.05% — $300
    (пул на 2.4% ниже оракула после продаж Atlas), через Aerodrome CL — $570: доля «приза» переплатила бы газом.
    V6_TIP_ON_ROUTE_EDGE=0 или оценки нет — приз как было."""
    prize = float(p.get("prize", 0.0) or 0.0)
    edge = p.get("route_edge_usd")
    if edge is None or not bool(getattr(config, "V6_TIP_ON_ROUTE_EDGE", False)):
        return prize
    return max(0.0, min(prize, float(edge) * float(p.get("cap_frac", 1.0) or 1.0)))


_race_tl = threading.local()               # VRP: доля ставки гонки для выбора ног на время сборки плана пути


def route_race_gwei(edge_usd: float, gas: int, eth_usd: float) -> float:
    """RRT (14.11): ставка гонки, под которую выбираются ноги — V6_ROUTE_RACE_PCT реальной оценки плана (выход ног −
    возврат Morpho) на газ плана, потолок V6_ROUTE_RACE_MAX_GWEI. 0 — выключено / нечего оценивать."""
    if not bool(getattr(config, "V6_ROUTE_RACE", False)) or edge_usd <= 0 or gas <= 0 or eth_usd <= 0:
        return 0.0
    pct = getattr(_race_tl, "pct", None)          # VRP (20.11): своя доля ставки пути (VT2G), иначе общая V6
    pct = float(getattr(config, "V6_ROUTE_RACE_PCT", 0.35) or 0.0) if pct is None else float(pct)
    g = pct * edge_usd / eth_usd * 1e18 / gas / 1e9
    cap = getattr(_race_tl, "cap", None)
    cap = float(getattr(config, "V6_ROUTE_RACE_MAX_GWEI", 0.0) or 0.0) if cap is None else float(cap)
    return min(g, cap) if cap > 0 else g


def _race_split(rec: dict, amt: int, repaid_per_coll: float, split: dict, get_state, get_ticks) -> dict:
    """RRT (14.11, форк cbBTC 16195): наши пачки V6 тратили 0.8–1.9M газа на 4–8 свопов (роутер дробил продажу при
    цене газа 0), победители вне Atlas — 1 флеш + 1–2 свопа (0x4131C1b5 127k/цель). На форке тот же V7 одной ногой:
    1 цель 333–453k газа, 4 цели 531–712k. Второй план — ноги по цене ставки гонки; берём его, если он продаёт не меньше
    V6_ROUTE_RACE_MIN_COVER залога и выгоднее по (выход − газ × ставка). Иначе — базовый."""
    from core.adapters import morpho_v5_router as _router
    from cache.price_cache import get_price
    raw_per_usd = _usd_to_loan_raw(1.0, rec)
    eth = float(get_price("WETH") or 0.0)
    seized = int(split.get("seized", 0) or 0)
    if raw_per_usd <= 0 or eth <= 0 or seized <= 0:
        return split
    edge_usd = (float(split.get("out", 0.0) or 0.0) - seized * repaid_per_coll) / raw_per_usd
    gwei = route_race_gwei(edge_usd, int(split.get("gas", 0) or 0), eth)
    if gwei < float(getattr(config, "V6_ROUTE_RACE_MIN_GWEI", 2.0) or 0.0):
        return split
    per_unit = gwei * 1e9 * eth / 1e18 * raw_per_usd                 # loan-raw за единицу газа
    try:
        alt = _router.plan_split(rec.get("collateral_symbol", ""), rec.get("debt_symbol", ""), int(amt),
                                 repaid_per_coll, per_unit, get_state, time.time(), get_ticks)
    except Exception as e:                       # noqa: BLE001 — второй план не повод терять первый
        print(f"[V6] route race {rec.get('collateral_symbol')}: {type(e).__name__}: {str(e)[:100]}")
        return split
    cover = float(getattr(config, "V6_ROUTE_RACE_MIN_COVER", 0.98) or 0.0)
    if int(alt.get("seized", 0) or 0) < seized * cover or not alt.get("legs"):
        return split
    v_base = float(split.get("out", 0.0)) - int(split.get("gas", 0)) * per_unit
    v_alt = float(alt.get("out", 0.0)) - int(alt.get("gas", 0)) * per_unit
    if v_alt <= v_base:
        return split
    alt = dict(alt)
    alt["race"] = {"gwei": round(gwei, 2), "legs": (len(split["legs"]), len(alt["legs"])),
                   "gas": (int(split.get("gas", 0)), int(alt.get("gas", 0))),
                   "out_usd": (float(split.get("out", 0.0)) / raw_per_usd, float(alt.get("out", 0.0)) / raw_per_usd)}
    with _lock:
        _stats["route_race"] = _stats.get("route_race", 0) + 1
    return alt


def legs_gas_of(split: dict) -> int:
    """GL3 (14.11): газ ног для лимита пачки — без базы роутера V5_GAS_BASE (200k: флеш/ликвидация MorphoLiquidatorV5).
    plan_gas уже кладёт свою базу V6_GAS_BASE, а ноги умножает на V6_GAS_LEGS_MULT → база роутера шла в лимит дважды
    (+260k): 1 цель 1 нога Uni — лимит 851k при 333k на форке. V6_LEGS_NO_ROUTER_BASE=0 — как было."""
    from core.adapters.v5_pools import V5_GAS_BASE
    gas = int(split.get("gas", 0) or 0)
    if bool(getattr(config, "V6_LEGS_NO_ROUTER_BASE", False)):
        gas -= int(V5_GAS_BASE)
    return max(0, gas)


def _legs_for(rec: dict, seized_raw: int, new_price: int, prior: dict | None = None) -> tuple[list, int]:
    """Ноги роутера v5 на ожидаемый залог → доли (bps); газ ног. [] — маршрута нет.
    P2 (ревью 10.11, Н2): prior = {"amt": уже продано цепочкой, "paths": {путь: amount}} — план на amt + seized_raw,
    ноги — ПРИРАЩЕНИЕ по путям (пулы сдвинуты предыдущими tx цепочки); .cap — сколько осталось этой пачке,
    .total — сколько роутер продаёт всего (с prior), .paths — суммы по путям всего плана."""
    from core.adapters import morpho_v5_router as _router
    from services import v5_pool_state as _pool_state
    mp = rec["market_params"]
    inv_lif = _inv_lif(int(mp.get("lltv_wad", 0) or 0))
    repaid_per_coll = new_price * inv_lif / (ORACLE_PRICE_SCALE * _WAD)
    get_ticks = _pool_state.get_ticks if _pool_state.tick_mode() == "on" else None
    done = int((prior or {}).get("amt", 0) or 0)
    done_paths = dict((prior or {}).get("paths") or {})
    split = _router.plan_split(rec.get("collateral_symbol", ""), rec.get("debt_symbol", ""), done + int(seized_raw),
                               repaid_per_coll, 0.0, _pool_state.get_state, time.time(), get_ticks)
    if not split.get("legs"):
        return [], 0
    split = _race_split(rec, done + int(seized_raw), repaid_per_coll, split, _pool_state.get_state, get_ticks)
    marg = []                              # (amount этой пачки, нога плана)
    paths: dict = {}
    for leg in split["legs"]:
        k = tuple(h[0].lower() for h in leg["hops"])
        paths[k] = int(leg["amount"])
        a = int(leg["amount"]) - int(done_paths.get(k, 0))
        if a > 0:
            marg.append((a, leg))
    legs = _Legs()
    legs.total = int(split.get("seized", 0) or 0)
    legs.paths = paths
    # CAP7: сколько залога роутер продаёт выше oracle/LIF×(1+edge); с prior — остаток после цепочки
    legs.cap = max(0, legs.total - done)
    if not marg or legs.cap <= 0:
        return [], 0
    total = sum(a for a, _l in marg) or 1
    n = len(marg)
    gas = legs_gas_of(split)
    legs.race = split.get("race")
    if done:                               # газ ног, которых в этой пачке нет (их заполнили предыдущие tx)
        gas -= sum(int(l.get("gas", 0) or 0) for l in split["legs"] if all(l is not m for _a, m in marg))
    for i, (a, leg) in enumerate(marg):
        hops = []
        for pool, _tin, tout, _venue in leg["hops"]:
            addr = config.token_address(tout)
            if not addr:
                return [], 0
            hops.append((0, pool, addr, b""))
        legs.append((0 if i == n - 1 else max(1, a * 10_000 // total), hops))
    # SS: хопы ног (пул, вход, выход, площадка) и выход/долг всего плана — порог цены пулов для безубыточных одиночек
    legs.hops_meta = [list(leg["hops"]) for _a, leg in marg]
    legs.amounts_meta = [int(a) for a, _leg in marg]
    legs.out = float(split.get("out", 0.0) or 0.0)
    legs.need = float(legs.total) * repaid_per_coll
    return legs, max(0, gas)


class _Legs(list):
    """Ноги роутера + .cap — ёмкость маршрута (raw залога). Простой list (подмена в тестах) — ёмкость неизвестна."""
    cap = 0
    total = 0
    paths: dict = {}
    hops_meta: list = []
    amounts_meta: list = []
    out = 0.0
    need = 0.0
    race = None


def chain_route_cap() -> bool:
    """P2 (ревью 10.11, Н2): ёмкость роутера общая на цепочку раунда."""
    return bool(getattr(config, "V6_VT_CHAIN_ROUTE_CAP", True))


def route_key(rec: dict) -> tuple:
    """Бюджет ёмкости — по паре залог/долг: рынки с одной парой продают в одни пулы."""
    return (str(rec.get("collateral_symbol") or ""), str(rec.get("debt_symbol") or ""))


def fit_route(recs: list, rec0: dict, price: int, cap_used: dict | None = None) -> dict | None:
    """CAP7 (10.11, форк cbXRP 2398): маршрут продажи под ёмкость роутера. None — маршрута нет.
    {"recs", "legs", "legs_gas", "max_seized", "cap_frac", "seized", "cap"}:
      V7 (capped()) — цели те же, max_seized = ёмкость × V6_SEIZED_CAP_FRAC (граничная цель — частично в контракте);
      V6 — цели по порядку, чей ожидаемый залог влезает в ёмкость (крупная не влезла — следующие мельче пробуются);
      ёмкость ≥ V6_SEIZED_CAP_FULL ожидаемого или неизвестна — без потолка (как было).
    cap_frac — доля ожидаемого залога, что пачка реально возьмёт (приз пачки × cap_frac).
    P2: cap_used — бюджет цепочки {route_key: {"amt", "paths"}} (общий для всех tx раунда, порядок — порядок цепочки);
    пачка продаёт в пулы, сдвинутые предыдущими; остатка нет → {"spent": True}. Запись бюджета — здесь же.
    Ёмкость связала пачку (потолок/отбор) — маршрут «закрыт»: следующие пачки цепочки на нём не строятся (форк 2398)."""
    seized = _expected_seized(recs, price)
    if seized <= 0:
        return None
    key = route_key(rec0) if cap_used is not None else None
    prior = cap_used.get(key) if key is not None else None
    if prior and prior.get("closed"):
        # форк 2398 (10.11): ёмкость маршрута уже связала предыдущую пачку цепочки — остаток в блоке разлока съедают
        # конкуренты (idx 4 продал раньше нас): 2-я tx ревертит ProfitTooLow ($470–534 газа) при любом FRAC
        return {"spent": True, "seized": seized}
    legs, legs_gas = _legs_for(rec0, seized, price, prior) if prior else _legs_for(rec0, seized, price)
    if not legs:
        return {"spent": True, "seized": seized} if prior else None
    cap = int(getattr(legs, "cap", 0) or 0)
    done = int((prior or {}).get("amt", 0) or 0)
    total = int(getattr(legs, "total", 0) or 0) or cap
    out = {"recs": recs, "legs": legs, "legs_gas": legs_gas, "max_seized": 0, "cap_frac": 1.0,
           "seized": seized, "cap": cap}
    full = float(getattr(config, "V6_SEIZED_CAP_FULL", 0.98) or 0.0)
    frac = min(1.0, max(0.0, float(getattr(config, "V6_SEIZED_CAP_FRAC", 1.0) or 0.0)))

    def _book(taken: int, lg, closed: bool = False) -> None:
        if key is None or taken <= 0:
            return
        tot_paths = dict(getattr(lg, "paths", {}) or {})
        prev = dict((prior or {}).get("paths") or {})
        add = {k: max(0, v - int(prev.get(k, 0))) for k, v in tot_paths.items()}
        s = sum(add.values()) or 1
        new = dict(prev)
        for k, v in add.items():
            new[k] = int(new.get(k, 0)) + v * min(1.0, taken / s)
        cap_used[key] = {"amt": done + int(taken), "paths": {k: int(v) for k, v in new.items()}, "closed": closed}

    if cap <= 0 and not prior:
        return out                         # ёмкость неизвестна (подмена в тестах) — как было
    if total >= (done + seized) * full:    # роутер продаёт всё запрошенное — ёмкость не связывает
        _book(seized, legs)
        return out
    limit = min(cap, int(total * frac) - done)
    if limit <= 0:
        return {"spent": True, "seized": seized} if prior else None
    if capped():
        out["max_seized"] = limit
        out["cap_frac"] = limit / seized
        _book(limit, legs, closed=True)
        return out
    keep, tot = [], 0                      # V6: только целиком влезающие цели
    for b, rec in recs:
        s = _expected_seized([(b, rec)], price)
        if s > 0 and tot + s <= limit:
            keep.append((b, rec))
            tot += s
    if not keep:
        return None
    legs2, gas2 = _legs_for(rec0, tot, price, prior) if prior else _legs_for(rec0, tot, price)
    if not legs2:
        return None
    out.update({"recs": keep, "legs": legs2, "legs_gas": gas2, "cap_frac": tot / seized})
    _book(tot, legs2, closed=True)
    return out


def _expected_seized(recs: list, new_price: int) -> int:
    tot = 0
    for _b, rec in recs:
        lltv = int((rec.get("market_params") or {}).get("lltv_wad", 0) or 0)
        borrow = int(rec.get("borrow_raw", 0) or 0)
        coll = int(rec.get("collateral_raw", 0) or 0)
        if lltv <= 0 or new_price <= 0:
            continue
        seized = borrow * _WAD * ORACLE_PRICE_SCALE // (new_price * _inv_lif(lltv))
        tot += min(coll, seized)
    return tot


def on_round(shot: dict, cands: list) -> None:
    """Из svr_shot._round_scan (поток svr_round) — план и запуск выстрелов раунда. Не бросает."""
    try:
        _on_round(shot, cands)
    except Exception as e:
        print(f"[V6] on_round error {shot.get('asset')}: {type(e).__name__}: {str(e)[:160]}")


def _on_round(shot: dict, cands: list) -> None:
    if not contract() or not cands:
        return
    from cache.price_cache import get_applied_oracle_price
    asset = shot["asset"]
    syms = set(shot.get("syms") or [asset])
    ev_block = int(shot.get("ev_block", 0) or 0)
    if ev_block and bool(getattr(config, "V6_SIBLING_DEDUP", True)):
        # SAL (04.11 cbBTC 13419/13420, 13129, 13194): один transmit агрегатора tBTC+cbBTC приходил
        # двумя раундами (поток R+1 / лог R) → два одинаковых плана по одному рынку, 6 гонок вместо 3.
        with _lock:                        # проверка и бронь — под одним замком (нити v6_round параллельны)
            dup = next(((a, r) for (a, r, blk), ss in _planned_blocks.items()
                        if blk == ev_block and ss & syms), None)
            if dup is None:
                _planned_blocks[(asset, int(shot["round"]), ev_block)] = set(syms)
                while len(_planned_blocks) > 64:
                    _planned_blocks.pop(next(iter(_planned_blocks)))
        if dup is not None:
            _skip("sibling_dup")
            print(f"[V6] plan {asset} round={shot['round']} ev_blk={ev_block} — уже есть {dup[0]} "
                  f"round={dup[1]} того же transmit'а, второй план не строим")
            return
    t_in = time.time()
    applied = get_applied_oracle_price(asset, max_age_s=600.0) or 0.0
    mult = float(shot["price"]) / applied if applied > 0 else 0.0
    deadline = int(shot["t_star"] + float(getattr(config, "V6_DEADLINE_AFTER_NSTAR_SEC", 4.0)))
    vt_plans, vt_prize, vt_n = None, 0.0, 0
    vt_singles: list = []
    vt_dust: list = []
    vt_dust_prize = 0.0
    vt_on = enabled() and vt_enabled()
    # P2 (ревью 10.11, Н2): ёмкость роутера — одна на цепочку раунда; пачки строятся в порядке будущей цепочки
    # (VTS2 → средние → одиночные → хвост → пыль), каждая следующая — в остаток после предыдущих
    cap_used: dict | None = {} if (vt_on and chain_route_cap()) else None

    def _bp(groups: dict) -> list:
        if cap_used is None:
            return _build_plans(asset, shot["round"], groups, syms, mult, deadline)
        return _build_plans(asset, shot["round"], groups, syms, mult, deadline, cap_used=cap_used)

    vt_vts2 = None
    if vt_on and bool(getattr(config, "V6_VTS2_ENABLED", False)):
        pick = vts2_pick(cands)
        if pick is not None:
            same, tgt, prize_s = pick
            # VSL2 (20.11, cbBTC/EURC 15:58 $7.4k): план VTS2 — 4 ноги × 2 хопа, лимит 4.65M против ≈0.96M одной ноги на
            # форке (выход −$200) → полоса 0.15 держала 29 gwei, победитель 1090. Ноги VTS2 — не больше V6_VTS2_MAX_LEGS.
            from core.adapters import morpho_v5_router as _rt
            _rt._plan_tl.max_legs = int(getattr(config, "V6_VTS2_MAX_LEGS", 2) or 0) or None
            try:
                ps = _bp(select(same, 0, len(same)))
            finally:
                _rt._plan_tl.max_legs = None
            if ps:
                vt_vts2 = ps[0]
                vt_vts2["prize"] = prize_s * vt_vts2.get("cap_frac", 1.0)   # CAP7: возьмём долю под ёмкость роутера
                vt_vts2["extra_preds"] = [vts2_predicate(tgt[1]["market_id"], tgt[0], int(tgt[1]["borrow_shares"]))]
                vt_vts2["vts2_target"] = (tgt[0], float(tgt[4] or 0.0))
    vt_mid: list = []
    mid_n = int(getattr(config, "V6_VT_MID_MAX_ITEMS", 0) or 0)
    p4_try = vt_on and mid_n > 0 and p4_enabled()
    n_chunks = 0
    if vt_on and mid_n > 0:
        # VTM2 (08.11): цели ≥ V6_VT_LEFTOVER_MAX_USD вне VTS2 — своими условными tx (cbXRP 2355: 22 цели $7.2k за
        # metacall по 60–98 gwei; cbBTC 14506: $21.9k взяли в N+2 — в блоке разлока они ещё были свободны)
        excl = set(vt_vts2.get("borrowers") or []) if vt_vts2 else set()
        if vt_on and left_enabled():
            excl |= left_ranked(cands, excl)[1]      # SP3: места ≤ CAP берёт LEFT — средние их не дублируют
        n_pick = max(mid_n, int(getattr(config, "V6_VT_P4_MID_MAX_ITEMS", 24) or 0)) if p4_try else mid_n
        for chunk in vt_mid_pick(cands, float(getattr(config, "V6_VT_LEFTOVER_MAX_USD", 30.0) or 0.0), excl, n_pick):
            n_chunks += 1
            prize_m = {c[0]: float(c[4] or 0.0) for c in chunk}
            for p in _bp(select(chunk, 0, len(chunk))):
                p["prize"] = sum(prize_m.get(b, 0.0) for b in p.get("borrowers") or []) * p.get("cap_frac", 1.0)
                guard_pred(p, chunk)
                p["mid_items"] = sum(1 for c in chunk if c[0] in set(p.get("borrowers") or []))
                vt_mid.append(p)
    p4_guard = None
    if p4_try and vt_mid:
        # P4 (ревью 10.11, Н3): глубокий рынок — ни VTS2, ни средние не урезаны ёмкостью роутера, все куски построены
        deep = (len(vt_mid) >= n_chunks
                and all(float(p.get("cap_frac", 1.0)) >= 1.0 for p in ([vt_vts2] if vt_vts2 else []) + vt_mid))
        if deep and p4_budget_ok():
            p4_guard = chain_guard(vt_mid, cands)
    if p4_guard is None and vt_mid:
        # как было: средние — не больше V6_VT_MID_MAX_ITEMS, у каждой свой страж
        keep, n_items = [], 0
        for p in vt_mid:
            if n_items >= mid_n:
                break
            keep.append(p)
            n_items += int(p.get("mid_items", p.get("n", 0)) or 0)
        vt_mid = keep
    vt_left: list = []
    left_ids: set = set()
    if vt_on and left_enabled():
        # LEFT (13.11): цели ниже потолка Atlas — своей цепочкой на своей полосе; ёмкость роутера — своя (главная в
        # обычном раунде не ложится). ALB (21.11): LEFT ложится ЗА metacall Atlas — его продажа забронирована первой
        cap_left: dict | None = {} if chain_route_cap() else None
        v2_ids = set(vt_vts2.get("borrowers") or []) if vt_vts2 else set()
        chunks_l = left_pick(cands, v2_ids)
        upper_l = left_ranked(cands, v2_ids)[1]
        if chunks_l:
            left_book_atlas(cands, syms, mult, cap_left, asset, shot["round"])    # ALB: Atlas продаёт раньше нас
        for chunk in chunks_l:
            prize_l = {c[0]: float(c[4] or 0.0) for c in chunk}
            groups = select(chunk, 0, len(chunk))
            # SP3: одиночка — одной ногой роутера (малый залог, лайт: 2 хопа, лимит ≈450k)
            ml = int(getattr(config, "V6_VT_LEFT_SINGLE_MAX_LEGS", 0) or 0) if len(chunk) == 1 else 0
            from core.adapters import morpho_v5_router as _rt_l
            _rt_l._plan_tl.max_legs = ml or None
            try:
                ps = (_build_plans(asset, shot["round"], groups, syms, mult, deadline, cap_used=cap_left, left=True)
                      if cap_left is not None else _build_plans(asset, shot["round"], groups, syms, mult, deadline,
                                                                left=True))
            finally:
                _rt_l._plan_tl.max_legs = None
            if len(chunk) == 1:
                ps = left_single_cap(ps, asset, shot["round"])
            for p in ps:
                if upper_l and any(b in upper_l for b in (p.get("borrowers") or [])):
                    p["left_upper"] = True
                p["prize"] = sum(prize_l.get(b, 0.0) for b in p.get("borrowers") or []) * p.get("cap_frac", 1.0)
                left_guard(p, chunk)
                if len(chunk) == 1 and not bool(getattr(config, "V6_VT_LEFT_SINGLE_GUARD", False)):
                    p["extra_preds"] = []          # LS1 (SINGLE_GUARD=0): одиночка без стража — пустая посадка платная
                    p.pop("guard", None)
                vt_left.append(p)
            left_ids.update(c[0] for c in chunk)
        vt_left = left_top(vt_left, asset, shot["round"])
    if vt_on:
        # VTA (06.11): условная пачка — только остатки Atlas (мелкие цели); ставка — от их суммы. LEFT: его цели — не здесь
        left, dust_c = vt_split_dust([c for c in cands if c[0] not in left_ids] if left_ids else cands,
                                     float(getattr(config, "V6_VT_LEFTOVER_MAX_USD", 30.0) or 0.0),
                                     int(getattr(config, "V6_VT_MAX_ITEMS", 16) or 0))
        if left is not None:
            vt_n = len(left) + len(dust_c)
            vt_prize = float(sum(float(c[4] or 0.0) for c in left))
            singles_c = vt_singles_pick(left)
            ids = {c[0] for c in singles_c}
            for c in singles_c:            # VTC: крупные остатки — отдельные условные tx цепочки
                for p in _bp(select([c], 0, 1)):
                    p["prize"] = float(c[4] or 0.0) * p.get("cap_frac", 1.0)
                    vt_singles.append(p)
            tail = [c for c in left if c[0] not in ids]
            vt_plans = _bp(select(tail, 0, int(getattr(config, "V6_MAX_CANDIDATES", 60)))) if tail else []
            prize_of = {c[0]: float(c[4] or 0.0) for c in tail}
            for p in vt_plans:
                p["prize"] = sum(prize_of.get(b, 0.0) for b in p.get("borrowers") or []) * p.get("cap_frac", 1.0)
                guard_pred(p, tail)
        if dust_c:                         # VTD: пыль — своей пачкой со своей ставкой (последней в цепочке)
            prize_d = {c[0]: float(c[4] or 0.0) for c in dust_c}
            vt_dust = _bp(select(dust_c, 0, len(dust_c)))
            for p in vt_dust:
                p["prize"] = sum(prize_d.get(b, 0.0) for b in p.get("borrowers") or []) * p.get("cap_frac", 1.0)
            vt_dust_prize = float(sum(prize_d.values()))
            vt_prize += vt_dust_prize
    if p4_guard is not None:
        # один страж — у головы цепочки (_vt_start_on); у VTS2, средних и хвоста — без стражей
        for p in ([vt_vts2] if vt_vts2 else []) + vt_mid + list(vt_plans or []) + vt_singles:
            p["extra_preds"] = []
            p.pop("guard", None)
    st = {"asset": asset, "syms": syms, "round": shot["round"], "n_star": shot["n_star"], "vt_cap": cap_used,
          "vt_chain_guard": p4_guard[0] if p4_guard else None, "p4": p4_guard is not None,
          "p4_guard_target": p4_guard[1] if p4_guard else None,
          "vt_vts2": vt_vts2, "vt_mid": vt_mid, "cands": cands, "vt_build": (syms, mult, deadline),
          "prize": float(sum(float(c[4] or 0.0) for c in cands)),
          "vt_plans": vt_plans, "vt_prize": vt_prize if vt_plans is not None else None, "vt_n": vt_n,
          "vt_singles": vt_singles, "vt_dust": vt_dust, "vt_left": vt_left,
          "t_star": shot["t_star"], "ev_block": shot.get("ev_block", 0), "plans": [],
          "unlocked_at": 0.0, "post": 0, "sent": [], "planned_at": t_in}
    with _lock:
        _stats["rounds"] += 1
        _rounds[(asset, int(shot["round"]))] = st
        for k in sorted(_rounds, key=lambda k: _rounds[k]["planned_at"])[:max(0, len(_rounds) - 48)]:
            _rounds.pop(k, None)
        if shot.get("unlocked"):
            st["unlocked_at"] = time.time()
    if st["vt_plans"] is not None:
        print(f"[V6] vt plan {asset} round={shot['round']} остатки Atlas (< ${getattr(config, 'V6_VT_LEFTOVER_MAX_USD', 30.0):.0f}): "
              f"цели={vt_n} из {len(cands)} prize_left≈${vt_prize:,.2f} (раунд ≈${st['prize']:,.0f}) "
              f"gas={sum(int(p['gas']) for p in st['vt_plans'])}"
              + (" одиночные: " + ", ".join(f"${p['prize']:,.0f}/{int(p['gas']) // 1000}k" for p in vt_singles)
                 if vt_singles else "")
              + (" пыль: " + ", ".join(f"{p['n']}×${p['prize']:,.1f}/{int(p['gas']) // 1000}k" for p in vt_dust)
                 if vt_dust else "")
              + (" сред: " + ", ".join(f"{p['n']}×${p['prize']:,.0f}/{int(p['gas']) // 1000}k" for p in vt_mid)
                 if vt_mid else "")
              + (f" VTS2: {vt_vts2['n']} целей ${vt_vts2['prize']:,.0f}/{int(vt_vts2['gas']) // 1000}k условие на "
                 f"{vt_vts2['vts2_target'][0][:10]} (${vt_vts2['vts2_target'][1]:,.0f})" if vt_vts2 else "")
              + (f" P4: страж цепочки на {st['p4_guard_target'][0][:10]} (${st['p4_guard_target'][1]:,.0f}), "
                 f"средних {sum(int(p.get('mid_items', p.get('n', 0)) or 0) for p in vt_mid)}" if st.get("p4") else ""))
    if vt_left:
        print(f"[V6] vt left plan {asset} round={shot['round']} ранг > {int(getattr(config, 'V6_ATLAS_CAP', 0))} "
              f"из {len(cands)}: целей {len(left_ids)} ${sum(float(p['prize']) for p in vt_left):,.2f} → tx "
              + ", ".join(f"{p['n']}×${float(p['prize']):,.0f}/{int(p['gas']) // 1000}k" for p in vt_left))
        # LEFT — отдельной нитью до главной цепочки (гонка с metacall Atlas; главная полоса её не ждёт)
        threading.Thread(target=_vt_left_start_safe, args=(st,), daemon=True, name="v6_vt_left").start()
    vt = None
    if vt_on and vt_plans is not None:
        # VTE (06.11, cbXRP 2300): условная пачка — СРАЗУ по своему плану, до полного плана раунда (гонка с metacall
        # Atlas, разлок через 2.0–2.9 с после transmit); полный план нужен только запасному пути и сводке
        st["t_build_ms"] = (time.time() - t_in) * 1000
        st["t_vt_call"] = time.perf_counter()
        vt = _vt_start(st)
    skip_top = _skip_top()
    groups = select(cands, skip_top, int(getattr(config, "V6_MAX_CANDIDATES", 60)))
    plans = _build_plans(asset, shot["round"], groups, syms, mult, deadline)
    st["plans"] = plans
    with _lock:
        _stats["planned"] += sum(p["n"] for p in plans)
    standing = standing_enabled() and any(p["gate"] for p in plans) and _budget_ok()
    for p in plans:
        print(f"[V6] plan {asset} round={shot['round']} N*={shot['n_star']} {p['pair']} market={p['mid'][:10]} "
              f"cands={p['n']} (из {len(cands)}, top {skip_top} — v5) gate={'on' if p['gate'] else 'off'} "
              f"legs={p['legs']} gas={p['gas']} mult={mult:.6f} live={'on' if enabled() else 'off'} "
              f"standing={'on' if standing else 'off'}")
    if vt is not None and vt != "fallback":  # "sent" — условная пачка в пуле; "skip" — раунд без V6
        st["vt"] = vt
        _arm_summary(st)
        return
    if not enabled() or not plans:
        return
    warm_lane()                            # LR: регистрация полосы (обычно уже сделал v6_lanes на старте)
    if vt_on:
        if vt is None:
            vt = _vt_start(st)             # фильтр остатков выключен — пачка по всему раунду
        if vt != "fallback":
            st["vt"] = vt
            _arm_summary(st)
            return
        if main_lane_busy():               # гонка на основной полосе встала бы nonce за условной пачкой
            _skip("vt_fallback_lane_busy")
            print(f"[V6] vt fallback {asset} round={shot['round']} — основная полоса занята условной пачкой, "
                  f"гонку не шлю")
            _arm_summary(st)
            return
    threading.Thread(target=_spray, args=(st, standing), daemon=True, name="v6_spray").start()
    _arm_summary(st)


def _build_plans(asset: str, round_, groups: dict, syms: set, mult: float, deadline: int,
                 cap_used: dict | None = None, left: bool = False) -> list:
    """План пачки по рынкам: calldata контракта V6, лимит газа (база + на цель + ноги свапа).
    cap_used (P2) — общий бюджет ёмкости роутера цепочки раунда (fit_route его пополняет).
    left (LS1) — tx цепочки LEFT: лимит газа по расходу (left_gas), формула ставки — прежняя."""
    plans = []
    for mid, recs in groups.items():
        rec0 = recs[0][1]
        mp = rec0["market_params"]
        old = int(rec0.get("oracle_price", 0) or 0)
        new = predicted_price(rec0, syms, mult)
        gate = gate_price(new, old)
        fit = fit_route(recs, rec0, new or old, cap_used)
        if fit and fit.get("spent"):
            _skip("route_cap_spent")
            print(f"[V6] plan {asset} round={round_} market={mid[:10]} n={len(recs)} → ёмкость роутера "
                  f"{rec0.get('collateral_symbol')}→{rec0.get('debt_symbol')} исчерпана цепочкой "
                  f"(продано {int((cap_used or {}).get(route_key(rec0), {}).get('amt', 0)):,}) — пачку не строю")
            continue
        if not fit:
            _skip("no_route")
            print(f"[V6] plan {asset} round={round_} market={mid[:10]} n={len(recs)} → нет маршрута "
                  f"{rec0.get('collateral_symbol')}→{rec0.get('debt_symbol')}")
            continue
        n_all = len(recs)
        recs, legs, legs_gas = fit["recs"], fit["legs"], fit["legs_gas"]
        if fit["cap_frac"] < 1.0:
            _skip("route_cap")
            print(f"[V6] plan {asset} round={round_} market={mid[:10]} ёмкость роутера {fit['cap']:,} из "
                  f"{fit['seized']:,} залога ({fit['cap_frac']:.0%}) → "
                  + (f"потолок maxSeized {fit['max_seized']:,} (V7, граничная цель частично)" if fit["max_seized"]
                     else f"цели {len(recs)} из {n_all} целиком (V6)"))
        n = len(recs)
        gas, formula = plan_gas(n, legs_gas)
        if left:
            gas = left_gas(n, legs_gas) or gas
        rr = getattr(legs, "race", None)
        if rr:
            print(f"[V6] route race {asset} round={round_} {rec0.get('collateral_symbol')}/{rec0.get('debt_symbol')} "
                  f"n={n} ставка≈{rr['gwei']:.1f}gw ноги {rr['legs'][0]}→{rr['legs'][1]} газ ног {rr['gas'][0] // 1000}k→"
                  f"{rr['gas'][1] // 1000}k выход ${rr['out_usd'][0]:,.2f}→${rr['out_usd'][1]:,.2f} лимит {gas // 1000}k")
        calldata = encode_batch(
            (mp["loanToken"], mp["collateralToken"], mp["oracle"], mp["irm"], int(mp["lltv_wad"])),
            [b for b, _ in recs],
            _usd_to_loan_raw(float(getattr(config, "V6_MIN_EACH_USD", 0.05)), rec0),
            _usd_to_loan_raw(float(getattr(config, "V6_MIN_GROSS_USD", 0.3)), rec0),
            _usd_to_loan_raw(float(getattr(config, "V6_MIN_PROFIT_USD", 0.05)), rec0),
            deadline, gate, legs, fit["max_seized"])
        lite = lite_plan((mp["loanToken"], mp["collateralToken"], mp["oracle"], mp["irm"], int(mp["lltv_wad"])),
                         recs[0][0], _usd_to_loan_raw(float(getattr(config, "V6_MIN_PROFIT_USD", 0.05)), rec0),
                         list(legs), legs_gas, fit["max_seized"],
                         [h[3] for leg in (getattr(legs, "hops_meta", []) or []) for h in leg]) if n == 1 else None
        if lite:
            with _lock:
                _stats["lite_plans"] = _stats.get("lite_plans", 0) + 1
            calldata, gas, formula = lite["calldata"], lite["gas"], 0
        plans.append({"mid": mid, "n": n, "gate": gate, "calldata": calldata, "gas": gas, "gas_formula": formula,
                      **({"lite": True, "to": lite["to"], "lite_exp": lite["lite_exp"]} if lite else {}),
                      "cap_frac": fit["cap_frac"], "max_seized": fit["max_seized"],
                      "usd_raw": _usd_to_loan_raw(1.0, rec0),           # LTG: raw долга за $1 (прибыль в $)
                      "borrowers": [b for b, _ in recs],
                      "route_hops": list(getattr(legs, "hops_meta", []) or []),          # SS
                      "route_amts": list(getattr(legs, "amounts_meta", []) or []),
                      "route_out": float(getattr(legs, "out", 0.0) or 0.0),
                      "route_need": float(getattr(legs, "need", 0.0) or 0.0),
                      "route_edge_usd": _route_edge_usd(legs, rec0),                                # RE
                      "legs": len(legs), "pair": f"{rec0.get('collateral_symbol')}/{rec0.get('debt_symbol')}"})
    return plans


def _route_edge_usd(legs, rec: dict) -> float | None:
    """RE: оценка маршрута пачки в $ — (выход − возврат) всего плана роутера × доля этой пачки (цепочка с prior)."""
    out, need, total = float(getattr(legs, "out", 0.0) or 0.0), float(getattr(legs, "need", 0.0) or 0.0), \
        int(getattr(legs, "total", 0) or 0)
    amts = list(getattr(legs, "amounts_meta", []) or [])
    raw_per_usd = _usd_to_loan_raw(1.0, rec)
    if out <= 0 or need <= 0 or total <= 0 or raw_per_usd <= 0 or not amts:
        return None
    return (out - need) * min(1.0, sum(amts) / total) / raw_per_usd


def vt_leftover(cands: list, max_usd: float, max_n: int) -> list | None:
    """VTA (06.11): цели условной пачки VT6 — то, что Atlas оставляет. Блоки разлока 05–06.11 (10 раундов): Atlas
    берёт ВЕРХ раунда по размеру (N разное: 1…33), остатки всегда мельче взятого и < $30 приза (cbXRP 2299: Atlas 10
    поз. ≥ $28.6 = $21.9k, вне Atlas 14 поз. ≤ $25.9 = $134). Пачка по всему раунду брала лимит газа на крупные цели
    (3.65M) → баланс полосы резал ставку до 1.7 gwei (конкуренты 3–19). None — фильтр выключен (весь раунд).
    Возврат: цели с призом < max_usd, крупнейшие первыми, не больше max_n."""
    if max_usd <= 0:
        return None
    left = [c for c in cands if float(c[4] or 0.0) < max_usd]
    left.sort(key=lambda c: -float(c[4] or 0.0))
    return left[:max_n] if max_n > 0 else left


def vt_split_dust(cands: list, max_usd: float, max_n: int) -> tuple:
    """VTD (06.11): (остатки для хвоста/одиночных, пыль). Пыль — призы [V6_VT_DUST_MIN_USD, V6_VT_DUST_MAX_USD),
    крупнейшие, до V6_VT_DUST_MAX_ITEMS; остатки — как vt_leftover, но только ≥ V6_VT_DUST_MAX_USD (пыль в хвосте по
    25–35 gwei — минус). V6_VT_DUST_MAX_USD ≤ 0 — пыли нет, остатки как раньше."""
    lo_cut = float(getattr(config, "V6_VT_DUST_MAX_USD", 0.0) or 0.0)
    if max_usd <= 0:
        return None, []
    if lo_cut <= 0:
        return vt_leftover(cands, max_usd, max_n), []
    lo = float(getattr(config, "V6_VT_DUST_MIN_USD", 1.0) or 0.0)
    n_d = int(getattr(config, "V6_VT_DUST_MAX_ITEMS", 40) or 0)
    big = [c for c in cands if lo_cut <= float(c[4] or 0.0) < max_usd]
    big.sort(key=lambda c: -float(c[4] or 0.0))
    dust = [c for c in cands if lo <= float(c[4] or 0.0) < min(lo_cut, max_usd)]
    dust.sort(key=lambda c: -float(c[4] or 0.0))
    return (big[:max_n] if max_n > 0 else big), (dust[:n_d] if n_d > 0 else [])


_LOW128 = (1 << 128) - 1


def morpho_position_slot(market_id: str, borrower: str) -> int:
    """Слот Morpho Blue position[id][borrower] + 1: borrowShares (младшие 128) | collateral (старшие 128).
    keccak(borrower · keccak(id · 2)) + 1 — сверено с position() 8/8 (ALS 07.11, блоки 54155414/15)."""
    from web3 import Web3
    mid = bytes.fromhex(str(market_id).removeprefix("0x").rjust(64, "0"))
    inner = Web3.keccak(mid + (2).to_bytes(32, "big"))
    b = bytes.fromhex(str(borrower).lower().removeprefix("0x").rjust(40, "0"))
    return int.from_bytes(Web3.keccak(bytes(12) + b + inner), "big") + 1


def vts2_pick(cands: list) -> tuple | None:
    """VTS2: (цели пачки — топ-K раунда на рынке цели №RANK, цель условия, приз пачки) или None.
    Приз — цели с №RANK: верх (№1…RANK-1) в провале Atlas обычно берёт сам (2325: его 1 ликвидация = №1 $8,096)."""
    k = int(getattr(config, "V6_VTS2_TOP_K", 5) or 0)
    rank = int(getattr(config, "V6_VTS2_RANK", 2) or 0)
    if k <= 0 or rank <= 0 or rank > k:
        return None
    top = sorted(cands, key=lambda c: -float(c[4] or 0.0))[:k]
    if len(top) < rank:
        return None
    tgt = top[rank - 1]
    if float(tgt[4] or 0.0) < float(getattr(config, "V6_VTS2_MIN_USD", 500.0) or 0.0):
        return None
    mid = str(tgt[1].get("market_id") or "")
    shares = int(tgt[1].get("borrow_shares", 0) or 0)
    if not mid or shares <= 0:
        return None
    same = [c for c in top if str(c[1].get("market_id") or "") == mid]
    prize = sum(float(c[4] or 0.0) for c in same if float(c[4] or 0.0) <= float(tgt[4] or 0.0))
    return same, tgt, prize


def vts2_predicate(market_id: str, borrower: str, shares: int) -> dict:
    """Условие: у цели осталось ≥ V6_VTS2_SHARE_FRAC её долей долга (не взята Atlas / конкурентом раньше нас)."""
    from services import validity_tx as _vt
    thr = max(1, int(int(shares) * float(getattr(config, "V6_VTS2_SHARE_FRAC", 0.5))))
    return _vt.pred_storage(config.MORPHO_BLUE_ADDRESS, morpho_position_slot(market_id, borrower), ">=", thr, _LOW128)


def guard_pred(plan: dict, cands: list) -> None:
    """VTG2 (09.11, cbXRP 2386/2387: средние пустые за metacall — газ $32/$26, Atlas взял 33/26 позиций): условие на долг
    крупнейшей цели самой tx (как у VTS2). Atlas её взял → секвенсер tx не включает → пустая посадка не стоит ничего;
    цель жива → tx ложится как раньше. V6_VT_GUARD_PRED=0 — как было."""
    if not bool(getattr(config, "V6_VT_GUARD_PRED", True)) or plan.get("extra_preds"):
        return
    mine = set(plan.get("borrowers") or [])
    best = max((c for c in cands if c[0] in mine and c[1].get("market_id") and c[1].get("borrow_shares")),
               key=lambda c: float(c[4] or 0.0), default=None)
    if best is None:
        return
    plan["extra_preds"] = [vts2_predicate(best[1]["market_id"], best[0], int(best[1]["borrow_shares"]))]
    plan["guard"] = best[0]


def left_enabled() -> bool:
    """LEFT (13.11): цепочка остатков Atlas сверх его потолка — на своей полосе."""
    return bool(str(getattr(config, "V6_VT_LEFT_LANE", "") or "").strip()) and int(
        getattr(config, "V6_ATLAS_CAP", 0) or 0) > 0


def left_ranked(cands: list, exclude: set | None = None) -> tuple[list, set]:
    """SP3: (цели LEFT по убыванию приза, id мест (RANK_FROM, CAP]). Ранг — по всем целям раунда (как Atlas)."""
    cap = int(getattr(config, "V6_ATLAS_CAP", 0) or 0)
    if cap <= 0 or not cands:
        return [], set()
    ranked = sorted(cands, key=lambda c: -float(c[4] or 0.0))
    rf = int(getattr(config, "V6_VT_LEFT_RANK_FROM", 0) or 0)
    start = rf if 0 < rf < cap else cap
    ex = exclude or set()
    upper = {c[0] for c in ranked[start:cap] if c[0] not in ex}
    return [c for c in ranked[start:] if c[0] not in ex], upper


def left_pick(cands: list, exclude: set | None = None) -> list:
    """LEFT (13.11): куски целей ранга > V6_ATLAS_CAP по призу (Atlas берёт верх раунда по долгу, ≤ CAP за metacall:
    7 сут 06–13.11 — ни одной цели того же рынка крупнее минимальной взятой Atlas вне его). Призы ≥ V6_VT_LEFT_MIN_USD,
    не больше V6_VT_LEFT_MAX_ITEMS, крупнейшие первыми, кусками по V6_VT_LEFT_CHUNK. Целей ≤ CAP — Atlas возьмёт всё: []."""
    cap = int(getattr(config, "V6_ATLAS_CAP", 0) or 0)
    rf = int(getattr(config, "V6_VT_LEFT_RANK_FROM", 0) or 0)
    if cap <= 0 or len(cands) <= (rf if 0 < rf < cap else cap):
        return []
    pool, upper = left_ranked(cands, exclude)
    lo = float(getattr(config, "V6_VT_LEFT_MIN_USD", 5.0) or 0.0)
    n = int(getattr(config, "V6_VT_LEFT_MAX_ITEMS", 40) or 0)
    # SP3: сначала ранг > CAP (как было), места ≤ CAP — после (лимит MAX_ITEMS их режет первыми)
    left = [c for c in pool if c[0] not in upper and float(c[4] or 0.0) >= lo] + \
        [c for c in pool if c[0] in upper and float(c[4] or 0.0) >= lo]
    if n > 0:
        left = left[:n]
    ch = max(1, int(getattr(config, "V6_VT_LEFT_CHUNK", 8) or 8))
    # LS1 (16.11): верхние цели — одиночками (тугой лимит газа → выше потолок ставки по балансу)
    s_max = int(getattr(config, "V6_VT_LEFT_SINGLE_MAX", 0) or 0)
    s_min = float(getattr(config, "V6_VT_LEFT_SINGLE_MIN_USD", 300.0) or 0.0)
    k = 0
    while k < min(s_max, len(left)) and float(left[k][4] or 0.0) >= s_min:
        k += 1
    rest = left[k:]
    pmax = float(getattr(config, "V6_VT_LEFT_CHUNK_MAX_PRIZE_USD", 0.0) or 0.0)
    if pmax <= 0:
        return [[c] for c in left[:k]] + [rest[i:i + ch] for i in range(0, len(rest), ch)]
    # SP3: кусок — не больше CH целей и не больше pmax суммарного приза (малая порция залога); места ≤ CAP — отдельно
    chunks: list = []
    for grp in ([c for c in rest if c[0] not in upper], [c for c in rest if c[0] in upper]):
        cur: list = []
        tot = 0.0
        for c in grp:
            v = float(c[4] or 0.0)
            if cur and (len(cur) >= ch or tot + v > pmax):
                chunks.append(cur)
                cur, tot = [], 0.0
            cur.append(c)
            tot += v
        if cur:
            chunks.append(cur)
    return [[c] for c in left[:k]] + chunks


def left_book_atlas(cands: list, syms: set, mult: float, cap_used: dict | None, asset: str = "",
                    round_=None) -> dict:
    """ALB (21.11, форк cbBTC 19326): до плана LEFT — бронь в бюджете ёмкости роутера залога, который продаст metacall
    Atlas (цели ранга ≤ V6_ATLAS_CAP по призу, как left_pick). Atlas исполняется в блоке разлока раньше нас и продаёт
    изъятое в те же пулы; без брони оценка маршрута LEFT (route_edge → ставка, VTP) — по пулам до его продажи.
    Роутер не продаёт с прибылью даже залог Atlas — маршрут «закрыт» (fit_route → spent, tx не строится).
    Возврат {route_key: (залог Atlas raw, роутер продаёт raw, закрыт)}; бронь пишется в cap_used. Не бросает."""
    if cap_used is None or not bool(getattr(config, "V6_VT_LEFT_BOOK_ATLAS", True)):
        return {}
    cap = int(getattr(config, "V6_ATLAS_CAP", 0) or 0)
    if cap <= 0 or not cands:
        return {}
    ranked = sorted(cands, key=lambda c: -float(c[4] or 0.0))[:cap]
    by_key: dict = {}
    for _mid, recs in select(ranked, 0, len(ranked)).items():
        rec0 = recs[0][1]
        price = predicted_price(rec0, syms, mult) or int(rec0.get("oracle_price", 0) or 0)
        s = _expected_seized(recs, price)
        if s <= 0:
            continue
        e = by_key.setdefault(route_key(rec0), [rec0, price, 0])
        e[2] += s
    full = float(getattr(config, "V6_SEIZED_CAP_FULL", 0.98) or 0.0)
    out: dict = {}
    for k, (rec0, price, s) in by_key.items():
        try:
            legs, _g = _legs_for(rec0, s, price)
        except Exception as e:                 # noqa: BLE001 — без брони хуже, чем без LEFT: маршрут закрыт
            print(f"[V6] vt left atlas-book {asset} round={round_} {k[0]}/{k[1]}: {type(e).__name__}: {str(e)[:100]}")
            legs = []
        total = int(getattr(legs, "total", 0) or 0) if legs else 0
        closed = (not legs) or total < s * full
        cap_used[k] = {"amt": min(total, s), "paths": dict(getattr(legs, "paths", {}) or {}) if legs else {},
                       "closed": closed}
        out[k] = (s, total, closed)
        print(f"[V6] vt left atlas-book {asset} round={round_} {k[0]}/{k[1]}: Atlas продаст ≈{s:,} залога, роутер "
              f"продаёт {total:,}" + (" — маршрут закрыт, LEFT на нём не ставлю" if closed else
                                      " — LEFT считает выход по пулам после него"))
    if out:
        with _lock:
            _stats["left_atlas_book"] = _stats.get("left_atlas_book", 0) + 1
            _stats["left_atlas_closed"] = _stats.get("left_atlas_closed", 0) + sum(1 for v in out.values() if v[2])
    return out


def left_reserve(order: list, prize: float, bal: int, use: float, base_wei: int, tip_min: float, st: dict,
                 r) -> list:
    """LS1: раунд LEFT с призом < V6_VT_LEFT_RESERVE_USD тратит по цепочке (Σ ожидаемый газ × (base + tip)) не больше
    max(SMALL_FRAC, приз / RESERVE_USD) × use × баланс — остаток полосы ждёт раунд крупнее (22:09: cbXRP $876 съел
    0.157 из 0.20 ETH за 14 с до cbBTC $6.7k). order — по ценности (LEFT3); tx сверх бюджета — с меньшей ставкой
    (не ниже tip_min) или вон. Крупный раунд / RESERVE_USD ≤ 0 — как было."""
    res_usd = float(getattr(config, "V6_VT_LEFT_RESERVE_USD", 0.0) or 0.0)
    if res_usd <= 0 or prize >= res_usd or not order:
        return order
    frac = min(1.0, max(float(getattr(config, "V6_VT_LEFT_SMALL_FRAC", 0.4) or 0.0), prize / res_usd))
    budget = int(int(bal) * float(use) * frac)
    mult = float(getattr(config, "VT_BASEFEE_MULT", 4.0))
    base_f = int(int(base_wei) * mult)
    out: list = []
    spent = 0
    cut = 0
    for p, t, w, k in order:
        g = tip_gas_p(p, "V6_VT_LEFT_TIP_GAS_FRAC")
        room = (budget - spent) // max(1, g) - base_f
        if room < int(t):
            cut += 1
            if room < int(tip_min * 1e9):
                continue
            t = snap_tip_wei(room, room)
            if t < int(tip_min * 1e9):
                continue
        out.append((p, int(t), w, k))
        spent += g * (base_f + int(t))
    if cut:
        _skip("left_reserve")
        print(f"[V6] vt left reserve {st.get('asset')} round={r} приз ${prize:,.0f} < ${res_usd:,.0f}: бюджет "
              f"{budget / 1e18:.4f} ETH ({frac:.0%} × {use:g} × bal {int(bal) / 1e18:.4f}) — урезано {cut} tx, "
              f"осталось {len(out)} из {len(order)}")
    return out


def left_gas(n: int, legs_gas: int) -> int | None:
    """LS1: лимит газа tx LEFT по расходу (BASE + n × PER_ITEM + LEGS_MULT × ноги); None — общая формула."""
    base = int(getattr(config, "V6_VT_LEFT_GAS_BASE", 0) or 0)
    if base <= 0:
        return None
    mult = max(1.0, min(3.0, float(getattr(config, "V6_GAS_LEGS_MULT", 1.3) or 1.0)))
    g = base + int(n) * int(getattr(config, "V6_VT_LEFT_GAS_PER_ITEM", 50_000)) + int(mult * int(legs_gas))
    return min(int(getattr(config, "V6_GAS_CAP", 8_000_000)), g)


def left_top(plans: list, asset: str = "", round_=None) -> list:
    """L1T (21.11, решение владельца): одна полоса LEFT — ложный страж головы держит все следующие nonce (03:31/03:44/
    04:04 цепочки истекли целиком). Оставить V6_VT_LEFT_MAX_TXS tx с лучшим выходом: оценка маршрута после продажи
    Atlas (route_edge_usd, ALB), без неё — приз; выход ≤ 0 — вон. 0 — как было (вся цепочка)."""
    n = int(getattr(config, "V6_VT_LEFT_MAX_TXS", 0) or 0)
    if n <= 0 or not plans:
        return plans

    # выход маршрута и приз по оракулу несравнимы (04:04: приз $18.6k, выход ≈$55) — есть оценки выхода, выбор только
    # среди них; приз — когда оценки нет ни у одного плана
    by_edge = any(p.get("route_edge_usd") is not None for p in plans)

    def val(p: dict) -> float:
        if by_edge:
            e = p.get("route_edge_usd")
            return float(e) if e is not None else 0.0
        return float(p.get("prize", 0.0) or 0.0)
    pool = sorted([p for p in plans if val(p) > 0], key=lambda p: -val(p))
    keep = pool[:n]
    if len(keep) < len(plans):
        with _lock:
            _stats["left_top_cut"] = _stats.get("left_top_cut", 0) + len(plans) - len(keep)
        print(f"[V6] vt left top {asset} round={round_} — одна полоса: ставлю {len(keep)} из {len(plans)} tx "
              + ", ".join(f"{p.get('n', 1)}×${float(p.get('prize', 0.0) or 0.0):,.0f} (выход ${val(p):,.0f})" for p in keep))
    return keep


def left_single_cap(plans: list, asset: str = "", round_=None) -> list:
    """LS450 (21.11): одиночка LEFT — лимит газа ≤ V6_VT_LEFT_SINGLE_GAS_CAP (потолок ставки = баланс ÷ лимит).
    Только лайт с ожидаемым расходом × MARGIN ≤ CAP; прочие (V7, тяжёлый маршрут) — вон: под тугим лимитом упали бы
    по газу. CAP ≤ 0 — как было."""
    cap = int(getattr(config, "V6_VT_LEFT_SINGLE_GAS_CAP", 0) or 0)
    if cap <= 0:
        return plans
    margin = max(1.0, float(getattr(config, "V6_VT_LEFT_SINGLE_GAS_MARGIN", 1.15) or 1.0))
    out = []
    for p in plans:
        exp = int(p.get("lite_exp", 0) or 0)
        if not p.get("lite") or exp <= 0 or exp * margin > cap:
            _skip("left_single_gas_cap")
            print(f"[V6] vt left single gas>cap {asset} round={round_} {p.get('pair')} "
                  f"{'лайт' if p.get('lite') else 'V7'} ожидаемый {exp // 1000 if exp else '?'}k лимит "
                  f"{int(p.get('gas', 0)) // 1000}k > потолка {cap // 1000}k (запас ×{margin:g}) — не ставлю")
            continue
        p["gas"] = min(int(p["gas"]), cap)
        out.append(p)
    return out


def left_guard(plan: dict, chunk: list) -> None:
    """LEFT: страж tx — на САМОЙ МЕЛКОЙ её цели (доли долга ≥ V6_VTS2_SHARE_FRAC). Взяли раньше нас (конкурент со
    ставкой выше, Atlas сверх CAP) — tx не включается (0 газа); крупнейшая как страж (VTG2) ложна чаще: за неё бьются."""
    mine = set(plan.get("borrowers") or [])
    pool = [c for c in chunk if c[0] in mine and c[1].get("market_id") and int(c[1].get("borrow_shares", 0) or 0) > 0]
    plan.pop("guard", None)
    if not pool:
        plan["extra_preds"] = []
        return
    low = min(pool, key=lambda c: float(c[4] or 0.0))
    plan["extra_preds"] = [vts2_predicate(low[1]["market_id"], low[0], int(low[1]["borrow_shares"]))]
    plan["guard"] = low[0]
    # LGT (20.11 19:18, tBTC 19122): 0x48C38637 (339 gwei, idx 3) взял 7 из 8 наших целей, мелкая (страж) — только в
    # idx 6 → наша tx легла в idx 4 пустой (min_gross), 110k газа × 198.7 gwei ≈ $36. Второй страж — на крупнейшей
    # цели tx (условия — И): верх транша взят → tx не включается.
    top = max(pool, key=lambda c: float(c[4] or 0.0))
    if bool(getattr(config, "V6_VT_LEFT_GUARD_TOP", True)) and top[0] != low[0]:
        plan["extra_preds"].append(vts2_predicate(top[1]["market_id"], top[0], int(top[1]["borrow_shares"])))
        plan["guard_top"] = top[0]


def p4_enabled() -> bool:
    return bool(getattr(config, "V6_VT_P4", False))


def chain_guard(mids: list, cands: list) -> tuple | None:
    """P4 (ревью 10.11, Н3): (условие, (заёмщик, приз)) — страж цепочки на САМОЙ МЕЛКОЙ цели средних. Atlas взял всё до
    неё → условие ложно → цепочка не включается (бесплатно, как раньше); что-то осталось → цепочка ложится, пачки, чьи
    цели взял Atlas, выходят по minGross. None — подходящей цели нет."""
    mine = {b for p in mids for b in (p.get("borrowers") or [])}
    pool = [c for c in cands if c[0] in mine and c[1].get("market_id") and int(c[1].get("borrow_shares", 0) or 0) > 0]
    if not pool:
        return None
    low = min(pool, key=lambda c: float(c[4] or 0.0))
    return (vts2_predicate(low[1]["market_id"], low[0], int(low[1]["borrow_shares"])), (low[0], float(low[4] or 0.0)))


def p4_budget_ok() -> bool:
    """P4: чистый убыток раундов P4 за сутки UTC < V6_VT_P4_DAILY_LOSS_USD (0 — без потолка)."""
    cap = float(getattr(config, "V6_VT_P4_DAILY_LOSS_USD", 0.0) or 0.0)
    return cap <= 0 or float(vt_day().get("p4_loss", 0.0) or 0.0) < cap


_POOL_META: dict = {}
_SQRTP_MASK = (1 << 160) - 1


def _pool_meta(addr: str) -> dict | None:
    if not _POOL_META:
        from core.adapters.v5_pools import V5_POOLS
        for m in V5_POOLS:
            _POOL_META[str(m["pool"]).lower()] = m
    return _POOL_META.get(str(addr).lower())


def sqrtp_slot(venue: str) -> int | None:
    """SS: слот хранилища пула, младшие 160 бит которого — sqrtPriceX96 (сверено на цепи 10.11 по всем 128 пулам
    роутера: Uniswap V3 / Pancake V3 — slot0 в слоте 0, все Aerodrome Slipstream — в слоте 6). None — площадка не знакома."""
    v = str(venue or "").lower()
    if v in ("uniswap", "pancake"):
        return 0
    if v.startswith("slipstream"):
        return 6
    return None


def safe_pool_preds(route_hops: list, move_coll: float, move_mid: float, get_state=None) -> list | None:
    """SS: условия «цена каждого пула маршрута не хуже порога»: пул залога — сдвиг против нас ≤ move_coll, магистральный
    (WETH/cbBTC/USDC/EURC) — ≤ move_mid (доля цены). Продаём token0 → √P падает: √P ≥ √P₀·√(1−x); продаём token1 →
    растёт: √P ≤ √P₀/√(1−x). None — условие не построить (нет пула/состояния/слота, пул в обе стороны, пулов больше
    V6_VT_SAFE_MAX_POOLS) — тогда одиночку не ставим."""
    from core.adapters import morpho_v5_router as _router
    from services import validity_tx as _vt
    if get_state is None:
        from services import v5_pool_state as _ps
        get_state = _ps.get_state
    if not route_hops or not (0.0 <= move_coll < 1.0) or not (0.0 <= move_mid < 1.0):
        return None
    want: dict = {}
    for leg in route_hops:
        for hop in leg:
            pool, tin = str(hop[0]).lower(), hop[1]
            if want.get(pool, tin) != tin:
                return None                # пул в обе стороны — порог не однозначен
            want[pool] = tin
    if len(want) > max(1, int(getattr(config, "V6_VT_SAFE_MAX_POOLS", 4) or 4)):
        return None
    out = []
    for pool, tin in want.items():
        meta = _pool_meta(pool)
        st = get_state(pool, time.time()) if meta else None
        slot = sqrtp_slot(meta.get("venue", "")) if meta else None
        sp = int((st or {}).get("sqrtP") or 0)
        if meta is None or st is None or slot is None or sp <= 0:
            return None
        s = math.sqrt(1.0 - (move_mid if _router.is_mid_pool(meta) else move_coll))
        if tin == meta["t0"]:
            out.append(_vt.pred_storage(meta["pool"], slot, ">=", min(_SQRTP_MASK, int(sp * s)), _SQRTP_MASK))
        elif tin == meta["t1"]:
            out.append(_vt.pred_storage(meta["pool"], slot, "<=", min(_SQRTP_MASK, int(sp / s)), _SQRTP_MASK))
        else:
            return None
    return out


def safe_move(p: dict, floor_out: float, move_mid: float, get_state=None, get_ticks=None) -> float:
    """SS: наибольший сдвиг цены пулов залога против нас (бисекция, ≤ V6_VT_SAFE_MAX_MOVE), при котором ФИКСИРОВАННЫЕ ноги
    tx (модель роутера с тиками, ноги последовательно) дают ≥ floor_out, когда и все магистральные пулы сдвинуты на
    move_mid. 0 — не окупается и без сдвига (или модель не исполняет ноги)."""
    from core.adapters import morpho_v5_router as _router
    from services import v5_pool_state as _ps
    gs = get_state or _ps.get_state
    gt = get_ticks if get_ticks is not None else (_ps.get_ticks if _ps.tick_mode() == "on" else None)
    hops, amts = p.get("route_hops") or [], p.get("route_amts") or []
    if not hops or len(hops) != len(amts):
        return 0.0
    now = time.time()

    def out_at(x: float) -> float:
        return _router.route_out_at(hops, amts, gs, now, gt, x, move_mid)

    if out_at(0.0) < floor_out:
        return 0.0
    lo, hi = 0.0, max(0.0, min(0.5, float(getattr(config, "V6_VT_SAFE_MAX_MOVE", 0.15) or 0.0)))
    if out_at(hi) >= floor_out:
        return hi
    for _ in range(14):
        mid = (lo + hi) / 2
        if out_at(mid) >= floor_out:
            lo = mid
        else:
            hi = mid
    return lo


def safe_build(st: dict, have: set, atlas_fail_pred: dict) -> list:
    """SS: безубыточные одиночки раунда — цели ≥ V6_VT_SAFE_MIN_USD вне уже поставленной цепочки, крупнейшие первыми,
    каждой — свой маршрут (без бюджета цепочки: защиту даёт условие на цену пулов), до V6_VT_SAFE_MAX штук.
    Не ставим: маршрут не продаёт цель целиком на текущих пулах; продажа не покрывает долг + газ + минимум."""
    from cache.price_cache import get_price
    cands = st.get("cands") or []
    if not cands or not st.get("vt_build") or atlas_fail_pred is None:
        return []
    syms, mult, deadline = st["vt_build"]
    n_max = int(getattr(config, "V6_VT_SAFE_MAX", 4) or 0)
    lo = float(getattr(config, "V6_VT_SAFE_MIN_USD", 60.0) or 0.0)
    eth = float(get_price("WETH") or 0.0)
    if n_max <= 0 or eth <= 0:
        return []
    base = _base_wei()
    buf = max(0.0, float(getattr(config, "V6_VT_SAFE_MODEL_BUF", 0.01) or 0.0))
    move_mid = max(0.0, float(getattr(config, "V6_VT_SAFE_MID_MOVE", 0.003) or 0.0))
    picks = sorted((c for c in cands if c[0] not in have and float(c[4] or 0.0) >= lo
                    and c[1].get("market_id") and int(c[1].get("borrow_shares", 0) or 0) > 0),
                   key=lambda c: -float(c[4] or 0.0))
    out, why = [], {}
    for c in picks[:n_max * 3]:
        if len(out) >= n_max:
            break
        ps = _build_plans(st["asset"], st["round"], select([c], 0, 1), syms, mult, deadline)
        if not ps:
            why["route"] = why.get("route", 0) + 1
            continue
        p = ps[0]
        need, got = float(p.get("route_need") or 0.0), float(p.get("route_out") or 0.0)
        if float(p.get("cap_frac", 1.0)) < 1.0 or need <= 0 or got <= 0 or not p.get("route_hops"):
            why["cap"] = why.get("cap", 0) + 1
            continue
        prize = float(c[4] or 0.0)
        ur = float(p.get("usd_raw") or 0)
        if ur <= 0:
            why["payback"] = why.get("payback", 0) + 1
            continue
        # SS2 (форк 2459): по 15 gwei одиночки встали бы ≈idx 24 — цели уже взяли конкуренты по 25–105 gwei. Условие
        # секвенсера включает tx, только если выход покроет долг + газ ПО ЭТОЙ СТАВКЕ на полный лимит + $1 (+буфер) →
        # высокая ставка не делает минус, она лишь сужает допуск цены пулов. Ставка = доля модельного профита на
        # ожидаемый газ, потолок V6_VT_SAFE_TIP_GWEI; допуск < V6_VT_SAFE_MIN_MOVE — ставка вдвое ниже (до 3 раз).
        profit_m = (got - need) / ur
        w_pct = value_tip_gwei(profit_m, tip_gas_p(p, "V6_VT_SAFE_TIP_GAS_FRAC"), eth,
                               float(getattr(config, "V6_VT_SAFE_PROFIT_PCT", 0.6)),
                               float(getattr(config, "V6_VT_TIP_FLOOR_GWEI", 1.0)),
                               float(getattr(config, "V6_VT_SAFE_TIP_GWEI", 150.0)))
        min_move = max(0.0, float(getattr(config, "V6_VT_SAFE_MIN_MOVE", 0.04) or 0.0))
        # газ в пороге — доля лимита (форк 2459: расход 0.51–0.63 лимита); полный лимит съедал допуск на высокой ставке
        g_floor = spend_gas_p(p, min(1.0, max(0.3, float(getattr(config, "V6_VT_SAFE_FLOOR_GAS_FRAC", 0.8) or 0.8))))

        def _tol(w_gwei: float) -> tuple:
            m_usd = g_floor * (w_gwei * 1e9 + base) / 1e18 * eth * float(
                getattr(config, "V6_VT_SAFE_GAS_MULT", 1.0)) + float(getattr(config, "V6_VT_SAFE_MIN_NET_USD", 1.0))
            f_out = need + m_usd * ur
            return (safe_move(p, f_out * (1.0 + buf), move_mid) if f_out < got else 0.0), m_usd

        # SS3 (форк 2459, места по ставке): ставка — наибольшая, при которой допуск цены пулов залога ≥ min_move
        # (сдвиг продажей Atlas в блоке разлока — 3.2%), но не выше доли профита и потолка. Условие включения
        # содержит газ по этой ставке → исполнилась = в плюсе по модели.
        floor_g = float(getattr(config, "V6_VT_TIP_FLOOR_GWEI", 1.0))
        x_lo, m_lo = _tol(floor_g)
        if x_lo < min_move:
            why["payback"] = why.get("payback", 0) + 1
            continue
        lo_w, hi_w = floor_g, max(floor_g, w_pct)
        x_hi, m_hi = _tol(hi_w)
        if x_hi >= min_move:
            w, x, margin_usd = hi_w, x_hi, m_hi
        else:
            w, x, margin_usd = lo_w, x_lo, m_lo
            for _ in range(10):
                mid_w = (lo_w + hi_w) / 2
                x_m, m_m = _tol(mid_w)
                if x_m >= min_move:
                    lo_w, w, x, margin_usd = mid_w, mid_w, x_m, m_m
                else:
                    hi_w = mid_w
        preds = safe_pool_preds(p["route_hops"], x, move_mid)
        if not preds:
            why["preds"] = why.get("preds", 0) + 1
            continue
        p["prize"] = prize
        p["safe_tip_gwei"] = w
        p["safe_f"] = x                    # допуск сдвига цены пулов залога
        p["safe_margin_usd"] = margin_usd
        p["extra_preds"] = [atlas_fail_pred, vts2_predicate(c[1]["market_id"], c[0], int(c[1]["borrow_shares"]))] + preds
        out.append(p)
    if why:
        _skip("vt_safe_drop")
        print(f"[V6] vt safe {st['asset']} round={st['round']} отсеяно {why} (кандидатов {len(picks)})")
    return out


def _vt_safe_append_safe(st: dict, acct, entries: list, ctx: dict) -> None:
    try:
        _vt_safe_append(st, acct, entries, ctx)
    except Exception as e:
        print(f"[V6] vt safe error {st['asset']}: {type(e).__name__}: {str(e)[:120]}")


def _vt_safe_append(st: dict, acct, entries: list, ctx: dict) -> None:
    """SS: дослать безубыточные одиночки ПОСЛЕ ушедшей цепочки (голова не ждёт), последними nonce, с условиями цепочки
    (разлок, окно) + своими. Только цепочка с VTS2, режим «по разлоку», разлока ещё нет, полоса за этим раундом."""
    from cache import operator_pool as _op_pool
    from services import validity_tx as _vt
    if not safe_enabled() or not safe_budget_ok() or ctx.get("direct") or st.get("unlocked_at"):
        return
    v2 = next((e for e in entries if e.get("kind") == "vts2"), None)
    if v2 is None or not (v2["plan"].get("extra_preds") or []):
        return                             # без VTS2 нет условия «провал Atlas» — одиночки не ставим
    have = {b for e in entries for b in (e["plan"].get("borrowers") or [])}
    plans = safe_build(st, have, v2["plan"]["extra_preds"][0])
    if not plans:
        return
    base_wei = _base_wei()
    try:
        bal = _lane_balance_wei(acct.address)
    except Exception:
        return
    use = float(getattr(config, "V6_VT_BALANCE_USE", 0.9))
    tip_min = float(getattr(config, "V6_VT_TIP_MIN_GWEI", 0.1))
    key = (st["asset"], int(st["round"]))
    lane = acct.address.lower()
    placed = []
    for p in plans:
        with _lock:
            alive = (_vt_active.get(lane) or {}).get("entries") is entries
            stop = (not alive or st.get("unlocked_at") or ctx.get("cancel_requested") or ctx.get("settling")
                    or ctx.get("released") or ctx.get("parked") or str(ctx.get("mode") or "unlock") != "unlock")
        if stop:
            break
        w = float(p["safe_tip_gwei"])
        t = vt_tip_wei(w, tip_min, base_wei, int(p["gas"]), bal, use)
        if t <= 0 or t < w * 1e9 * 0.5:
            _skip("vt_safe_balance")
            continue
        ub = int(ctx.get("ub_last") or ctx["ub"])
        preds = [_vt.unlock_predicate(ctx["agg"], ctx["latest"]), _vt.pred_block("<=", ub)]
        nonce = _op_pool.allocate_nonce_for(acct)
        if nonce < 0:
            break
        e = {"nonce": nonce, "plan": p, "hs": [], "landed": False, "tip0": int(t), "kind": "safe", "ub": ub}
        try:
            ok, res = _vt_sign_send(acct, e, preds, int(t), base_wei)
        except Exception as ex:
            ok, res = False, f"{type(ex).__name__}: {str(ex)[:100]}"
        if not ok:
            if not _vt_nonce_resync(acct, nonce, res, f"safe {st['asset']} round={st['round']}"):
                _op_pool.reset_nonce_for(acct, nonce)
            print(f"[V6] vt safe send error {st['asset']} round={st['round']}: {str(res)[:140]}")
            break                          # отказ секвенсера (в т.ч. число условий) — дальше не шлём
        e["hs"].append(res)
        with _lock:
            entries.append(e)
            _vt_pending[res] = {"nonce": nonce, "ub": ub, "key": key, "lane": lane}
            st.setdefault("safe_hashes", set()).add(res.lower())
            _stats["vt_safe"] = _stats.get("vt_safe", 0) + 1
        st["sent"].append((res, "vt", time.time()))
        placed.append(e)
    if placed:
        print(f"[V6] vt safe {st['asset']} round={st['round']} одиночки за VTS2: "
              + ", ".join(f"n{e['nonce']} {e['plan']['borrowers'][0][:10]} ${float(e['plan']['prize']):,.0f} "
                          f"{e['tip0'] / 1e9:.1f}gw f={float(e['plan']['safe_f']):.4f} "
                          f"пулов {len(e['plan']['extra_preds']) - 2}" for e in placed))


def vt_singles_pick(left: list) -> list:
    """VTC (06.11): из остатков Atlas — крупнейшие с призом ≥ V6_VT_SINGLE_MIN_USD, не больше V6_VT_SINGLE_MAX:
    им — отдельная условная tx со ставкой от своего приза (cbXRP 2301: одиночные конкуренты 16–85 gwei взяли $2.15k
    остатков раньше нашей пачки 7.74 gwei). left уже отсортирован крупнейшими вперёд."""
    lo = float(getattr(config, "V6_VT_SINGLE_MIN_USD", 0.0) or 0.0)
    n = int(getattr(config, "V6_VT_SINGLE_MAX", 0) or 0)
    if lo <= 0 or n <= 0:
        return []
    return [c for c in left if float(c[4] or 0.0) >= lo][:n]


def vt_mid_pick(cands: list, cap_usd: float, exclude: set, n_max: int | None = None) -> list:
    """VTM2 (08.11): цели с призом ≥ cap_usd (выше хвоста) вне exclude (VTS2) — крупнейшие первыми, не больше
    V6_VT_MID_MAX_ITEMS (P4: n_max), кусками по V6_VT_MID_CHUNK (одна tx — кусок; маршрут продажи залога и лимит газа)."""
    n = int(getattr(config, "V6_VT_MID_MAX_ITEMS", 0) or 0) if n_max is None else int(n_max)
    ch = max(1, int(getattr(config, "V6_VT_MID_CHUNK", 8) or 8))
    if n <= 0 or cap_usd <= 0:
        return []
    mid = [c for c in cands if float(c[4] or 0.0) >= cap_usd and c[0] not in exclude]
    mid.sort(key=lambda c: -float(c[4] or 0.0))
    mid = mid[:n]
    return [mid[i:i + ch] for i in range(0, len(mid), ch)]


def _arm_summary(st: dict) -> None:
    with _lock:                            # LEFT: сводку раунда может взвести и цепочка остатков — одна на раунд
        if st.get("summary_armed"):
            return
        st["summary_armed"] = True
    t = threading.Timer(max(0.0, st["t_star"] + float(getattr(config, "V6_SUMMARY_DELAY_SEC", 8.0)) - time.time()),
                        _summary_safe, args=(st,))
    t.daemon = True
    t.start()


def _skip_top() -> int:
    """VS: V6_SKIP_TOP ≥ 0 — явно; −1 — как до 02.11 (top SVR_SHOT_JOINT_MAX у v5, если v5 боевой)."""
    n = int(getattr(config, "V6_SKIP_TOP", -1))
    if n >= 0:
        return n
    return int(getattr(config, "SVR_SHOT_JOINT_MAX", 12)) if _v5_live() else 0


def _v5_live() -> bool:
    try:
        from workers import svr_shot
        return svr_shot._live_enabled()
    except Exception:
        return False


# ── разлок / кадры ──────────────────────────────────────────────────────────

def on_unlock(asset: str) -> None:
    """svr_shot.on_unlock (поток кадра / опрос / запечатанный блок) — раунды фида разлочены."""
    now = time.time()
    blk = 0
    try:                                   # блок разлока из preconf (scheduler отмечает до on_unlock)
        from cache.price_cache import get_svr_unlock_landed
        e = get_svr_unlock_landed(asset, 30.0)
        blk = int(e[1]) if e else 0
    except Exception:
        pass
    with _lock:
        for st in _rounds.values():
            if (asset in st["syms"]) and not st["unlocked_at"] and st["t_star"] > now - 2:
                st["unlocked_at"] = now
                st["unlock_block"] = blk
    _frame.set()


def on_frame() -> None:
    """flashblocks_feed: кадр потока принят — момент отправки следующего «стоящего» выстрела."""
    _frame.set()


# ── отправка ────────────────────────────────────────────────────────────────

_lane_lock = threading.Lock()


def _lane():
    """Полоса V6. LR (03.11 03:01 cbBTC round 13194): регистрировалась лениво — в первом _send после
    рестарта, nonce через mainnet.base.org (429) ≈7 с → гонка ушла через 7 с после разлока; две нити
    спрея (cbBTC/tBTC) зарегистрировали её дважды. Теперь — под замком, один раз, nonce — максимум по
    узлам квитанций (chain_pending_nonce); прогрев — warm_lane() при плане раунда."""
    if _lane_acct[0] is not None:
        return _lane_acct[0]
    want = (getattr(config, "V6_LANE", "") or "").lower()
    if not want:
        return None
    with _lane_lock:
        if _lane_acct[0] is not None:
            return _lane_acct[0]
        from cache import operator_pool as _op_pool
        from core.adapters.registry import get_adapter
        acct = next((a for a in get_adapter("morpho")._operators if a.address.lower() == want), None)
        if acct is None:
            print(f"[V6] lane {want[:10]} не среди ключей Morpho — выключено")
            return None
        if not _op_pool.is_registered(acct):
            nonce = None
            try:
                from services.receipt_collector import chain_pending_nonce
                nonce = chain_pending_nonce(acct.address)
            except Exception:
                nonce = None
            if nonce is None:
                from web3 import Web3
                w3 = Web3(Web3.HTTPProvider(config.RPC_NATIVE or config.RPC_WARM, request_kwargs={"timeout": 5.0}))
                nonce = int(w3.eth.get_transaction_count(acct.address, "pending"))
            _op_pool.register(acct, int(nonce))
        _lane_acct[0] = acct
        return acct


def warm_lane() -> None:
    """LR: полоса регистрируется до разлока (при плане раунда / старте), а не в миг выстрела."""
    try:
        _lane()
    except Exception as e:
        print(f"[V6] lane warm error: {type(e).__name__}: {str(e)[:100]}")


_bal_cache: dict = {}                  # VTE: адрес → (wei, ts) — балансы полос (фон v6_lanes), не RPC в раунде
_bal_dirty: set = set()                # VTE: своя tx на полосе — кэш устарел, обновить
_hot_cache: dict = {}                  # VTE: агрегатор Dual → (latest, secondary, ts)


def _fetch_balance_wei(addr: str) -> int:
    from services import validity_tx as _vt
    url = config.RPC_NATIVE or config.RPC_WARM
    r = _vt._session.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "eth_getBalance",
                                     "params": [addr, "latest"]}, timeout=4).json()
    v = int(r["result"], 16)
    with _lock:
        _bal_cache[addr.lower()] = (v, time.time())
    return v


def _lane_balance_wei(addr: str) -> int:
    """VTE (06.11, cbXRP 2300): было два get_balance через новый Web3 в каждом раунде VT6 (0.85–1.33 с под GIL и 429)
    — пачка ушла позже metacall. Теперь кэш; RPC — только если кэша нет / своя tx после замера / старше потолка."""
    k = addr.lower()
    e = _bal_cache.get(k)
    if e is not None and k not in _bal_dirty and time.time() - e[1] <= float(
            getattr(config, "V6_BAL_CACHE_MAX_AGE_SEC", 180.0)):
        return int(e[0])
    return _fetch_balance_wei(addr)


def mark_balance_dirty(addr: str) -> None:
    with _lock:
        _bal_dirty.add((addr or "").lower())


def _hot_vars(agg: str, r: int) -> tuple[int, int, str] | None:
    """VTE: (latest, secondary, источник) hotVars Dual из кэша, если раскладка сходится с раундом (±слак); иначе None."""
    e = _hot_cache.get(agg.lower())
    if e is None:
        return None
    latest, secondary, ts = e
    slack = int(getattr(config, "V6_HOT_ROUND_SLACK", 50))
    if 0 < secondary <= latest and abs(int(r) - int(latest)) <= slack:
        return int(latest), int(secondary), f"кэш {time.time() - ts:.0f}с"
    return None


def _refresh_hot(agg: str) -> None:
    from services import validity_tx as _vt
    latest, secondary = _vt.read_dual_hot(agg)
    with _lock:
        _hot_cache[agg.lower()] = (int(latest), int(secondary), time.time())


def lane_keeper() -> None:
    """VTE (06.11): фоновый поток v6_lanes. Полосы V6/VT6 регистрируются на старте (было — в первом раунде после
    рестарта: 0.7–1.1 с, nonce с цепи); балансы полос — раз в V6_BAL_REFRESH_SEC и сразу после своей tx; hotVars
    агрегаторов Dual — раз в V6_HOT_REFRESH_SEC (keyless publicnode). В горячем пути раунда — только подпись и send."""
    period = float(getattr(config, "V6_LANE_KEEPER_SEC", 2.0))
    last_bal = last_hot = last_retry = 0.0
    hot_failed: set[str] = set()     # HVR (07.11): агрегаторы, чьё чтение упало, — повтор через V6_HOT_RETRY_SEC
    announced = False
    while True:
        try:
            if enabled():
                lanes = _vt_lanes() if vt_enabled() else [a for a in [_lane()] if a is not None]
                if vt_enabled() and left_enabled():              # LEFT: полоса остатков — регистрация и баланс
                    la_ = _left_lane()
                    if la_ is not None and all(x.address.lower() != la_.address.lower() for x in lanes):
                        lanes = lanes + [la_]
                now = time.time()
                full = now - last_bal >= float(getattr(config, "V6_BAL_REFRESH_SEC", 60.0))
                for a in lanes:
                    k = a.address.lower()
                    if full or k in _bal_dirty or k not in _bal_cache:
                        with _lock:
                            _bal_dirty.discard(k)
                        try:
                            _fetch_balance_wei(a.address)
                        except Exception:
                            mark_balance_dirty(k)
                if full:
                    last_bal = now
                if vt_enabled():
                    # HVR (07.11): на старте 07:53 publicnode не ответил → hotVars=0 до следующего обновления через
                    # 300 с, ошибки глушились. Теперь упавшие агрегаторы повторяются через V6_HOT_RETRY_SEC, в лог —
                    # только смена набора упавших и восстановление.
                    retry = float(getattr(config, "V6_HOT_RETRY_SEC", 15.0))
                    full_hot = now - last_hot >= float(getattr(config, "V6_HOT_REFRESH_SEC", 300.0))
                    retry_due = bool(hot_failed) and now - last_retry >= retry
                    if full_hot or retry_due:
                        from services.chainlink_aggregators import get_aggregator_map
                        aggs = list(get_aggregator_map().keys())
                        todo = aggs if full_hot else [a for a in aggs if a.lower() in hot_failed]
                        if full_hot:
                            last_hot = now
                        last_retry = now
                        fails: dict[str, str] = {}
                        for agg in todo:
                            try:
                                _refresh_hot(agg)
                            except Exception as e:
                                fails[agg.lower()] = f"{agg[:10]}:{type(e).__name__}"
                        new_failed = (hot_failed - {a.lower() for a in todo}) | set(fails)
                        if new_failed and new_failed != hot_failed:
                            print(f"[V6] hotVars refresh: упало {len(new_failed)}/{len(aggs)} — повтор через "
                                  f"{retry:.0f}с: " + ", ".join(list(fails.values())[:4]))
                        elif hot_failed and not new_failed:
                            print(f"[V6] hotVars refresh: ✅ восстановлено, кэш {len(_hot_cache)}/{len(aggs)}")
                        hot_failed = new_failed
                if not announced and lanes:
                    announced = True
                    print(f"[V6] lanes warm: " + ", ".join(
                        f"{a.address[:10]} bal={(_bal_cache.get(a.address.lower()) or (0, 0))[0] / 1e18:.5f}"
                        for a in lanes) + f" hotVars={len(_hot_cache)}")
        except Exception as e:
            print(f"[V6] lane keeper error: {type(e).__name__}: {str(e)[:120]}")
        time.sleep(period)


_vt_daybook = {"date": "", "gas_usd": 0.0, "profit_usd": 0.0, "rounds": 0, "capped": False, "restored": 0,
               "p4_loss": 0.0, "safe_loss": 0.0, "safe_gas": 0.0, "safe_profit": 0.0}


def empty_worst_usd(tip_wei: int, base_wei: int, eth_usd: float) -> float:
    """DSF: цена пустой посадки tx при ставке tip — V6_VT_EMPTY_WORST_GAS × (base + tip × VT_REPLACE_BUMP)
    (продление поднимает ставку); пустые посадки 06–16.11: 86–130k газа."""
    g = int(getattr(config, "V6_VT_EMPTY_WORST_GAS", 130_000) or 0)
    bump = max(1.0, float(getattr(config, "VT_REPLACE_BUMP", 1.2) or 1.0))
    return g * (int(base_wei) + int(tip_wei) * bump) / 1e18 * float(eth_usd)


def vt_inflight_worst_usd(skip_lane: str | None = None) -> float:
    """DSF: Σ пустых посадок невзятых tx всех цепочек VT6/LEFT в пуле (кроме skip_lane)."""
    try:
        from cache.price_cache import get_price
        eth = float(get_price("WETH") or 0.0)
        base = _base_wei()
    except Exception:
        return 0.0
    if eth <= 0:
        return 0.0
    with _lock:
        tips = [int(e.get("tip0", 0) or 0) for lane, h in _vt_active.items() if lane != skip_lane
                for e in (h.get("entries") or []) if not e.get("landed")]
    return float(sum(empty_worst_usd(t, base, eth) for t in tips))


def dsf_trim(order: list, base_wei: int, lane: str, st: dict, r) -> list:
    """DSF: новая цепочка — не больше остатка суточного стопа после факта дня и цепочек в пуле (худший случай: все её
    tx легли пустыми). order — уже в порядке nonce; tx, не влезающие в остаток, выпадают (раньше стоящие остаются).
    Голова проходит всегда при остатке > 0 → худший день = порог + худший случай одной tx."""
    cap = float(getattr(config, "V6_VT_DAILY_NET_LOSS_USD", 0.0) or 0.0)
    if cap <= 0 or not order:
        return order
    from cache.price_cache import get_price
    eth = float(get_price("WETH") or 0.0)
    if eth <= 0:
        return order
    d = vt_day()
    room = cap - (d["gas_usd"] - d["profit_usd"]) - vt_inflight_worst_usd(skip_lane=lane)
    out, acc = [], 0.0
    for x in order:
        w = empty_worst_usd(int(x[1]), base_wei, eth)
        if acc + w > room and (out or room <= 0):
            continue                       # голова (самая ценная tx) — всегда, пока день под порогом: потолок дня =
            #                                порог + одна tx (иначе в начале пролива, без прибыли, резались бы VTS2/одиночки)
        out.append(x)
        acc += w
    if len(out) < len(order):
        _skip("vt_budget_trim")
        print(f"[V6] vt budget trim {st.get('asset')} round={r} — остаток суточного стопа ${max(0.0, room):,.2f}: "
              f"ставлю {len(out)} из {len(order)} tx (худший случай ${acc:,.2f})")
    return out


def vt_day() -> dict:
    today = time.strftime("%Y-%m-%d", time.gmtime())
    with _lock:
        if _vt_daybook["date"] != today:
            _vt_daybook.update(date=today, gas_usd=0.0, profit_usd=0.0, rounds=0, capped=False, restored=0, p4_loss=0.0,
                               safe_loss=0.0, safe_gas=0.0, safe_profit=0.0)
        return dict(_vt_daybook)


def vt_safe_add(gas_usd: float, profit_usd: float) -> None:
    """SS: итог безубыточной одиночки — в СВОЙ счёт (основной стоп VT6 не трогает)."""
    vt_day()
    with _lock:
        _vt_daybook["safe_gas"] += max(0.0, float(gas_usd or 0.0))
        _vt_daybook["safe_profit"] += max(0.0, float(profit_usd or 0.0))
        _vt_daybook["safe_loss"] = max(0.0, _vt_daybook["safe_gas"] - _vt_daybook["safe_profit"])


def safe_enabled() -> bool:
    return bool(getattr(config, "V6_VT_SAFE_SINGLES", False))


def safe_budget_ok() -> bool:
    """SS: чистый убыток одиночек за сутки UTC < V6_VT_SAFE_DAILY_LOSS_USD (0 — без потолка)."""
    cap = float(getattr(config, "V6_VT_SAFE_DAILY_LOSS_USD", 0.0) or 0.0)
    return cap <= 0 or float(vt_day().get("safe_loss", 0.0) or 0.0) < cap


def vt_day_add(gas_usd: float, profit_usd: float, p4: bool = False) -> None:
    """VTB (06.11): итог посадки VT6 (газ всех наших tx раунда, профит по BatchLiquidated) — в дневной счёт.
    P4: раунд со стражем цепочки — его чистый убыток ещё и в отдельный потолок (V6_VT_P4_DAILY_LOSS_USD)."""
    vt_day()
    with _lock:
        _vt_daybook["gas_usd"] += max(0.0, float(gas_usd or 0.0))
        _vt_daybook["profit_usd"] += max(0.0, float(profit_usd or 0.0))
        _vt_daybook["rounds"] += 1
        if p4:
            _vt_daybook["p4_loss"] += max(0.0, float(gas_usd or 0.0) - float(profit_usd or 0.0))


_VT_PATHS = ("v6_vt", "v6_nstar", "v6_vt_p4")


def vt_day_restore() -> None:
    """TGR-VTD (06.11): на старте (main, до воркеров) — сутки VT6 из batch_results, чтобы рестарт не обнулял
    счёт и стоп по чистому убытку. Не hot path: vt_day()/vt_budget_ok() БД не трогают, читают только память.
    Сбой БД — счёт с нуля, как было до TGR-VTD (fail-open, строка в журнале)."""
    today = time.strftime("%Y-%m-%d", time.gmtime())
    try:
        import db.database as db
        s = db.get_batch_totals_since(f"{today} 00:00:00", _VT_PATHS)
    except Exception as e:
        print(f"[V6] vt day restore error: {type(e).__name__}: {str(e)[:120]} — счёт суток VT6 с нуля")
        return
    vt_day()
    with _lock:
        _vt_daybook["gas_usd"] += s["gas_usd"]
        _vt_daybook["profit_usd"] += s["profit_usd"]
        _vt_daybook["rounds"] += s["n"]
        _vt_daybook["restored"] = s["n"]
    try:                                   # P4: убыток раундов со стражем цепочки (сумма по суткам — оценка сверху)
        s4 = db.get_batch_totals_since(f"{today} 00:00:00", ("v6_vt_p4",))
        with _lock:
            _vt_daybook["p4_loss"] = max(0.0, s4["gas_usd"] - s4["profit_usd"])
    except Exception:
        pass
    try:                                   # SS: свой счёт одиночек — рестарт не обнуляет их стоп
        ss = db.get_batch_totals_since(f"{today} 00:00:00", ("v6_vt_safe",))
        with _lock:
            _vt_daybook["safe_gas"] = float(ss["gas_usd"])
            _vt_daybook["safe_profit"] = float(ss["profit_usd"])
            _vt_daybook["safe_loss"] = max(0.0, ss["gas_usd"] - ss["profit_usd"])
    except Exception:
        pass
    print(f"[V6] vt day restored {today}: посадок {s['n']}, газ ${s['gas_usd']:,.2f}, профит ${s['profit_usd']:,.2f}")
    if s["n"]:
        vt_budget_ok()          # уже за порогом — стоп и пуш сразу, а не после следующей посадки


def vt_budget_ok() -> bool:
    """VTB (06.11): VT6 — не под потолком убыли баланса (V6_DAILY_CAP_USD — только «стоящие»): в пролив прибыльные
    посадки тратят много газа, потолок трат заморозил бы путь в самый денежный момент. Стоп — только по ЧИСТОМУ
    убытку за сутки UTC (газ − профит ≥ V6_VT_DAILY_NET_LOSS_USD; 0 — без стопа): серия пустых посадок."""
    cap = float(getattr(config, "V6_VT_DAILY_NET_LOSS_USD", 60.0) or 0.0)
    if cap <= 0:
        return True
    d = vt_day()
    loss = d["gas_usd"] - d["profit_usd"]
    if loss < cap:
        # DSF (16.11): цепочки в пуле секвенсера — худший случай (все легли пустыми) к факту дня; иначе стоп $400 —
        # только на старте, а стоящие цепочки уводили убыток за порог. Это не стоп суток: следующий раунд — заново.
        fly = vt_inflight_worst_usd()
        if fly > 0 and loss + fly >= cap:
            _skip("vt_budget_inflight")
            print(f"[V6] vt budget: убыток дня ${loss:,.2f} + худший случай цепочек в пуле ${fly:,.2f} ≥ ${cap:,.0f} — "
                  f"новую цепочку не ставлю")
            return False
    if loss >= cap:
        if not d["capped"]:
            with _lock:
                _vt_daybook["capped"] = True
            print(f"[V6] vt budget: чистый убыток ${loss:,.2f} ≥ ${cap:,.0f} за {d['date']} — VT6 стоп до 00:00 UTC")
            try:
                from tg import notifier
                notifier.send_direct(f"⏸ VT6: чистый убыток за сутки ${loss:,.2f} ≥ ${cap:,.0f} "
                                     f"(газ ${d['gas_usd']:,.2f}, профит ${d['profit_usd']:,.2f}) — стоп до 00:00 UTC")
            except Exception:
                pass
        return False
    return True


def _budget_ok() -> bool:
    """Суточный потолок «стоящих» выстрелов (UTC): убыль баланса полосы с начала суток."""
    acct = _lane()
    if acct is None:
        return False
    try:
        bal = _lane_balance_wei(acct.address)
    except Exception:
        return not _day["capped"]
    from cache.price_cache import get_price
    eth = float(get_price("WETH") or 0.0)
    today = time.strftime("%Y-%m-%d", time.gmtime())
    with _lock:
        if _day["date"] != today or bal > _day["start_wei"]:
            _day.update(date=today, start_wei=bal, spent_wei=0, capped=False)
        _day["spent_wei"] = _day["start_wei"] - bal
        spent_usd = _day["spent_wei"] / 1e18 * eth
        cap = float(getattr(config, "V6_DAILY_CAP_USD", 1.0))
        if spent_usd >= cap and not _day["capped"]:
            _day["capped"] = True
            print(f"[V6] budget: потрачено ${spent_usd:.3f} ≥ ${cap:.2f} за {today} — «стоящие» выключены до 00:00 UTC")
            try:
                from tg import notifier
                notifier.send_direct(f"⏸ V6: «стоящие» выстрелы — потолок ${cap:.2f}/сут (${spent_usd:.2f})")
            except Exception:
                pass
        return not _day["capped"]


def _send(st: dict, plan: dict, tip_gwei: float, kind: str) -> bool:
    import core.kill_switch as _ks
    if _ks.KILL_EVENT.is_set() or time.time() < _ks.EXEC_PAUSED_UNTIL:
        _skip("kill_switch")
        return False
    from cache import operator_pool as _op_pool
    from cache.gas_cache import get_gas_price
    from services import seq_sender
    acct = _lane()
    if acct is None:
        return False
    base = max(float(get_gas_price() or 0.0), 0.001)
    tip = int(tip_gwei * 1e9)
    max_fee = int(base * 2 * 1e9) + tip
    nonce = _op_pool.allocate_nonce_for(acct)
    if nonce < 0:
        _skip("no_nonce")
        return False
    tx = {"to": tx_to(plan), "data": with_gas_floor(plan, tip, int(base * 1e9)), "gas": plan["gas"], "nonce": nonce,
          "chainId": config.CHAIN_ID, "type": 2, "maxPriorityFeePerGas": tip, "maxFeePerGas": max_fee}
    try:
        raw = bytes(acct.sign_transaction(tx).raw_transaction)
    except Exception as e:
        _op_pool.reset_nonce_for(acct, nonce)
        _skip("sign_error")
        print(f"[V6] sign error: {type(e).__name__}: {str(e)[:100]}")
        return False
    if not seq_sender.submit(raw, f"v6 {kind} {st['asset']}", lane=acct.address):
        _op_pool.reset_nonce_for(acct, nonce)
        _skip("submit")
        return False
    from web3 import Web3
    st["sent"].append(("0x" + Web3.keccak(primitive=raw).hex().removeprefix("0x"), kind, time.time()))
    with _lock:
        _stats["sent"] += 1
        _stats[kind] = _stats.get(kind, 0) + 1
    mark_balance_dirty(acct.address)     # VTE: кэш баланса полосы — обновить
    return True


# ── VT6: условная пачка «за metacall» ──────────────────────────────────────

_vt_pending: dict = {}                 # tx_hash → {"nonce", "ub", "key", "lane"} — условные tx в пуле секвенсера
_extra_lanes: dict = {}                # VTL: адрес → acct (V6_VT_EXTRA_LANES, зарегистрированы в operator_pool)


def vt_enabled() -> bool:
    if not (enabled() and bool(getattr(config, "V6_VT_ENABLED", False))):
        return False
    try:
        from services import base_time as _bt
        return _bt.denim_on()              # до Denim условие не нужно и не проверено
    except Exception:
        return False


def nstar_no_guard() -> bool:
    """P1 (ревью 10.11, Н1): в N* Atlas нет — стражи долга и условие VTS2 только блокируют цепочку."""
    return bool(getattr(config, "V6_VT_NSTAR_NO_GUARD", True))


def _agg_for(syms: set) -> str:
    """Агрегатор фида раунда (Dual). tBTC/cbBTC — один агрегатор: любой символ раунда."""
    from services.chainlink_aggregators import get_aggregator_map
    for agg, sym in get_aggregator_map().items():
        if sym in syms:
            return agg
    return ""


def vt_window() -> int:
    """Срок жизни условной tx у секвенсера mainnet — 15 с (ошибка «maximum validity window of 15 seconds»,
    05.11; basehub писал 60). Запас на отставание нашей оценки головы."""
    return int(getattr(config, "VT_MAX_LIFETIME_BLOCKS", 65))


def vt_ub(n_star: int, cur_block: int) -> int:
    """Граница текущей постановки: N* + запас, но не дальше окна секвенсера от текущего блока."""
    ub = int(n_star) + int(getattr(config, "V6_VT_AFTER_NSTAR_BLOCKS", 10))
    return min(ub, int(cur_block) + vt_window())


def vt_threshold(latest: int, round_id: int) -> int:
    """VTT (06.11): порог условия разлока — не ниже раунда плана. latest с узла, отставшего на раунд (R−1), при
    secondary уже = R−1 давал условие, истинное СРАЗУ: пачка ложилась до разлока вхолостую (газ, nonce, хвост)."""
    return max(int(latest), int(round_id))


def vt_tip_wei(want_gwei: float, min_gwei: float, base_wei: int, gas_total: int, bal_wei: int,
               use: float) -> int:
    """Ставка под баланс полосы: узел требует Σ gas × maxFee ≤ баланса (maxFee = base × VT_BASEFEE_MULT + tip).
    0 — не влезает даже минимальная."""
    want = int(want_gwei * 1e9)
    if gas_total <= 0:
        return snap_tip_wei(want, want)
    mult = float(getattr(config, "VT_BASEFEE_MULT", 4.0))
    room = int(bal_wei * use) // gas_total - int(int(base_wei) * mult)
    tip = snap_tip_wei(min(want, room), room)
    return tip if tip >= int(min_gwei * 1e9) else 0


def snap_tip_wei(tip_wei: int, room_wei: int) -> int:
    """SNAP (14.11, cbBTC 16222): LEFT 19.82 gwei проиграла 0x9ccb2ef0 на 20.00 ($109) — боты ставят круглые числа
    (1.5, 3.5, 20, 500). Ставка ≥ V6_VT_TIP_SNAP_MIN_GWEI в пределах V6_VT_TIP_SNAP_PCT ниже кратного шага (5 gwei;
    до 5 gwei — 0.5) поднимается до шага + 0.01 gwei, если влезает в потолок баланса. 0 у доли — выключено."""
    pct = float(getattr(config, "V6_VT_TIP_SNAP_PCT", 0.0) or 0.0)
    g = int(tip_wei) / 1e9
    if pct <= 0 or g < float(getattr(config, "V6_VT_TIP_SNAP_MIN_GWEI", 1.0) or 0.0):
        return int(tip_wei)
    step = 5.0 if g >= 5.0 else 0.5
    k = int(g / step + 1e-9)
    nxt = (k + 1) * step if abs(g - k * step) > 1e-9 else k * step
    if nxt - g > nxt * pct:
        return int(tip_wei)
    out = int((nxt + 0.01) * 1e9)
    return out if out <= int(room_wei) else int(tip_wei)


def value_tip_gwei(value_usd: float, gas_total: int, eth_usd: float, pct: float, floor_gwei: float,
                   cap_gwei: float) -> float:
    """VTV (06.11): ставка условной tx от ценности цели — pct × приз на лимит газа, в [floor, cap]. Было фиксом
    (1 → 5 gwei) для любого раунда: пустая посадка (90–140k газа) мелкого раунда стоила как крупного и съедала тихие
    дни; крупный упирался в тот же фикс. Потолок баланса полосы режет дальше (vt_tip_wei)."""
    want = 0.0
    if value_usd > 0 and gas_total > 0 and eth_usd > 0:
        want = pct * value_usd / eth_usd * 1e18 / gas_total / 1e9
    return min(max(want, floor_gwei), cap_gwei) if cap_gwei > 0 else max(want, floor_gwei)


def _tip_gas(gas_limit: int, frac_key: str = "V6_VT_TIP_GAS_FRAC") -> int:
    """VTG (06.11 tBTC 14234): газ, на который делится доля приза — ожидаемый расход (лимит × V6_VT_TIP_GAS_FRAC),
    не лимит: одиночная tBTC с лимитом 2.02M давала «хочу» 5.74 gwei против 6–20 у конкурентов.
    VTS: у одиночных своя доля (V6_VT_SINGLE_TIP_GAS_FRAC) — их расход ≈ 230–415k против лимита 2.02M."""
    frac = float(getattr(config, frac_key, None) or getattr(config, "V6_VT_TIP_GAS_FRAC", 1.0) or 1.0)
    frac = min(1.0, frac / gas_scale())                                   # GLS
    return max(1, int(int(gas_limit) * min(1.0, max(0.05, frac))))


def vt_payback(prize_usd: float, gas_limit: int, tip_wei: int, base_wei: int, eth_usd: float, exp_gas: int = 0) -> tuple:
    """VTP (07.11, cbXRP 2322): (окупается?, ожидаемый газ взятой tx $). Взятая tx платит продажу залога (≈1M газа и
    больше) по своей ставке — пыль $24 при газе ≈$19 взяла 1 цель и дала −$14. Пустая посадка (≈90k) не в счёт:
    это цена попытки, её режут ставка и баланс. V6_VT_PAYBACK_MULT ≤ 0 или нет цены ETH — не режем."""
    mult = float(getattr(config, "V6_VT_PAYBACK_MULT", 0.0) or 0.0)
    frac = gas_frac("V6_VT_PAYBACK_GAS_FRAC", 0.5)
    gas = int(exp_gas) if int(exp_gas or 0) > 0 else int(gas_limit) * frac      # LITE: модель расхода
    cost = gas * (int(base_wei) + int(tip_wei)) / 1e18 * float(eth_usd or 0.0)
    if mult <= 0 or eth_usd <= 0 or cost <= 0:
        return True, cost
    return float(prize_usd or 0.0) >= mult * cost, cost


def vt_value(st: dict) -> float:
    """VTA: ценность условной пачки — сумма призов её целей (остатки Atlas); без фильтра — весь раунд."""
    v = st.get("vt_prize")
    return float(v if v is not None else (st.get("prize", 0.0) or 0.0))


def v6_vt_want_gwei(prize_usd: float, gas_total: int) -> float:
    from cache.price_cache import get_price
    return value_tip_gwei(prize_usd, gas_total, float(get_price("WETH") or 0.0),
                          float(getattr(config, "V6_VT_TIP_PCT", 0.02)),
                          float(getattr(config, "V6_VT_TIP_FLOOR_GWEI", 1.0)),
                          float(getattr(config, "V6_VT_TIP_GWEI", 20.0)))


def nstar_tip_gwei(prize_usd: float, gas_total: int, eth_usd: float) -> float:
    """VT6-N*: ставка хвоста без разлока — доля SVR_DENIM_TAIL_TIP_PCT призов раунда на газ пачек (как путь 1 PCT)."""
    pct = float(getattr(config, "SVR_DENIM_TAIL_TIP_PCT", 0.20) or 0.0)
    if prize_usd <= 0 or gas_total <= 0 or eth_usd <= 0:
        return 0.0
    return pct * prize_usd / eth_usd * 1e18 / gas_total / 1e9


def chain_budget_on() -> bool:
    return bool(getattr(config, "V6_VT_CHAIN_BUDGET", False))


def rival_bar_wei(prize_usd: float, eth_usd: float) -> int:
    """CB: ставка, которую одиночка-конкурент даст за цель: V6_VT_CB_RIVAL_PCT приза на V6_VT_CB_RIVAL_GAS газа."""
    pct = float(getattr(config, "V6_VT_CB_RIVAL_PCT", 0.05) or 0.0)
    gas = max(1, int(getattr(config, "V6_VT_CB_RIVAL_GAS", 400_000) or 1))
    if eth_usd <= 0 or pct <= 0:
        return 0
    return int(pct * float(prize_usd) / eth_usd * 1e18 / gas)


def winnable_usd(plan: dict, tip_wei: int, prize_of: dict, eth_usd: float) -> float:
    """CB: сумма призов целей пачки, которые наша ставка выигрывает у одиночек (× cap_frac). Призов нет — весь приз."""
    bs = [b for b in (plan.get("borrowers") or []) if b in prize_of]
    if not bs:
        return float(plan.get("prize", 0.0) or 0.0)
    won = sum(prize_of[b] for b in bs if rival_bar_wei(prize_of[b], eth_usd) <= int(tip_wei))
    return won * float(plan.get("cap_frac", 1.0) or 1.0)


def cb_spend_wei(plan: dict, tip_wei: int, base_wei: int, full: bool) -> int:
    """CB: ожидаемая трата полосы, если tx ляжет: продажа залога (лимит × V6_VT_CB_SPEND_FRAC; форк 2398: 0.85–0.96)
    или пустой выход по minGross (V6_VT_CB_EMPTY_GAS)."""
    if full and int(plan.get("lite_exp", 0) or 0) > 0:
        gas = int(plan["lite_exp"])         # LITE: модель расхода взятой лайт-tx
    else:
        gas = (int(int(plan.get("gas", 0) or 0) * float(getattr(config, "V6_VT_CB_SPEND_FRAC", 0.9))) if full
               else int(getattr(config, "V6_VT_CB_EMPTY_GAS", 100_000)))
    return gas * (int(base_wei) + int(tip_wei))


def _nstar_rank_budget(st: dict, order: list, bal: int, use: float, base_wei: int, tip_min: float) -> list:
    """CB: цепочка в N* — порядок по выигрываемой ценности на ожидаемую трату; бюджет полосы (bal × use) делится между tx
    по выигрываемой ценности (остаток — следующим), ставка ≤ своей «хочу» и ≤ проверки исполнения: лимит × maxFee от
    баланса после ожидаемых трат предыдущих. Tx без выигрышных целей — последними по минимальной ставке (пустой выход дёшев)."""
    from cache.price_cache import get_price
    eth = float(get_price("WETH") or 0.0)
    prize_of = {c[0]: float(c[4] or 0.0) for c in (st.get("cands") or [])}
    frac = float(getattr(config, "V6_VT_CB_SPEND_FRAC", 0.9))
    t_min = int(tip_min * 1e9)
    scored = []
    for x in order:
        p, t, _w, _k = x
        v = winnable_usd(p, int(t), prize_of, eth)
        scored.append((x, v, v / (cb_spend_wei(p, int(t), base_wei, v > 0) or 1)))
    scored.sort(key=lambda z: (z[2], int(z[0][1])), reverse=True)
    budget = int(int(bal) * use)
    out, spent, dropped, parts = [], 0, [], []
    for i, (x, v, _r) in enumerate(scored):
        p, t0, w, kind = x
        gas = int(p["gas"])
        room = max(0, budget - spent)
        cap_exec = vt_tip_wei(int(t0) / 1e9, tip_min, base_wei, gas, room, 1.0)   # исполнение после трат предыдущих
        if cap_exec <= 0:
            dropped.append(kind)
            _skip("vt_cb_drop")
            continue
        rest_v = sum(z[1] for z in scored[i:])
        if v > 0 and rest_v > 0:
            share = room * v / rest_v                                     # доля остатка бюджета по ценности
            t_share = int(share / max(1.0, spend_gas_p(p, frac))) - int(base_wei)
            t = min(int(cap_exec), max(t_share, t_min))
        else:
            t = min(int(cap_exec), t_min)
        v2 = winnable_usd(p, t, prize_of, eth)
        spent += cb_spend_wei(p, t, base_wei, v2 > 0)
        out.append((p, t, w, kind))
        parts.append(f"{kind}:{t / 1e9:.1f}gw/выигр ${v2:,.0f}")
    st["vt_cb_spent"] = spent
    print(f"[V6] vt cb {st['asset']} round={st['round']} N* — порядок по выигрываемой ценности, бюджет "
          f"{budget / 1e18:.5f} ETH: [{', '.join(parts)}] ожидаемая трата {spent / 1e18:.5f}"
          + (f", не влезли: {dropped}" if dropped else ""))
    return out


def weak_bar_gwei(want_gwei: float) -> float:
    """VTW4 (09.11): планка «полоса не слабая» = min(V6_VT_MIN_TIP_FRAC × «хочу», V6_VT_WEAK_ABS_GWEI).
    «Хочу» — на ожидаемый газ, держать полоса обязана весь лимит: без абсолютной планки полоса 0.2 ETH с 106 gwei
    «слабая» для VTS2 с «хочу» 1733 (2385), хотя за metacall конкуренты ставят 7–98 gwei. 0 у абсолютной — только доля."""
    frac = float(getattr(config, "V6_VT_MIN_TIP_FRAC", 0.5) or 0.0)
    bar = frac * float(want_gwei or 0.0)
    cap = float(getattr(config, "V6_VT_WEAK_ABS_GWEI", 0.0) or 0.0)
    return min(bar, cap) if cap > 0 else bar


def spend_cap_wei(plan: dict, kind: str = "") -> int:
    """VTF2: потолок maxFee (base + tip) = V6_VT_SPEND_PCT × приз пачки / ожидаемый газ взятой tx
    (лимит × V6_VT_SPEND_GAS_FRAC; JitoSOL 5778: 796k из 1463k = 0.54). 0 — без потолка (нет приза/цены/флаг 0)."""
    pct = float(getattr(config, "V6_VT_SPEND_PCT", 0.0) or 0.0)
    prize = float(plan.get("prize", 0.0) or 0.0)
    gas = eff_gas(plan)                   # GLS2: ожидаемый расход от масштаба самой пачки
    if pct <= 0 or prize <= 0 or gas <= 0:
        return 0
    from cache.price_cache import get_price
    eth = float(get_price("WETH") or 0.0)
    if eth <= 0:
        return 0
    if kind == "single":                  # одиночные тратят ≈0.25 лимита (VTS) — та же доля, что в их ставке
        frac = gas_frac("V6_VT_SINGLE_TIP_GAS_FRAC", 0.25)
    else:
        frac = gas_frac("V6_VT_SPEND_GAS_FRAC", 0.6)
    return int(pct * prize / eth * 1e18 / max(1, spend_gas_p(plan, frac)))


def _vt_nonce_resync(acct, nonce: int, res, where: str) -> bool:
    """NM (пролив 10.11 15:35:55–15:40:22): «nonce too low: next nonce N» — свой nonce отдан, счётчик полосы → N.
    Было: reset_nonce_for(nonce) возвращал тот же устаревший nonce → каждый следующий раунд падал так же, до
    NONCE_SYNC (раз в 5 мин). True — пересинхронизировано (вызывающий может повторить с новым nonce)."""
    from cache import operator_pool as _op_pool
    from services import validity_tx as _vt
    nxt = _vt.nonce_too_low_next(res)
    if nxt is None or nxt <= int(nonce):
        return False
    _op_pool.reset_nonce_for(acct, nonce)
    _op_pool.advance_nonce_for(acct, nxt)
    _op_pool.purge_free_below_by_address(acct.address, nxt)
    _vt.note_nonce(acct.address, nxt)
    print(f"[V6] vt nonce resync {where} lane={acct.address[:10]} nonce {nonce} → цепь {nxt}")
    return True


def _vt_sign_send(acct, e: dict, preds: list, tip: int, base_wei: int, replace: bool = False,
                  tm: dict | None = None) -> tuple[bool, str]:
    """Подпись пачки e (nonce e["nonce"]) со ставкой tip → validity tx. (ok, хеш | ошибка).
    replace — замена ещё живой tx тем же nonce: maxFee тоже обязан вырасти (×VT_REPLACE_BUMP)."""
    from services import validity_tx as _vt
    from web3 import Web3
    floor = int(int(e.get("max_fee", 0)) * float(getattr(config, "VT_REPLACE_BUMP", 1.2))) + 1 if replace else 0
    max_fee = _vt.max_fee_wei(base_wei, tip, floor)
    cap = spend_cap_wei(e["plan"], str(e.get("kind") or ""))
    if cap > 0 and max_fee > cap:
        # VTF2 (08.11 JitoSOL 5778: tip 51 gwei, в блоке base ≈37 → 88.9 gwei, газ $147 из $225): весь газ взятой tx
        # (base + tip) — не больше V6_VT_SPEND_PCT приза. Base вырос — ставка сама уменьшается (tip ≤ maxFee − base);
        # base выше потолка — tx ждёт (невключённая газа не стоит). Замена тем же nonce ниже floor невозможна —
        # тогда без потолка (как было).
        if cap >= floor:
            max_fee = cap
            tip = min(int(tip), cap)
    tx_tip = int(tip)
    tx = {"to": tx_to(e["plan"]), "data": with_gas_floor(e["plan"], tx_tip, base_wei), "gas": e["plan"]["gas"],
          "nonce": e["nonce"], "chainId": config.CHAIN_ID, "type": 2, "maxPriorityFeePerGas": tx_tip,
          "maxFeePerGas": max_fee}
    t0 = time.perf_counter()
    raw = bytes(acct.sign_transaction(tx).raw_transaction)
    t1 = time.perf_counter()
    # VTS2/VTG2: условие на долг цели; P1 (10.11): в N* (e["no_guard"]) — без него, только условия по блоку
    extra = [] if e.get("no_guard") else list(e["plan"].get("extra_preds") or []) + list(e.get("chain_guard") or [])
    ok, res = _vt.send(raw, list(preds) + extra)
    if tm is not None:                     # VTE2: этапы горячего пути — в строку vt placed
        tm["sign"] = tm.get("sign", 0.0) + (t1 - t0) * 1000
        tm["send"] = tm.get("send", 0.0) + (time.perf_counter() - t1) * 1000
    if not ok:
        return False, res
    e["max_fee"] = max_fee
    e["tip_sent"] = tx_tip                 # VTC2: замена-отмена обязана превысить и ставку
    if e["plan"].get("lite") and not replace:
        with _lock:
            _stats["lite_sent"] = _stats.get("lite_sent", 0) + 1
    return True, "0x" + Web3.keccak(primitive=raw).hex().removeprefix("0x")


def _base_wei() -> int:
    from cache.gas_cache import get_gas_price
    return int(max(float(get_gas_price() or 0.0), 0.001) * 1e9)


def _register_lane(want: str):
    """VTL: доп. полоса VT6 — ключ Morpho, nonce с цепи (как _lane)."""
    want = (want or "").lower()
    if want in _extra_lanes:
        return _extra_lanes[want]
    with _lane_lock:
        if want in _extra_lanes:
            return _extra_lanes[want]
        from cache import operator_pool as _op_pool
        from core.adapters.registry import get_adapter
        acct = next((a for a in get_adapter("morpho")._operators if a.address.lower() == want), None)
        if acct is None:
            print(f"[V6] vt lane {want[:10]} не среди ключей Morpho — пропущена")
            _extra_lanes[want] = None
            return None
        if not _op_pool.is_registered(acct):
            from services import validity_tx as _vt
            n = None
            try:
                from services.receipt_collector import chain_pending_nonce
                n = chain_pending_nonce(acct.address)
            except Exception:
                n = None
            if n is None:
                n = _vt.chain_nonce(acct.address)
            if n is None:
                print(f"[V6] vt lane {want[:10]} nonce не прочитан — позже")
                return None
            _op_pool.register(acct, int(n))
            print(f"[V6] vt lane {acct.address[:10]} registered nonce={n}")
        _extra_lanes[want] = acct
        return acct


def _vt_lanes() -> list:
    """Полосы VT6: основная V6_LANE + V6_VT_EXTRA_LANES (по порядку)."""
    out = []
    main = _lane()
    if main is not None:
        out.append(main)
    for a in getattr(config, "V6_VT_EXTRA_LANES", ()) or ():
        acct = _register_lane(a)
        if acct is not None and all(x.address.lower() != acct.address.lower() for x in out):
            out.append(acct)
    return out


def _lane_busy(addr: str) -> bool:
    with _lock:
        return any(v.get("lane", "") == addr.lower() for v in _vt_pending.values())


def main_lane_busy() -> bool:
    """На основной полосе ждёт условная пачка — гонка/стоящие на ней встали бы nonce за ней."""
    acct = _lane()
    return acct is not None and _lane_busy(acct.address)


_vt_reserved: set = set()
_vt_active: dict = {}                  # VTC2 (08.11): полоса → активная условная пачка {st, acct, entries, ctx}              # VTX (06.11): полосы, на которые сейчас ставится пачка (выбор — атомарно)


def _vt_start(st: dict) -> str:
    """Условные пачки раунда → пул секвенсера. "sent" | "skip" (V6 этого раунда нет) | "fallback" (как было).

    VTX (06.11, прод 05.11 23:08:38.148): планы cbXRP и cbADA пришли в одну миллисекунду из двух нитей — обе прошли
    проверку «полоса свободна» до записи в _vt_pending и встали на ОДНУ полосу (nonce 180/181: вторая зависела от
    разлока первой). Теперь полоса резервируется под замком. VTP: раунд с призом < V6_VT_MIN_PRIZE_USD полосу не
    занимает (23:02:11 tBTC 14035 ≈$20k получил vt_busy — полосу держал cbADA с призом $3)."""
    import core.kill_switch as _ks
    if _ks.KILL_EVENT.is_set() or time.time() < _ks.EXEC_PAUSED_UNTIL:
        _skip("kill_switch")
        return "skip"
    min_prize = float(getattr(config, "V6_VT_MIN_PRIZE_USD", 25.0) or 0.0)
    if float(st.get("prize", 0.0) or 0.0) < min_prize:
        _skip("vt_small_prize")
        print(f"[V6] vt fallback {st['asset']} round={st['round']} — приз ≈${float(st.get('prize', 0.0) or 0.0):,.0f} "
              f"< ${min_prize:,.0f}: полосу условной пачкой не занимаю")
        return "fallback"
    if st.get("vt_prize") is not None:
        min_left = float(getattr(config, "V6_VT_MIN_LEFTOVER_USD", 2.0) or 0.0)
        if ((not st.get("vt_plans") and not st.get("vt_singles") and not st.get("vt_dust"))
                or float(st["vt_prize"]) < min_left) and not st.get("vt_vts2") and not st.get("vt_mid"):
            # VTA: остатков нет / пыль — Atlas заберёт всё; гонка после разлока (N+2) бессмысленна → раунд без V6
            _skip("vt_no_leftover")
            print(f"[V6] vt skip {st['asset']} round={st['round']} — остатки Atlas ≈${float(st['vt_prize']):,.2f} "
                  f"< ${min_left:,.2f} (целей {st.get('vt_n', 0)}): пачку не ставлю")
            return "skip"
    lanes = _vt_lanes()
    if not lanes:
        return "skip"
    # VTQ (08.11): главная полоса — под крупные раунды. Раунд с призом < V6_VT_MAIN_RESERVE_USD сначала пробует
    # запасные; главную берёт, только если запасная его не держит (баланс/слабая ставка). Пролив 08.11: мелкие раунды
    # занимали главную, и крупный (WETH 12517 $96k, cbXRP 2356 $175k) получал vt_busy или слабую полосу.
    reserve = float(getattr(config, "V6_VT_MAIN_RESERVE_USD", 0.0) or 0.0)
    prize = float(st.get("prize", 0.0) or 0.0)
    if reserve > 0 and prize < reserve and len(lanes) > 1:
        lanes = lanes[1:] + lanes[:1]
    tried: set = set()
    cancel_tried = False
    res = "skip"
    while True:
        with _lock:
            busy = {v.get("lane", "") for v in _vt_pending.values()} | _vt_reserved | tried
            acct = next((a for a in lanes if a.address.lower() not in busy), None)
            if acct is not None:
                _vt_reserved.add(acct.address.lower())
        if acct is None and not cancel_tried:
            cancel_tried = True
            # VTC4 (09.11 SOL 2131): отмена держателя — и после отказа запасной (было: только при пустом tried → запасная
            # 0xEdbd отвергнута как слабая, главная держала неисполнившиеся под стражем nonce JitoSOL 5810 → SOL без VT6,
            # 8 позиций за metacall ушли по 0.15–0.96 gwei)
            if _vt_cancel_for(st, lanes):
                continue                   # VTC2: полосу освободила отмена отработавшей пачки — выбор заново
        if acct is None:
            _skip("vt_busy")
            st["vt_busy"] = True           # P3: занятость полосы (очередь/повтор), а не отказ раунда
            quiet = st.get("vt_busy_noted")
            st["vt_busy_noted"] = True
            if tried:                      # запасная не держит, главная занята — раунд без VT6
                if not quiet:
                    print(f"[V6] vt skip {st['asset']} round={st['round']} prize≈${prize:,.0f} — запасная не держит, "
                          f"главная занята, отмена держателя не вышла")
                _vt_wait_enqueue(st)
                return res
            if not quiet:                  # nonce второй пачки встал бы за условной первой
                print(f"[V6] vt skip {st['asset']} round={st['round']} prize≈${prize:,.0f} — на "
                      f"всех {len(lanes)} полосах ждут условные пачки (V6_VT_EXTRA_LANES)")
            _vt_wait_enqueue(st)
            return "skip"
        st.pop("vt_lane_reject", None)
        try:
            res = _vt_start_on(st, acct)
        finally:
            with _lock:
                _vt_reserved.discard(acct.address.lower())
        if res == "skip" and st.get("vt_lane_reject") == acct.address.lower():
            tried.add(acct.address.lower())
            print(f"[V6] vt lane {acct.address[:10]} не держит {st['asset']} round={st['round']} — пробую следующую")
            continue
        return res


def _left_lane():
    """LEFT: полоса цепочки остатков — не главная и не из V6_VT_EXTRA_LANES (иначе её nonce держала бы чужая пачка)."""
    addr = str(getattr(config, "V6_VT_LEFT_LANE", "") or "").strip().lower()
    if not addr:
        return None
    main = _lane()
    extra = {a.lower() for a in (getattr(config, "V6_VT_EXTRA_LANES", ()) or ())}
    if (main is not None and main.address.lower() == addr) or addr in extra:
        return None
    return _register_lane(addr)


def _vt_left_start_safe(st: dict) -> None:
    try:
        _vt_left_start(st)
    except Exception as e:
        print(f"[V6] vt left error {st.get('asset')}: {type(e).__name__}: {str(e)[:160]}")


def _vt_left_start(st: dict) -> str:
    """LEFT (13.11): цепочка остатков Atlas раунда — на своей полосе. Своё состояние раунда (вид «left», без VTS2,
    средних, хвоста и N*-добора — это главная полоса), но общий список отправленных: сводка, TG и дневной счёт VT6
    раунда видят посадки LEFT. Регистрируется в _rounds — on_unlock отмечает разлок и у неё."""
    import core.kill_switch as _ks
    if _ks.KILL_EVENT.is_set() or time.time() < _ks.EXEC_PAUSED_UNTIL:
        _skip("kill_switch")
        return "skip"
    plans = [p for p in (st.get("vt_left") or []) if p.get("calldata")]
    if not plans:
        return "skip"
    acct = _left_lane()
    if acct is None:
        _skip("left_no_lane")
        print(f"[V6] vt left skip {st['asset']} round={st['round']} — полоса V6_VT_LEFT_LANE не готова "
              f"(не ключ Morpho / главная / из EXTRA / nonce не прочитан)")
        return "skip"
    lane = acct.address.lower()
    prize = float(sum(float(p.get("prize", 0.0) or 0.0) for p in plans))

    def _reserve() -> bool:
        with _lock:
            b = lane in {v.get("lane", "") for v in _vt_pending.values()} or lane in _vt_reserved
            if not b:
                _vt_reserved.add(lane)
            return b
    busy = _reserve()
    if busy and bool(getattr(config, "V6_VT_LEFT_PREEMPT", False)):
        # LPR (21.11, tBTC 19292): cbXRP 3036 ($107) занял полосу LEFT за 2 с до раунда с $47k вне Atlas — у главной
        # полосы мелкого держателя снимает VTQ2/P3, у LEFT не было. Те же правила: приз LEFT ≥ V6_VT_PREEMPT_RATIO ×
        # приза держателя (или держатель отработал), отмена пустыми tx ≤ max(V6_VT_CANCEL_MAX_USD, доля приза).
        if _vt_cancel_for({"asset": st["asset"], "round": st["round"], "prize": prize}, [acct]):
            busy = _reserve()
            with _lock:
                _stats["left_preempt"] = _stats.get("left_preempt", 0) + (0 if busy else 1)
            print(f"[V6] vt left preempt {st['asset']} round={st['round']} приз ${prize:,.0f} — держатель полосы "
                  f"{acct.address[:10]} снят" + (", но полоса ещё занята" if busy else ", ставлю"))
    if busy:
        _skip("left_busy")
        print(f"[V6] vt left skip {st['asset']} round={st['round']} — полоса {acct.address[:10]} занята цепочкой "
              f"прошлого раунда")
        return "skip"
    sl = dict(st)                          # sent — тот же список (сводка/TG раунда)
    sl.update({"vt_plans": [], "vt_singles": [], "vt_dust": [], "vt_mid": [], "vt_vts2": None, "vt_left": [],
               "vt_left_plans": plans, "vt_chain_guard": None, "p4": False, "p4_guard_target": None,
               "vt_prize": prize, "prize": prize, "cands": [], "left_lane": True, "vt_nstar_direct": False})
    with _lock:
        sl["unlocked_at"] = st.get("unlocked_at", 0.0)
        _rounds[(st["asset"], int(st["round"]), "left")] = sl
    try:
        res = _vt_start_on(sl, acct)
    finally:
        with _lock:
            _vt_reserved.discard(lane)
    st["vt_left_res"] = res
    if res == "sent":
        _arm_summary(st)
    return res


def _vt_cancel_for(st: dict, lanes: list) -> bool:
    """VTC2 (08.11): все полосы заняты, а на одной стоит пачка, которой уже нечего ждать (разлок был — VTR2 release,
    или раунд без разлока отдал полосу — VTP3 park): её невзятые nonce заменяются пустой tx себе (21k газа, условие
    только по блоку) → через 1–2 блока счётчик цепи проходит их, _vt_finish освобождает полосу. Только если приз нового
    раунда ≥ приза держателя и отмена ≤ V6_VT_CANCEL_MAX_USD. True — полоса освободилась за V6_VT_CANCEL_WAIT_SEC."""
    if not bool(getattr(config, "V6_VT_CANCEL_ON_DEMAND", True)):
        return False
    prize = float(st.get("prize", 0.0) or 0.0)
    # VTQ2 (08.11): крупный раунд (≥ V6_VT_MAIN_RESERVE_USD) снимает мелкого держателя (< порога) сразу, не дожидаясь
    # его разлока/park — мелкий теряет свой шанс, крупный получает полосу (окно до 5 с, когда мелкого снять было нельзя).
    # P3 (ревью 10.11, Н4): порог относительный — приз ≥ V6_VT_PREEMPT_RATIO × приза держателя (и ≥ V6_VT_MIN_PRIZE_USD),
    # в том числе держателя в режиме N* (пик 08.11: cbADA $1.1k в N* держал полосу, cbXRP $94.9k остался без VT6).
    # Было: только ≥ $5k против < $5k и не в N* — $13k не снимал $5.1k, $4.9k не снимал $30. RATIO ≤ 0 — как было.
    reserve = float(getattr(config, "V6_VT_MAIN_RESERVE_USD", 0.0) or 0.0)
    on = bool(getattr(config, "V6_VT_PREEMPT_SMALL", True))
    ratio = float(getattr(config, "V6_VT_PREEMPT_RATIO", 0.0) or 0.0)
    min_p = float(getattr(config, "V6_VT_MIN_PRIZE_USD", 25.0) or 0.0)
    preempt = on and reserve > 0 and prize >= reserve
    pick = None
    with _lock:
        for a in lanes:
            h = _vt_active.get(a.address.lower())
            if not h or h["ctx"].get("cancel_requested") or h["ctx"].get("settling"):
                continue                   # NS: держатель уже возвращает nonce в пул — отменять нечего
            h_prize = float(h["st"].get("prize", 0.0) or 0.0)
            done = h["ctx"].get("released") or h["ctx"].get("parked")
            if done and h_prize <= prize:
                pass
            elif on and ratio > 0:
                if not (prize >= min_p and prize >= ratio * h_prize):
                    continue               # P3: держатель не в RATIO раз мельче — не снимаем
            elif preempt and h_prize < reserve and h["ctx"].get("mode", "unlock") != "nstar":
                pass                       # VTQ2: мелкий, ещё ждёт разлока — снимаем ради крупного
            else:
                continue
            pick = h
            h["ctx"]["cancel_requested"] = True
            h["ctx"]["cancel_busy"] = True
            break
    if pick is None:
        return False
    sent_box = [0]
    try:
        return _vt_cancel_send(st, pick, prize, sent_box)
    finally:
        with _lock:
            pick["ctx"]["cancel_busy"] = False
        if sent_box[0] == 0:
            # VTC3 (09.11 ревью): отмена не ушла ни одной tx (цена > потолка / RPC / ошибка секвенсера) — держатель
            # продолжает продлеваться. Было: флаг оставался → держатель «vt yield» и терял продление, а новый раунд
            # всё равно получал vt_busy — проигрывали оба.
            with _lock:
                pick["ctx"]["cancel_requested"] = False
                pick["ctx"]["cancel_sent"] = False


def _vt_cancel_send(st: dict, pick: dict, prize: float, sent_box: list, wait: bool = True) -> bool:
    acct, entries = pick["acct"], pick["entries"]
    from cache.price_cache import get_price
    from services import base_time as _bt
    from services import validity_tx as _vt
    from web3 import Web3
    n_chain = _vt.chain_nonce(acct.address)
    if n_chain is None:
        return False
    live = [e for e in entries if e["nonce"] >= n_chain]
    base = _base_wei()
    eth = float(get_price("WETH") or 0.0)
    bump = float(getattr(config, "V6_VT_CANCEL_BUMP", 1.25))
    cap_usd = float(getattr(config, "V6_VT_CANCEL_MAX_USD", 5.0))
    cur = _bt.first_block_at(time.time())
    sent = 0
    # VTCA (09.11 ревью): потолок — на ВСЮ отмену и до первой отправки. Было: потолок $5 на каждую tx по очереди —
    # VTS2 по 108 gwei (отмена ≈$6) срывала отмену ПОСЛЕ уже ушедших младших nonce: деньги потрачены, полоса занята.
    # Потолок растёт с призом раунда, ради которого снимаем (V6_VT_CANCEL_PRIZE_PCT).
    plan_c = []
    for e in sorted(live, key=lambda x: x["nonce"]):
        tip = int(int(e.get("tip_sent") or e.get("tip0") or 0) * bump) + 1
        mf = max(int(int(e.get("max_fee") or 0) * bump) + 1, base * 2 + tip)
        plan_c.append((e, tip, mf))
    total = sum(21_000 * (base + tip) for _e, tip, _mf in plan_c) / 1e18 * eth
    cap_all = max(cap_usd, float(getattr(config, "V6_VT_CANCEL_PRIZE_PCT", 0.005) or 0.0) * float(prize or 0.0))
    # SS: отмена одиночек за VTS2 (≈$0.5–0.8 каждая) — сверх потолка: они не должны мешать раунду дороже снять держателя
    cap_all += sum(21_000 * (base + tip) for e_, tip, _mf in plan_c if e_.get("kind") == "safe") / 1e18 * eth
    if eth > 0 and total > cap_all:
        print(f"[V6] vt cancel skip {pick['st']['asset']} round={pick['st']['round']} nonces={[e['nonce'] for e in live]} — "
              f"отмена ≈${total:.2f} > ${cap_all:.2f}")
        return False
    for e, tip, mf in plan_c:
        tx = {"to": acct.address, "value": 0, "data": b"", "gas": 21_000, "nonce": e["nonce"],
              "chainId": config.CHAIN_ID, "type": 2, "maxPriorityFeePerGas": tip, "maxFeePerGas": mf}
        with _lock:
            # NS (пролив 10.11 15:42:05–06, tBTC 15083 → WETH 12989): держатель уже вернул эти nonce в пул (settle),
            # новый раунд поставил на них VTS2 $15.4k и средние — наша отмена их съела. Держатель в settle — стоп.
            if pick["ctx"].get("settling"):
                print(f"[V6] vt cancel stop {pick['st']['asset']} round={pick['st']['round']} nonce={e['nonce']} — "
                      f"держатель уже вернул nonce в пул (отправлено {sent})")
                return sent > 0
            pick["ctx"]["cancel_sent"] = True  # VTC3: держатель уходит только после реальной отправки
        try:
            raw = bytes(acct.sign_transaction(tx).raw_transaction)
            ok, res = _vt.send(raw, [_vt.pred_block("<=", cur + 20)])
        except Exception as ex:
            ok, res = False, f"{type(ex).__name__}: {str(ex)[:100]}"
        if not ok:
            print(f"[V6] vt cancel error {pick['st']['asset']} nonce={e['nonce']}: {res[:140]}")
            return False
        sent += 1
        sent_box[0] = sent
        e["hs"].append("0x" + Web3.keccak(primitive=raw).hex().removeprefix("0x"))
    print(f"[V6] vt cancel {pick['st']['asset']} round={pick['st']['round']} lane={acct.address[:10]} "
          f"nonces={[e['nonce'] for e in live]} → полоса для {st['asset']} round={st['round']} "
          f"(приз ${prize:,.0f} ≥ ${float(pick['st'].get('prize', 0.0) or 0.0):,.0f})")
    if not wait:                           # P3.6: зовёт сам держатель (_vt_finish) — полосу он освободит сам
        return True
    t_end = time.time() + float(getattr(config, "V6_VT_CANCEL_WAIT_SEC", 1.5))
    while time.time() < t_end:
        if not _lane_busy(acct.address):
            return True
        time.sleep(0.05)
    return False


def _vt_nstar_reenter(st: dict) -> None:
    """VTP3: пачка раунда без разлока отдала полосу (park) — за V6_VT_NSTAR_LEAD_BLOCKS до N* ставится заново на
    свободную полосу (выбор как обычно, VTQ) с условием block ∈ [N*, N*+10]. Разлок пришёл раньше — не нужно."""
    from services import base_time as _bt
    n_star = int(st["n_star"])
    t_go = _bt.t(n_star - int(getattr(config, "V6_VT_NSTAR_LEAD_BLOCKS", 10)))
    while time.time() < t_go:
        if st.get("unlocked_at"):
            print(f"[V6] vt nstar reenter {st['asset']} round={st['round']} — разлок пришёл после park, заново не ставлю")
            return
        time.sleep(min(0.2, max(0.0, t_go - time.time())))
    if st.get("unlocked_at"):
        return
    st["vt_nstar_direct"] = True
    # P3 (ревью 10.11, Н4): полоса занята — повтор каждые 0.2 с до N*+2 (было: одна попытка в N*−10)
    t_end = _bt.t(n_star + 2) if bool(getattr(config, "V6_VT_WAIT_QUEUE", True)) else 0.0
    tries = 0
    while True:
        st.pop("vt_busy", None)
        tries += 1
        res = _vt_start(st)
        if res != "skip" or not st.get("vt_busy") or st.get("unlocked_at") or time.time() + 0.2 >= t_end:
            break
        time.sleep(0.2)
    if res == "sent":
        st["vt"] = "sent"
    print(f"[V6] vt nstar reenter {st['asset']} round={st['round']} N*={n_star} → {res}"
          + (f" (попыток {tries}, полоса занята)" if tries > 1 else ""))


# ── P3 (ревью 10.11, Н4): очередь полосы ────────────────────────────────────

_vt_waiting: dict = {}                 # (asset, round) → {"st", "prize", "ev"} — раунды, получившие vt_busy


def _vt_wait_enqueue(st: dict) -> bool:
    """Раунд с vt_busy ждёт освобождения полосы (до N* − lead); было — skip навсегда (пик 08.11 21:55: три раунда
    $13k/$8k/$4.8k получили vt_busy за ≈7 с, пока полосу держала ложная голова). Не из повтора N*/самого ожидания."""
    if (not bool(getattr(config, "V6_VT_WAIT_QUEUE", True)) or st.get("unlocked_at") or st.get("vt_waiter")
            or st.get("vt_nstar_direct")):
        return False
    key = (st["asset"], int(st["round"]))
    with _lock:
        if key in _vt_waiting:
            return False
        _vt_waiting[key] = {"st": st, "prize": float(st.get("prize", 0.0) or 0.0), "ev": threading.Event()}
        n = len(_vt_waiting)
    st["vt_waiter"] = True
    print(f"[V6] vt wait {st['asset']} round={st['round']} prize≈${float(st.get('prize', 0.0) or 0.0):,.0f} — полоса "
          f"занята, жду освобождения до N*−{int(getattr(config, 'V6_VT_NSTAR_LEAD_BLOCKS', 10))} (в очереди {n})")
    threading.Thread(target=_vt_wait_loop_safe, args=(st,), daemon=True, name="v6_vt_wait").start()
    return True


def _vt_wait_top() -> tuple | None:
    """Ключ крупнейшего ожидающего раунда без разлока (под _lock)."""
    best = None
    for k, w in _vt_waiting.items():
        if w["st"].get("unlocked_at"):
            continue
        if best is None or w["prize"] > _vt_waiting[best]["prize"]:
            best = k
    return best


def _vt_wake() -> None:
    """Полоса освободилась (_vt_drop) — будим крупнейший ожидающий раунд."""
    with _lock:
        k = _vt_wait_top()
        if k is not None:
            _vt_waiting[k]["ev"].set()


def _vt_lane_free() -> bool:
    try:
        lanes = _vt_lanes()
    except Exception:
        return False
    with _lock:
        busy = {v.get("lane", "") for v in _vt_pending.values()} | _vt_reserved
    return any(a.address.lower() not in busy for a in lanes)


def _vt_wait_loop_safe(st: dict) -> None:
    try:
        _vt_wait_loop(st)
    except Exception as e:
        print(f"[V6] vt wait error {st.get('asset')}: {type(e).__name__}: {str(e)[:120]}")
    finally:
        with _lock:
            _vt_waiting.pop((st["asset"], int(st["round"])), None)


def _vt_wait_loop(st: dict) -> None:
    from services import base_time as _bt
    key = (st["asset"], int(st["round"]))
    n_star = int(st["n_star"])
    lead = int(getattr(config, "V6_VT_NSTAR_LEAD_BLOCKS", 10))
    t_dead = _bt.t(n_star - lead)
    t0 = time.time()
    w = _vt_waiting.get(key)
    if w is None:
        return
    while True:
        if st.get("unlocked_at"):
            print(f"[V6] vt wait {st['asset']} round={st['round']} — разлок пришёл за {time.time() - t0:.1f} с ожидания, "
                  f"полосы не дождался")
            return
        now = time.time()
        if now >= t_dead:
            break
        w["ev"].wait(timeout=max(0.01, min(0.5, t_dead - now)))
        w["ev"].clear()
        if st.get("unlocked_at") or not _vt_lane_free():
            continue
        with _lock:
            top = _vt_wait_top()
        if top != key:
            continue                       # полосу первым берёт крупнейший ожидающий
        st.pop("vt_busy", None)
        res = _vt_start(st)
        if res == "sent":
            st["vt"] = "sent"
            print(f"[V6] vt wait {st['asset']} round={st['round']} → sent через {time.time() - t0:.1f} с")
            return
        if not st.get("vt_busy"):
            print(f"[V6] vt wait {st['asset']} round={st['round']} → {res} (не занятость полосы) — ожидание снято")
            return
    with _lock:
        _vt_waiting.pop(key, None)
    if st.get("unlocked_at") or not bool(getattr(config, "V6_VT_NSTAR", True)):
        return
    # до N* − lead разлока нет и полосы не дождались — заход в N* с повтором (как после park)
    print(f"[V6] vt wait {st['asset']} round={st['round']} — полосы не дождался за {time.time() - t0:.1f} с, захожу в N*")
    _vt_nstar_reenter(st)


def _vt_start_on(st: dict, acct) -> str:
    t_entry = time.perf_counter()
    tm: dict = {}
    from cache import operator_pool as _op_pool
    from services import base_time as _bt
    from services import validity_tx as _vt
    key = (st["asset"], int(st["round"]))
    agg = _agg_for(set(st["syms"]))
    if not agg:
        _skip("vt_no_agg")
        print(f"[V6] vt fallback {st['asset']} — нет агрегатора фида")
        return "fallback"
    r = int(st["round"])
    hv = _hot_vars(agg, r)                 # VTE: кэш v6_lanes — без RPC в раунде
    if hv is not None:
        latest, secondary, hot_src = hv
    else:
        try:
            latest, secondary = _vt.read_dual_hot(agg)
            hot_src = "rpc"
        except Exception as e:
            _skip("vt_read")
            print(f"[V6] vt fallback {st['asset']} — hotVars: {type(e).__name__}: {str(e)[:80]}")
            return "fallback"
        if abs(latest - r) <= 2:
            with _lock:
                _hot_cache[agg.lower()] = (int(latest), int(secondary), time.time())
    if hot_src == "rpc" and abs(latest - r) > 2:   # раскладка слота не та (или чужой агрегатор) — не ставим вслепую
        _skip("vt_layout")
        print(f"[V6] vt fallback {st['asset']} round={r} — hotVars latest={latest} не похоже на раунд")
        return "fallback"
    thr = vt_threshold(latest, r)
    if not vt_budget_ok():
        _skip("vt_budget")
        d = vt_day()
        print(f"[V6] vt skip {st['asset']} round={r} — чистый убыток VT6 за {d['date']}: газ ${d['gas_usd']:,.2f} − "
              f"профит ${d['profit_usd']:,.2f} ≥ ${float(getattr(config, 'V6_VT_DAILY_NET_LOSS_USD', 60.0)):,.0f}")
        return "skip"
    src = st["vt_plans"] if st.get("vt_plans") is not None else st["plans"]
    tail = [p for p in (src or []) if p.get("calldata")]
    singles = [p for p in (st.get("vt_singles") or []) if p.get("calldata")]
    dust = [p for p in (st.get("vt_dust") or []) if p.get("calldata")]
    mids = [p for p in (st.get("vt_mid") or []) if p.get("calldata")]
    lefts = [p for p in (st.get("vt_left_plans") or []) if p.get("calldata")]
    gas_total = sum(int(p["gas"]) for p in tail + singles + dust + mids + lefts)
    base_wei = _base_wei()
    try:
        bal = _lane_balance_wei(acct.address)
    except Exception:
        bal = 0
    use = float(getattr(config, "V6_VT_BALANCE_USE", 0.9))
    tip_min = float(getattr(config, "V6_VT_TIP_MIN_GWEI", 0.1))
    # VTC: проба 06.11 — секвенсер проверяет баланс КАЖДОЙ условной tx (лимит × maxFee ≤ баланса), не сумму цепочки:
    # потолок ставки — по газу своей tx. Одиночные — ставка от своего приза; хвост — от суммы своих целей.
    order: list = []                       # (план, tip wei, хочу gwei, вид)
    if singles:
        from cache.price_cache import get_price
        eth = float(get_price("WETH") or 0.0)
        for p in singles:
            w_i = value_tip_gwei(tip_prize(p), tip_gas_p(p, "V6_VT_SINGLE_TIP_GAS_FRAC"), eth,
                                 float(getattr(config, "V6_VT_SINGLE_TIP_PCT", 0.35)),
                                 float(getattr(config, "V6_VT_TIP_FLOOR_GWEI", 1.0)),
                                 float(getattr(config, "V6_VT_SINGLE_TIP_GWEI", 150.0)))
            t_i = vt_tip_wei(w_i, tip_min, base_wei, int(p["gas"]), bal, use)
            if t_i > 0:
                order.append((p, t_i, w_i, "single"))
        order.sort(key=lambda x: -x[1])    # nonce по убыванию ставки: крупнейшая цель — первой
    if tail:
        tail_value = (sum(tip_prize(p) for p in tail) if all("prize" in p for p in tail)
                      else vt_value(st))
        want = v6_vt_want_gwei(tail_value, sum(tip_gas_p(p) for p in tail))
        t_tail = vt_tip_wei(want, tip_min, base_wei, max(int(p["gas"]) for p in tail), bal, use)
        if t_tail > 0:
            order += [(p, t_tail, want, "tail") for p in tail]
    if dust:
        # VTD: пыль — фикс. ставка выше сборщиков пыли (их макс. 6 gwei за сутки), не от хвоста: в хвосте по 25–35 gwei
        # взятая пылинка стоит ≈$7 газа
        want_d = float(getattr(config, "V6_VT_DUST_TIP_GWEI", 7.0))
        pct_d = float(getattr(config, "V6_VT_DUST_TIP_PCT", 0.0) or 0.0)
        eth_d = 0.0
        if pct_d > 0:
            from cache.price_cache import get_price
            eth_d = float(get_price("WETH") or 0.0)
        for p in dust:
            w_d = want_d
            if pct_d > 0 and eth_d > 0:    # VDC: потолок — доля приза пачки на её ожидаемый газ
                w_d = min(want_d, value_tip_gwei(tip_prize(p), tip_gas_p(p), eth_d, pct_d, 0.0, want_d))
            t_d = vt_tip_wei(w_d, tip_min, base_wei, int(p["gas"]), bal, use)
            if t_d > 0:
                order.append((p, t_d, w_d, "dust"))
    if mids:
        # VTM2: ставка — доля СВОЕГО приза (V6_VT_MID_TIP_PCT; часть целей обычно уже взял Atlas — контракт их
        # пропустит, пустая посадка ≈90k газа по GF), потолок — баланс полосы
        from cache.price_cache import get_price
        eth_m = float(get_price("WETH") or 0.0)
        for p in mids:
            pct_m = (float(getattr(config, "V6_VT_P4_MID_TIP_PCT", 0.20)) if st.get("p4")
                     else float(getattr(config, "V6_VT_MID_TIP_PCT", 0.10)))     # P4: ставка средних выше 60 gwei конкурента
            w_m = value_tip_gwei(tip_prize(p), tip_gas_p(p), eth_m, pct_m,
                                 float(getattr(config, "V6_VT_TIP_FLOOR_GWEI", 1.0)),
                                 float(getattr(config, "V6_VT_MID_TIP_GWEI", 100.0)))
            t_m = vt_tip_wei(w_m, tip_min, base_wei, int(p["gas"]), bal, use)
            if t_m > 0:
                order.append((p, t_m, w_m, "mid"))
            else:
                _skip("vt_mid_balance")
    if lefts:
        # LEFT (13.11): ставка — доля СВОЕГО приза куска на ожидаемый газ; потолок — баланс полосы на его лимит.
        # Выше нас в блоке разлока — только чужие со ставкой больше (остальные ≈90% остатков — в блоках +2…+5)
        from cache.price_cache import get_price
        eth_l = float(get_price("WETH") or 0.0)
        big_l = float(getattr(config, "V6_VT_LEFT_BIG_USD", 0.0) or 0.0)
        for p in lefts:
            pct_l = float(getattr(config, "V6_VT_LEFT_TIP_PCT", 0.35))
            if big_l > 0 and tip_prize(p) >= big_l:          # LS1: крупные — доля выше (победители 41–62%)
                pct_l = max(pct_l, float(getattr(config, "V6_VT_LEFT_TIP_PCT_BIG", pct_l) or pct_l))
            w_l = value_tip_gwei(tip_prize(p), tip_gas_p(p, "V6_VT_LEFT_TIP_GAS_FRAC"), eth_l,
                                 pct_l,
                                 float(getattr(config, "V6_VT_TIP_FLOOR_GWEI", 1.0)),
                                 float(getattr(config, "V6_VT_LEFT_TIP_GWEI", 3000.0)))
            t_l = vt_tip_wei(w_l, tip_min, base_wei, int(p["gas"]), bal, use)
            if t_l > 0:
                order.append((p, t_l, w_l, "left"))
            else:
                _skip("vt_left_balance")
    # VTP: tx, чей приз не окупает газ взятой tx по своей ставке, не ставим (2322: пыль $24 vs ≈$19 → −$14.25)
    if order and float(getattr(config, "V6_VT_PAYBACK_MULT", 0.0) or 0.0) > 0:
        from cache.price_cache import get_price
        eth_p = float(get_price("WETH") or 0.0)
        n_tail = max(1, sum(1 for x in order if x[3] == "tail"))
        kept: list = []
        for x in order:
            p, tip_i, _w, kind = x
            if kind == "single":          # ставка одиночной — доля СВОЕГО приза (V6_VT_SINGLE_TIP_PCT): окупаемость в ней
                kept.append(x)
                continue
            prize_i = tip_prize(p) if "prize" in p else (tail_value / n_tail if kind == "tail" else 0.0)
            ok_i, cost_i = vt_payback(prize_i, eff_gas(p), int(tip_i), base_wei, eth_p, int(p.get("lite_exp", 0) or 0))
            if ok_i:
                kept.append(x)
            else:
                _skip("vt_payback")
                print(f"[V6] vt payback skip {st['asset']} round={r} {kind} приз ${prize_i:,.2f} < "
                      f"{float(getattr(config, 'V6_VT_PAYBACK_MULT', 0.0)):g}× газа взятой tx ≈${cost_i:,.2f} "
                      f"({int(p['gas']) // 1000}k × {float(getattr(config, 'V6_VT_PAYBACK_GAS_FRAC', 0.5)):g} @ "
                      f"{int(tip_i) / 1e9:.2f} gwei) — не ставлю")
        if not kept and not st.get("vt_vts2"):
            print(f"[V6] vt skip {st['asset']} round={r} — ни одна tx не окупает газ взятой tx (VTP), раунд не беру")
            return "skip"
        order = kept
    # VTG (tBTC 14234): хвост 24.1 gwei стоял последним nonce за одиночными 4.2–5.7 и ждал их — секвенсер не ставит
    # tx раньше предыдущего nonce. Вся цепочка — по убыванию ставки: голова = самая дорогая.
    if st.get("vt_nstar_direct") and order:
        # VTP3: ставка в N* — как у перехода в N* (доля призов раунда без разлока), потолок — баланс
        from cache.price_cache import get_price
        w_n = nstar_tip_gwei(vt_value(st), max(tip_gas_p(x[0]) for x in order), float(get_price("WETH") or 0.0))
        t_n = vt_tip_wei(w_n, tip_min, base_wei, max(int(x[0]["gas"]) for x in order), bal, use)
        order = [(p_, max(int(t_), t_n) if k_ in ("tail", "mid") else t_, max(float(w_), w_n) if k_ in ("tail", "mid")
                  else w_, k_) for p_, t_, w_, k_ in order]
    order.sort(key=lambda x: -x[1])
    if st.get("left_lane") and order:
        # LEFT3 (13.11 cbBTC 15877): по убыванию ставки мелкие пачки (малый лимит газа → потолок баланса выше, 125 gwei)
        # вставали перед крупными ($4.0k/$3.0k по 72–79 gwei) — ложный страж мелкой убил бы ценные. Цепочка остатков —
        # по ЦЕННОСТИ пачки; ставка следующей ≤ предыдущей: раньше предыдущего nonce она не исполнится, лишнее — переплата
        order.sort(key=lambda x: -float(x[0].get("prize", 0.0) or 0.0))
        # SP3: места ≤ CAP — хвостом, мелкие первыми (Atlas берёт верх: ложный страж держит только себя и выше)
        order = ([x for x in order if not x[0].get("left_upper")]
                 + sorted([x for x in order if x[0].get("left_upper")], key=lambda x: float(x[0].get("prize", 0.0) or 0.0)))
        prev_t: int | None = None
        capped_o: list = []
        for p_, t_, w_, k_ in order:
            if prev_t is not None and int(t_) > prev_t:
                t_ = prev_t
            capped_o.append((p_, int(t_), w_, k_))
            prev_t = int(t_)
        order = capped_o
        order = left_reserve(order, float(st.get("prize", 0.0) or 0.0), bal, use, base_wei, tip_min, st, r)
    # VTW4 (09.11): средние — та же проверка слабой полосы, что у хвоста. 04:55 cbXRP 2384: мелкий раунд ушёл (VTQ) на
    # запасную 0xEdbd (0.0039 ETH), хвост и VTS2 отсеяны как слабые, а средние $1.5k встали по 1.4 gwei при «хочу» 57.9 —
    # при свободной главной 0.2 ETH. Теперь слабые средние снимаются → пустая полоса отвергается (VTQ) → следующая.
    weak_mids = [x for x in order if x[3] == "mid" and float(x[2]) > 0 and x[1] < weak_bar_gwei(float(x[2])) * 1e9]
    if weak_mids:
        _skip("vt_mid_weak")
        print(f"[V6] vt mid skip {st['asset']} round={r} — полоса {acct.address[:10]} bal={bal / 1e18:.5f} держит "
              f"tip {weak_mids[0][1] / 1e9:.2f} < планки {weak_bar_gwei(float(weak_mids[0][2])):.2f} gwei "
              f"(«хочу» {float(weak_mids[0][2]):.2f}): средние ({len(weak_mids)}) не ставлю")
        drop = {id(x[0]) for x in weak_mids}
        order = [x for x in order if not (x[3] == "mid" and id(x[0]) in drop)]
    core = [x for x in order if x[3] != "mid"]       # средние, прошедшие планку, остаются при слабом хвосте
    if core and float(core[0][2]) > 0 and core[0][1] < weak_bar_gwei(float(core[0][2])) * 1e9:
        _skip("vt_weak_lane")
        print(f"[V6] vt skip {st['asset']} round={r} — полоса {acct.address[:10]} bal={bal / 1e18:.5f} держит "
              f"tip {core[0][1] / 1e9:.2f} < планки {weak_bar_gwei(float(core[0][2])):.2f} gwei "
              f"(«хочу» {float(core[0][2]):.2f}): пустые посадки, пачку остатков не ставлю")
        order = [x for x in order if x[3] == "mid"]
    v2 = st.get("vt_vts2")
    if v2 and v2.get("calldata"):
        # VTS2: ПОСЛЕДНЕЙ по nonce — ложное условие держит только себя, хвост/пыль впереди не ждут её; ставка — своя
        # доля призов, потолок — баланс (невключённая tx газа не стоит, поэтому без проверки окупаемости пустой)
        from cache.price_cache import get_price
        w_s = value_tip_gwei(tip_prize(v2), tip_gas_p(v2), float(get_price("WETH") or 0.0),
                             float(getattr(config, "V6_VTS2_TIP_PCT", 0.35)),
                             float(getattr(config, "V6_VT_TIP_FLOOR_GWEI", 1.0)),
                             float(getattr(config, "V6_VTS2_TIP_GWEI", 300.0)))
        t_s = vt_tip_wei(w_s, tip_min, base_wei, int(v2["gas"]), bal, use)
        if (t_s > 0 and bool(getattr(config, "V6_VTS2_WEAK_SKIP", True))
                and t_s < weak_bar_gwei(w_s) * 1e9):
            # VTW3 (08.11 21:53–21:56): полоса 0xEdbd (0.0039 ETH) ставила VTS2 по 1.6–1.9 gwei при «хочу» 199–1153 —
            # заведомый проигрыш (чужие за metacall 225–282 gwei), а полосу держала весь раунд.
            # VTW4 (09.11): планка ≤ V6_VT_WEAK_ABS_GWEI — «хочу» 1733 (2385) не делает полосу 0.2 ETH со 106 gwei слабой
            _skip("vts2_weak_lane")
            print(f"[V6] vts2 skip {st['asset']} round={r} — полоса {acct.address[:10]} bal={bal / 1e18:.5f} держит "
                  f"tip {t_s / 1e9:.2f} < планки {weak_bar_gwei(w_s):.2f} gwei («хочу» {w_s:.2f}): полосу не занимаю")
            t_s = -1
        if t_s > 0:
            if bool(getattr(config, "V6_VTS2_HEAD", True)):
                # VTH (09.11 cbXRP 2398, провал Atlas: $14.8k вне Atlas): VTS2 стояла ПОСЛЕДНЕЙ (108.6 gwei, $18.7k) за
                # средними со стражем VTG2 (67.7 gwei, страж 0x7BAE взял idx 6 по 103) — n235 не включается никогда →
                # VTS2 и хвост за ней мертвы, ≈$9–13k. Ложное условие держит все следующие nonce → самое ценное —
                # ГОЛОВОЙ: VTS2 ложна (Atlas взял верх) → остальная цепочка тоже не ляжет (решение владельца: хвост в
                # обычных раундах теряем, провалы Atlas берём).
                order.insert(0, (v2, t_s, w_s, "vts2"))
            else:
                order.append((v2, t_s, w_s, "vts2"))
        elif t_s == 0:
            _skip("vts2_balance")
    if st.get("vt_nstar_direct") and order and chain_budget_on():
        order = _nstar_rank_budget(st, order, bal, use, base_wei, tip_min)   # CB: в N* — по бюджету полосы
    order = dsf_trim(order, base_wei, acct.address.lower(), st, r)       # DSF: суточный стоп — с худшим случаем
    if not order:
        _skip("vt_balance")
        # VTW4: сюда попадают и «всё отсеяно» (слабая планка / окупаемость), не только баланс — без ложного «не держит газ»
        print(f"[V6] vt skip {st['asset']} round={r} — на полосе {acct.address[:10]} bal={bal / 1e18:.5f} ETH ставить "
              f"нечего (баланс / слабая ставка / окупаемость; газ плана {gas_total})")
        st["vt_lane_reject"] = acct.address.lower()             # VTQ
        return "skip"
    # опорная ставка: продление/N* масштабируют всю цепочку от неё. VTH: VTS2 головой не продлевается заменой —
    # опора — первая не-VTS2 (как было, когда VTS2 стояла последней)
    ref_x = next((x for x in order if x[3] != "vts2"), order[0])
    tip = int(ref_x[1])
    want = float(ref_x[2])
    plans = [x[0] for x in order]
    cur = _bt.first_block_at(time.time())
    direct = bool(st.get("vt_nstar_direct"))
    if direct:                             # VTP3: повторный заход в N* — условие по блоку, не по разлоку
        ub = int(st["n_star"]) + int(getattr(config, "V6_VT_AFTER_NSTAR_BLOCKS", 10))
        preds = [_vt.pred_block(">=", int(st["n_star"])), _vt.pred_block("<=", ub)]
    else:
        ub = vt_ub(int(st["n_star"]), cur)
        first = int(getattr(config, "V6_VT_FIRST_WINDOW_BLOCKS", 0) or 0)
        if first > 0:
            # VTW5 (09.11): разлок ложился через 6–15 блоков после постановки (8/8 посадок 08–09.11); окно 65 блоков (13 с)
            # держало главную полосу ещё ~8 с — следующий раунд ждал или платил $2–3 за отмену (VTC2). Без разлока за
            # окно — park (VTP3) и заново к N*.
            ub = min(ub, cur + first)
        preds = [_vt.unlock_predicate(agg, thr), _vt.pred_block("<=", ub)]
    lane = acct.address.lower()
    entries: list = []
    late = False
    tm["pre"] = (time.perf_counter() - t_entry) * 1000
    for p, tip_i, _w, kind in order:
        if st.get("unlocked_at"):
            # VTE (cbXRP 2300): разлок уже виден — условие истинно сразу, tx пойдёт обычной в N+2 вхолостую ($2.90)
            late = True
            _skip("vt_after_unlock")
            print(f"[V6] vt late {st['asset']} round={r} — разлок Atlas уже виден "
                  f"(+{(time.time() - float(st['unlocked_at'])) * 1000:.0f} мс), пачку не ставлю: легла бы в N+2 "
                  f"(поставлено {len(entries)} из {len(plans)})")
            break
        t_n = time.perf_counter()
        nonce = _op_pool.allocate_nonce_for(acct)
        tm["nonce"] = tm.get("nonce", 0.0) + (time.perf_counter() - t_n) * 1000
        if nonce < 0:
            _skip("no_nonce")
            break
        e = {"nonce": nonce, "plan": p, "hs": [], "landed": False, "tip0": int(tip_i), "kind": kind, "ub": ub}
        if direct and nstar_no_guard():
            e["no_guard"] = True           # P1: заход в N* — без стражей долга и условия VTS2
        elif not entries and st.get("vt_chain_guard"):
            e["chain_guard"] = [st["vt_chain_guard"]]   # P4: один страж цепочки — у головы (мелкая цель средних)
        if config.SNIPER_DRY_RUN:
            _op_pool.reset_nonce_for(acct, nonce)
            print(f"[DRY_RUN] V6 VT {st['asset']} round={r} {p['pair']} nonce={nonce}")
            continue
        try:
            ok, res = _vt_sign_send(acct, e, preds, int(tip_i), base_wei, tm=tm)
            if not ok and _vt.classify(res) == "window":
                # VTW2 (прод 05.11 23:10:39–44, SOL/tBTC/cbDOGE): в пролив голова секвенсера отстаёт от часов —
                # cur+65 для него уже > 15 с. Окно вдвое короче (продление его догонит), повтор один раз.
                ub = min(ub, _bt.first_block_at(time.time()) + vt_window() // 2)
                preds = [preds[0], _vt.pred_block("<=", ub)]
                _skip("vt_window_retry")
                ok, res = _vt_sign_send(acct, e, preds, int(tip_i), base_wei)
            if not ok and _vt_nonce_resync(acct, nonce, res, f"{st['asset']} round={r}"):
                # NM: локальный счётчик отстал от цепи — повтор один раз со свежим nonce
                nonce = _op_pool.allocate_nonce_for(acct)
                if nonce < 0:
                    _skip("no_nonce")
                    break
                e["nonce"] = nonce
                ok, res = _vt_sign_send(acct, e, preds, int(tip_i), base_wei)
        except Exception as ex:
            ok, res = False, f"{type(ex).__name__}: {str(ex)[:100]}"
        if not ok:
            if not _vt_nonce_resync(acct, nonce, res, f"{st['asset']} round={r}"):
                _op_pool.reset_nonce_for(acct, nonce)
            _skip("vt_send")
            print(f"[V6] vt send error {st['asset']} round={r}: {res}")
            break
        e["hs"].append(res)
        e["ub"] = ub                       # VTW2 мог сузить окно
        entries.append(e)
        st["sent"].append((res, "vt", time.time()))
        with _lock:
            _vt_pending[res] = {"nonce": nonce, "ub": ub, "key": key, "lane": lane}
            _stats["sent"] += 1
            _stats["vt"] = _stats.get("vt", 0) + 1
    t_loop_end = time.perf_counter()
    if not entries:
        return "skip" if (late or config.SNIPER_DRY_RUN) else "fallback"
    chain_s = ", ".join(f"{e['kind']}{'·lite' if e['plan'].get('lite') else ''}:{e['tip0'] / 1e9:.1f}gw/{int(e['plan']['gas']) // 1000}k"
                        + (f"/${float(e['plan']['prize']):,.0f}" if "prize" in e["plan"] else "")
                        + (f"/gf${float(e['plan']['gross_floor_usd']):,.2f}" if "gross_floor_usd" in e["plan"] else "")
                        for e in entries)
    print(f"[V6] vt placed {st['asset']} round={r} agg={agg[:10]} secondary={secondary}→≥{thr} (latest={latest}) "
          f"N*={st['n_star']} ub={ub} (+{ub - cur} блоков) tip={tip / 1e9:.3f}gwei (хочу {want:.2f}) txs={len(entries)} "
          + (f"P4 страж у головы на {st['p4_guard_target'][0][:10]} " if entries[0].get("chain_guard") else "")
          + f"цепочка=[{chain_s}] "
          f"lane={acct.address[:10]} nonces={[e['nonce'] for e in entries]} gas={gas_total} bal={bal / 1e18:.5f} "
          f"prize≈${st.get('prize', 0):,.0f} left≈${vt_value(st):,.2f} "
          f"t=+{(time.time() - float(st.get('planned_at', time.time()))) * 1000:.0f}мс от плана hot={hot_src} "
          f"этапы: план→старт={float(st.get('t_build_ms', 0.0)):.0f} старт→вход={(t_entry - float(st.get('t_vt_call', t_entry))) * 1000:.0f} "
          f"подготовка={tm.get('pre', 0.0):.0f} nonce={tm.get('nonce', 0.0):.0f} подпись={tm.get('sign', 0.0):.0f} "
          f"send={tm.get('send', 0.0):.0f} после={(time.perf_counter() - t_loop_end) * 1000:.0f} "
          f"цикл={(t_loop_end - t_entry) * 1000:.0f} мс")
    # VTC: проверка баланса при продлении — по самой «тяжёлой» tx цепочки в пересчёте на опорную ставку
    g_eff = max([int(int(e["plan"]["gas"]) * int(e["tip0"]) / max(1, tip)) for e in entries if e["kind"] != "vts2"]
                or [int(entries[0]["plan"]["gas"])])     # VTS2 не продлевается заменой — проверку баланса не задаёт
    st["vt_tip_ref"] = tip
    ctx = {"agg": agg, "latest": thr, "tip": tip, "ub": ub, "gas_total": g_eff, "bal": bal, "use": use,
           "lane": lane, "t_placed": time.time(), "mode": "nstar" if direct else "unlock", "direct": direct}
    with _lock:
        _vt_active[lane] = {"st": st, "acct": acct, "entries": entries, "ctx": ctx}
    threading.Thread(target=_vt_watch, args=(st, acct, entries, ctx), daemon=True, name="v6_vt_watch").start()
    if safe_enabled() and not direct and any(e.get("kind") == "vts2" for e in entries):
        # SS: одиночки за VTS2 — отдельной нитью ПОСЛЕ ушедшей цепочки (её план и отправка их не ждут)
        threading.Thread(target=_vt_safe_append_safe, args=(st, acct, entries, ctx), daemon=True,
                         name="v6_vt_safe").start()
    return "sent"


def _vt_watch(st: dict, acct, entries: list, ctx: dict) -> None:
    """Цикл условной пачки до N*+запас: продление окна 15 с, переход на N* без разлока, откат nonce в конце."""
    try:
        _vt_cycle(st, acct, entries, ctx)
        _vt_finish(st, acct, entries, ctx)
    except Exception as e:
        print(f"[V6] vt watch error {st['asset']}: {type(e).__name__}: {str(e)[:120]}")
    finally:
        _vt_drop(acct, entries)
    if ctx.get("parked") and not st.get("left_lane"):     # LEFT: в N* без Atlas раунд берёт главная полоса
        try:
            _vt_nstar_reenter(st)
        except Exception as e:
            print(f"[V6] vt nstar reenter error {st['asset']}: {type(e).__name__}: {str(e)[:120]}")


def _vt_drop(acct, entries: list) -> None:
    """Полоса больше не держит эти tx: снять их из _vt_pending и держателя полосы (идемпотентно)."""
    with _lock:
        for e in entries:
            for h in e["hs"]:
                _vt_pending.pop(h, None)
        if _vt_active.get(acct.address.lower(), {}).get("entries") is entries:
            _vt_active.pop(acct.address.lower(), None)
    _vt_wake()                             # P3: полоса свободна — крупнейший ожидающий раунд


def _vts2_bump_tip(acct, e: dict, base_wei: int) -> int:
    """P1 (Н7): ставка замены живой VTS2 (×VT_REPLACE_BUMP от отправленной), если баланс полосы держит её на СВОЙ лимит
    (узел проверяет каждую tx отдельно); 0 — не держит."""
    bump = float(getattr(config, "VT_REPLACE_BUMP", 1.2))
    new_tip = int(int(e.get("tip_sent") or e.get("tip0") or 0) * bump) + 1
    try:
        bal = _lane_balance_wei(acct.address)
    except Exception:
        return 0
    use = float(getattr(config, "V6_VT_BALANCE_USE", 0.9))
    gas = int(e["plan"].get("gas", 0) or 0)
    return new_tip if vt_tip_wei(new_tip / 1e9, 0.0, base_wei, gas, bal, use) >= new_tip else 0


def _vt_filler(st: dict, acct, e: dict, ub: int, prize: float) -> bool:
    """P1 (Н1): nonce VTS2 в N*, чью ставку не поднять (VTS2 на потолке баланса, замена тяжёлой пачкой — ещё ниже):
    заменить пустой tx себе (21k газа, ставка ×bump) — голова цепочки больше не держит условие «разлок/долг цели»;
    цели VTS2 добирает _vt_nstar_full новыми nonce. Потолок цены — как у отмены (V6_VT_CANCEL_*)."""
    from cache.price_cache import get_price
    from services import validity_tx as _vt
    from web3 import Web3
    base = _base_wei()
    bump = float(getattr(config, "VT_REPLACE_BUMP", 1.2))
    tip = int(int(e.get("tip_sent") or e.get("tip0") or 0) * bump) + 1
    mf = max(int(int(e.get("max_fee") or 0) * bump) + 1, int(base * float(getattr(config, "VT_BASEFEE_MULT", 4.0))) + tip)
    eth = float(get_price("WETH") or 0.0)
    cost = 21_000 * (base + tip) / 1e18 * eth
    cap = max(float(getattr(config, "V6_VT_CANCEL_MAX_USD", 5.0)),
              float(getattr(config, "V6_VT_CANCEL_PRIZE_PCT", 0.005) or 0.0) * float(prize or 0.0))
    if eth > 0 and cost > cap:
        print(f"[V6] vt filler skip {st['asset']} round={st['round']} nonce={e['nonce']} — ≈${cost:.2f} > ${cap:.2f}")
        return False
    tx = {"to": acct.address, "value": 0, "data": b"", "gas": 21_000, "nonce": e["nonce"], "chainId": config.CHAIN_ID,
          "type": 2, "maxPriorityFeePerGas": tip, "maxFeePerGas": mf}
    try:
        raw = bytes(acct.sign_transaction(tx).raw_transaction)
        ok, res = _vt.send(raw, [_vt.pred_block("<=", int(ub))])
    except Exception as ex:
        ok, res = False, f"{type(ex).__name__}: {str(ex)[:100]}"
    if not ok:
        print(f"[V6] vt filler error {st['asset']} nonce={e['nonce']}: {res[:140]}")
        return False
    h = "0x" + Web3.keccak(primitive=raw).hex().removeprefix("0x")
    old = e["plan"]
    e.update(kind="filler", plan={"borrowers": [], "gas": 21_000, "prize": 0.0, "pair": old.get("pair", "")},
             tip_sent=tip, max_fee=mf, ub=int(ub), stale=False)
    e["hs"].append(h)
    with _lock:
        _vt_pending[h] = {"nonce": e["nonce"], "key": (st["asset"], int(st["round"])), "lane": acct.address.lower()}
    what = (f"одиночка за VTS2 в N* не нужна" if e.get("was_safe")
            else f"VTS2 ({old.get('n', '?')} целей) ставку не поднять")
    print(f"[V6] vt filler {st['asset']} round={st['round']} nonce={e['nonce']} — {what}: пустая tx "
          f"{tip / 1e9:.1f} gwei ≈${cost:.2f}, цели — пачкой N*")
    return True


def _resend(st: dict, acct, entries: list, preds: list, tip: int, why: str, replace: bool = False,
            ub: int | None = None, nstar: bool = False) -> int:
    """Повторная постановка (тот же nonce) всех не легших. Возврат — сколько принято.
    replace — замена живой tx (ставка и maxFee выше); иначе — после истечения (та же ставка принимается).
    nstar (P1) — переход в N*: стражи снимаются (e["no_guard"]), VTS2 — заменой ×bump или пустой tx (_vt_filler)."""
    from services import base_time as _bt
    from services import validity_tx as _vt
    base_wei = _base_wei()
    n_ok = 0
    ref = int(st.get("vt_tip_ref") or 0)
    fix_head = nstar_no_guard()
    cur = _bt.first_block_at(time.time()) if fix_head else 0
    for e in entries:
        if e["landed"]:
            continue
        if nstar and fix_head:
            e["no_guard"] = True
        if e.get("kind") == "filler":     # пустая tx на nonce VTS2: условие только «≤ ub» — ложится сразу, не трогаем
            continue
        if e.get("kind") == "safe":
            # SS: одиночка за VTS2 — всегда со своими условиями (no_guard не бывает), ставка своя (не опорная цепочки)
            if nstar:
                # N* (разлока нет): одиночка держала бы новые nonce VTN за собой, если её условие ложно → пустая tx
                e["was_safe"] = True
                if _vt_filler(st, acct, e, int(ub or 0) or int(st["n_star"]) + 10, float(st.get("prize") or 0)):
                    n_ok += 1
                continue
            e.pop("no_guard", None)
            t_s = int(e["tip0"])
            if replace:
                t_s = int(int(e.get("tip_sent") or e["tip0"]) * float(getattr(config, "VT_REPLACE_BUMP", 1.2))) + 1
                if t_s > float(getattr(config, "V6_VT_SAFE_TIP_MAX_GWEI", 20.0)) * 1e9:
                    continue              # заменой не продлеваем выше потолка — истечёт своим окном (последний nonce)
            try:
                ok, res = _vt_sign_send(acct, e, preds, t_s, base_wei, replace=replace)
            except Exception as ex:
                ok, res = False, f"{type(ex).__name__}: {str(ex)[:100]}"
            if ok:
                n_ok += 1
                e["hs"].append(res)
                if ub is not None:
                    e["ub"] = int(ub)
                st["sent"].append((res, "vt", time.time()))
                with _lock:
                    _vt_pending[res] = {"nonce": e["nonce"], "key": (st["asset"], int(st["round"])),
                                        "lane": acct.address.lower()}
                    st.setdefault("safe_hashes", set()).add(res.lower())
            continue
        if e.get("kind") == "vts2":
            rep = replace and not (fix_head and e.get("ub") is not None and cur > int(e["ub"]) + 1)
            t_v = int(e["tip0"])
            if rep:
                if not fix_head:          # как до 10.11: живая VTS2 — не трогаем (ставку не поднять)
                    continue
                t_v = _vts2_bump_tip(acct, e, base_wei)
                if t_v <= 0:
                    # Н7: VTS2-голова не продлевается → дыра в nonce. В N* — пустая tx на её nonce; до N* — переставить
                    # после истечения её окна (_vt_cycle, e["stale"])
                    if nstar and e.get("kind") == "vts2" and _vt_filler(st, acct, e, int(ub or 0) or
                                                                      int(st["n_star"]) + 10, float(st.get("prize") or 0)):
                        n_ok += 1
                    else:
                        e["stale"] = True
                    continue
            ok, res = False, ""
            try:
                ok, res = _vt_sign_send(acct, e, preds, t_v, base_wei, replace=rep)   # + своё условие на долг
            except Exception as ex:
                ok, res = False, f"{type(ex).__name__}: {str(ex)[:100]}"
            if ok:
                n_ok += 1
                e["hs"].append(res)
                e["stale"] = False
                if ub is not None:
                    e["ub"] = int(ub)
                st["sent"].append((res, "vt", time.time()))
                with _lock:
                    _vt_pending[res] = {"nonce": e["nonce"], "key": (st["asset"], int(st["round"])),
                                        "lane": acct.address.lower()}
            elif fix_head:
                e["stale"] = True
            continue
        # VTC: у tx цепочки своя ставка — масштаб от опорной (продление ×bump, N*) сохраняет порядок по убыванию
        t_e = int(int(e["tip0"]) * tip / ref) if ref and e.get("tip0") else int(tip)
        ok, res = False, ""
        for attempt in range(6):          # истёкшая ещё не выкинута секвенсером → underpriced/known: подождать блок
            try:
                ok, res = _vt_sign_send(acct, e, preds, t_e, base_wei, replace=replace)
            except Exception as ex:
                ok, res = False, f"{type(ex).__name__}: {str(ex)[:100]}"
            if ok or _vt.classify(res) not in ("underpriced", "known") or attempt == 5:
                break
            time.sleep(0.2)
        if ok:
            n_ok += 1
            e["hs"].append(res)
            if ub is not None:
                e["ub"] = int(ub)
            st["sent"].append((res, "vt", time.time()))
            with _lock:
                _vt_pending[res] = {"nonce": e["nonce"], "key": (st["asset"], int(st["round"])),
                                    "lane": acct.address.lower()}
            continue
        # отказ: легла ли уже? — по счётчику цепи, не по тексту (коды секвенсера «not yet stable»)
        n = _vt.chain_nonce(acct.address)
        if n is not None and e["nonce"] < n:
            e["landed"] = True
        else:
            print(f"[V6] vt {why} error {st['asset']} nonce={e['nonce']}: {res[:140]}")
    return n_ok


def _vt_cycle(st: dict, acct, entries: list, ctx: dict) -> None:
    from services import base_time as _bt
    from services import validity_tx as _vt
    n_star = int(st["n_star"])
    final = n_star + int(getattr(config, "V6_VT_AFTER_NSTAR_BLOCKS", 10))
    lead = int(getattr(config, "V6_VT_NSTAR_LEAD_BLOCKS", 10))
    nstar_on = bool(getattr(config, "V6_VT_NSTAR", True))
    renew_lead = int(getattr(config, "VT_RENEW_LEAD_BLOCKS", 5))
    bump = float(getattr(config, "VT_REPLACE_BUMP", 1.2))
    tip_cap = int(int(ctx["tip"]) * float(getattr(config, "VT_RENEW_MAX_MULT", 3.0)))
    mode, ub, tip = str(ctx.get("mode") or "unlock"), int(ctx["ub"]), int(ctx["tip"])
    pre_blocked = False                    # ставку дальше не поднять — продление после истечения
    if mode == "nstar" and ctx.get("direct"):
        try:                               # VTP3: повторный заход в N* — крупные цели сразу
            _vt_nstar_full(st, acct, entries, ctx, n_star, final)
        except Exception as ex:
            print(f"[V6] vt nstar_full error {st['asset']}: {type(ex).__name__}: {str(ex)[:120]}")
    # VTP3 (08.11): разлока нет за V6_VT_UNLOCK_WAIT_SEC после постановки и до N* далеко — полосу отдаём (продление
    # стоп, ждём окно ub), за V6_VT_NSTAR_LEAD_BLOCKS до N* пачка ставится заново на свободную полосу (_vt_nstar_reenter).
    park_sec = float(getattr(config, "V6_VT_UNLOCK_WAIT_SEC", 0.0) or 0.0)
    park_min = int(getattr(config, "V6_VT_PARK_MIN_BLOCKS", 30) or 0)
    # VTR2 (08.11 пролив 21:55–21:57): после разлока условная пачка продлевалась до N*+10 (≈30 с) — полоса занята,
    # 17 раундов получили vt_busy (WETH 12517: пачка 0xd9d8 по 8 gwei взяла $15k в N*). После разлока условие
    # истинно: что могло лечь — легло в блоке разлока; стоять остаётся только VTS2 с ложным условием на долг.
    # Продление прекращаем; _vt_finish ждёт истечения последнего окна (ub), а не N*+10.
    rel_sec = float(getattr(config, "V6_VT_RELEASE_AFTER_UNLOCK_SEC", 1.0) or 0.0)
    ctx["ub_last"] = ub
    while True:
        ctx["ub_last"] = ub
        if all(e["landed"] for e in entries):
            return
        if ctx.get("cancel_sent"):         # VTC2/VTQ2: полосу забрала отмена — не продлевать (замена перебила бы её)
            print(f"[V6] vt yield {st['asset']} round={st['round']} — полоса {acct.address[:10]} отдана раунду дороже")
            return
        if ctx.get("cancel_requested"):    # VTC3: отмена решается — продление на паузе (не дать замене её перебить)
            t_p = ctx.setdefault("pause_t0", time.time())
            if time.time() - t_p < 5.0:   # отмена решается ≤ ~2 с; дольше — считаем отданной (как было)
                time.sleep(0.05)
                continue
            print(f"[V6] vt yield {st['asset']} round={st['round']} — полоса {acct.address[:10]} отдана раунду дороже")
            return
        if rel_sec > 0 and st.get("unlocked_at") and time.time() - float(st["unlocked_at"]) >= rel_sec:
            ctx["released"] = True
            print(f"[V6] vt release {st['asset']} round={st['round']} — разлок +{rel_sec:g} с, продление стоп; "
                  f"полоса {acct.address[:10]} свободна после ub={ub}")
            return
        cur = _bt.first_block_at(time.time())
        if rel_sec > 0 and st.get("unlocked_at"):
            # VTU (09.11 cbZEC 5983): разлок виден, release через rel_sec — не продлевать в этот промежуток (продление
            # за <1 с после разлока растянуло ub на +65 блоков: полоса держалась ≈13 с вместо ≤5). Окно истекло
            # раньше release — держать нечего.
            if cur > ub + 1:
                ctx["released"] = True
                print(f"[V6] vt release {st['asset']} round={st['round']} — разлок, окно ub={ub} истекло; полоса "
                      f"{acct.address[:10]} свободна")
                return
            time.sleep(0.05)
            continue
        unlock_preds = [_vt.unlock_predicate(ctx["agg"], ctx["latest"])]
        stale = [e for e in entries if e.get("stale") and not e["landed"] and cur > int(e.get("ub") or 0) + 1]
        if stale:
            # P1 (Н7): VTS2-голова не продлилась заменой — её окно истекло, ставим заново (после истечения — любая ставка)
            if mode == "nstar":
                _resend(st, acct, stale, [_vt.pred_block(">=", n_star), _vt.pred_block("<=", final)], tip, "stale",
                        ub=final, nstar=True)
            else:
                _resend(st, acct, stale, unlock_preds + [_vt.pred_block("<=", ub)], tip, "stale", ub=ub)
            for e in stale:
                if e.get("stale") and cur > int(e.get("ub") or 0) + 3:
                    e["stale"] = False     # не принялась и после истечения — не долбим каждые 0.2 с
                    print(f"[V6] vt stale {st['asset']} round={st['round']} nonce={e['nonce']} — переставить не вышло")
        short_exp =(int(getattr(config, "V6_VT_FIRST_WINDOW_BLOCKS", 0) or 0) > 0 and not ctx.get("direct")
                     and ub - renew_lead <= cur)  # VTW5: короткое первое окно кончается — park, а не продление ×1.2
        if (mode == "unlock" and park_sec > 0 and nstar_on and not st["unlocked_at"]
                and (time.time() - float(ctx.get("t_placed") or time.time()) >= park_sec or short_exp)
                and cur < n_star - lead - park_min):
            ctx["parked"] = True
            print(f"[V6] vt park {st['asset']} round={st['round']} — разлока нет {park_sec:g} с, до N* {n_star - cur} "
                  f"блоков: полоса {acct.address[:10]} свободна после ub={ub}, в N* — заново")
            return
        if mode == "unlock" and nstar_on and cur >= n_star - lead and not st["unlocked_at"]:
            # разлока Atlas нет за ~2 с до N*: цена применится по cutoff в N* — пачка головой N* по ставке хвоста
            from cache.price_cache import get_price
            want = nstar_tip_gwei(vt_value(st), ctx["gas_total"], float(get_price("WETH") or 0.0))
            capped = vt_tip_wei(max(want, tip / 1e9 * bump),
                                float(getattr(config, "V6_VT_TIP_MIN_GWEI", 0.1)), _base_wei(),
                                ctx["gas_total"], ctx["bal"], ctx["use"])
            if capped > tip:
                tip = capped
                ub = final
                mode = "nstar"
                st["vt_mode"] = "nstar"
                _resend(st, acct, entries, [_vt.pred_block(">=", n_star), _vt.pred_block("<=", final)], tip, "nstar",
                        replace=cur <= ub, ub=final, nstar=True)
                print(f"[V6] vt nstar {st['asset']} round={st['round']} разлока нет — пачка в N*={n_star} "
                      f"tip={tip / 1e9:.3f}gwei (хвост {want:.3f}) ub={final}")
                try:
                    _vt_nstar_full(st, acct, entries, ctx, n_star, final)
                except Exception as ex:
                    print(f"[V6] vt nstar_full error {st['asset']}: {type(ex).__name__}: {str(ex)[:120]}")
            else:
                mode = "unlock_only"       # ставку не поднять (баланс) — остаёмся на условии разлока
        elif mode != "nstar" and ub < final and not pre_blocked and ub - renew_lead <= cur <= ub:
            # VTR: продление ДО истечения — замена тем же nonce, ставка ×bump (без слепого окна)
            new_tip = int(tip * bump) + 1
            ok_tip = new_tip <= tip_cap and vt_tip_wei(new_tip / 1e9, 0.0, _base_wei(), ctx["gas_total"],
                                                        ctx["bal"], ctx["use"]) >= new_tip
            if ok_tip:
                new_ub = min(final, cur + vt_window())
                if _resend(st, acct, entries, unlock_preds + [_vt.pred_block("<=", new_ub)], new_tip, "renew",
                           replace=True, ub=new_ub):
                    tip, ub = new_tip, new_ub
                else:
                    pre_blocked = True
            else:
                pre_blocked = True
        elif cur > ub + 1:
            if mode == "nstar" or ub >= final:
                return
            ub = min(final, cur + vt_window())   # окно 15 с истекло — та же пачка, тот же nonce, новое окно
            tip = int(ctx["tip"])                # после истечения принимается любая ставка — назад к исходной
            pre_blocked = False
            _resend(st, acct, entries, unlock_preds + [_vt.pred_block("<=", ub)], tip, "renew", ub=ub)
        time.sleep(0.2)


def _vt_nstar_full(st: dict, acct, entries: list, ctx: dict, n_star: int, final: int) -> None:
    """VTN (08.11 WETH 12517): раунд без разлока Atlas — цена в N* по cutoff, Atlas нет → фильтр «остатки < $100»
    бессмыслен. В N* пачка 0xd9d8 по 8.2 gwei взяла ≈$15k целей ≥ $100, которых в нашей цепочке не было.
    Крупные цели раунда (кроме уже стоящих в цепочке) — пачками по V6_VT_NSTAR_CHUNK с условием block ∈ [N*, final].
    VTS2 (последний nonce, условие на долг цели №2) в N* без Atlas не нужна и держала бы новые nonce за собой —
    её nonce заменяется первой такой пачкой (ставка ≥ ×VT_REPLACE_BUMP); остальные — новыми nonce за ней."""
    from cache import operator_pool as _op_pool
    from cache.price_cache import get_price
    from services import validity_tx as _vt
    n_max = int(getattr(config, "V6_VT_NSTAR_MAX_ITEMS", 0) or 0)
    cands = st.get("cands") or []
    if n_max <= 0 or not cands or not st.get("vt_build"):
        return
    syms, mult, deadline = st["vt_build"]
    # P1 (ревью 10.11, Н1): VTS2 в N* — обычный участник цепочки без условия (заход direct / переход в N* уже сняли
    # стражи), её не заменяем: замена требовала ставку ×1.2 сверх потолка баланса, а пачка-замена тяжелее → невозможна.
    # Добавляем новыми nonce только цели вне цепочки; бюджет каждой пачки — баланс × use на её лимит.
    no_guard = nstar_no_guard()
    vts2_e = None if no_guard else next((e for e in entries if e.get("kind") == "vts2" and not e["landed"]), None)
    have = set()
    for e in entries:
        if e is not vts2_e:
            have.update(e["plan"].get("borrowers") or [])
    top = sorted((c for c in cands if c[0] not in have), key=lambda c: -float(c[4] or 0.0))[:n_max]
    if not top:
        return
    ch = max(1, int(getattr(config, "V6_VT_NSTAR_CHUNK", 8) or 8))
    plans = []
    cap_used = st.get("vt_cap") if chain_route_cap() else None    # P2: остаток ёмкости роутера после цепочки
    for i in range(0, len(top), ch):
        chunk = top[i:i + ch]
        prize = {c[0]: float(c[4] or 0.0) for c in chunk}
        for p in _build_plans(st["asset"], st["round"], select(chunk, 0, len(chunk)), syms, mult, deadline,
                              **({"cap_used": cap_used} if cap_used is not None else {})):
            p["prize"] = sum(prize.get(b, 0.0) for b in p.get("borrowers") or []) * p.get("cap_frac", 1.0)
            plans.append(p)
    # NFX (09.11, WETH 12691 08:00: ушла пачка на цель $0 — ложная цель после рестарта): порог приза пачки.
    min_usd = float(getattr(config, "V6_VT_NSTAR_MIN_USD", getattr(config, "V6_VT_MIN_PRIZE_USD", 25.0)) or 0.0)
    small = [p for p in plans if float(p["prize"]) < min_usd]
    plans = [p for p in plans if float(p["prize"]) >= min_usd]
    if small:
        _skip("vt_nstar_full_small")
    if not plans:
        if small:
            print(f"[V6] vt nstar_full {st['asset']} round={st['round']} — пачки ${max(float(p['prize']) for p in small):,.0f}"
                  f" < ${min_usd:,.0f}: не ставлю")
        return
    plans.sort(key=lambda p: -float(p["prize"]))
    eth = float(get_price("WETH") or 0.0)
    base_wei = _base_wei()
    try:
        bal = _lane_balance_wei(acct.address)
    except Exception:
        bal = int(ctx.get("bal") or 0)
    use = float(ctx.get("use") or 0.9)
    mult = float(getattr(config, "VT_BASEFEE_MULT", 4.0))
    # NFX: узел держит Σ лимит × maxFee всех стоящих tx полосы — баланс под новые пачки = остаток после цепочки
    # (VTS2, которую заменяем, не в счёт). Было: каждая пачка считала весь баланс — крупнейшую мог отвергнуть узел.
    cb = chain_budget_on() and no_guard
    prize_cb = {c[0]: float(c[4] or 0.0) for c in cands}
    cb_spent = sum(cb_spend_wei(e["plan"], int(e.get("tip_sent") or e.get("tip0") or 0), base_wei,
                                winnable_usd(e["plan"], int(e.get("tip_sent") or e.get("tip0") or 0), prize_cb, eth) > 0)
                   for e in entries if not e.get("landed") and e.get("kind") != "filler") if cb else 0
    committed = 0 if no_guard else sum(
        int(e["plan"].get("gas", 0)) * int(e.get("max_fee") or (int(base_wei * mult) + int(e.get("tip0") or 0)))
        for e in entries if not e.get("landed") and e is not vts2_e)
    tip_min = float(getattr(config, "V6_VT_TIP_MIN_GWEI", 0.1))
    bump = float(getattr(config, "VT_REPLACE_BUMP", 1.2))
    preds = [_vt.pred_block(">=", n_star), _vt.pred_block("<=", final)]
    key = (st["asset"], int(st["round"]))
    lane = acct.address.lower()
    done = []
    for i_p, p in enumerate(plans):
        want = nstar_tip_gwei(float(p["prize"]), tip_gas_p(p), eth)
        replace_e = vts2_e if (vts2_e is not None and not done) else None
        if replace_e is not None:
            want = max(want, int(replace_e.get("tip0") or 0) * bump / 1e9 + 1e-9)
        free = max(0, int(int(bal) * use) - committed)
        if cb:
            # CB: остаток баланса после ожидаемых трат стоящей цепочки и уже добавленных пачек
            t = vt_tip_wei(want, tip_min, base_wei, int(p["gas"]), max(0, int(int(bal) * use) - cb_spent), 1.0)
        elif no_guard:
            # P1: секвенсер проверяет баланс каждой условной tx отдельно (проба 06.11: 3 × 0.6 баланса легли подряд)
            t = vt_tip_wei(want, tip_min, base_wei, int(p["gas"]), int(bal), use)
        else:
            # доля свободного баланса — по призу среди ещё не поставленных пачек (иначе первая забирает всё)
            rest = sum(float(x["prize"]) for x in plans[i_p:]) or 1.0
            t = vt_tip_wei(want, tip_min, base_wei, int(p["gas"]), int(free * float(p["prize"]) / rest), 1.0)
        if t > 0:
            ok_pb, cost = vt_payback(float(p["prize"]), eff_gas(p), t, base_wei, eth, int(p.get("lite_exp", 0) or 0))
            if not ok_pb:
                _skip("vt_nstar_full_payback")
                print(f"[V6] vt nstar_full {st['asset']} round={st['round']} — пачка ${float(p['prize']):,.0f} не окупает "
                      f"газ взятой tx ≈${cost:,.2f} при {t / 1e9:.2f} gwei — пропуск")
                continue
        if not no_guard and (replace_e is None or not bool(getattr(config, "V6_VTS2_HEAD", True))):
            guard_pred(p, cands)           # NFX: цель взяли раньше нас в N* — tx не включается, газ 0
        # VTH: замена VTS2 = ГОЛОВА цепочки — без стража: его ложь держала бы все nonce за ней (пустая — GF ≈90k газа)
        if t <= 0 or (replace_e is not None and t < int(int(replace_e.get("tip0") or 0) * bump) + 1):
            _skip("vt_nstar_full_balance")
            print(f"[V6] vt nstar_full {st['asset']} round={st['round']} — баланс {bal / 1e18:.5f} не держит "
                  f"{'замену VTS2' if replace_e is not None else 'пачку'} ${float(p['prize']):,.0f} "
                  f"(свободно {free / 1e18:.5f} после цепочки) — стоп")
            break
        if replace_e is not None:
            e = replace_e
            old_plan = e["plan"]
            e["plan"] = p                     # без extra_preds: условие на долг цели №2 в N* не нужно
            try:
                ok, res = _vt_sign_send(acct, e, preds, t, base_wei, replace=True)
            except Exception as ex:
                ok, res = False, f"{type(ex).__name__}: {str(ex)[:100]}"
            if not ok:
                e["plan"] = old_plan
                print(f"[V6] vt nstar_full {st['asset']} round={st['round']} замена VTS2 nonce={e['nonce']}: {res[:140]}"
                      f" — новые nonce за ней не ставлю")
                break
            e["kind"], e["tip0"] = "nstar_full", int(t)
            committed += int(p["gas"]) * int(e.get("max_fee") or 0)
        else:
            nonce = _op_pool.allocate_nonce_for(acct)
            if nonce < 0:
                _skip("no_nonce")
                break
            e = {"nonce": nonce, "plan": p, "hs": [], "landed": False, "tip0": int(t), "kind": "nstar_full",
                 "ub": int(final), "no_guard": no_guard}
            try:
                ok, res = _vt_sign_send(acct, e, preds, t, base_wei)
            except Exception as ex:
                ok, res = False, f"{type(ex).__name__}: {str(ex)[:100]}"
            if not ok:
                if not _vt_nonce_resync(acct, nonce, res, f"nstar_full {st['asset']} round={st['round']}"):
                    _op_pool.reset_nonce_for(acct, nonce)
                print(f"[V6] vt nstar_full {st['asset']} round={st['round']} send error: {res[:140]}")
                break
            entries.append(e)
            committed += int(p["gas"]) * int(e.get("max_fee") or 0)
            if cb:
                cb_spent += cb_spend_wei(p, int(t), base_wei, winnable_usd(p, int(t), prize_cb, eth) > 0)
        e["hs"].append(res)
        st["sent"].append((res, "vt", time.time()))
        with _lock:
            _vt_pending[res] = {"nonce": e["nonce"], "key": key, "lane": lane}
            _stats["sent"] += 1
            _stats["vt"] = _stats.get("vt", 0) + 1
        done.append(f"{'↺' if replace_e is not None else '+'}n{e['nonce']}:{p['n']}×${float(p['prize']):,.0f}"
                    f"/{t / 1e9:.1f}gw")
    if done:
        print(f"[V6] vt nstar_full {st['asset']} round={st['round']} N*={n_star} крупные цели: [{', '.join(done)}] "
              f"lane={acct.address[:10]} bal={bal / 1e18:.5f}")


def _vt_fast_cancel(st: dict, acct, entries: list, ctx: dict) -> bool:
    """P3.6: отмена своей мёртвой цепочки ради ожидающего раунда (крупнейшего). True — отмена ушла."""
    with _lock:
        k = _vt_wait_top()
        w = _vt_waiting.get(k) if k is not None else None
        if w is None or ctx.get("cancel_requested") or ctx.get("settling"):
            return False
        ctx["cancel_requested"] = True
        ctx["cancel_busy"] = True
    box = [0]
    pick = {"st": st, "acct": acct, "entries": entries, "ctx": ctx}
    try:
        _vt_cancel_send(w["st"], pick, float(w["prize"]), box, wait=False)
    finally:
        with _lock:
            ctx["cancel_busy"] = False
        if box[0] == 0:
            with _lock:
                ctx["cancel_requested"] = False
                ctx["cancel_sent"] = False
    if box[0]:
        print(f"[V6] vt fast cancel {st['asset']} round={st['round']} — после разлока цепочка стоит (ложная голова), "
              f"полоса {acct.address[:10]} для {w['st']['asset']} round={w['st']['round']}")
    return box[0] > 0


def _vt_safe_settle(st: dict, e: dict, url: str) -> None:
    """SS: итог легшего nonce одиночки (взяли / пустая / откат / пустая tx отмены или N*) — по квитанции: газ и профит
    в свой суточный счёт, строка `v6_vt_safe` в batch_results, TG при взятии или откате."""
    from cache.price_cache import get_price
    from web3 import Web3
    rc = None
    for _ in range(4):                     # реплика может ещё не знать квитанцию свежего блока
        for h in reversed(e["hs"]):
            try:
                rc = _rpc(url, "eth_getTransactionReceipt", [h])
            except Exception:
                rc = None
            if rc:
                break
        if rc:
            break
        time.sleep(1.0)
    if not rc:
        print(f"[V6] vt safe result {st['asset']} round={st['round']} nonce={e['nonce']} — квитанции нет, не учтено")
        return
    eth = float(get_price("WETH") or 0.0)
    gas_used = int(rc.get("gasUsed", "0x0"), 16)
    gas_usd = (gas_used * int(rc.get("effectiveGasPrice", "0x0"), 16)
               + int(rc.get("l1Fee", "0x0") or "0x0", 16)) / 1e18 * eth
    t_liq = "0x" + Web3.keccak(text=_T_LIQ).hex().removeprefix("0x")
    ur = int(e["plan"].get("usd_raw") or 0)
    n_liq, profit_usd = 0, 0.0
    for lg in rc.get("logs") or []:
        if (str(lg.get("address", "")).lower() in {a.lower() for a in our_contracts()} and lg.get("topics")
                and lg["topics"][0].lower() == t_liq):
            data = bytes.fromhex(lg["data"][2:])
            if len(data) >= 160:
                n_liq += int.from_bytes(data[32:64], "big")
                if ur > 0:
                    profit_usd += int.from_bytes(data[128:160], "big") / ur
    status = str(rc.get("status", ""))
    what = ("взяли" if n_liq else "откат" if status == "0x0"
            else "пустая tx (отмена/N*)" if gas_used <= 21_000 else "пусто (цель взята)")
    vt_safe_add(gas_usd, profit_usd)
    h = rc.get("transactionHash", "")
    blk, idx = int(rc.get("blockNumber", "0x0"), 16), int(rc.get("transactionIndex", "0x0"), 16)
    d = vt_day()
    print(f"[V6] vt safe result {st['asset']} round={st['round']} nonce={e['nonce']} {what} ликвидаций={n_liq} "
          f"профит ${profit_usd:,.2f} газ ${gas_usd:,.2f} блок {blk} idx {idx} | сутки одиночек: газ "
          f"${d['safe_gas']:,.2f} профит ${d['safe_profit']:,.2f} убыток ${d['safe_loss']:,.2f}")
    try:
        import db.database as db
        db.insert_batch_result({"protocol": "morpho", "path": "v6_vt_safe", "asset": st.get("asset"),
                                "round_id": st.get("round"), "ok": bool(n_liq), "n_liq": n_liq,
                                "profit_usd": profit_usd, "gas_usd": gas_usd, "tx_hash": h, "block": blk,
                                "tx_index": idx, "tip_gwei": int(e.get("tip_sent") or e.get("tip0") or 0) / 1e9,
                                "note": ("LITE; " if e["plan"].get("lite") else "") + f"SS {what}"})
    except Exception as ex:
        print(f"[V6] batch_results error safe {st.get('asset')}: {type(ex).__name__}: {str(ex)[:120]}")
    from tg import notifier
    if n_liq:
        from services import owner_sweep_trigger
        owner_sweep_trigger.kick(f"V6 safe {st['asset']} {st['round']} ${profit_usd:,.2f}")
        notifier.send_direct(f"✅ <b>[MORPHO] Ликвидация исполнена</b>\n\nПуть: путь 6 · одиночка за VTS2 (провал Atlas)\n"
                             f"{st['asset']} раунд {st['round']}: ликвидаций {n_liq}, профит ≈${profit_usd:,.2f}, "
                             f"газ ${gas_usd:,.2f}\nМесто: блок {blk} idx {idx}\nTx: basescan.org/tx/{h}")
    elif status == "0x0":
        notifier.send_direct(f"⚠️ <b>[MORPHO] Одиночка за VTS2 — откат</b>\n\n{st['asset']} раунд {st['round']}: "
                             f"газ ${gas_usd:,.2f} (сутки: убыток одиночек ${d['safe_loss']:,.2f} из "
                             f"${float(getattr(config, 'V6_VT_SAFE_DAILY_LOSS_USD', 30.0)):,.0f})\nTx: basescan.org/tx/{h}")
    if not safe_budget_ok():
        print(f"[V6] vt safe budget: убыток одиночек ${d['safe_loss']:,.2f} ≥ "
              f"${float(getattr(config, 'V6_VT_SAFE_DAILY_LOSS_USD', 30.0)):,.0f} — одиночки стоп до 00:00 UTC")


def _vt_finish(st: dict, acct, entries: list, ctx: dict) -> None:
    """После N*+запас: судьба nonce — по счётчику цепи (сбой RPC ≠ «не легла»); квитанции — только для строки."""
    from cache import operator_pool as _op_pool
    from services import base_time as _bt
    from services import validity_tx as _vt
    url = config.RPC_PUBLICNODE or config.RPC_NATIVE
    final = int(st["n_star"]) + int(getattr(config, "V6_VT_AFTER_NSTAR_BLOCKS", 10))
    if (ctx.get("released") or ctx.get("parked")) and ctx.get("ub_last"):
        final = min(final, int(ctx["ub_last"]))   # VTR2/VTP3: пачка не продлевалась — ждём только её окно
    # VTC2 (08.11): все nonce уже израсходованы (легли в блоке разлока / сняты заменой) — полоса свободна сразу,
    # а не по истечении окна (≈13 с). Счётчик цепи — тот же арбитр, что settle ниже.
    if bool(getattr(config, "V6_VT_FINISH_POLL", True)) and entries and (
            ctx.get("released") or ctx.get("parked") or ctx.get("cancel_requested")):
        top = max(e["nonce"] for e in entries)
        step = float(getattr(config, "V6_VT_FINISH_POLL_SEC", 0.3))
        t_end = _bt.t(final) + 1.5
        fast = (bool(getattr(config, "V6_VT_FAST_CANCEL", True)) and ctx.get("released")
                and float(st.get("unlocked_at") or 0.0) > 0
                and not st.get("left_lane"))   # LEFT: ожидающие раунды — главной полосы, отмена на LEFT им не поможет
        n_seen, t_seen = None, 0.0
        low, kicked = min(e["nonce"] for e in entries), False
        while time.time() < t_end:
            n = _vt.chain_nonce(acct.address)
            if not kicked and n is not None and n > low and not ctx.get("cancel_sent"):
                kicked = True              # SWF: первая tx цепочки легла — SWEEP сразу (≈0.3 с), не ждать vt result
                try:
                    from services import owner_sweep_trigger
                    owner_sweep_trigger.kick(f"V6 nonce {st['asset']} {st['round']}")
                except Exception:          # noqa: BLE001
                    pass
            if (fast and n is not None and n <= top and not ctx.get("cancel_requested")
                    and time.time() >= float(st["unlocked_at"]) + 2.5):
                # P3.6 (ревью 10.11, Н4): после разлока счётчик цепи стоит ≥ 1 с — остаток цепочки мёртв (ложный страж);
                # есть ожидающий раунд — снимаем сразу, а не держим полосу до ub (≈7–8 с после постановки)
                if n != n_seen:
                    n_seen, t_seen = n, time.time()
                elif time.time() - t_seen >= 1.0 and _vt_fast_cancel(st, acct, entries, ctx):
                    fast = False
            if n is not None and n > top:
                print(f"[V6] vt free {st['asset']} round={st['round']} — nonce до {top} израсходованы (цепь {n}), "
                      f"полоса {acct.address[:10]} свободна за {max(0.0, t_end - time.time()):.1f} с до окна")
                # VTCF (09.11 ревью): полоса свободна СЕЙЧАС — все nonce израсходованы, откатывать нечего. Было: снятие из
                # _vt_pending только после settle + квитанций (несколько RPC) → отмена ждала 1.5 с и сдавалась (vt_busy)
                _vt_drop(acct, entries)
                final = 0
                break
            time.sleep(step)
    time.sleep(max(0.0, _bt.t(final) + 1.5 - time.time()) if final else 0.0)
    for _ in range(20):                    # секвенсер выкидывает условную tx, когда блок ub закоммичен
        if not final:                      # VTC2: всё израсходовано — ждать окна не нужно
            break
        try:
            head = int(_rpc(url, "eth_blockNumber", []) or "0x0", 16)
        except Exception:
            head = 0
        if head > final:
            break
        time.sleep(1.0)
    else:
        print(f"[V6] vt watch {st['asset']} round={st['round']} — голова не прошла {final}, nonce не трогаю")
        return
    nonces = [e["nonce"] for e in entries]
    # NS (пролив 10.11 15:42:05–06): с этого момента nonce держателя могут вернуться в пул и уйти новому раунду —
    # отмена держателя запрещена (_vt_cancel_for / _vt_cancel_send смотрят флаг). Отмена уже в полёте — дождаться её:
    # её пустые tx израсходуют nonce, settle до их посадки вернул бы их в пул (коллизия с новым раундом).
    with _lock:
        ctx["settling"] = True
    t_c = time.time() + 3.0
    while ctx.get("cancel_busy") and time.time() < t_c:
        time.sleep(0.05)
    if ctx.get("cancel_sent") and nonces:
        top_c = max(nonces)
        t_c = time.time() + 5.0
        while time.time() < t_c:
            n_c = _vt.chain_nonce(acct.address)
            if n_c is not None and n_c > top_c:
                break
            time.sleep(0.3)
    used, free, ok = [], [], False
    for _ in range(5):
        used, free, ok = _vt.settle(acct.address, nonces)
        if ok:
            break
        time.sleep(1.0)
    if not ok:
        print(f"[V6] vt result {st['asset']} round={st['round']} — счётчик nonce {acct.address[:10]} не прочитан: "
              f"откат не делаю (BR4 сверит полосу с цепью) nonces={nonces}")
        return
    landed = []
    for e in entries:
        if e["nonce"] not in used:
            continue
        rc = None
        for h in e["hs"]:
            try:
                rc = _rpc(url, "eth_getTransactionReceipt", [h])
            except Exception:
                rc = None
            if rc:
                break
        landed.append((e["nonce"], int(rc["blockNumber"], 16), int(rc["transactionIndex"], 16), rc.get("status"))
                      if rc else (e["nonce"], 0, -1, "?"))
    for e in entries:                      # SS: одиночки за VTS2 — свой счёт и строка (основная сводка их не считает)
        if (e.get("kind") == "safe" or e.get("was_safe")) and e["nonce"] in used:
            try:
                _vt_safe_settle(st, e, url)
            except Exception as ex:
                print(f"[V6] vt safe settle error {st['asset']}: {type(ex).__name__}: {str(ex)[:120]}")
    for n in free:                         # сверху вниз
        _op_pool.reset_nonce_for(acct, n)
    if landed:
        mark_balance_dirty(acct.address)   # VTE: газ списан — кэш баланса полосы обновит v6_lanes
    with _lock:
        _stats["vt_landed"] = _stats.get("vt_landed", 0) + len(landed)
        _stats["vt_expired"] = _stats.get("vt_expired", 0) + len(free)
    print(f"[V6] vt result {st['asset']} round={st['round']} landed={landed} (nonce, блок, idx, status) "
          f"expired_nonces={free} renewals={sum(len(e['hs']) - 1 for e in entries)} lane={acct.address[:10]} "
          f"unlocked={'yes' if st['unlocked_at'] else 'no'}")
    # SWF (20.11): профит owner → полосы с МОМЕНТА посадки. Прибыль приходит owner'у в той же tx, что ликвидация;
    # раньше пуск SWEEP шёл из итога раунда (summary) — 14.11 22:09 cbXRP: посадка ≈22:09:05, пуск 22:09:39,
    # деньги на полосах 22:09:45 (≈40 с). Пустая посадка — запуск ничего не переведёт (скрипт смотрит баланс owner);
    # повторный пуск из итога — без вреда (flock скрипта, события склеиваются).
    if any(len(x) > 3 and x[3] == "0x1" for x in landed):
        try:
            from services import owner_sweep_trigger
            owner_sweep_trigger.kick(f"V6 landed {st['asset']} {st['round']}")
        except Exception as ex:                          # noqa: BLE001
            print(f"[V6] sweep kick error: {type(ex).__name__}: {str(ex)[:80]}")


def _spray(st: dict, standing: bool) -> None:
    """Пока раунд жив: «стоящий» выстрел на каждый кадр (только планы с порогом цены); после разлока —
    V6_POST_UNLOCK_SHOTS выстрелов гонки по всем планам."""
    stand_tip = float(getattr(config, "V6_STANDING_TIP_GWEI", 0.01))
    race_tip = float(getattr(config, "V6_RACE_TIP_GWEI", 0.15))
    post_max = int(getattr(config, "V6_POST_UNLOCK_SHOTS", 3))
    end = st["t_star"] + float(getattr(config, "V6_SPRAY_AFTER_NSTAR_SEC", 1.0))
    while time.time() < end:
        _frame.wait(timeout=0.25)
        _frame.clear()
        if st["unlocked_at"]:
            if st["post"] >= post_max:
                break
            st["post"] += 1
            for p in st["plans"]:
                if st["post"] == 1:
                    _await_meta_tail(st, p)
                if _all_in_meta(st, p):
                    continue
                _send(st, p, race_tip, "race")
            continue
        if standing:
            for p in st["plans"]:
                if p["gate"]:
                    _send(st, p, stand_tip, "standing")


def _meta_resolved(st: dict, p: dict) -> tuple[int, int, int] | None:
    """(в calldata metacall, Liquidate замечен после плана, всего целей); None — сбой проверки.
    PL (03.11 05:32 cbZEC round 5280): разлок пришёл ОПРОСОМ getLogs раньше кадра потока — calldata
    metacall ещё не записан (None → «шлём»), 2 гонки ушли, хотя Liquidate Atlas по обеим целям уже
    был в той же выборке (competitor_preconf за 7 мс до разлока). Лог ликвидации сильнее calldata:
    цель взята, если её Liquidate во флешблоке замечен ПОСЛЕ плана раунда (старше — не этот раунд)."""
    try:
        from services.flashblocks_feed import in_recent_metacall, preconf_liquidated_age
        since_plan = max(0.0, time.time() - float(st.get("planned_at", 0.0) or 0.0))
        n_meta = n_liq = 0
        for b in p["borrowers"]:
            if in_recent_metacall(b) is True:
                n_meta += 1
                continue
            age = preconf_liquidated_age(b)
            if age is not None and age <= since_plan:
                n_liq += 1
        return n_meta, n_liq, len(p["borrowers"])
    except Exception:
        return None


def _await_meta_tail(st: dict, p: dict) -> None:
    """MW (05.11 18:00:42 JitoSOL round 5718, первый разлок после Denim): канонические логи приходят
    по одному сообщению на лог — разлок пришёл с 1 ликвидацией Atlas из 7, остальные 6 той же tx —
    следующими сообщениями за ≈50 мс; гонка ушла раньше них (no-op в N+2). Если часть целей плана уже
    взята, а часть нет — ждём хвост логов, пока набор взятых растёт (тишина V6_META_TAIL_QUIET_MS),
    но не дольше V6_META_TAIL_WAIT_MS. Ни одной взятой — не ждём (шанс на настоящий хвост)."""
    cap = float(getattr(config, "V6_META_TAIL_WAIT_MS", 60.0)) / 1000.0
    if cap <= 0 or not p.get("borrowers") or not bool(getattr(config, "V6_SKIP_ALL_IN_META", True)):
        return
    try:
        from services import denim_feed
        if not denim_feed.active():
            return
    except Exception:
        return
    r = _meta_resolved(st, p)
    if r is None or r[0] + r[1] == 0 or r[0] + r[1] >= r[2]:
        return
    quiet = float(getattr(config, "V6_META_TAIL_QUIET_MS", 20.0)) / 1000.0
    t0 = last_change = time.monotonic()
    seen = r[0] + r[1]
    while True:
        now = time.monotonic()
        if now - t0 >= cap or now - last_change >= quiet:
            break
        time.sleep(0.003)
        r = _meta_resolved(st, p)
        if r is None:
            break
        if r[0] + r[1] >= r[2]:
            seen = r[0] + r[1]
            break
        if r[0] + r[1] > seen:
            seen, last_change = r[0] + r[1], time.monotonic()
    print(f"[V6] meta tail wait {st['asset']} round={st['round']} market={p['mid'][:10]} "
          f"{(time.monotonic() - t0) * 1000:.0f}ms взяты {seen}/{len(p['borrowers'])}")


def _all_in_meta(st: dict, p: dict) -> bool:
    """MV (02.11 19:34 cbHYPE round 2318): единственную цель пачки Atlas взял в транзакции разлока, а 3
    выстрела гонки V6 ушли и вернули skip=none. Все цели плана в calldata metacall → гонку не шлём
    (бэктест 3 сут: в calldata ≈ взята, 81/81, FP 2). metacall не виден (разлок не из потока) — шлём."""
    if not bool(getattr(config, "V6_SKIP_ALL_IN_META", True)) or not p.get("borrowers"):
        return False
    r = _meta_resolved(st, p)
    if r is None:
        return False
    n_meta, n_liq, total = r
    if n_meta + n_liq < total:
        return False
    _skip("all_in_meta")
    noted = st.setdefault("meta_noted", set())
    if p["mid"] not in noted:
        noted.add(p["mid"])
        print(f"[V6] race skip {st['asset']} round={st['round']} market={p['mid'][:10]} n={p['n']}: "
              f"все цели взяты Atlas (calldata metacall {n_meta}, Liquidate во флешблоке {n_liq}) "
              f"— гонку не шлём")
    return True


# ── итог раунда ─────────────────────────────────────────────────────────────

def _summary_safe(st: dict) -> None:
    try:
        _summary(st)
    except Exception as e:
        print(f"[V6] summary error {st['asset']}: {type(e).__name__}: {str(e)[:120]}")


def _summary(st: dict) -> None:
    import requests
    from web3 import Web3
    if not st["sent"]:
        if st["unlocked_at"]:              # VS: раунд разлочен, а мы ничего не отправили — тоже факт
            print(f"[V6] place {st['asset']} round={st['round']} sent=0 verdict=not_sent "
                  f"plans={len(st['plans'])} gate={[bool(p['gate']) for p in st['plans']]}")
        _miss_alert_safe(st, 0)
        return
    t_liq = "0x" + Web3.keccak(text=_T_LIQ).hex().removeprefix("0x")
    t_skip = "0x" + Web3.keccak(text=_T_SKIP).hex().removeprefix("0x")
    frm = max(0, int(st["ev_block"]) - 1)
    r = requests.post(config.RPC_PUBLICNODE or config.RPC_NATIVE, json={
        "jsonrpc": "2.0", "id": 1, "method": "eth_getLogs",
        "params": [{"fromBlock": hex(frm), "toBlock": "latest", "address": our_contracts(),
                    "topics": [[t_liq, t_skip]]}]}, timeout=10).json()
    # V6X (04.11): только события tx ЭТОГО раунда. Окно ev_block..latest захватывало пачки соседних
    # раундов: 03:03 одна пачка JitoSOL 5631 (7 ликвидаций, $2.70) попала в сводки cbBTC 13419 и tBTC 13420
    # тоже — три строки/TG «🧺 V6 … ликвидаций 7» на одно взятие.
    # SS: одиночки за VTS2 — свой учёт (_vt_safe_settle): в сводку раунда и основной счёт VT6 не идут
    own = {h.lower() for h, _k, _t in st["sent"]} - set(st.get("safe_hashes") or ())
    logs = [lg for lg in (r.get("result") or []) if (lg.get("transactionHash") or "").lower() in own]
    liq = n_items = 0
    profit_raw = 0
    skips: dict = {}
    for lg in logs:
        data = bytes.fromhex(lg["data"][2:])
        if lg["topics"][0].lower() == t_liq:
            liq += 1
            n_items += int.from_bytes(data[32:64], "big")
            profit_raw += int.from_bytes(data[128:160], "big")
        else:
            reason = int.from_bytes(data[0:32], "big")
            skips[_SKIP_NAMES.get(reason, str(reason))] = skips.get(_SKIP_NAMES.get(reason, str(reason)), 0) + 1
    kinds: dict = {}
    for _h, k, _t in st["sent"]:
        kinds[k] = kinds.get(k, 0) + 1
    line = (f"[V6] summary {st['asset']} round={st['round']} N*={st['n_star']} sent={len(st['sent'])} "
            f"{kinds} landed={len(logs)} batches={liq} liquidated={n_items} profit_raw={profit_raw} "
            f"skips={skips} unlocked={'yes' if st['unlocked_at'] else 'no'}")
    print(line)
    if not logs:
        _miss_alert_safe(st, len(st["sent"]))
    _p4_measure_safe(st, bool(logs))
    place = None
    if st["unlocked_at"]:
        try:
            place = _placement(st, config.RPC_PUBLICNODE or config.RPC_NATIVE)
        except Exception as e:
            print(f"[V6] place error {st['asset']}: {type(e).__name__}: {str(e)[:120]}")
    if place:
        print(f"[V6] place {st['asset']} round={st['round']} {place['line']}")
    try:
        _tg_result(st, logs, liq, n_items, skips, place)
    except Exception as e:
        print(f"[V6] tg error {st['asset']}: {type(e).__name__}: {str(e)[:120]}")


def _p4_measure_safe(st: dict, landed: bool) -> None:
    try:
        _p4_measure(st, landed)
    except Exception as e:
        print(f"[V6] P4 measure error {st.get('asset')}: {type(e).__name__}: {str(e)[:120]}")


def p4_chain_borrowers(st: dict) -> list:
    """Цели главной цепочки раунда (VTS2, средние, хвост, одиночные) — всё, что стоит за стражем P4."""
    plans = ([st["vt_vts2"]] if st.get("vt_vts2") else []) + list(st.get("vt_mid") or []) + \
        list(st.get("vt_plans") or []) + list(st.get("vt_singles") or [])
    return list(dict.fromkeys(b.lower() for p in plans for b in (p.get("borrowers") or [])))


def p4_verdict(guard: str, chain: list, takers: dict, ours: set, prize_of: dict, landed: bool) -> dict:
    """P4M (17.11): исход стража P4 по факту взятий. guard_atlas — цель-стража взял Atlas; lost — цели цепочки,
    взятые не нами и не Atlas (их могла взять наша цепочка); killed — цепочка не легла, страж взят Atlas, а lost есть."""
    g = (takers or {}).get(guard.lower()) or {}
    lost = [b for b in chain if b != guard.lower() and (takers or {}).get(b)
            and not takers[b].get("atlas") and (takers[b].get("tx") or "").lower() not in ours]
    lost_usd = sum(prize_of.get(b, 0.0) for b in lost)
    guard_atlas = bool(g.get("atlas"))
    return {"guard_atlas": guard_atlas, "guard_taken": bool(g), "lost": lost, "lost_usd": lost_usd,
            "killed": (not landed) and guard_atlas and bool(lost)}


def _p4_measure(st: dict, landed: bool) -> None:
    """P4M (17.11, решение владельца): цена стража P4 у головы цепочки. Строка журнала — в ОБОИХ исходах (легла / нет),
    пуш — когда страж (цель, взятая Atlas) не пустил цепочку, а её цели забрали вне Atlas. Только чтение (сводка)."""
    if not st.get("p4") or not st.get("p4_guard_target") or not st.get("sent"):
        return
    from services import liq_attribution as la
    guard = str(st["p4_guard_target"][0])
    chain = p4_chain_borrowers(st)
    if not chain:
        return
    prize_of = {c[0].lower(): float(c[4] or 0.0) for c in (st.get("cands") or [])}
    ev = int(st.get("ev_block") or 0)
    head = int(_rpc(config.RPC_PUBLICNODE or config.RPC_NATIVE, "eth_blockNumber", []) or "0x0", 16)
    if ev <= 0 or head <= 0:
        return
    takers = la.morpho_takers(list(dict.fromkeys(chain + [guard.lower()])), max(0, ev - 1), head)
    if takers is None:
        print(f"[V6] P4M {st['asset']} round={st['round']} — взятия не прочитаны (RPC)")
        return
    ours = {h.lower() for h, _k, _t in st["sent"]}
    v = p4_verdict(guard, chain, takers, ours, prize_of, landed)
    with _lock:
        d = _stats.setdefault("p4m", {"rounds": 0, "landed": 0, "killed": 0, "killed_usd": 0.0})
        d["rounds"] += 1
        d["landed"] += int(landed)
        if v["killed"]:
            d["killed"] += 1
            d["killed_usd"] += v["lost_usd"]
    print(f"[V6] P4M {st['asset']} round={st['round']} цепочка={'легла' if landed else 'не легла'} "
          f"страж {guard[:10]} (${float(st['p4_guard_target'][1]):,.0f}) "
          f"{'взят Atlas' if v['guard_atlas'] else 'взят другим' if v['guard_taken'] else 'жив'} | "
          f"целей цепочки {len(chain)}, вне Atlas взяли {len(v['lost'])} на ${v['lost_usd']:,.0f}"
          + (" → СТРАЖ УБИЛ ЦЕПОЧКУ" if v["killed"] else ""))
    if v["killed"] and v["lost_usd"] >= float(getattr(config, "V6_P4M_TG_MIN_USD", 50.0) or 0.0):
        from tg import notifier
        notifier.send_direct(
            f"🛡 <b>[MORPHO] Страж P4 не пустил цепочку</b>\n\n{st['asset']} раунд {st['round']}: Atlas взял цель-стража "
            f"{guard[:10]} (${float(st['p4_guard_target'][1]):,.0f}), цепочка не легла; её цели вне Atlas взяли другие — "
            f"{len(v['lost'])} поз. ≈${v['lost_usd']:,.0f} (по книге).\nЗамер цены стража (решение после события, см. /vt).\n\n"
            + "\n".join(la.takers_lines({b: takers[b] for b in v["lost"]})[:6]))


def _miss_alert_safe(st: dict, sent_n: int) -> None:
    try:
        _miss_alert(st, sent_n)
    except Exception as e:
        print(f"[V6] miss alert error {st.get('asset')}: {type(e).__name__}: {str(e)[:120]}")


def _miss_alert(st: dict, sent_n: int) -> None:
    """VTM (09.11 cbXRP 2398): раунд дал ≥ V6_MISS_TG_MIN_USD вне Atlas, а мы не взяли ничего — пуш с причиной.
    Было: TG только при посадке нашей tx → пропуск $14.8k (цепочка заблокирована стражем) прошёл молча. Цены — по
    книге раунда (частичные ликвидации конкурентов её завышают). Только чтение логов, вне горячего пути (таймер)."""
    min_usd = float(getattr(config, "V6_MISS_TG_MIN_USD", 500.0) or 0.0)
    if min_usd <= 0 or float(st.get("prize", 0.0) or 0.0) < min_usd or not st.get("cands"):
        return
    from services import liq_attribution as la
    from tg import notifier
    prize_of = {c[0].lower(): float(c[4] or 0.0) for c in st["cands"]}
    head = 0
    try:
        head = int(_rpc(config.RPC_PUBLICNODE or config.RPC_NATIVE, "eth_blockNumber", []) or "0x0", 16)
    except Exception:
        pass
    ev = int(st.get("ev_block") or 0)
    if ev <= 0 or head <= 0:
        return
    takers = la.morpho_takers(list(prize_of), max(0, ev - 1), head)
    if not takers:
        return
    ours = {h.lower() for h, _k, _t in st["sent"]}
    others = {b: t for b, t in takers.items() if (t.get("tx") or "").lower() not in ours}
    out_usd = sum(prize_of.get(b, 0.0) for b, t in others.items() if not t.get("atlas"))
    atlas_usd = sum(prize_of.get(b, 0.0) for b, t in others.items() if t.get("atlas"))
    if out_usd < min_usd:
        return
    vt = st.get("vt")
    why = (f"наши {sent_n} tx не легли (условие ложно / nonce за ложной / ставка)" if sent_n
           else f"не ставили (vt={vt or '—'}; см. `[V6] vt skip` в журнале)")
    print(f"[V6] MISS {st['asset']} round={st['round']} вне Atlas ≈${out_usd:,.0f} Atlas ≈${atlas_usd:,.0f} "
          f"мы $0 — {why}")
    notifier.send_direct(
        f"⚠️ <b>[MORPHO] Пропуск раунда</b>\n\n{st['asset']} раунд {st['round']}: вне Atlas взяли ≈${out_usd:,.0f} "
        f"(по книге), Atlas ≈${atlas_usd:,.0f}, мы — $0.\nПричина: {why}\n\n"
        + "\n".join(la.takers_lines({b: t for b, t in others.items() if not t.get('atlas')})[:8]))


def _tg_result(st: dict, logs: list, liq: int, n_items: int, skips: dict, place: dict | None) -> None:
    """LTG (06.11): взяли — «✅ Ликвидация исполнена» в $ (было «🧺 прибыль (raw)»); легли пусто — кто взял цели:
    Atlas в tx разлока / конкурент вне Atlas (место, tip) / никто (цена не довела HF<1)."""
    from services import liq_attribution as la
    from tg import notifier
    if not logs:
        return
    kinds = {h.lower(): k for h, k, _t in st["sent"]}
    first = logs[0]
    our_hash = first["transactionHash"].lower()
    kind = kinds.get(our_hash, "race")
    trig = "v6_race" if kind != "vt" else ("v6_nstar" if st.get("vt_mode") == "nstar"
                                           else ("v6_vt_p4" if st.get("p4") else "v6_vt"))
    our_block = int(first["blockNumber"], 16)
    our_idx = int(first["transactionIndex"], 16)
    gas_eth = 0.0
    for h in {lg["transactionHash"].lower() for lg in logs}:
        try:
            rc = _rpc(config.RPC_PUBLICNODE or config.RPC_NATIVE, "eth_getTransactionReceipt", [h]) or {}
            gas_eth += (int(rc.get("gasUsed", "0x0"), 16) * int(rc.get("effectiveGasPrice", "0x0"), 16)
                        + int(rc.get("l1Fee", "0x0") or "0x0", 16)) / 1e18
        except Exception:
            pass
    from cache.price_cache import get_price
    gas_usd = gas_eth * float(get_price("WETH") or 0.0)
    our_tip = (la.tx_info(our_hash) or {}).get("tip_gwei")
    from web3 import Web3
    t_liq = "0x" + Web3.keccak(text=_T_LIQ).hex().removeprefix("0x")
    # PSW3 (06.11 cbXRP 2302): полный план раунда «нет маршрута» (60 целей) → st["plans"] пуст → профит $0 и пуш без
    # kick перевода. Пачки VT6 строятся своими планами — считаем по всем планам раунда.
    all_plans = (list(st["plans"] or []) + list(st.get("vt_plans") or []) + list(st.get("vt_singles") or [])
                 + list(st.get("vt_dust") or []) + list(st.get("vt_left") or []))
    by_mid = {str(p.get("mid", "")).lower().removeprefix("0x"): p for p in all_plans}
    profit_usd = 0.0
    for lg in logs:
        data = bytes.fromhex(lg["data"][2:])
        if len(data) >= 160 and lg["topics"][0].lower() == t_liq:
            # TGR-BF (06.11): id рынка — индексированный topics[1]; data = (в пачке, ликвидировано, погашено, брутто,
            # профит) — data[0:32] это счётчик, профит считался по первому плану раунда (верно лишь при общем USDC)
            mid_hex = lg["topics"][1][2:].lower() if len(lg["topics"]) > 1 else data[0:32].hex()
            p = by_mid.get(mid_hex, all_plans[0] if all_plans else {})
            ur = int(p.get("usd_raw") or 0)
            if ur > 0:
                profit_usd += int.from_bytes(data[128:160], "big") / ur
    if any(k == "vt" for k in kinds.values()):
        vt_day_add(gas_usd, profit_usd, p4=trig == "v6_vt_p4")    # VTB: дневной счёт VT6 (газ − профит)
    lc = lite_contract().lower()
    lite_hit = bool(lc) and any(str(lg.get("address", "")).lower() == lc for lg in logs)
    if lite_hit:
        with _lock:
            _stats["lite_landed"] = _stats.get("lite_landed", 0) + 1
            if liq:
                _stats["lite_won"] = _stats.get("lite_won", 0) + 1
                _stats["lite_profit"] = float(_stats.get("lite_profit", 0.0)) + profit_usd
            _stats["lite_gas"] = float(_stats.get("lite_gas", 0.0)) + gas_usd
    lite_s = "\nКонтракт: 🪶 лайт (одна цель, без флеш-займа)" if lite_hit else ""
    meta = place.get("meta") if place else None
    where = f"блок {our_block} idx {our_idx}" + (f" (metacall idx {meta})" if meta is not None else "")
    tip_s = f", tip {our_tip:.2f} gwei" if isinstance(our_tip, (int, float)) else ""
    borrowers = list(dict.fromkeys(b for p in all_plans for b in (p.get("borrowers") or [])))
    takers = la.morpho_takers(borrowers, max(0, int(st.get("ev_block") or our_block) - 1), our_block)
    others = {b: t for b, t in (takers or {}).items()
              if (t.get("tx") or "").lower() not in kinds}
    if liq:
        # PSW2/PSW3: профит owner → полосы сразу; по факту взятия, не по нашей оценке профита (скрипт сам решит)
        from services import owner_sweep_trigger
        owner_sweep_trigger.kick(f"V6 {st['asset']} {st['round']} ${profit_usd:,.2f}")
        text = (f"✅ <b>[MORPHO] Ликвидация исполнена</b>\n\nПуть: {la.path_label(trig)}\n"
                f"{st['asset']} раунд {st['round']}: ликвидаций {n_items} (пачек {liq}), "
                f"профит ≈${profit_usd:,.2f}, газ ${gas_usd:,.2f}\nМесто: {where}{tip_s}{lite_s}\n"
                f"Tx: basescan.org/tx/{our_hash}")
        if others:
            text += "\n\nОстальные цели раунда взяли:\n" + "\n".join(la.takers_lines(others, our_block, our_idx, our_tip))
    else:
        text = (f"↩️ <b>[MORPHO] Не взяли</b> ({la.path_label(trig)})\n\n"
                f"{st['asset']} раунд {st['round']}: пачка легла пустой — {where}{tip_s}, газ ${gas_usd:,.2f}{lite_s}\n")
        if takers is None:
            text += "Кто взял цели — не установлено (сбой RPC)."
        else:
            free = len(set(b.lower() for b in borrowers)) - len(others)
            lines = la.takers_lines(others, our_block, our_idx, our_tip)
            text += ("Цели взяли:\n" + "\n".join(lines) + "\n") if lines else ""
            if free > 0:
                text += (f"• никто не взял: {free} поз. — цена раунда не довела HF ниже 1 "
                         f"(skip {','.join(skips) or 'none'})")
    # TGR (06.11): итог посадки — в batch_results (не в executions: там kill switch одиночных путей)
    try:
        import db.database as db
        note = "; ".join(la.takers_lines(others, our_block, our_idx, our_tip))[:500] if others else ""
        if not liq and takers is None:
            note = "кто взял — не установлено (сбой RPC)"
        if lite_hit:
            note = ("LITE; " + note)[:500]
        db.insert_batch_result({"protocol": "morpho", "path": trig, "asset": st.get("asset"),
                                "round_id": st.get("round"), "ok": bool(liq), "n_liq": n_items if liq else 0,
                                "profit_usd": profit_usd, "gas_usd": gas_usd, "tx_hash": our_hash,
                                "block": our_block, "tx_index": our_idx, "tip_gwei": our_tip, "note": note})
    except Exception as e:
        print(f"[V6] batch_results error {st.get('asset')}: {type(e).__name__}: {str(e)[:120]}")
    notifier.send_direct(text)

_place_tg = {"t": 0.0}


def _place_tg_due() -> bool:
    now = time.time()
    with _lock:
        if now - _place_tg["t"] < float(getattr(config, "V6_PLACE_TG_EVERY_SEC", 600.0)):
            return False
        _place_tg["t"] = now
        return True


def _rpc(url: str, method: str, params: list):
    import requests
    return requests.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                         timeout=10).json().get("result")


def place_verdict(meta_idx: int | None, ours: list) -> str:
    """ours — индексы наших tx в блоке разлока. Приёмка VS: встала ли «стоящая» tx сразу за metacall."""
    if meta_idx is None:
        return "no_metacall"
    if not ours:
        return "not_in_block"
    after = [i for i in ours if i > meta_idx]
    if after:
        return "after_meta"
    return "before_meta_only"


def _placement(st: dict, url: str) -> dict | None:
    """Блок разлока: idx metacall Atlas (события EntryPoint) и idx наших tx (по хешам). Два RPC."""
    blk = int(st.get("unlock_block") or 0)
    if blk <= 0:
        return None
    atlas = str(getattr(config, "ATLAS_ENTRYPOINT_BASE", "") or "")
    logs = _rpc(url, "eth_getLogs", [{"address": atlas, "fromBlock": hex(blk), "toBlock": hex(blk)}]) or []
    metas = sorted({int(lg["transactionIndex"], 16) for lg in logs})
    meta_idx = metas[0] if metas else None
    b = _rpc(url, "eth_getBlockByNumber", [hex(blk), False]) or {}
    hashes = [h.lower() for h in (b.get("transactions") or [])]
    kind_of = {h.lower(): k for h, k, _t in st["sent"]}
    ours = [(i, kind_of[h]) for i, h in enumerate(hashes) if h in kind_of]
    verdict = place_verdict(meta_idx, [i for i, _k in ours])
    first_after = next(((i, k) for i, k in ours if meta_idx is not None and i > meta_idx), None)
    delta = (first_after[0] - meta_idx) if first_after else None
    ours_s = ",".join(f"{i}{'s' if k == 'standing' else 'r'}" for i, k in ours) or "—"
    line = (f"blk={blk} metacall={meta_idx if meta_idx is not None else '—'} (Atlas tx в блоке {len(metas)}) "
            f"ours=[{ours_s}] of {len(hashes)} verdict={verdict}"
            + (f" first_after=+{delta}({first_after[1]})" if first_after else ""))
    tg = (f"разлок blk {blk}: metacall idx {meta_idx if meta_idx is not None else '—'}, "
          f"наши idx [{ours_s}] (s — стоящая, r — гонка) → {verdict}"
          + (f", первая за metacall +{delta}" if first_after else ""))
    return {"blk": blk, "meta": meta_idx, "ours": ours, "verdict": verdict, "delta": delta,
            "line": line, "tg": tg}


def stats() -> dict:
    with _lock:
        return {**_stats, "skips": dict(_stats["skips"]), "day": dict(_day)}
