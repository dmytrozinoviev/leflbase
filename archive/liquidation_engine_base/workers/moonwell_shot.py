"""MW-L L3 (13.10.2026) — выстрел Moonwell: пара, размер, ноги v5, calldata, подпись, отправка к сроку.

docs/2026-10_MOONWELL/2026-10-13_L3_PREP.md §2–§3 (часть 2 — §5).

Кандидат приходит из workers/moonwell_worker двумя путями:
  • transmit — раунд агрегатора OCR2-обёртки увиден во флешблоке (или в запечатанном блоке); цена
    станет ценой Comptroller в N* (первый блок с ts ≥ updatedAt + maxRoundDelay), кандидаты посчитаны
    по «ожидающей» цене на ts(N*). Отправка — к ts(N*) + MOONWELL_SEND_OFFSET_SEC (окно fb1 N*,
    L3_PREP §1); серия MOONWELL_SERIES — по разным полосам, смещения offset ± gap/2·k;
  • reactive — переход shortfall 0 → > 0 по процентам / действию заёмщика / применённой цене; отправка
    сразу. Гейт — eth_call `checkLiquidatable` нашего контракта на latest (когда адрес задан).

Здесь:
  1. pick_pair — пара долг × залог с наибольшей валовой премией по квоте контракта (`liquidation_quote` —
     копия MoonwellLiquidatorV1._size: close factor → залог → кэш); рынки долга без флеша Morpho
     (MOONWELL_EXCLUDED_LOAN) не берутся;
  2. plan — продажа выкупа (redeem) залога в underlying долга маршрутом v5 (`morpho_v5_router.plan_split`,
     живые пулы `v5_pool_state`); маршрут берёт не всё → repayAmount режется пропорционально; последняя
     нога amountIn = 0; один и тот же underlying → без ног;
  3. calldata `liquidate(mLoan, mColl, borrower, repayAmount, minProfit, deadline, legs)`;
  4. shadow — всё, кроме подписи: `[MW_SHOT] would fire`; live — try_claim, nonce полосы Morpho, ставка
     гонки (`get_fire_fee_params_wei(race=True)`), подпись, корутина в горячем loop'е до t_send;
  5. отправка — `_fire_async_coro` с путём `protocol_moonwell` (квитанции: MoonwellSkipped / ошибки
     контракта — services/receipt_collector); отмена (опоздание, kill switch) откатывает nonce, только
     если он верхний на полосе, иначе tx уходит (контракт закроет её Skipped за газ предпроверки);
  6. сверка после N*: LiquidateBorrow в N*−1…N*+2 по кандидатам раунда — победитель (блок, txIndex)
     против нашей посадки (`[MW_SHOT] verify`).

MW-FIX (15.10.2026, docs/2026-10_MOONWELL/2026-10-15_MW_REVIEW.md §5):
  R1 — полоса по индексу кандидата раунда (lane_idx), не по индексу серии; ставка режется под баланс полосы
       за вычетом уже зарезервированного её выстрелами (gas × maxFee) — нода отвергает overdraft суммы;
  R2 — подписанные, не ушедшие выстрелы держат полосу (held_operator_addresses → резерв BR15a снайпера),
       а свои полосы обходят выстрелы SVR_SHOT;
  R3 — пара без маршрута → следующая по премии; R9 — путь есть, но продажа не окупается → `no_profit_route`;
  R5 — свой процент бюджета ставки MOONWELL_TIP_PROFIT_PCT; R6 — fire_now: цена раунда применена раньше N*
       (чужой платный разлок) → подписанный выстрел уходит сразу.

MW-PAID (19.10.2026, docs/2026-10_MOONWELL/2026-10-19_MW_PAID.md): arm_paid — на transmit OCR2-обёртки кандидат,
  чей залог на этой обёртке, стреляет сразу (kind="paid") через MoonwellLiquidatorV3.liquidatePaid: цена ещё старая →
  платный разлок (нам погашение + 30% излишка), уже применена → обычная ликвидация. Оценка ниже
  MOONWELL_PAID_MIN_USD → обычный выстрел к N*.
"""
from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from eth_abi import encode
from eth_utils import keccak

import config
from analysis.moonwell_hf import EXP, liquidation_quote, liquidity, usd
from services import hot_prep as _hot_prep

LIQUIDATE_SELECTOR = keccak(text="liquidate(address,address,address,uint256,uint256,uint256,"
                                 "(uint256,(uint8,address,address,bytes)[])[])")[:4]
LIQUIDATE_PAID_SELECTOR = keccak(text="liquidatePaid(address,address,address,uint256,uint256,uint256,address,"
                                      "(uint256,(uint8,address,address,bytes)[])[])")[:4]
CHECK_SELECTOR = keccak(text="checkLiquidatable(address,address,address,uint256)")[:4]
# MW-LITE (20.11): MoonwellLiteLiquidator — тот же порядок аргументов, ноги упакованы в bytes (encode_route)
LITE_LIQUIDATE_SELECTOR = keccak(text="liquidate(address,address,address,uint256,uint256,uint256,bytes)")[:4]
LITE_PAID_SELECTOR = keccak(text="liquidatePaid(address,address,address,uint256,uint256,uint256,address,bytes)")[:4]
LIQUIDATE_BORROW_TOPIC = "0x" + keccak(text="LiquidateBorrow(address,address,uint256,address,uint256)").hex()
HOP_V3_POOL = 0
SKIP_NAMES = {0: "ok", 1: "healthy", 2: "no_debt", 3: "no_collateral", 4: "expired", 5: "no_cash",
              6: "paused", 7: "comptroller", 8: "paid_failed", 9: "shrunk"}

_lock = threading.Lock()
_stats: dict = {"rounds": 0, "cands": 0, "planned": 0, "would_fire": 0, "signed": 0, "sent": 0,
                "aborted": 0, "dry": 0, "reactive": 0, "verify": 0, "won": 0, "lost": 0}
_skips: dict = {}
_skip_by_borrower: dict = {}         # MW-TG: borrower → (причина, ts) — «почему не мы» в пропуске
_taken: dict = {}                    # MTK: borrower → (block, ts) чужого LiquidateBorrow
_entries: list = []                  # подписанные/теневые выстрелы (последние _ENTRIES_MAX)
_ENTRIES_MAX = 256
_prep_pool: ThreadPoolExecutor | None = None
_prep_lock = threading.Lock()
_sign_lock = threading.Lock()        # R1: выбор полосы + подпись + запись — атомарно (2 потока подготовки)


class NoRoute(ValueError):
    """plan: продать нечем. reason — метка skip: `no_route` (путей нет) / `no_profit_route` (пути есть,
    но ни один не окупает газ — R9)."""

    def __init__(self, msg: str, reason: str = "no_route"):
        super().__init__(msg)
        self.reason = reason


def _skip(reason: str, detail: str = "", borrower: str = "") -> None:
    with _lock:
        _skips[reason] = _skips.get(reason, 0) + 1
        if borrower:
            _skip_by_borrower[borrower.lower()] = (reason, time.time())
            if len(_skip_by_borrower) > 2048:
                for k in sorted(_skip_by_borrower, key=lambda b: _skip_by_borrower[b][1])[:1024]:
                    _skip_by_borrower.pop(k, None)
    if detail:
        print(f"[MW_SHOT] skip {reason}: {detail}")


def get_stats() -> dict:
    with _lock:
        return {**_stats, "skips": dict(_skips)}


def recent_entries(n: int = 10) -> list:
    """Последние выстрелы (копии без ключа/сырой tx) — для /moonwell_shots и сверки."""
    keep = ("kind", "borrower", "pair", "plan", "status", "n_target", "round", "tx_hash", "tip_wei",
            "t_send", "t_fired", "t_armed", "nonce")
    with _lock:
        return [{k: e.get(k) for k in keep} for e in _entries[-n:]]


def last_attempt(borrower: str, within_sec: float = 120.0) -> str:
    """Что шот делал с заёмщиком недавно: «стреляли …» / «skip …» / ''."""
    b, now = borrower.lower(), time.time()
    with _lock:
        for e in reversed(_entries):
            if e.get("borrower", "").lower() == b and now - float(e.get("t_armed") or 0) <= within_sec:
                return f"стреляли {e.get('kind')} ({e.get('status')})"
        sk = _skip_by_borrower.get(b)
    if sk and now - sk[1] <= within_sec:
        return f"кандидат, skip {sk[0]}"
    return ""


def taken_recently(borrower: str, now: float | None = None) -> tuple | None:
    """MTK: (block, ts) чужого взятия заёмщика за последние MOONWELL_TAKEN_HOLD_SEC, иначе None."""
    hold = float(getattr(config, "MOONWELL_TAKEN_HOLD_SEC", 0) or 0)
    if hold <= 0:
        return None
    now = time.time() if now is None else now
    with _lock:
        t = _taken.get(borrower.lower())
    return t if t and now - t[1] <= hold else None


def mark_taken(borrower: str, block: int, now: float | None = None) -> int:
    """MTK (04.11): чужой LiquidateBorrow — снять подписанные выстрелы заёмщика (nonce откатывается, если
    верхний; иначе fire_at отменит по метке taken) и не подписывать новые MOONWELL_TAKEN_HOLD_SEC.
    Уже ушедшие в секвенсер (t_direct/sent) не трогаем. Возвращает число снятых/помеченных."""
    if float(getattr(config, "MOONWELL_TAKEN_HOLD_SEC", 0) or 0) <= 0:
        return 0
    b = borrower.lower()
    now = time.time() if now is None else now
    n = 0
    with _lock:
        _taken[b] = (int(block), now)
        if len(_taken) > 1024:
            for k in sorted(_taken, key=lambda x: _taken[x][1])[:512]:
                _taken.pop(k, None)
        ents = [e for e in _entries
                if e.get("borrower", "").lower() == b and e.get("status") == "signed" and not e.get("t_direct")
                and e.get("kind") != "reactive"]          # реактивный — после предпроверки по latest
        ents.sort(key=lambda e: (getattr(e.get("operator"), "address", ""), -int(e.get("nonce") or 0)))
        for e in ents:                                      # сверху вниз по полосе (ATD 04.11)
            e["taken"] = True
            n += 1
            try:
                if _release(e, "taken"):
                    _stats["aborted"] += 1
            except Exception as ex:                  # noqa: BLE001 — метка taken всё равно остановит fire_at
                print(f"[MW_SHOT] taken release {b[:10]}: {type(ex).__name__}: {str(ex)[:80]}")
    if n:
        print(f"[MW_SHOT] taken {b[:10]} block={block}: чужая ликвидация — снято выстрелов {n}")
    return n


def submit(fn, *args, urgent: bool = False, **kwargs) -> None:
    """Подготовка выстрела — в своём пуле: поток флешблоков и цикл книги не ждут.
    urgent (HY-MW, 28.10) — выстрел уходит сразу (платный OCR2, реактивный): подготовка в окне HY (переборы
    hot loop отпускают GIL), в строке `live signed` — prep=wall/cpu, очередь пула и hy=."""
    global _prep_pool
    with _prep_lock:
        if _prep_pool is None:
            _prep_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="mw_shot")
    tok = _hot_prep.enter() if urgent and getattr(config, "MOONWELL_HOT_YIELD", True) else None
    _prep_pool.submit(_safe, fn, *args, _mw_prep=(time.perf_counter(), tok, urgent), **kwargs)


_tl = threading.local()


def _safe(fn, *args, _mw_prep=None, **kwargs) -> None:
    t_q, tok, urgent = _mw_prep or (time.perf_counter(), None, False)
    _tl.prep = (time.perf_counter(), time.thread_time(), t_q, tok) if urgent else None
    try:
        fn(*args, **kwargs)
    except Exception as e:                       # noqa: BLE001
        _skip("prep_error", f"{getattr(fn, '__name__', fn)}: {type(e).__name__}: {str(e)[:140]}")
    finally:
        _tl.prep = None
        _hot_prep.leave(tok)


def _prep_note() -> str:
    """HY-MW: « prep=wall/cpu q=очередь hy=…» срочной подготовки этого потока (иначе пусто)."""
    p = getattr(_tl, "prep", None)
    if not p:
        return ""
    t0, c0, t_q, tok = p
    return (f" prep={(time.perf_counter() - t0) * 1000:.0f}/{(time.thread_time() - c0) * 1000:.0f}ms "
            f"q={(t0 - t_q) * 1000:.0f}ms {_hot_prep.since(tok)}")


def _direct(e: dict) -> bool:
    """SEQ-MW (28.10): выстрел, чей t_send уже наступил, — в секвенсер потоком seq_sender сейчас, мимо hot loop.
    Было: fire_at в hot loop → seq_sender — платные 26–27.10 ушли на t_send +10 / +17 / +86 мс (AERO $7.70 —
    гонка за голову кадра), loop стоит за переборами до сотен мс. Те же запреты, что у fire_at, — до отправки;
    fire_at ушедший так выстрел не откатывает, а доотправляет рассылкой (хэш тот же, seq_sender — дедуп)."""
    import core.kill_switch as _ks
    now = time.time()
    if (not getattr(config, "MOONWELL_DIRECT_SEND", True) or config.SNIPER_DRY_RUN
            or _ks.KILL_EVENT.is_set() or _ks.mw_paused(now)
            or now - e["t_send"] > float(config.MOONWELL_LATE_SEC) or cash_gone(e, now)):
        return False                                     # MWCL: кэш выбран — решает fire_at (abort cash_gone)
    try:
        from services import seq_sender as _seq_sender
        with _lock:
            if e.get("status") != "signed" or e.get("taken"):   # MTK: взятый — решает fire_at (откат/abort)
                return False
            _lane = getattr(e.get("operator"), "address", "") or ""
            if not _seq_sender.submit(e["raw_tx"], f"mw_{e['kind']} {e['borrower'][:10]}", lane=_lane):
                return False
            e["t_direct"] = time.time()
        return True
    except Exception:                            # noqa: BLE001
        return False


# ── пара и размер (без RPC) ──────────────────────────────────────────────────

def pick_pair(acc, markets: dict, *, close_factor: int, liquidation_incentive: int, ts: int,
              prices: dict | None = None, excluded_loan=None) -> dict | None:
    """Пара (долг, залог) с наибольшей валовой премией redeem_usd − repay_usd по квоте контракта.
    None — нечего брать (нет пары с ненулевым размером)."""
    ranked = rank_pairs(acc, markets, close_factor=close_factor, liquidation_incentive=liquidation_incentive,
                        ts=ts, prices=prices, excluded_loan=excluded_loan)
    return ranked[0] if ranked else None


def rank_pairs(acc, markets: dict, *, close_factor: int, liquidation_incentive: int, ts: int,
               prices: dict | None = None, excluded_loan=None) -> list[dict]:
    """Все пары с ненулевым размером по убыванию валовой премии (R3: при `no_route` — следующая)."""
    excluded = config.MOONWELL_EXCLUDED_LOAN if excluded_loan is None else excluded_loan
    prices = prices or {}
    out: list[dict] = []
    for ml_addr in acc.borrow:
        ml = markets.get(ml_addr)
        if ml is None or ml.symbol in excluded:
            continue
        for mc_addr, bal in acc.m_balance.items():
            mc = markets.get(mc_addr)
            if mc is None or not bal:
                continue
            q = liquidation_quote(acc, ml, mc, close_factor=close_factor,
                                  liquidation_incentive=liquidation_incentive, ts=ts, prices=prices)
            if q["repay"] <= 0:
                continue
            p_l = prices.get(ml.m, ml.price)
            p_c = prices.get(mc.m, mc.price)
            repay_usd = usd(q["repay"], p_l)
            redeem_usd = usd(q["redeem"], p_c)
            gross = redeem_usd - repay_usd
            out.append({"n_assets": len(getattr(acc, "assets_in", ()) or ()),          # MG: газ проверки ликвидности
                        "debt": int(acc.borrow.get(ml_addr) or 0),     # MWV5: borrowBalanceStored книги — граница долга
                        "m_loan": ml.m, "m_coll": mc.m, "loan_sym": ml.symbol, "coll_sym": mc.symbol,
                        "quote": q, "repay_usd": repay_usd, "redeem_usd": redeem_usd, "gross_usd": gross,
                        "p_loan": p_l, "p_coll": p_c})
    out.sort(key=lambda x: x["gross_usd"], reverse=True)       # стабильно: при равных — порядок рынков
    return out


def shortfall_at(acc, markets: dict, *, ts: int, prices: dict | None = None, pair: dict | None = None) -> int:
    """Shortfall позиции на момент ts. Без пары — все её рынки начислены вперёд (детектор перехода, верхняя
    оценка долга); с парой — только рынки пары, как liquidateBorrow контракта (R10: accrueInterest долга и
    залога, остальные рынки — stored)."""
    accrue = (pair["m_loan"], pair["m_coll"]) if pair else acc.assets_in
    return liquidity(acc, markets, prices=prices, accrue=accrue, ts=ts)[1]


def _token_addr(sym: str, markets: dict) -> str:
    for mk in markets.values():
        if mk.symbol == sym and mk.underlying:
            return mk.underlying
    addr = config.token_address(sym) if hasattr(config, "token_address") else None
    if not addr:
        raise ValueError(f"moonwell: нет адреса токена {sym}")
    return addr


def _eth_usd(markets: dict) -> float:
    try:
        from cache.price_cache import get_price
        p = float(get_price("WETH") or 0.0)
        if p > 0:
            return p
    except Exception:
        pass
    for mk in markets.values():
        if mk.symbol == "WETH" and mk.price:
            return usd(10 ** mk.decimals, mk.price)
    return 0.0


def _gas_gwei() -> float:
    try:
        from cache.gas_cache import get_gas_price
        return float(get_gas_price())
    except Exception:
        return 0.0


def plan(pair: dict, markets: dict, *, get_state=None, get_ticks=None, now: float | None = None,
         gas_gwei: float | None = None, eth_usd: float | None = None, leg_gwei: float = 0.0) -> dict:
    """Размер и ноги продажи. Возвращает {repay, redeem, legs, out, gas, est_usd, gas_usd} или бросает
    ValueError (маршрута нет / продавать некуда — fail-closed).
    leg_gwei (MW-RQ2): газ ног роутер оценивает ещё и по этой цене (ставка гонки платного) — поверх EXCL_GAS."""
    from core.adapters import morpho_v5_router as _router
    from core.adapters.v5_pools import V5_GAS_BASE
    ml, mc = markets[pair["m_loan"]], markets[pair["m_coll"]]
    q = pair["quote"]
    repay, redeem = int(q["repay"]), int(q["redeem"])
    if repay <= 0 or redeem <= 0:
        raise NoRoute("moonwell plan: нулевой размер", "zero_size")
    gas_gwei = _gas_gwei() if gas_gwei is None else gas_gwei
    eth_usd = _eth_usd(markets) if eth_usd is None else eth_usd
    loan_usd_per_raw = pair["p_loan"] / 1e36
    legs: list = []
    if ml.underlying.lower() == mc.underlying.lower():
        out = float(redeem)
        leg_gas = 0
    else:
        if get_state is None:
            from services import v5_pool_state as _ps
            get_state = _ps.get_state
            if get_ticks is None and _ps.tick_mode() == "on":
                get_ticks = _ps.get_ticks
        per_unit = (gas_gwei * 1e9 * eth_usd / 1e18 / loan_usd_per_raw) if loan_usd_per_raw > 0 else 0.0
        if config.PROFIT_GATE_EXCL_GAS and config.MOONWELL_ROUTER_EXCL_GAS:
            per_unit = 0.0          # MWRV2: газ вне гейта и в роутере; пыль за проход режет воркер (DUST_PER_PASS)
        if leg_gwei > 0 and loan_usd_per_raw > 0:
            per_unit += leg_gwei * 1e9 * eth_usd / 1e18 / loan_usd_per_raw
        split = _router.plan_split(pair["coll_sym"], pair["loan_sym"], redeem, repay / redeem, per_unit,
                                   get_state, time.time() if now is None else now, get_ticks)
        if split["seized"] <= 0:
            # R9: пути есть, но продажа не окупает газ — не «нет маршрута» (у Morpho так же с ffcee5d0)
            raise NoRoute(f"moonwell plan: нет маршрута {pair['coll_sym']}→{pair['loan_sym']} "
                          f"(свежих путей {split['paths']})",
                          "no_profit_route" if int(split.get("paths") or 0) > 0 else "no_route")
        if split["seized"] < redeem:                    # маршрут берёт не всё — режем погашение
            repay = repay * int(split["seized"]) // redeem
            redeem = int(split["seized"])
        out = float(split["out"])
        legs = split["legs"]
        leg_gas = int(split["gas"]) - V5_GAS_BASE
    # MG (15.10): газ = ядро + рынки заёмщика × ставка + ноги. Форк E1–E4 (--isolate): getAccountLiquidity
    # ≈ 90–98k на рынок + liquidateBorrowAllowed ≈ 36k на рынок, ядро (флеш/ликвидация/redeem) ≈ 650k без
    # свопа; успех 1.20–2.26M. Было 520k + ноги → лимит 819k: 02:24 выстрел — OOG (798k из 819k), успех
    # тоже не влез бы. Рынков не знаем — берём MOONWELL_GAS_ASSETS_DEFAULT.
    n_assets = int(pair.get("n_assets") or getattr(config, "MOONWELL_GAS_ASSETS_DEFAULT", 8))
    gas = int(config.MOONWELL_GAS_CORE) + int(config.MOONWELL_GAS_PER_MARKET) * max(1, n_assets) + leg_gas
    gas_usd = gas_gwei * 1e9 * gas * eth_usd / 1e18 if eth_usd > 0 else 0.0
    # 22.10 PROFIT_GATE_EXCL_GAS: гейт по свопу, газ — плата за боевую проверку (gas_usd в плане остаётся честным)
    est = (out - repay) * loan_usd_per_raw - (0.0 if config.PROFIT_GATE_EXCL_GAS else gas_usd)
    return {"repay": repay, "redeem": redeem, "legs": legs, "out": out, "gas": gas,
            "gas_usd": gas_usd, "est_usd": est}


def encode_legs(legs: list, markets: dict) -> list:
    """Ноги плана → ABI-кортежи Leg (V1/V2/V3 одинаково): хопы pool.swap (HOP_V3_POOL), последняя amountIn = 0."""
    out = []
    n = len(legs)
    for i, leg in enumerate(legs):
        hops = [(HOP_V3_POOL, pool, _token_addr(tout, markets), b"") for pool, _tin, tout, _venue in leg["hops"]]
        out.append((0 if i == n - 1 else int(leg["amount"]), hops))
    return out


def lite_address() -> str:
    """MW-LITE: адрес MoonwellLiteLiquidator, если включён (флаг + адрес), иначе ''."""
    if not getattr(config, "MOONWELL_LITE_ENABLED", False):
        return ""
    return str(getattr(config, "MOONWELL_LITE_ADDRESS", "") or "").strip()


def encode_route(legs: list, markets: dict) -> bytes:
    """Ноги плана → маршрут MoonwellLiteLiquidator: uint8 nLegs ‖ (uint128 amountIn ‖ uint8 nHops ‖ (pool ‖ tokenOut)×)×.
    Последняя нога amountIn = 0 (всё непроданное), как encode_legs. Без ног — b'' (залог = долг)."""
    if not legs:
        return b""
    if len(legs) > 255:
        raise ValueError("moonwell lite: ног > 255")
    out = bytearray([len(legs)])
    n = len(legs)
    for i, leg in enumerate(legs):
        hops = leg["hops"]
        if not hops or len(hops) > 255:
            raise ValueError("moonwell lite: пустая нога / хопов > 255")
        amt = 0 if i == n - 1 else int(leg["amount"])
        if amt < 0 or amt >= 1 << 128:
            raise ValueError("moonwell lite: amountIn вне uint128")
        out += amt.to_bytes(16, "big") + bytes([len(hops)])
        for pool, _tin, tout, _venue in hops:
            out += bytes.fromhex(str(pool)[2:].rjust(40, "0")) + \
                bytes.fromhex(str(_token_addr(tout, markets))[2:].rjust(40, "0"))
    return bytes(out)


def encode_lite_liquidate(m_loan: str, m_coll: str, borrower: str, repay: int, min_profit: int, deadline: int,
                          legs: list, markets: dict, min_redeem: int = 0, min_debt: int = 0) -> bytes:
    """calldata MoonwellLiteLiquidator.liquidate — deadline со стражами V4/V5 (pack_deadline), маршрут bytes."""
    return LITE_LIQUIDATE_SELECTOR + encode(
        ["address", "address", "address", "uint256", "uint256", "uint256", "bytes"],
        [m_loan, m_coll, borrower, int(repay), int(min_profit), pack_deadline(deadline, min_redeem, min_debt),
         encode_route(legs, markets)])


def encode_lite_paid(m_loan: str, m_coll: str, borrower: str, repay: int, min_profit: int, deadline: int,
                     wrapper: str, legs: list, markets: dict, min_redeem: int = 0, min_debt: int = 0) -> bytes:
    """calldata MoonwellLiteLiquidator.liquidatePaid — как encode_lite_liquidate + обёртка залога."""
    return LITE_PAID_SELECTOR + encode(
        ["address", "address", "address", "uint256", "uint256", "uint256", "address", "bytes"],
        [m_loan, m_coll, borrower, int(repay), int(min_profit), pack_deadline(deadline, min_redeem, min_debt),
         wrapper, encode_route(legs, markets)])


_race_seen: dict = {}


def race_legs(pl: dict | None, pair: dict, markets: dict, *, pct: float, extra: int = 0, max_loss: float = 0.10,
              tag: str = "MVT", borrower: str = "") -> dict | None:
    """MW-RL (20.11): второй план с газом ног по ставке гонки (pct × оценка / ожидаемый газ, как ставка условной tx);
    берём его, если ставка на газ выше, а оценка ≥ (1 − max_loss) первой. extra — газ сверх плана (обёртка платного).
    План возвращается без extra (как best_plan). Ноги планов разные — строка в лог (раз на смену решения по цели)."""
    if not pl or not pl.get("legs") or pct <= 0:
        return pl
    eth = _eth_usd(markets)
    g0 = int(pl["gas"]) + int(extra)
    if eth <= 0 or g0 <= 0 or pl["est_usd"] <= 0:
        return pl
    race = float(pct) * pl["est_usd"] / eth * 1e18 / g0 / 1e9
    try:
        alt = plan(pair, markets, leg_gwei=race)
    except Exception as e:                       # noqa: BLE001 — второй план не повод терять первый
        if not isinstance(e, ValueError):
            print(f"[{tag}] race legs {borrower[:10]}: {type(e).__name__}: {str(e)[:100]}")
        return pl
    g1 = int(alt["gas"]) + int(extra)
    race_alt = float(pct) * alt["est_usd"] / eth * 1e18 / g1 / 1e9 if g1 > 0 and alt["est_usd"] > 0 else 0.0
    use = race_alt > race and alt["est_usd"] >= pl["est_usd"] * (1.0 - float(max_loss))
    if len(alt["legs"]) != len(pl["legs"]) or int(alt["gas"]) != int(pl["gas"]):
        key, sig = (tag, borrower.lower()), (len(pl["legs"]), len(alt["legs"]), use)
        if _race_seen.get(key) != sig:
            if len(_race_seen) > 2000:
                _race_seen.clear()
            _race_seen[key] = sig
            print(f"[{tag}] race legs {borrower[:10]} {pair.get('coll_sym')}/{pair.get('loan_sym')} "
                  f"race={race:.3f}→{race_alt:.3f}gwei gas={g0}→{g1} legs={len(pl['legs'])}→{len(alt['legs'])} "
                  f"est=${pl['est_usd']:.2f}→${alt['est_usd']:.2f} use={int(use)}")
    return alt if use else pl


def pack_debt_floor(min_debt: int) -> int:
    """MWV5: граница долга → биты 64..127 deadline: мантисса 56 бит << 8 | показатель (floor = m << e, вниз)."""
    v = int(min_debt)
    if v <= 0:
        return 0
    e = max(0, v.bit_length() - 56)
    return (((v >> e) << 8) | min(e, 255)) << 64


def pack_deadline(deadline: int, min_redeem: int = 0, min_debt: int = 0) -> int:
    """MWV4: deadline контракта V4 = ts (младшие 64 бита) | нижняя граница нашего redeem << 128 (залог underlying).
    V4: кэш рынка залога < границы → Skipped(5) до accrue/getAccountLiquidity (≈62k газа вместо 1.9–3.6M),
    размер после клампов < границы → Skipped(9). Без MOONWELL_CONTRACT_V4 — как было (V3 понял бы как ts).
    MWV5: | граница долга заёмщика в битах 64..127 (pack_debt_floor) → Skipped(10) «уже взят» за ≈60k газа;
    только с MOONWELL_CONTRACT_V5 (V4 эти биты не читает)."""
    out = int(deadline)
    if getattr(config, "MOONWELL_CONTRACT_V4", False) and int(min_redeem) > 0:
        out = (out & ((1 << 64) - 1)) | (min(int(min_redeem), (1 << 128) - 1) << 128)
    if getattr(config, "MOONWELL_CONTRACT_V5", False) and int(min_debt) > 0:
        out = (out & ~(((1 << 64) - 1) << 64)) | pack_debt_floor(min_debt)
    return out


def floor_debt(pair: dict) -> int:
    """Граница долга для V5: MOONWELL_MIN_DEBT_FRAC × borrowBalanceStored книги на плане (0 — без границы)."""
    frac = float(getattr(config, "MOONWELL_MIN_DEBT_FRAC", 0.75) or 0.0)
    return int(int(pair.get("debt") or 0) * frac) if frac > 0 else 0


def floor_redeem(pl: dict) -> int:
    """Граница redeem для V4: MOONWELL_MIN_REDEEM_FRAC × redeem плана (0 — без границы)."""
    frac = float(getattr(config, "MOONWELL_MIN_REDEEM_FRAC", 0.5) or 0.0)
    return int(int(pl.get("redeem") or 0) * frac) if frac > 0 else 0


def encode_liquidate(m_loan: str, m_coll: str, borrower: str, repay: int, min_profit: int, deadline: int,
                     legs: list, markets: dict, min_redeem: int = 0, min_debt: int = 0) -> bytes:
    """calldata MoonwellLiquidatorV1.liquidate; ноги — хопы pool.swap (HOP_V3_POOL), последняя amountIn = 0.
    min_redeem — граница V4, min_debt — граница долга V5 (pack_deadline)."""
    deadline = pack_deadline(deadline, min_redeem, min_debt)
    enc_legs = encode_legs(legs, markets)
    return LIQUIDATE_SELECTOR + encode(
        ["address", "address", "address", "uint256", "uint256", "uint256",
         "(uint256,(uint8,address,address,bytes)[])[]"],
        [m_loan, m_coll, borrower, int(repay), int(min_profit), int(deadline), enc_legs])


def encode_liquidate_paid(m_loan: str, m_coll: str, borrower: str, repay: int, min_profit: int, deadline: int,
                          wrapper: str, legs: list, markets: dict, min_redeem: int = 0, min_debt: int = 0) -> bytes:
    """calldata MoonwellLiquidatorV3.liquidatePaid — как liquidate + обёртка залога."""
    base = encode_liquidate(m_loan, m_coll, borrower, repay, min_profit, deadline, legs, markets, min_redeem,
                            min_debt)
    from eth_abi import decode as _decode
    args = _decode(["address", "address", "address", "uint256", "uint256", "uint256",
                    "(uint256,(uint8,address,address,bytes)[])[]"], base[4:])
    return LIQUIDATE_PAID_SELECTOR + encode(
        ["address", "address", "address", "uint256", "uint256", "uint256", "address",
         "(uint256,(uint8,address,address,bytes)[])[]"],
        [*args[:6], wrapper, args[6]])


def paid_pair(pair: dict, fee_bps: int | None = None) -> dict:
    """Пара на платном пути: обёртка отдаёт погашение + fee_bps излишка по ценам Chainlink
    (ChainlinkOEVWrapper._calculateCollateralSplit). Излишек считается от нашей доли изъятого (после 3% протокола)
    = quote["redeem"]; остальное обёртка оставляет протоколу. Залог дешевле погашения — весь нам."""
    bps = int(config.MOONWELL_PAID_FEE_BPS if fee_bps is None else fee_bps)
    q = dict(pair["quote"])
    redeem_usd, repay_usd = float(pair["redeem_usd"]), float(pair["repay_usd"])
    if redeem_usd > repay_usd > 0:
        ours_usd = repay_usd + (redeem_usd - repay_usd) * bps / 10_000
        q["redeem"] = int(int(q["redeem"]) * ours_usd / redeem_usd)
    else:
        ours_usd = redeem_usd
    return {**pair, "quote": q, "redeem_usd": ours_usd, "gross_usd": ours_usd - repay_usd, "paid": True}


def encode_check(m_loan: str, m_coll: str, borrower: str, repay: int = 0) -> bytes:
    return CHECK_SELECTOR + encode(["address", "address", "address", "uint256"],
                                   [m_loan, m_coll, borrower, int(repay)])


def decode_check(raw: bytes) -> tuple[int, int, int, int]:
    """checkLiquidatable → (reason, repay, seizeTokens, redeemAmount)."""
    w = [int.from_bytes(raw[32 * i:32 * i + 32], "big") for i in range(4)]
    return w[0], w[1], w[2], w[3]


def send_offsets(series: int, offset: float, gap: float) -> list[float]:
    """Смещения отправки серии от ts(N*): симметрично вокруг offset (2 → offset ∓ gap/2)."""
    s = max(1, int(series))
    return [offset + (k - (s - 1) / 2.0) * gap for k in range(s)]


# ── подготовка выстрела ──────────────────────────────────────────────────────

def _lanes() -> list:
    """Кошельки Morpho (setOperator на контракте Moonwell — L4) по убыванию баланса.
    R2: под MOONWELL_LANE_RESERVE — мимо полос с ждущим выстрелом SVR_SHOT (все заняты — как есть)."""
    from cache import operator_pool as _op_pool
    from core.adapters import registry as _reg
    adapter = _reg.get_adapter("morpho")
    own = own_lanes()
    if own is not None:                           # MWL: свои полосы Moonwell — мимо пустого пула Morpho
        pool = own
    else:
        pool = [a for a in adapter.pool_operators if _op_pool.is_registered(a)]
    pool = _op_pool.fit_lanes(pool)
    if bool(getattr(config, "MOONWELL_LANE_RESERVE", True)):
        try:
            from workers.svr_shot import held_operator_addresses as _svr_held
            held = _svr_held()
        except Exception:
            held = set()
        free = [a for a in pool if a.address.lower() not in held]
        pool = free or pool
    return sorted(pool, key=lambda a: -_op_pool.get_balance_wei(a.address))


_own_lock = threading.Lock()
_own_accts: dict = {}                     # MWL: адрес → acct (зарегистрирован в operator_pool) | None (не годен)


def _own_conflicts() -> set:
    """MWL: полосы, чей nonce держат условные цепочки, — Moonwell их не берёт."""
    out = {str(getattr(config, k, "") or "").strip().lower() for k in ("V6_LANE", "MW_VT_LANE", "V6_VT_LEFT_LANE",
                                                                       "MW_CV_LANE")}
    out |= {a.lower() for a in (getattr(config, "V6_VT_EXTRA_LANES", ()) or ())}
    out |= {a.lower() for a in (getattr(config, "MW_CV_ALL_LANES", ()) or ())}      # MCV4: все полосы MCV
    out |= {a.lower() for a in (getattr(config, "MW_VT_ALL_LANES", ()) or ())}      # MV2L: все полосы MVT
    return {a for a in out if a}


def own_lanes() -> list | None:
    """MWL (13.11): зарегистрированные свои полосы Moonwell (MOONWELL_OWN_LANES); None — не заданы (пул Morpho как было).
    Регистрация — nonce с цепи (pending), один раз; не ключ Morpho / конфликт с условной полосой — пропуск с логом."""
    want = tuple(getattr(config, "MOONWELL_OWN_LANES", ()) or ())
    if not want:
        return None
    from cache import operator_pool as _op_pool
    from core.adapters import registry as _reg
    out = []
    bad = _own_conflicts()
    for addr in want:
        a = addr.lower()
        if a in _own_accts:
            if _own_accts[a] is not None:
                out.append(_own_accts[a])
            continue
        with _own_lock:
            if a in _own_accts:
                if _own_accts[a] is not None:
                    out.append(_own_accts[a])
                continue
            if a in bad:
                print(f"[MW] own lane {a[:10]} — занята условной цепочкой (V6/LEFT/MVT/EXTRA), пропущена")
                _own_accts[a] = None
                continue
            acct = next((x for x in _reg.get_adapter("morpho")._operators if x.address.lower() == a), None)
            if acct is None:
                print(f"[MW] own lane {a[:10]} не среди ключей Morpho — пропущена")
                _own_accts[a] = None
                continue
            if not _op_pool.is_registered(acct):
                n = None
                try:
                    from services.receipt_collector import chain_pending_nonce
                    n = chain_pending_nonce(acct.address)
                except Exception:
                    n = None
                if n is None:
                    print(f"[MW] own lane {a[:10]} nonce не прочитан — позже")
                    continue                      # не кэшируем: повтор на следующем вызове
                _op_pool.register(acct, int(n))
                print(f"[MW] own lane {acct.address[:10]} registered nonce={n}")
            _own_accts[a] = acct
            out.append(acct)
    return out


def warm_own_lanes() -> None:
    """MWL: регистрация своих полос на старте Moonwell (не в горячем пути первого выстрела)."""
    try:
        own = own_lanes()
        if own is not None:
            print(f"[MW] own lanes: {[a.address[:10] for a in own]}")
    except Exception as e:
        print(f"[MW] own lanes error: {type(e).__name__}: {str(e)[:120]}")


def held_operator_addresses() -> set:
    """R2 (BR15a): полосы (lower) с подписанными, ещё не ушедшими выстрелами Moonwell. OCR2 держит подпись
    ~9–10 с до t_send — снайпер, взявший nonce над ней, стоит за нами (класс 08.10 04:21)."""
    with _lock:
        return {e["operator"].address.lower() for e in _entries
                if e.get("status") == "signed" and e.get("operator") is not None}


def _committed_wei(address: str, now: float | None = None) -> int:
    """R1: сколько баланса полосы уже держат наши выстрелы: gas × maxFee подписанных и недавно ушедших
    (до посадки; нода считает overdraft по сумме ожидающих tx отправителя)."""
    a, now = address.lower(), time.time() if now is None else now
    hold = float(getattr(config, "MOONWELL_COMMIT_HOLD_SEC", 6.0))
    with _lock:
        return sum(int(e.get("cost_wei") or 0) for e in _entries
                   if e.get("operator") is not None and e["operator"].address.lower() == a
                   and (e.get("status") == "signed"
                        or (e.get("status") == "sent" and now - float(e.get("t_fired") or 0) <= hold)))


def _pick_lane(lanes: list, start: int, gas_limit: int) -> tuple:
    """R1: полоса для выстрела — по кругу от start; первая без наших ждущих выстрелов, иначе — с наибольшим
    свободным балансом. Возврат (op, свободный баланс wei; 0 — неизвестен) или (None, 0) — все в overdraft."""
    from cache import operator_pool as _op_pool
    min_net = int(getattr(config, "BASE_MIN_GAS_PRICE_WEI", int(0.005e9)))
    floor = int(getattr(config, "GAS_TIP_FLOOR_WEI", int(0.002e9)))
    need = int(gas_limit) * (min_net + floor)              # меньше — не подписать ничем (clamp_fee_to_balance)
    order = [lanes[(start + i) % len(lanes)] for i in range(len(lanes))]
    best, best_free, unknown = None, -1, None
    for op in order:
        bal = int(_op_pool.get_balance_wei(op.address) or 0)
        held = _committed_wei(op.address)
        if bal <= 0:                                       # баланс неизвестен — fail-open, как G5
            if not held:
                return op, 0
            unknown = unknown or op
            continue
        # LC (29.10): общий учёт полосы — и свои подписи, и SVR/реактивные tx, ещё не севшие
        free = _op_pool.free_balance_wei(op.address) if _op_pool._lc_on() else bal - held
        if free < need:
            continue
        if not held:
            return op, free
        if free > best_free:
            best, best_free = op, free
    if best is not None:
        return best, best_free
    return (unknown, 0) if unknown is not None else (None, 0)


def cand_pairs(cand: dict) -> list:
    """Пары кандидата к плану: лучшая по оракулу + запасные (R3; при MW-REST — до PAIR_PLAN_MAX)."""
    if not getattr(config, "MOONWELL_PAIR_FALLBACK", True):
        return [cand["pair"]]
    return [cand["pair"]] + list(cand.get("alts") or [])


def best_plan(pairs: list, markets: dict, **kw) -> tuple:
    """(план, пара, ошибка). MW-REST: план каждой пары, лучшая по est_usd (рынок пулов, а не оракул — залог
    cbETH 15.02: оракул $3, план $65k). Иначе R3: первая пара с маршрутом по порядку премии оракула."""
    by_plan = bool(getattr(config, "MOONWELL_PAIR_BY_PLAN", False))
    best, best_pair, err = None, pairs[0] if pairs else None, None
    for p in pairs:
        try:
            pl = plan(p, markets, **kw)
        except NoRoute as e:
            err = e if err is None else err
            continue
        except ValueError as e:
            err = err or NoRoute(str(e))
            continue
        if best is None or pl["est_usd"] > best["est_usd"]:
            best, best_pair = pl, p
        if not by_plan:
            break
    return best, best_pair, err


# ── кэш рынка залога (MWCL, 13.11) ───────────────────────────────────────────
# 13.11 13:32: три выстрела по одному кэшу cbETH ≈$109, каждый с repay $227; кэш выбрали конкуренты за 3 блока,
# контракт урезал redeem до остатка 0.00003 cbETH → ProfitTooLow ×3, −$16.8 чаевыми. Кэш — общий бюджет: размер
# режется под кэш сейчас (тик + пуши) минус занятое выстрелами за MOONWELL_CASH_CLAIM_SEC.
_cash_claims: dict = {}
_claims_lock = threading.RLock()              # кэп + план + занятие — атомарно между потоками arm


def claimed_cash(m: str, now: float | None = None) -> int:
    now = time.time() if now is None else now
    win = float(getattr(config, "MOONWELL_CASH_CLAIM_SEC", 3.0))
    with _claims_lock:
        xs = [x for x in _cash_claims.get(m.lower(), []) if now - x[0] <= win]
        _cash_claims[m.lower()] = xs
        return sum(r for _t, r in xs)


def claim_cash(m: str, redeem: int, now: float | None = None) -> tuple:
    x = (time.time() if now is None else now, int(redeem))
    with _claims_lock:
        _cash_claims.setdefault(m.lower(), []).append(x)
    return (m.lower(), x)


def unclaim_cash(token: tuple | None) -> None:
    if not token:
        return
    with _claims_lock:
        try:
            _cash_claims.get(token[0], []).remove(token[1])
        except ValueError:
            pass


def _cash_of(book, m: str) -> int | None:
    try:
        from workers import moonwell_worker as _mw
        return _mw.cash_now(book, m)
    except Exception:
        return None


def cash_cap_pairs(pairs: list, book, now: float | None = None) -> list:
    """Пары с размером под свободный кэш рынка залога; пара без кэша выпадает. Один рынок (долг = залог) —
    как есть: наше погашение само входит в кэш (MWC в liquidation_quote)."""
    if not getattr(config, "MOONWELL_CASH_GATE", True) or book is None:
        return pairs
    frac = float(getattr(config, "MOONWELL_CASH_GATE_FRAC", 0.98))
    out = []
    for p in pairs:
        mc = p["m_coll"].lower()
        if mc == p["m_loan"].lower():
            out.append(p)
            continue
        cash = _cash_of(book, mc)
        if cash is None:
            out.append(p)
            continue
        lim = int(max(0, cash - claimed_cash(mc, now)) * frac)
        q = p["quote"]
        red = int(q.get("redeem") or 0)
        if red <= lim:
            out.append(p)
            continue
        if lim <= 0 or red <= 0:
            continue
        k_num, k_den = lim, red
        q2 = {**q, "repay": int(q["repay"]) * k_num // k_den, "seize": int(q.get("seize", 0)) * k_num // k_den,
              "ours": int(q.get("ours", 0)) * k_num // k_den, "redeem": lim, "limit": 2}
        if q2["repay"] <= 0:
            continue
        k = k_num / k_den
        out.append({**p, "quote": q2, "repay_usd": p["repay_usd"] * k, "redeem_usd": p["redeem_usd"] * k,
                    "gross_usd": p["gross_usd"] * k, "cash_capped": True})
    return out


def cash_gone(e: dict, now: float | None = None) -> bool:
    """Перед отправкой: кэша рынка залога меньше MOONWELL_CASH_GATE_SEND_FRAC нашего redeem — tx почти наверняка
    ProfitTooLow с полными чаевыми. Не знаем кэш — не режем."""
    if not getattr(config, "MOONWELL_CASH_GATE", True):
        return False
    pair = e.get("pair") or {}
    mc = str(pair.get("m_coll") or "").lower()
    if not mc or mc == str(pair.get("m_loan") or "").lower():
        return False
    try:
        from workers import moonwell_worker as _mw
        book = _mw._book
    except Exception:
        return False
    cash = _cash_of(book, mc) if book is not None else None
    if cash is None:
        return False
    need = int((e.get("plan") or {}).get("redeem") or 0)
    return need > 0 and cash < need * float(getattr(config, "MOONWELL_CASH_GATE_SEND_FRAC", 0.5))


def arm(cand: dict, book, *, kind: str, t_sends: list[float], ts_target: int, n_target: int,
        prices: dict | None = None, round_key=None, lane_idx: int = 0) -> list:
    """Один кандидат → план, calldata и (live) подписанные выстрелы. Возвращает записи (для тестов).
    lane_idx — индекс кандидата в раунде (R1: полоса по кругу от него)."""
    mode = config.moonwell_mode()
    borrower = cand["borrower"]
    with book._lock:
        markets = dict(book.markets)
        li = book.liquidation_incentive
    with _claims_lock:                                   # MWCL: два arm по одному кэшу не займут его дважды
        pairs = cash_cap_pairs(cand_pairs(cand), book)
        if not pairs:
            _skip("cash_gone", f"{borrower[:10]} кэш залога выбран (тик + пуши − занятое выстрелами)", borrower)
            return []
        pl, pair, err = best_plan(pairs, markets)
        if pl is not None and kind == "ocr2" and getattr(config, "MOONWELL_OCR2_RACE_LEGS", False):
            pl = race_legs(pl, pair, markets, pct=_ocr2_tip_pct(), tag="MW_SHOT", borrower=borrower,
                           max_loss=float(getattr(config, "MOONWELL_PAID_LEG_RACE_MAX_LOSS", 0.10)))   # MW-E2
        token = (claim_cash(pair["m_coll"], pl["redeem"])
                 if pl is not None and pair["m_coll"].lower() != pair["m_loan"].lower() else None)
    if pl is None:
        _skip(getattr(err, "reason", "no_route"), f"{borrower[:10]} {err}"
              + (f" (+{len(pairs) - 1} запасных)" if len(pairs) > 1 else ""), borrower)
        return []
    if (pair["m_coll"], pair["m_loan"]) != (cand["pair"]["m_coll"], cand["pair"]["m_loan"]):
        print(f"[MW_SHOT] pair {'by plan' if config.MOONWELL_PAIR_BY_PLAN else 'fallback'} {borrower[:10]} {cand['pair']['coll_sym']}/{cand['pair']['loan_sym']} "
              f"→ {pair['coll_sym']}/{pair['loan_sym']}")
    group = _arm_planned(cand, pl, pair, markets, li, mode=mode, kind=kind, t_sends=t_sends, ts_target=ts_target,
                         n_target=n_target, round_key=round_key, lane_idx=lane_idx)
    if not group:
        unclaim_cash(token)
    return group


def arm_paid(cand: dict, book, *, wrappers: dict, t_sends: list[float], ts_target: int, n_target: int,
             round_key=None, lane_idx: int = 0, now: float | None = None, hold_until: float | None = None) -> list:
    """MW-PAID: transmit OCR2-обёртки → кандидат с залогом на ней (wrappers: mToken → обёртка) стреляет сейчас
    платным путём, если оценка ≥ MOONWELL_PAID_MIN_USD; иначе — обычный выстрел к N* (t_sends).
    hold_until (MW-PAID-D, Dual): платный выстрел подписывается сейчас и ждёт до hold_until или fire_now (разлок
    Atlas); ниже порога — ничего, кандидат остаётся выбору N* в MW-D."""
    borrower = cand["borrower"]
    with book._lock:
        markets = dict(book.markets)
        li = book.liquidation_incentive
    wr = {m.lower(): w for m, w in (wrappers or {}).items() if w}
    pl = pair = token = None
    with _claims_lock:
        pairs = [paid_pair(p) for p in cash_cap_pairs(cand_pairs(cand), book) if p["m_coll"].lower() in wr]
        if pairs:
            pl, pair, _err = best_plan(pairs, markets)
            if pl is not None and pair["m_coll"].lower() != pair["m_loan"].lower():
                token = claim_cash(pair["m_coll"], pl["redeem"])
    extra = int(config.MOONWELL_PAID_GAS_EXTRA)
    if pl is not None:
        extra_usd = pl["gas_usd"] * extra / pl["gas"] if pl["gas"] else 0.0
        pl = {**pl, "gas": pl["gas"] + extra, "gas_usd": pl["gas_usd"] + extra_usd,
              "est_usd": pl["est_usd"] - extra_usd}
        pl = _paid_race_legs(pl, pair, markets, borrower, extra)
    if pl is None or pl["est_usd"] < float(config.MOONWELL_PAID_MIN_USD):
        unclaim_cash(token)
        if pl is not None:
            print(f"[MW_SHOT] paid skip {borrower[:10]} {pair['coll_sym']}/{pair['loan_sym']} "
                  f"est=${pl['est_usd']:.2f} < ${float(config.MOONWELL_PAID_MIN_USD):g} → ждём N*")
        if hold_until is not None:
            return []
        return arm(cand, book, kind="ocr2", t_sends=t_sends, ts_target=ts_target, n_target=n_target,
                   round_key=round_key, lane_idx=lane_idx)
    t0 = (time.time() if now is None else now) if hold_until is None else hold_until
    group = _arm_planned(cand, pl, pair, markets, li, mode=config.moonwell_mode(), kind="paid", t_sends=[t0],
                         ts_target=ts_target, n_target=n_target, round_key=round_key, lane_idx=lane_idx,
                         wrapper=wr[pair["m_coll"].lower()])
    if not group:
        unclaim_cash(token)
    return group


def _ocr2_tip_pct() -> float:
    """Процент оценки на ставку обычного выстрела (как _sign_series: MOONWELL_TIP_PROFIT_PCT, иначе общий)."""
    pct = getattr(config, "MOONWELL_TIP_PROFIT_PCT", None)
    return float(pct if pct is not None else getattr(config, "GAS_TIP_PROFIT_PCT", 0.15))


def early_shift(kind: str, tip_wei: int, base_wei: int, eth_usd: float) -> tuple[float, float]:
    """MW-E1: (на сколько секунд раньше слать, цена посадки в N*−1 $). Только ocr2; 0 — если выкл. или Skipped
    в N*−1 дороже MOONWELL_EARLY_MAX_SKIP_USD (нет цены ETH — не рискуем)."""
    sec = float(getattr(config, "MOONWELL_OCR2_EARLY_SEC", 0.0) or 0.0)
    skip_usd = int(getattr(config, "MOONWELL_SKIP_GAS", 500000)) * (int(base_wei) + int(tip_wei)) / 1e18 \
        * float(eth_usd or 0.0)
    if kind != "ocr2" or sec <= 0 or eth_usd <= 0:
        return 0.0, skip_usd
    return (sec if skip_usd <= float(getattr(config, "MOONWELL_EARLY_MAX_SKIP_USD", 0.0)) else 0.0), skip_usd


def _paid_tip_gwei(est_usd: float, gas: int, eth_usd: float) -> float:
    """Ставка платного на единицу газа, как её даст get_fire_tip_wei (процент оценки / ожидаемый газ)."""
    pct = getattr(config, "MOONWELL_PAID_TIP_PCT", None)
    if pct is None:
        pct = getattr(config, "MOONWELL_TIP_PROFIT_PCT", None)
    if pct is None:
        pct = float(getattr(config, "GAS_TIP_PROFIT_PCT", 0.15))
    if est_usd <= 0 or gas <= 0 or eth_usd <= 0:
        return 0.0
    return float(pct) * est_usd / eth_usd * 1e18 / gas / 1e9


def _paid_race_legs(pl: dict, pair: dict, markets: dict, borrower: str, extra: int) -> dict:
    """MW-RQ2: платный разлок — гонка ставок за голову кадра, газ стоит нашу ставку (AERO 26.10: 0.66 gwei при
    базе 0.005), а роутер при EXCL_GAS дробит продажу на ноги бесплатно (3 ноги = 1.06M из 3.1M газа; конкурент
    0xcbE8B450 весь выстрел — 2.0M). Второй план: газ ног по ставке гонки; берём его, если ставка на газ выше
    (порядок в кадре — по tip), а оценка не ниже 1 − MOONWELL_PAID_LEG_RACE_MAX_LOSS. 0 — как было."""
    if not getattr(config, "MOONWELL_PAID_LEG_RACE", False) or not pl.get("legs"):
        return pl
    eth = _eth_usd(markets)
    race = _paid_tip_gwei(pl["est_usd"], pl["gas"], eth)
    if race <= 0:
        return pl
    try:
        alt = plan(pair, markets, leg_gwei=race)
    except Exception as e:                       # noqa: BLE001 — второй план не повод терять первый
        if not isinstance(e, ValueError):
            print(f"[MW_SHOT] paid legs {borrower[:10]}: {type(e).__name__}: {str(e)[:100]}")
        return pl
    extra_usd = alt["gas_usd"] * extra / alt["gas"] if alt["gas"] else 0.0
    alt = {**alt, "gas": alt["gas"] + extra, "gas_usd": alt["gas_usd"] + extra_usd,
           "est_usd": alt["est_usd"] - extra_usd}
    race_alt = _paid_tip_gwei(alt["est_usd"], alt["gas"], eth)
    floor = pl["est_usd"] * (1.0 - float(getattr(config, "MOONWELL_PAID_LEG_RACE_MAX_LOSS", 0.10)))
    use = race_alt > race and alt["est_usd"] >= floor
    print(f"[MW_SHOT] paid legs {borrower[:10]} race={race:.4f}→{race_alt:.4f}gwei gas={pl['gas']}→{alt['gas']} "
          f"legs={len(pl['legs'])}→{len(alt['legs'])} est=${pl['est_usd']:.2f}→${alt['est_usd']:.2f} "
          f"use={int(use)}")
    return alt if use else pl


def _arm_planned(cand: dict, pl: dict, pair: dict, markets: dict, li, *, mode: str, kind: str, t_sends: list[float],
                 ts_target: int, n_target: int, round_key=None, lane_idx: int = 0, wrapper: str = "") -> list:
    borrower = cand["borrower"]
    cand = {**cand, "pair": pair, "liq_bonus": max(0.0, li / EXP - 1.0) if li else 0.07}
    with _lock:
        _stats["planned"] += 1
    # MTK: уже взят чужим — tx = MoonwellSkipped(healthy). Реактивный (пути 5/7, MW-REST — добор остатка
    # после чужой ликвидации) не держим: его допускает предпроверка контракта по latest, она точнее метки.
    tk = taken_recently(borrower) if kind != "reactive" else None
    if tk is not None:
        _skip("taken", f"{borrower[:10]} {pair['coll_sym']}/{pair['loan_sym']} взят чужим в блоке {tk[0]} "
              f"{time.time() - tk[1]:.1f}s назад", borrower)
        return []
    if pl["est_usd"] < float(config.MOONWELL_MIN_PROFIT_USD):
        _skip("low_profit", f"{borrower[:10]} {pair['coll_sym']}/{pair['loan_sym']} est=${pl['est_usd']:.2f}", borrower)
        return []
    min_profit_raw = int(float(config.MOONWELL_MIN_PROFIT_ONCHAIN_USD) / (pair["p_loan"] / 1e36)) \
        if pair["p_loan"] else 0
    deadline = int(ts_target) + int(config.MOONWELL_DEADLINE_SEC)
    if kind == "reactive" and mode == "live" and config.MOONWELL_STALE_GUARD and time.time() >= deadline:
        # MWRV2: очередь подготовки/долгий проход — дедлайн уже прошёл, tx = гарантированный MoonwellSkipped(4)
        _skip("stale_target", f"{borrower[:10]} N={n_target} deadline {deadline} < now {time.time():.0f}", borrower)
        return []
    if wrapper:
        calldata = encode_liquidate_paid(pair["m_loan"], pair["m_coll"], borrower, pl["repay"], min_profit_raw,
                                         deadline, wrapper, pl["legs"], markets, floor_redeem(pl), floor_debt(pair))
    else:
        calldata = encode_liquidate(pair["m_loan"], pair["m_coll"], borrower, pl["repay"], min_profit_raw,
                                    deadline, pl["legs"], markets, floor_redeem(pl), floor_debt(pair))
    gas_limit = min(int(config.MOONWELL_GAS_LIMIT_MAX), int(pl["gas"] * 1.3))
    head = (f"{kind} N={n_target} borrower={borrower} {pair['coll_sym']}/{pair['loan_sym']} "
            f"repay=${usd(pl['repay'], pair['p_loan']):,.2f} est=${pl['est_usd']:,.2f} "
            f"gas={pl['gas']} legs={len(pl['legs'])} hf={cand.get('hf', 0):.4f}"
            + (f" wrapper={wrapper[:10]}" if wrapper else ""))
    if mode != "live":
        e = {"kind": kind, "borrower": borrower, "pair": pair, "plan": pl, "status": "shadow",
             "n_target": n_target, "t_sends": list(t_sends), "calldata": calldata, "round": round_key,
             "t_armed": time.time()}
        with _lock:
            _stats["would_fire"] += 1
            _remember(e)
        print(f"[MW_SHOT] would fire {head} send_in={min(t_sends) - time.time():+.2f}s")
        return [e]
    return _sign_series(cand, pl, calldata, gas_limit, t_sends, kind, n_target, round_key, head, lane_idx)


def _remember(e: dict) -> None:
    _entries.append(e)
    if len(_entries) > _ENTRIES_MAX:
        del _entries[:len(_entries) - _ENTRIES_MAX]


def payback(est_usd: float, exp_gas: int, tip_wei: int, base_wei: int, eth_usd: float) -> tuple:
    """MPB (07.11): (окупается?, ожидаемый газ $). Прибыль без газа ≥ MOONWELL_PAYBACK_MULT × exp_gas × (base + tip).
    Выкл. (MULT ≤ 0) или нет цены ETH — не режем."""
    mult = float(getattr(config, "MOONWELL_PAYBACK_MULT", 0.0) or 0.0)
    cost = int(exp_gas) * (int(base_wei) + int(tip_wei)) / 1e18 * float(eth_usd or 0.0)
    if mult <= 0 or cost <= 0:
        return True, cost
    return float(est_usd or 0.0) >= mult * cost, cost


def _base_wei_now() -> int:
    from cache.gas_cache import get_gas_price
    return int(max(float(get_gas_price() or 0.0), 0.001) * 1e9)


def _eth_usd_now() -> float:
    from cache.price_cache import get_price
    return float(get_price("WETH") or 0.0)


def _sign_series(cand, pl, calldata, gas_limit, t_sends, kind, n_target, round_key, head, lane_idx=0) -> list:
    from cache import operator_pool as _op_pool
    from cache.execution_state import clear_execution, try_claim
    from cache.gas_cache import get_fire_fee_params_wei
    from workers import sniper_broadcast as _sb
    borrower = cand["borrower"]
    if _sb._hot_loop is None:
        _skip("no_hot_loop", "broadcast loop не поднят")
        return []
    if min(t_sends) - time.time() < -float(config.MOONWELL_LATE_SEC):
        _skip("too_late", f"{borrower[:10]} t_send прошёл", borrower)
        return []
    lanes = _lanes()
    if not lanes:
        _skip("no_operator", "нет зарегистрированных кошельков Morpho", borrower)
        return []
    if not try_claim(borrower):
        _skip("claimed", borrower[:10], borrower)
        return []
    from web3 import Web3
    group: list = []
    by_lane = bool(getattr(config, "MOONWELL_LANE_BY_CANDIDATE", True))
    series = max(1, len(t_sends))
    tip_pct = getattr(config, "MOONWELL_TIP_PROFIT_PCT", None)
    if kind == "paid" and getattr(config, "MOONWELL_PAID_TIP_PCT", None) is not None:
        tip_pct = config.MOONWELL_PAID_TIP_PCT        # MW-RQ: гонка за голову кадра после transmit
    if (isinstance(round_key, tuple) and round_key and round_key[0] == "cash_push"
            and getattr(config, "MOONWELL_CASH_PUSH_TIP_PCT", None) is not None):
        tip_pct = config.MOONWELL_CASH_PUSH_TIP_PCT   # MWCL: реверт по выбранному кэшу = все чаевые (13.11 −$16.8)
    with _sign_lock:
        for k, t_send in enumerate(sorted(t_sends)):
            if by_lane:                                   # R1: кандидат раунда → своя полоса, серия — соседние
                op, free = _pick_lane(lanes, int(lane_idx) * series + k, gas_limit)
                if op is None:
                    _skip("overdraft", f"{borrower[:10]} все полосы заняты выстрелами раунда", borrower)
                    continue
            else:
                op = lanes[k % len(lanes)]
                free = _op_pool.free_balance_wei(op.address)          # LC (29.10)
            nonce = _op_pool.allocate_nonce_for(op)
            if nonce < 0:
                _skip("no_nonce", op.address[:10], borrower)
                continue
            try:
                fees = get_fire_fee_params_wei(config.GAS_MULTIPLIER_ATTACK, est_profit_usd=pl["est_usd"],
                                               gas_limit=gas_limit, balance_wei=free, race=True,
                                               expected_gas=pl["gas"], tip_pct=tip_pct)
                tx = {"to": Web3.to_checksum_address(config.MOONWELL_CONTRACT_ADDRESS), "data": calldata,
                      "gas": gas_limit, "nonce": nonce, "chainId": config.CHAIN_ID, **fees}
                if "maxFeePerGas" in fees:
                    tx["type"] = 2
                raw_tx = bytes(op.sign_transaction(tx).raw_transaction)
            except Exception as ex:                  # noqa: BLE001
                _op_pool.reset_nonce_for(op, nonce)
                _skip("sign_error", f"{borrower[:10]} {type(ex).__name__}: {str(ex)[:80]}", borrower)
                continue
            tip = int(fees.get("maxPriorityFeePerGas", fees.get("gasPrice", 0)))
            tip_1559 = tip if "maxPriorityFeePerGas" in fees else 0
            base_w = _base_wei_now() if "maxPriorityFeePerGas" in fees else int(fees.get("gasPrice", 0))
            eth_now = _eth_usd_now()
            ok_pb, gas_exp_usd = payback(pl["est_usd"], pl["gas"], tip_1559, base_w, eth_now)
            if not ok_pb:                               # MPB: прибыль не покрывает газ при этой ставке
                _op_pool.reset_nonce_for(op, nonce)
                _skip("gas_payback", f"{borrower[:10]} est=${pl['est_usd']:.2f} < "
                      f"{float(config.MOONWELL_PAYBACK_MULT):g}×газ ${gas_exp_usd:.2f} "
                      f"(tip {tip / 1e9:.3f}gwei, газ {pl['gas']})", borrower)
                continue
            early, skip_usd = early_shift(kind, tip_1559, base_w, eth_now)          # MW-E1
            t_send -= early
            cost = gas_limit * int(fees.get("maxFeePerGas", fees.get("gasPrice", 0)))
            _op_pool.commit_spend(op.address, nonce, cost)                # LC (29.10)
            e = {"kind": kind, "borrower": borrower, "pair": cand["pair"], "plan": pl, "operator": op,
                 "nonce": nonce, "raw_tx": raw_tx, "tx_hash": "0x" + Web3.keccak(primitive=raw_tx).hex().removeprefix("0x"),
                 "t_send": t_send, "t_signed": time.time(), "t_armed": time.time(), "tip_wei": tip, "gas": gas_limit,
                 "cost_wei": cost, "status": "signed", "n_target": n_target, "round": round_key, "group": group,
                 "hf": float(cand.get("hf", 0.0) or 0.0), "liq_bonus": cand.get("liq_bonus", 0.07),
                 "early_sec": early, "skip_usd": skip_usd}
            group.append(e)
            with _lock:                                   # видно следующему выбору полосы (_committed_wei)
                _stats["signed"] += 1
                _remember(e)
    if not group:
        clear_execution(borrower)
        return []
    for e in group:
        direct = e["t_send"] <= time.time() + 0.005 and _direct(e)    # SEQ-MW: сразу — мимо loop
        print(f"[MW_SHOT] live signed {head} tip={e['tip_wei'] / 1e9:.4f}gwei op={e['operator'].address[:10]} "
              f"nonce={e['nonce']} send_in={e['t_send'] - time.time():+.2f}s tx={e['tx_hash'][:14]}"
              + (f" early={'-%.2fs' % e['early_sec'] if e['early_sec'] else 'off'} skip≈${e['skip_usd']:.2f}"
                 if e["kind"] == "ocr2" and getattr(config, "MOONWELL_OCR2_EARLY_SEC", 0) else "")
              + f"{' direct' if direct else ''}{_prep_note()}")
        asyncio.run_coroutine_threadsafe(fire_at(e), _sb._hot_loop)
    try:
        import services.fire_log as _fl
        _fl.mark_fire(f"mw_{n_target}_{borrower[:10]}", borrower, f"mw_{kind} n={len(group)}", group[0]["t_send"])
    except Exception:
        pass
    return group


def fire_now(borrower: str, n_target: int | None = None) -> int:
    """R6: цена раунда уже применена (чужой платный разлок до N*) — подписанные выстрелы заёмщика уходят
    сейчас, а не в t_send. Возвращает число разбуженных (0 — подписанного нет: снять подавление реактива)."""
    from workers import sniper_broadcast as _sb
    b, now, woke = borrower.lower(), time.time(), 0
    with _lock:
        ents = [e for e in _entries if e.get("borrower", "").lower() == b and e.get("status") == "signed"
                and not e.get("taken")                          # MTK: взятый чужим не будим
                and (n_target is None or e.get("n_target") == n_target)]
        for e in ents:
            if e["t_send"] > now:
                e["t_send"], e["early"] = now, True        # раньше чтения wake в fire_at — см. порядок там
                woke += 1
    for e in ents:
        if e.get("early"):
            _direct(e)                                     # SEQ-MW: разлок — в секвенсер сейчас, не через loop
    for e in ents:
        ev, loop = e.get("wake"), _sb._hot_loop
        if ev is not None and loop is not None:
            try:
                loop.call_soon_threadsafe(ev.set)
            except Exception:
                pass
    if woke:
        print(f"[MW_SHOT] early {b[:10]} N={n_target}: цена применена до N* — {woke} выстр. сейчас")
    return woke


def _release(e: dict, why: str) -> bool:
    """Отменить подписанный выстрел: nonce откатывается, только если он верхний на полосе."""
    from cache import operator_pool as _op_pool
    from cache.execution_state import clear_execution
    if _op_pool.is_registered(e["operator"]) and not _op_pool.release_if_top_for(e["operator"], e["nonce"]):
        return False
    e["status"] = why
    if all(x.get("status") not in ("signed", "sent") for x in e.get("group") or [e]):
        clear_execution(e["borrower"])
    return True


async def fire_at(e: dict) -> None:
    """В горячем loop'е: дождаться t_send и отправить подписанную tx."""
    import core.kill_switch as _ks
    from core.execution_paths import EXEC_PATH_PROTOCOL_MOONWELL
    from workers.sniper_broadcast import _fire_async_coro
    ev = asyncio.Event()
    e["wake"] = ev                                   # R6: сначала событие, потом t_send (fire_now — наоборот)
    delay = e["t_send"] - time.time()
    if delay > 0:
        try:
            await asyncio.wait_for(ev.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass
    now = time.time()
    with _lock:
        if e.get("status") != "signed":
            return
    abort = ""
    if e.get("t_direct"):
        pass                                             # SEQ-MW: уже в секвенсере — только рассылка
    elif e.get("taken"):
        abort = "taken"                                  # MTK: чужой LiquidateBorrow после подписи
    elif now - e["t_send"] > float(config.MOONWELL_LATE_SEC):
        abort = "late"
    elif _ks.mw_paused(now) or _ks.KILL_EVENT.is_set():      # KS-MW: своя пауза Moonwell
        abort = "kill_switch"
    elif cash_gone(e, now):
        abort = "cash_gone"                              # MWCL: Redeem/Borrow конкурентов выбрали кэш залога
    pair = e["pair"]
    if config.SNIPER_DRY_RUN:
        with _lock:
            _release(e, "dry_run")
            _stats["dry"] += 1
        print(f"[DRY_RUN] MW_SHOT FIRE {e['kind']} {e['borrower'][:10]} {pair['coll_sym']}/{pair['loan_sym']} "
              f"est=${e['plan']['est_usd']:.2f} at t_send{(now - e['t_send']) * 1000:+.0f}ms"
              f"{' (would abort: ' + abort + ')' if abort else ''}")
        return
    if abort:
        with _lock:
            released = _release(e, abort)
            if released:
                _stats["aborted"] += 1
        if released:
            print(f"[MW_SHOT] abort {abort} {e['borrower'][:10]} nonce={e['nonce']} откатан")
            return
        print(f"[MW_SHOT] abort {abort} {e['borrower'][:10]}: nonce {e['nonce']} подпёрт следующим — "
              f"отправляем (контракт вернёт MoonwellSkipped)")
    with _lock:
        if e.get("status") != "signed":
            return
        e["status"] = "sent"
        _stats["sent"] += 1
    e["t_fired"] = now
    pl = e["plan"]
    await _fire_async_coro(
        e["raw_tx"], e["borrower"], pl["est_usd"], e["hf"], now, e["t_signed"],
        pair["coll_sym"], pair["loan_sym"], EXEC_PATH_PROTOCOL_MOONWELL, 0.0, 0.0, e["nonce"],
        debt_to_cover_usd=usd(pl["repay"], pair["p_loan"]),
        liq_bonus=float(e.get("liq_bonus", 0.07)),
        trigger_reason=f"mw_{e['kind']}",
        operator_address=e["operator"].address,
        stages={"t_wake": e["t_signed"], "t_sign": e["t_signed"], "tip_gwei": e["tip_wei"] / 1e9,
                "tip_mode": f"mw_{e['kind']} at t_send{(now - e['t_send']) * 1000:+.0f}ms"},
    )
    print(f"[MW_SHOT] FIRE {e['kind']} {e['borrower'][:10]} {pair['coll_sym']}/{pair['loan_sym']} "
          f"tx={e['tx_hash'][:14]} est=${pl['est_usd']:.2f} at t_send{(now - e['t_send']) * 1000:+.0f}ms")


# ── сверка после N* ──────────────────────────────────────────────────────────

def parse_liquidate_borrow(log: dict) -> dict | None:
    """LiquidateBorrow(liquidator, borrower, repayAmount, mTokenCollateral, seizeTokens) — всё в data."""
    data = log.get("data") or "0x"
    if not isinstance(data, str):
        data = "0x" + bytes(data).hex()
    if len(data) < 2 + 64 * 5:
        return None
    w = [data[2 + 64 * i: 66 + 64 * i] for i in range(5)]
    tx = log.get("transactionHash") or ""
    if not isinstance(tx, str):
        tx = "0x" + bytes(tx).hex()
    bn = log.get("blockNumber") or 0
    ti = log.get("transactionIndex") or 0
    return {"liquidator": "0x" + w[0][24:], "borrower": "0x" + w[1][24:], "repay": int(w[2], 16),
            "m_coll": "0x" + w[3][24:], "m_loan": str(log.get("address") or "").lower(),
            "block": int(bn, 16) if isinstance(bn, str) else int(bn),
            "tx_index": int(ti, 16) if isinstance(ti, str) else int(ti), "tx": tx.lower()}


def verify_rows(round_info: dict, logs: list, receipts: dict) -> list[dict]:
    """Сверка по каждому кандидату раунда: кто взял (блок − N*, txIndex), где сели мы.
    receipts: tx_hash → (block, txIndex, status[, примечание]) наших выстрелов."""
    n_star = int(round_info["n_star"])
    wins: dict = {}
    for lg in logs:
        x = parse_liquidate_borrow(lg)
        if x:
            wins.setdefault(x["borrower"], []).append(x)
    our_contract = str(getattr(config, "MOONWELL_CONTRACT_ADDRESS", "") or "").lower()
    out = []
    for c in round_info.get("cands") or []:
        b = c["borrower"].lower()
        w = sorted(wins.get(b, []), key=lambda x: (x["block"], x["tx_index"]))
        our_txs = {h.lower() for h in c.get("tx_hashes") or []}
        winners = [{"liquidator": x["liquidator"],
                    "ours": (bool(our_contract) and x["liquidator"] == our_contract) or x["tx"] in our_txs,
                    "dn": x["block"] - n_star, "idx": x["tx_index"], "tx": x["tx"]} for x in w]
        ours = []
        for h in c.get("tx_hashes") or []:
            r = receipts.get(h)
            ours.append({"tx": h, "landed": r is not None, "dn": (r[0] - n_star) if r else None,
                         "idx": r[1] if r else None, "status": r[2] if r else None,
                         "note": (r[3] if r and len(r) > 3 else "") or ""})
        won = any(x["ours"] for x in winners)
        with _lock:
            _stats["verify"] += 1
            if ours and winners:
                _stats["won" if won else "lost"] += 1
        out.append({"borrower": c["borrower"], "pair_txt": c.get("pair_txt", ""), "est": float(c.get("est", 0) or 0),
                    "winners": winners, "ours": ours, "won": won})
    return out


def verify_round(round_info: dict, logs: list, receipts: dict) -> list[str]:
    """Строки журнала сверки (`[MW_SHOT] verify`) — по verify_rows."""
    return verify_lines(int(round_info["n_star"]), verify_rows(round_info, logs, receipts))


def verify_lines(n_star: int, rows: list[dict]) -> list[str]:
    """Строки журнала по готовым verify_rows (счётчики won/lost уже учтены — второй раз не считать)."""
    out = []
    for r in rows:
        wtxt = ", ".join(f"{x['liquidator'][:10]}{'(мы)' if x['ours'] else ''}@N*{x['dn']:+d}#{x['idx']}"
                         for x in r["winners"]) or "никто"
        otxt = ", ".join(f"{o['tx'][:10]}@" + (f"N*{o['dn']:+d}#{o['idx']} st={o['status']}" if o["landed"]
                                               else "нет квитанции") for o in r["ours"]) or "не стреляли"
        out.append(f"[MW_SHOT] verify N*={n_star} {r['borrower'][:10]} {r['pair_txt']} "
                   f"est=${r['est']:.2f} взял: {wtxt} | мы: {otxt}")
    return out
