"""MVT (06.11.2026): Moonwell путь 2 через validity tx — цепочка условных `liquidatePaid` на своей полосе.

Почему: после Denim реакция на transmit ложится в N+2 — туда же, куда платные разлоки конкурентов (cbXRP 2302,
06.11 07:31: `0xf34707e5` в T+2, tip 0.17). Условная tx секвенсера ложится в блок transmit сразу за ним (проба VT
23/23) — раньше всех. У Morpho это VT6/VT2 (первые деньги 06.11); у Moonwell VT2 был одной tx на всю полосу, без
WETH/cbBTC/cbXRP (считались Dual — FP) и на полосе с 0.0033 ETH (691 отказ по балансу) → выключен VTA 06.11.

Устройство (одна полоса MW_VT_LANE, вне пула выстрелов; капитал — с V6, решение владельца 06.11):
  • скан книги без RPC: для каждого агрегатора OCR2-обёрток (вкл. быстрый прокси Dual — FP) позиции, которые
    уходят в shortfall при падении цены залога в пределах MW_VT_REACH; порог answer — бисекция HF по ожидающей цене;
  • лучший агрегатор (сумма оценок) → цепочка до MW_VT_MAX_TXS условных liquidatePaid, nonce по УБЫВАНИЮ порога:
    условие tx k — answer(R+1) < thr_k (и ≠ 0), thr_1 ≥ thr_2 ≥ … ⇒ если истинно условие k, истинны и все до неё —
    цепочка ложится подряд; первая платит обёртке разлок, следующие берут по уже применённой цене (V3 — путь V1);
  • ставка tx — MW_VT_TIP_PCT × оценка / ожидаемый газ, [пол, потолок], дальше баланс полосы (секвенсер проверяет
    gas × maxFee каждой условной tx отдельно — проба VTC);
  • раунд R+1 пришёл без посадки / до истечения ≤ MW_VT_RENEW_LEAD_BLOCKS → замена тем же nonce на новый план
    (tip ×VT_REPLACE_BUMP, не выше MW_VT_RENEW_MAX_MULT × исходной — иначе пусть истечёт и встанет заново);
  • «легла» — по счётчику nonce цепи (квитанция только для строки/TG); после истечения свободные nonce — откат
    сверху вниз. Слоты агрегатора: OCR2 hotVars 0xb / карта 12, Dual 0xd / 17 — проверяются на старте актива.
Строки `[MVT] placed|replace|renew|landed|expired|status`; TG — как у VT2 («Ликвидация исполнена» / «Не взяли»).
Откат: `MW_VT_ENABLED=0` + restart.
"""
from __future__ import annotations

import threading
import time

import config

U192 = (1 << 192) - 1
U32 = 0xFFFFFFFF
ROUND_BIT = 48
_SEL_LATEST_ROUND = "0x668a0f02"
_SEL_LATEST_ANSWER = "0x50d25bcd"
LAYOUTS = ((0xB, 12), (0xD, 17))       # (hotVars, слот карты transmissions): OCR2, Dual — services/validity_tx

_lock = threading.Lock()
_lane_acct = [None]
_lane_lock = threading.Lock()
_layout: dict = {}                     # agg → (hot, p) | None (раскладка не совпала)
_chain: dict = {}                      # {"agg","asset","hot","p","round","entries":[...],"t","blocked"}
_scan_at = [0.0]
_wake = threading.Event()
_status_at = [0.0]
_day = {"date": "", "gas_usd": 0.0, "profit_usd": 0.0, "stopped": False}
_stats = {"placed": 0, "replaced": 0, "renewed": 0, "landed": 0, "won": 0, "expired": 0, "skips": {}}


class Lane:
    """MV2L (20.11): полоса MVT — свой кошелёк/nonce, своя цепочка, свой поток. only — символы залога (основная при
    MW_VT_LANE_ASSETS), exclude — их же для второй полосы (MW_VT_LANE2: всё остальное)."""

    def __init__(self, addr: str = "", only=None, exclude=None, name: str = ""):
        self.addr = (addr or "").strip().lower()
        self.only = set(only or ()) or None
        self.exclude = set(exclude or ()) or None
        self.name = name or self.addr[:10]
        self.acct = None
        self.chain: dict = {}
        self.scan_at = [0.0]
        self.wake = threading.Event()
        self.started = False


_MAIN = Lane(name="все")              # основная (MW_VT_LANE): состояние — модульные _chain/_scan_at/_wake
_MAIN.chain, _MAIN.scan_at, _MAIN.wake = _chain, _scan_at, _wake
_EXTRA: list = []


def lanes() -> list:
    """[основная] + [вторая, если заданы MW_VT_LANE_ASSETS и MW_VT_LANE2]."""
    assets = tuple(getattr(config, "MW_VT_LANE_ASSETS", ()) or ())
    _MAIN.addr = (getattr(config, "MW_VT_LANE", "") or "").strip().lower()
    _MAIN.only = set(assets) or None
    _MAIN.name = "/".join(assets) if assets else "все"
    l2 = (getattr(config, "MW_VT_LANE2", "") or "").strip().lower()
    if assets and l2 and l2 != _MAIN.addr:
        if not _EXTRA or _EXTRA[0].addr != l2:
            _EXTRA[:] = [Lane(l2, exclude=set(assets), name="прочие")]
    else:
        _EXTRA.clear()
    return [_MAIN] + _EXTRA


def _kw(ln) -> dict:
    """Аргумент полосы для внутренних вызовов: основной — без него (прежние сигнатуры, тесты)."""
    return {} if ln is None or ln is _MAIN else {"ln": ln}


def _scan_kw(ln) -> dict:
    ln = ln or _MAIN
    kw = {}
    if ln.only:
        kw["only"] = ln.only
    if ln.exclude:
        kw["exclude"] = ln.exclude
    return kw


def lane_ok(ln) -> bool:
    """Полоса не делит nonce с другими условными путями / своими выстрелами Moonwell."""
    a = ln.addr
    if not a:
        return False
    if getattr(config, "VT2_ENABLED", False) and (getattr(config, "VT2_LANE", "") or "").strip().lower() == a:
        return False
    others = {x.lower() for x in (getattr(config, "MW_CV_ALL_LANES", ()) or ())}
    others |= {x.lower() for x in (getattr(config, "MOONWELL_OWN_LANES", ()) or ())}
    others |= {str(getattr(config, k, "") or "").strip().lower() for k in ("V6_LANE", "V6_VT_LEFT_LANE")}
    others |= {x.lower() for x in (getattr(config, "V6_VT_EXTRA_LANES", ()) or ())}
    return a not in others


def enabled() -> bool:
    lane = (getattr(config, "MW_VT_LANE", "") or "").strip().lower()
    if not bool(getattr(config, "MW_VT_ENABLED", False)) or not lane:
        return False
    if config.moonwell_mode() != "live" or not getattr(config, "MOONWELL_PAID_UNLOCK", False) \
            or not getattr(config, "MOONWELL_CONTRACT_ADDRESS", ""):
        return False
    if getattr(config, "VT2_ENABLED", False) and (getattr(config, "VT2_LANE", "") or "").strip().lower() == lane:
        return False                   # одна полоса — один хозяин nonce
    try:
        from services import base_time as _bt
        return _bt.denim_on()
    except Exception:
        return False


def _skip(why: str) -> None:
    with _lock:
        _stats["skips"][why] = _stats["skips"].get(why, 0) + 1


def _rpc(method: str, params: list):
    from workers.vt2_transmit import _rpc as rpc
    return rpc(method, params)


# ── раскладка слотов агрегатора ────────────────────────────────────────────────

def tx_slot(round_id: int, p: int) -> int:
    from eth_utils import keccak
    return int.from_bytes(keccak(int(round_id).to_bytes(32, "big") + int(p).to_bytes(32, "big")), "big")


def layout(agg: str):
    """(hot, p) агрегатора: hotVars бит 48 == latestRound(), слот keccak(R, p) & U192 == latestAnswer(). Сбой RPC —
    None без кэша (повтор позже); несовпадение обеих раскладок — None в кэше (актив пропускается)."""
    a = (agg or "").lower()
    if a in _layout:
        return _layout[a]
    try:
        lr = int(_rpc("eth_call", [{"to": a, "data": _SEL_LATEST_ROUND}, "latest"]), 16)
        la = int(_rpc("eth_call", [{"to": a, "data": _SEL_LATEST_ANSWER}, "latest"]), 16)
        found = None
        for hot, p in LAYOUTS:
            r = (int(_rpc("eth_getStorageAt", [a, hex(hot), "latest"]), 16) >> ROUND_BIT) & U32
            if r <= 0 or r != lr:
                continue
            s = int(_rpc("eth_getStorageAt", [a, hex(tx_slot(r, p)), "latest"]), 16) & U192
            if s == la:
                found = (hot, p)
                break
    except Exception as e:                               # noqa: BLE001
        print(f"[MVT] layout {a[:10]} error: {type(e).__name__}: {str(e)[:80]}")
        return None
    _layout[a] = found
    print(f"[MVT] layout {a[:10]} " + (f"OK hot=0x{found[0]:x} p={found[1]}" if found else "MISMATCH — пропуск"))
    return found


def read_round(agg: str, hot: int) -> int:
    return (int(_rpc("eth_getStorageAt", [agg, hex(hot), "latest"]), 16) >> ROUND_BIT) & U32


def predicates(agg: str, p: int, round_next: int, thr_answer: int, ub: int, guard=None) -> list:
    """answer(R+1) ≠ 0 и < порога (цена залога упала за порог ликвидации), block ≤ ub; MVG — guard=(mToken займа,
    заёмщик, principal): accountBorrows[заёмщик].principal == прочитанному (взяли раньше / погасил → не включается)."""
    from services import validity_tx as _vt
    slot = tx_slot(round_next, p)
    out = [_vt.pred_storage(agg, slot, ">", 0, U192),
           _vt.pred_storage(agg, slot, "<", int(thr_answer), U192),
           _vt.pred_block("<=", int(ub))]
    if guard:
        from workers import mw_cash_vt as _mcv
        m_loan, borrower, principal = guard
        out.append(_vt.pred_storage(m_loan, _mcv.map_slot(borrower, _mcv.ACCOUNT_BORROWS_SLOT), "=", int(principal)))
    return out


def _guard_on() -> bool:
    return bool(getattr(config, "MW_VT_GUARD", True))


def _guard_rpc(method: str, params: list):
    """MVG: чтение стража — НЕ на publicnode (там уже ≈7/с: MVT, VT2G, MCV; предел карты RPC ≈4 Гц): сначала
    бесключевой mainnet.base.org (≈0.5/с), publicnode — запасной. Сбой обоих — исключение (цель не ставится)."""
    from services import validity_tx as _vt
    urls = [u for u in (getattr(config, "MW_VT_GUARD_RPC", "") or "https://mainnet.base.org").split(",") if u.strip()]
    urls.append(getattr(config, "RPC_PUBLICNODE", "") or config.RPC_NATIVE)
    err = None
    for u in urls:
        try:
            r = _vt._session.post(u.strip(), json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                                  timeout=2).json()
            if "result" in r:
                return r["result"]
            err = str(r.get("error"))[:120]
        except Exception as e:                           # noqa: BLE001
            err = f"{type(e).__name__}"
    raise RuntimeError(err or "guard rpc")


def _principals(items: list) -> dict:
    """MVG: principal долга каждой цели по цепи (параллельно); сбой — None (цель без стража не ставим)."""
    if not _guard_on():
        return {}
    from concurrent.futures import ThreadPoolExecutor
    from workers import mw_cash_vt as _mcv
    todo = [it for it in items if it.get("m_loan")]

    def one(it):
        try:
            slot = hex(_mcv.map_slot(it["borrower"], _mcv.ACCOUNT_BORROWS_SLOT))
            return it["borrower"], int(_guard_rpc("eth_getStorageAt", [it["m_loan"], slot, "latest"]), 16)
        except Exception:
            return it["borrower"], None
    if not todo:
        return {}
    with ThreadPoolExecutor(max_workers=min(6, len(todo))) as ex:
        return dict(ex.map(one, todo))


# ── полоса ───────────────────────────────────────────────────────────────────

def _lane(ln=None):
    if ln is not None and ln is not _MAIN:
        return _lane_extra(ln)
    if _lane_acct[0] is not None:
        return _lane_acct[0]
    want = (getattr(config, "MW_VT_LANE", "") or "").strip().lower()
    with _lane_lock:
        if _lane_acct[0] is not None:
            return _lane_acct[0]
        from cache import operator_pool as _op_pool
        from core.adapters.registry import get_adapter
        acct = next((a for a in get_adapter("morpho")._operators if a.address.lower() == want), None)
        if acct is None:
            print(f"[MVT] lane {want[:10]} не среди ключей Morpho — выключено")
            return None
        if not _op_pool.is_registered(acct):
            from services.receipt_collector import chain_pending_nonce
            n = chain_pending_nonce(acct.address)
            if n is None:
                n = int(_rpc("eth_getTransactionCount", [acct.address, "pending"]), 16)
            _op_pool.register(acct, int(n))
            print(f"[MVT] lane {acct.address[:10]} registered nonce={n}")
        _lane_acct[0] = acct
        return acct


def _lane_extra(ln):
    if ln.acct is not None:
        return ln.acct
    with _lane_lock:
        if ln.acct is not None:
            return ln.acct
        if not lane_ok(ln):
            print(f"[MVT] lane {ln.addr[:10]} ({ln.name}) делит nonce с другим путём — выключено")
            return None
        from cache import operator_pool as _op_pool
        from core.adapters.registry import get_adapter
        acct = next((a for a in get_adapter("morpho")._operators if a.address.lower() == ln.addr), None)
        if acct is None:
            print(f"[MVT] lane {ln.addr[:10]} ({ln.name}) не среди ключей Morpho — выключено")
            return None
        if not _op_pool.is_registered(acct):
            from services.receipt_collector import chain_pending_nonce
            n = chain_pending_nonce(acct.address)
            if n is None:
                n = int(_rpc("eth_getTransactionCount", [acct.address, "pending"]), 16)
            _op_pool.register(acct, int(n))
            print(f"[MVT] lane {acct.address[:10]} ({ln.name}) registered nonce={n}")
        ln.acct = acct
        return acct


def _base_wei() -> int:
    from cache.gas_cache import get_gas_price
    return int(max(float(get_gas_price() or 0.0), 0.001) * 1e9)


def _eth_usd() -> float:
    from cache.price_cache import get_price
    return float(get_price("WETH") or 0.0)


# ── скан книги ─────────────────────────────────────────────────────────────────

def _bisect_ratio(f, lo: float, hi: float, iters: int = 24) -> float:
    """f(x) — HF при цене ×x, монотонно растёт по x. Возвращает x, где HF пересекает 1 (между lo и hi)."""
    for _ in range(iters):
        mid = (lo + hi) / 2
        if f(mid) < 1.0:
            lo = mid
        else:
            hi = mid
    return hi


def pick_chain(items: list, max_txs: int) -> list:
    """Цели цепочки: max_txs самых ценных → порядок nonce по убыванию порога (первой срабатывает старшая)."""
    top = sorted(items, key=lambda it: -float(it["value"]))[:max(1, int(max_txs))]
    return sorted(top, key=lambda it: -int(it["thr"]))


# MVN (18.11): кэш ОТРИЦАТЕЛЬНОГО ответа скана. Тик раз в 1 с гонял best_plan → plan_split по каждой позиции
# у границы на каждой обёртке — почти всегда «целей нет» (no_target); поток mw_vt ≈2.5 с CPU/мин на троттлинге
# Lightsail. Помним только «план None / ниже MW_VT_MIN_USD» по отпечатку квот пар (корзины 5%, как SVC
# moonwell_worker._sv_key: долг/цена порога/кэш) — изменились квоты → пересчёт сразу, только пулы → не позже
# MW_VT_NEG_TTL_SEC. Положительный ответ НЕ кэшируется: план и calldata — всегда свежие. 0 — выкл.
_neg: dict = {}
_neg_lock = threading.Lock()
_neg_stats = {"hit": 0, "put": 0}


def _neg_key(borrower: str, agg: str, pairs: list, min_usd: float):
    if float(getattr(config, "MW_VT_NEG_TTL_SEC", 0.0) or 0.0) <= 0:
        return None
    from workers import moonwell_worker as mw
    k = mw._sv_key(pairs)
    return None if k is None else (str(borrower).lower(), str(agg).lower(), round(float(min_usd), 6), k)


def _neg_hit(key) -> bool:
    ttl = float(getattr(config, "MW_VT_NEG_TTL_SEC", 0.0) or 0.0)
    with _neg_lock:
        t = _neg.get(key)
        if t is not None and time.monotonic() - t < ttl:
            _neg_stats["hit"] += 1
            return True
    return False


def _neg_put(key) -> None:
    now = time.monotonic()
    ttl = float(getattr(config, "MW_VT_NEG_TTL_SEC", 0.0) or 0.0)
    with _neg_lock:
        _neg_stats["put"] += 1
        _neg[key] = now
        if len(_neg) > 20_000:
            for k in [k for k, t in _neg.items() if now - t >= ttl]:
                del _neg[k]


_scan_cache = {"t": 0.0, "res": None}
_scan_lock = threading.Lock()


def scan(only_agg: str | None = None, only=None, exclude=None) -> dict | None:
    """Лучший агрегатор для полосы: only — только эти символы залога, exclude — кроме этих (MV2L). only_agg —
    свежий скан одного агрегатора (замена тем же nonce). Скан всех — общий для полос, кэш MW_VT_SCAN_CACHE_SEC."""
    if only_agg:
        res = _scan_aggs(only_agg)
    else:
        with _scan_lock:
            now = time.time()
            if _scan_cache["res"] is None or now - _scan_cache["t"] > float(getattr(config, "MW_VT_SCAN_CACHE_SEC", 2.5)):
                _scan_cache.update(t=now, res=_scan_aggs(None))
            res = _scan_cache["res"]
    best = None
    for v in (res or {}).values():
        if only and v["asset"] not in only:
            continue
        if exclude and v["asset"] in exclude:
            continue
        if best is None or v["value"] > best["value"]:
            best = v
    return best


def _scan_aggs(only_agg: str | None = None) -> dict:
    """{agg: {"agg","asset","items":[{borrower, thr, value, calldata, gas, exp_gas, pair, usd_raw, m_loan}],"value"}}.
    Без RPC: книга воркера Moonwell, ожидающая цена — от цены рынка книги (порог абсолютный)."""
    from analysis.moonwell_hf import hf
    from services import hot_prep as _hot_prep
    from workers import moonwell_shot as shot
    from workers import moonwell_worker as mw
    book, feeds = mw.get_book(), mw.get_feeds()
    if book is None or feeds is None:
        return {}
    reach = float(getattr(config, "MW_VT_REACH", 0.05))
    margin = float(getattr(config, "MW_VT_PRICE_MARGIN_BPS", 10)) / 10_000
    min_usd = float(getattr(config, "MW_VT_MIN_USD", 1.0))
    accounts, markets, cf, li = mw._snapshot(book)
    ts = int(time.time()) + 2
    accrued = {m: mk.accrued(ts) for m, mk in markets.items()}
    near = []                                            # (borrower, acc, h0) — один проход по книге
    for i, (borrower, acc) in enumerate(accounts.items()):
        if not i & 127:
            _hot_prep.wait_if_hot(bg=True)
        if not acc.borrow:
            continue
        try:
            h0 = hf(acc, accrued)
        except (KeyError, ValueError, ZeroDivisionError):
            continue
        if 1.0 <= h0 <= 1.0 + 2 * reach:
            near.append((borrower, acc, h0))
    out = {}
    aggs = [only_agg.lower()] if only_agg else feeds.ocr2_aggregators()
    for agg in aggs:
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

        def hf_at(acc, x, _agg=agg, _a0=a0):
            return hf(acc, accrued, prices=feeds.pending_prices(_agg, int(_a0 * x)))
        items = []
        for borrower, acc, h0 in near:
            if not mset.intersection(acc.assets_in) or not any(acc.m_balance.get(m) for m in mset):
                continue                                 # залог не на этой обёртке — платный путь не применим
            try:
                if hf_at(acc, 1.0 - reach) >= 1.0:
                    continue
                x = _bisect_ratio(lambda v: hf_at(acc, v), 1.0 - reach, 1.0)
                thr = int(a0 * x * (1 - margin))         # VT2M: запас — за порогом (гарантия ликвидации)
                prices = feeds.pending_prices(agg, thr)
                ranked = shot.rank_pairs(acc, markets, close_factor=cf, liquidation_incentive=li, ts=ts, prices=prices)
                pairs = [shot.paid_pair(p) for p in ranked if p["m_coll"].lower() in wr]
                if not pairs:
                    continue
                nkey = _neg_key(borrower, agg, pairs, min_usd)
                if nkey is not None and _neg_hit(nkey):
                    continue                             # MVN: тот же отрицательный ответ при тех же квотах
                pl, pair, _err = shot.best_plan(pairs, markets)
            except (KeyError, ValueError, ZeroDivisionError):
                continue
            if pl is None or pl["est_usd"] < min_usd or not pair.get("p_loan"):
                if nkey is not None:
                    _neg_put(nkey)
                continue
            min_profit_raw = int(float(config.MOONWELL_MIN_PROFIT_ONCHAIN_USD) / (pair["p_loan"] / 1e36))
            lite = shot.lite_address()
            extra = int(getattr(config, "MOONWELL_PAID_GAS_EXTRA", 250_000)) - \
                (int(getattr(config, "MOONWELL_LITE_GAS_SAVE_PAID", 110_000)) if lite else 0)
            if getattr(config, "MW_VT_LEG_RACE", False):
                # MW-RL: ноги по ставке гонки (MW_VT_TIP_PCT × оценка / ожидаемый газ) — меньше свопов, выше ставка
                pl = shot.race_legs(pl, pair, markets, pct=float(getattr(config, "MW_VT_TIP_PCT", 0.35)),
                                    extra=extra, max_loss=float(getattr(config, "MW_VT_LEG_RACE_MAX_LOSS", 0.15)),
                                    tag="MVT", borrower=borrower)
                if pl["est_usd"] < min_usd:
                    continue
            enc = shot.encode_lite_paid if lite else shot.encode_liquidate_paid
            calldata = enc(pair["m_loan"], pair["m_coll"], borrower, pl["repay"], min_profit_raw, 0,
                           wr[pair["m_coll"].lower()], pl["legs"], markets, shot.floor_redeem(pl),
                           shot.floor_debt(pair))
            exp_gas = int(pl["gas"]) + extra
            items.append({"borrower": borrower, "thr": thr, "value": float(pl["est_usd"]), "calldata": calldata,
                          "to": lite or str(config.MOONWELL_CONTRACT_ADDRESS), "lite": bool(lite),
                          "legs": len(pl["legs"]),
                          "gas": min(int(config.MOONWELL_GAS_LIMIT_MAX),
                                     int(exp_gas * float(getattr(config, "MW_VT_GAS_LIMIT_MULT", 1.3) or 1.3))),
                          "exp_gas": exp_gas,
                          "pair": f"{pair['coll_sym']}/{pair['loan_sym']}", "x": x, "hf": h0,
                          "usd_raw": int(1e36 / pair["p_loan"]), "m_loan": str(pair["m_loan"]).lower()})
        if not items:
            continue
        chain = pick_chain(items, int(getattr(config, "MW_VT_MAX_TXS", 6)))
        out[agg] = {"agg": agg, "asset": fi0.symbol, "items": chain, "value": sum(it["value"] for it in chain)}
    return out


# ── отправка ──────────────────────────────────────────────────────────────────

def want_tip_gwei(value_usd: float, exp_gas: int, eth_usd: float) -> float:
    from workers import v6_batch as v6
    return v6.value_tip_gwei(value_usd, int(exp_gas), eth_usd, float(getattr(config, "MW_VT_TIP_PCT", 0.35)),
                             float(getattr(config, "MW_VT_TIP_FLOOR_GWEI", 0.2)),
                             float(getattr(config, "MW_VT_TIP_GWEI", 25.0)))


def _use() -> float:
    return float(getattr(config, "V6_VT_BALANCE_USE", 0.9))


def _clamp_tip(want_gwei: float, gas: int, bal_wei: int, base_wei: int, headroom: float = 1.0) -> int:
    """headroom > 1 (MVT2): новая цепочка оставляет запас баланса под одну замену тем же nonce — секвенсер требует
    maxFee ×VT_REPLACE_BUMP, а gas × maxFee каждой tx ≤ баланса (06.11 19:35: «insufficient funds» на продлении)."""
    from workers import v6_batch as v6
    return v6.vt_tip_wei(want_gwei, float(getattr(config, "MW_VT_TIP_MIN_GWEI", 0.05)), base_wei, gas, bal_wei,
                         _use() / max(1.0, float(headroom)))


def replace_fits(gas: int, max_fee_wei: int, bal_wei: int) -> bool:
    """Замена влезает в баланс: gas × maxFee ≤ баланс × доля (иначе секвенсер — insufficient funds)."""
    return int(gas) * int(max_fee_wei) <= int(int(bal_wei) * _use())


def _payback_ok(it: dict, tip: int, base_wei: int, eth_usd: float, why: str) -> bool:
    """MPB (07.11): звено окупает ожидаемый газ при этой ставке (shot.payback)."""
    from workers import moonwell_shot as shot
    ok, cost = shot.payback(float(it["value"]), int(it["exp_gas"]), int(tip), int(base_wei), eth_usd)
    if not ok:
        _skip("gas_payback")
        print(f"[MVT] gas_payback {why} {it['pair']} {it['borrower'][:10]} ${float(it['value']):.2f} < "
              f"{float(config.MOONWELL_PAYBACK_MULT):g}×газ ${cost:.2f} (tip {tip / 1e9:.3f}gwei, газ {it['exp_gas']})")
    return ok


def _sign_send(acct, nonce: int, it: dict, preds: list, tip: int, base_wei: int, fee_floor: int = 0):
    """(ok, хеш | ошибка, maxFee)."""
    from services import validity_tx as _vt
    from web3 import Web3
    max_fee = _vt.max_fee_wei(base_wei, tip, fee_floor)
    tx = {"to": Web3.to_checksum_address(it.get("to") or config.MOONWELL_CONTRACT_ADDRESS), "data": it["calldata"],
          "gas": int(it["gas"]), "nonce": int(nonce), "chainId": config.CHAIN_ID, "type": 2,
          "maxPriorityFeePerGas": int(tip), "maxFeePerGas": int(max_fee)}
    raw = bytes(acct.sign_transaction(tx).raw_transaction)
    ok, res = _vt.send(raw, preds)
    if not ok:
        return False, res, 0
    return True, "0x" + Web3.keccak(primitive=raw).hex().removeprefix("0x"), max_fee


def _day_ok() -> bool:
    today = time.strftime("%Y-%m-%d", time.gmtime())
    with _lock:
        if _day["date"] != today:
            _day.update(date=today, gas_usd=0.0, profit_usd=0.0, stopped=False)
        cap = float(getattr(config, "MW_VT_DAILY_NET_LOSS_USD", 20.0) or 0.0)
        if cap > 0 and _day["gas_usd"] - _day["profit_usd"] > cap:
            if not _day["stopped"]:
                _day["stopped"] = True
                print(f"[MVT] стоп до конца суток: чистый убыток ${_day['gas_usd'] - _day['profit_usd']:.2f} > ${cap:g}")
            return False
    return True


def place_new(acct, ln=None) -> bool:
    import core.kill_switch as _ks
    from cache import operator_pool as _op_pool
    from services import base_time as _bt
    if _ks.KILL_EVENT.is_set() or time.time() < _ks.EXEC_PAUSED_UNTIL or _ks.mw_paused():
        _skip("kill_switch")
        return False
    if not _day_ok():
        _skip("daily_stop")
        return False
    ln = ln or _MAIN
    plan = scan(**_scan_kw(ln))
    if plan is None:
        _skip("no_target")
        return False
    agg = plan["agg"]
    lay = layout(agg)
    if lay is None:
        _skip("layout")
        return False
    hot, p = lay
    try:
        r = read_round(agg, hot)
        bal = int(_rpc("eth_getBalance", [acct.address, "latest"]), 16)
    except Exception:
        _skip("rpc")
        return False
    base = _base_wei()
    eth = _eth_usd()
    ub = _bt.first_block_at(time.time()) + int(getattr(config, "VT_MAX_LIFETIME_BLOCKS", 65))
    if config.SNIPER_DRY_RUN:
        print(f"[DRY_RUN] MVT {plan['asset']} R+1={r + 1} txs={len(plan['items'])} ≈${plan['value']:,.2f}")
        return False
    entries = []
    pr = _principals(plan["items"])
    for it in plan["items"]:
        guard = None
        if _guard_on():
            principal = pr.get(it["borrower"])
            if not principal:                            # не прочитан / долга нет — без стража не ставим
                _skip("guard_principal")
                continue
            guard = (it["m_loan"], it["borrower"], principal)
        want = want_tip_gwei(it["value"], it["exp_gas"], eth)
        tip = _clamp_tip(want, it["gas"], bal, base, headroom=float(getattr(config, "VT_REPLACE_BUMP", 1.2)) * 1.02)
        if tip <= 0:
            _skip("balance")
            break                                        # дальше — ниже порог и не лучше по балансу
        if not _payback_ok(it, tip, base, eth, "new"):
            continue                                     # MPB: звено не окупает газ — без nonce, цепочка без дыры
        nonce = _op_pool.allocate_nonce_for(acct)
        if nonce < 0:
            _skip("no_nonce")
            break
        ok, res, max_fee = _sign_send(acct, nonce, it, predicates(agg, p, r + 1, it["thr"], ub, guard), tip, base)
        if not ok:
            _op_pool.reset_nonce_for(acct, nonce)
            _skip("send")
            print(f"[MVT] send error {plan['asset']} nonce={nonce}: {res}")
            break                                        # над дырой следующие не лягут
        entries.append({**{k: it[k] for k in ("borrower", "thr", "value", "gas", "exp_gas", "pair", "usd_raw")},
                        "lite": bool(it.get("lite")), "legs": int(it.get("legs") or 0),
                        "nonce": nonce, "tip": tip, "tip0": tip, "max_fee": max_fee, "hs": [res], "ub": ub,
                        "guard": bool(guard)})
    if not entries:
        return False
    with _lock:
        ln.chain.clear()
        ln.chain.update({"agg": agg, "asset": plan["asset"], "hot": hot, "p": p, "round": r + 1,
                         "entries": entries, "t": time.time(), "blocked": False})
        _stats["placed"] += 1
    tag = "" if ln is _MAIN and not _EXTRA else f"[{ln.name}] "
    print(f"[MVT] placed {tag}{plan['asset']} agg={agg[:10]} R+1={r + 1} ub={ub} ≈${sum(e['value'] for e in entries):,.2f} "
          f"цепочка=[" + ", ".join(f"{e['pair']} {e['borrower'][:10]} ${e['value']:.2f} <{e['thr']} "
                                    f"{e['tip'] / 1e9:.2f}gw n{e['nonce']} g{e['gas'] / 1e6:.2f}M/{e['legs']}н"
                                    f"{'·lite' if e['lite'] else ''}" for e in entries) + f"] bal={bal / 1e18:.5f}")
    return True


def _replace(acct, ch: dict, remaining: list, why: str, ln=None) -> bool:
    """Замена тем же nonce на свежий план того же агрегатора и следующий раунд. Сбой на k-й — выше не трогаем
    (над непосаженной они всё равно не лягут), цепочка помечается blocked — истечёт и встанет заново."""
    from services import base_time as _bt
    from services import validity_tx as _vt
    agg, hot, p = ch["agg"], ch["hot"], ch["p"]
    try:
        r = read_round(agg, hot)
        bal = int(_rpc("eth_getBalance", [acct.address, "latest"]), 16)
    except Exception:
        return False
    plan = scan(only_agg=agg)
    if plan is None:
        _skip("replace_no_target")
        return False
    ln = ln or _MAIN
    base, eth = _base_wei(), _eth_usd()
    pr = _principals(plan["items"])
    bump = float(getattr(config, "VT_REPLACE_BUMP", 1.2))
    cap_mult = float(getattr(config, "MW_VT_RENEW_MAX_MULT", 3.0))
    ub = _bt.first_block_at(time.time()) + int(getattr(config, "VT_MAX_LIFETIME_BLOCKS", 65))
    done = 0
    for e, it in zip(remaining, plan["items"]):
        guard = None
        if _guard_on():
            principal = pr.get(it["borrower"])
            if not principal:                            # без стража не заменяем — цепочка истечёт и встанет заново
                _skip("guard_principal")
                break
            guard = (it["m_loan"], it["borrower"], principal)
        want = max(want_tip_gwei(it["value"], it["exp_gas"], eth), e["tip"] / 1e9 * bump)
        tip = _clamp_tip(want, it["gas"], bal, base)
        if tip <= e["tip"] or tip > e["tip0"] * cap_mult:
            _skip("renew_cap" if tip > e["tip0"] * cap_mult else "balance")
            break
        if not _payback_ok(it, tip, base, eth, "replace"):
            break                                        # MPB: дороже не продлеваем — истечёт и встанет заново
        floor = int(e["max_fee"] * bump) + 1
        if not replace_fits(it["gas"], max(_vt.max_fee_wei(base, tip, floor), floor), bal):
            _skip("replace_balance")                     # не шлём заведомый отказ — истечёт и встанет заново
            break
        ok, res, max_fee = _sign_send(acct, e["nonce"], it, predicates(agg, p, r + 1, it["thr"], ub, guard), tip, base,
                                      fee_floor=floor)
        if not ok:
            if _vt.classify(res) != "nonce_low":
                print(f"[MVT] {why} error nonce={e['nonce']}: {res}")
            break
        with _lock:
            e.update({k: it[k] for k in ("borrower", "thr", "value", "gas", "exp_gas", "pair", "usd_raw")})
            e.update(lite=bool(it.get("lite")), legs=int(it.get("legs") or 0))
            e.update(tip=tip, max_fee=max_fee, ub=ub, hs=e["hs"] + [res])
        done += 1
    with _lock:
        if done:
            ln.chain["round"] = r + 1
            _stats["renewed" if why == "renew" else "replaced"] += 1
        if done < len(remaining):
            ln.chain["blocked"] = True
    if done:
        print(f"[MVT] {why} {ch['asset']} R+1={r + 1} ub={ub} заменено {done}/{len(remaining)}")
    return done == len(remaining)


def _report(ch: dict, e: dict) -> None:
    """Посадка — строка + TG + batch_results (как VT2), профит — в дневной счёт; взятый — метка для путей 1–7."""
    from workers import vt2_transmit as _vt2
    rc = _vt2._receipt(e["hs"])
    blk = int(rc["blockNumber"], 16) if rc else 0
    idx = int(rc["transactionIndex"], 16) if rc else -1
    st = rc.get("status") if rc else "?"
    res = _vt2._decode_result(rc, {"usd_raw": e["usd_raw"]}) if rc and st == "0x1" else {"ok": False}
    gas_usd = 0.0
    if rc:
        gas_usd = (int(rc.get("gasUsed", "0x0"), 16) * int(rc.get("effectiveGasPrice", "0x0"), 16)
                   + int(rc.get("l1Fee", "0x0") or "0x0", 16)) / 1e18 * _eth_usd()
    with _lock:
        _stats["landed"] += 1
        _stats["won"] += int(bool(res.get("ok")))
        _day["gas_usd"] += gas_usd
        _day["profit_usd"] += float(res.get("profit_usd", 0.0) or 0.0)
    print(f"[MVT] landed {ch['asset']} R+1={ch['round']} {e['pair']} {e['borrower'][:10]}{' ·lite' if e.get('lite') else ''} "
          f"gas={int((rc or {}).get('gasUsed', '0x0'), 16)}/{e.get('gas', 0)} blk={blk} idx={idx} "
          f"status={st} ok={int(bool(res.get('ok')))} profit≈${res.get('profit_usd', 0.0):.2f} gas≈${gas_usd:.2f} "
          f"nonce={e['nonce']} tx={(rc or {}).get('transactionHash', e['hs'][-1])[:12]}")
    if res.get("ok") and blk:
        try:
            from workers import moonwell_shot as shot
            shot.mark_taken(e["borrower"], blk)          # наши подписанные по нему — снять (уже взят нами)
        except Exception:
            pass
    p = {"asset": ch["asset"], "pair": e["pair"], "round": ch["round"], "agg": ch["agg"], "src": "mw",
         "borrowers": [e["borrower"]], "usd_raw": e["usd_raw"], "hs": e["hs"], "nonce": e["nonce"], "path": "mw_vt"}
    try:
        _vt2._tg_landed(p, rc, blk, idx)
    except Exception as ex:                              # noqa: BLE001
        print(f"[MVT] tg error: {type(ex).__name__}: {str(ex)[:120]}")


def tick(ln=None) -> None:
    """Шаг цикла: нет цепочки → скан (не чаще MW_VT_SCAN_SEC); есть → посадки по счётчику nonce, истечение,
    раунд R+1 пришёл / скоро истечёт → замена. Сбой RPC — ничего не решаем на этом шаге."""
    from cache import operator_pool as _op_pool
    from services import base_time as _bt
    from services import validity_tx as _vt
    ln = ln or _MAIN
    acct = _lane() if ln is _MAIN else _lane(ln)
    if acct is None:
        return
    with _lock:
        ch = dict(ln.chain)
        ents = list(ch.get("entries") or [])
    if not ch:
        if time.time() - ln.scan_at[0] < float(getattr(config, "MW_VT_SCAN_SEC", 5.0)):
            return
        ln.scan_at[0] = time.time()
        place_new(acct, **_kw(ln))
        return
    try:                                                 # раунд — раньше nonce: посадка в блоке раунда видна
        stale = read_round(ch["agg"], ch["hot"]) >= int(ch["round"])
    except Exception:
        stale = False
    n = _vt.chain_nonce(acct.address)
    if n is None:
        _skip("nonce_read")
        return
    landed = [e for e in ents if e["nonce"] < n]
    for e in landed:
        _report(ch, e)
    remaining = [e for e in ents if e["nonce"] >= n]
    with _lock:
        ln.chain["entries"] = remaining
    if not remaining:
        with _lock:
            ln.chain.clear()
        ln.scan_at[0] = time.time()
        place_new(acct, **_kw(ln))
        return
    cur = _bt.first_block_at(time.time())
    max_ub = max(int(e["ub"]) for e in remaining)
    if cur > max_ub + 2:
        try:
            head = int(_rpc("eth_blockNumber", []), 16)
        except Exception:
            return
        if head <= max_ub:
            return
        used, free, ok = _vt.settle(acct.address, [e["nonce"] for e in remaining])
        if not ok:
            return
        for e in remaining:
            if e["nonce"] in used:
                _report(ch, e)
        for nn in free:                                  # сверху вниз
            _op_pool.reset_nonce_for(acct, nn)
        with _lock:
            ln.chain.clear()
            _stats["expired"] += 1
        ln.scan_at[0] = time.time()
        place_new(acct, **_kw(ln))                                  # сразу — окно без условной минимально
        return
    if ch.get("blocked"):
        return
    if stale:                                            # MVT2: запас баланса — на эту замену (R+1 → R+2)
        _replace(acct, ch, remaining, "replace", **_kw(ln))
    elif bool(getattr(config, "MW_VT_RENEW", False)):    # продление по таймеру — только при явном флаге:
        lead = int(getattr(config, "MW_VT_RENEW_LEAD_BLOCKS", 15))   # ×1.2 каждые 13 с съедает баланс; без него
        if min(int(e["ub"]) for e in remaining) - lead <= cur:       # цепочка истекает и сразу встаёт заново
            _replace(acct, ch, remaining, "renew", **_kw(ln))


def on_round_agg(agg: str) -> None:
    """Хук moonwell_worker.on_preconf_answer: раунд агрегатора полосы — разбудить её цикл (раунд прочитает с цепи)."""
    for ln in [_MAIN] + list(_EXTRA):
        with _lock:
            mine = (ln.chain.get("agg") or "").lower() == (agg or "").lower()
        if mine:
            ln.wake.set()


def _chain_str(ln) -> str:
    ch = ln.chain
    return str((ch.get("asset"), ch.get("round"), len(ch.get("entries") or []))) if ch else "—"


def status_line() -> str:
    with _lock:
        st = dict(_stats)
        ch = dict(_chain)
        day = dict(_day)
        extra = " ".join(f"{ln.name}:{_chain_str(ln)}" for ln in _EXTRA)
    return (f"[MVT] status placed={st['placed']} replaced={st['replaced']} renewed={st['renewed']} "
            f"landed={st['landed']} won={st['won']} expired={st['expired']} skips={st['skips']} "
            f"day gas=${day['gas_usd']:.2f} profit=${day['profit_usd']:.2f} "
            f"chain={(ch.get('asset'), ch.get('round'), len(ch.get('entries') or [])) if ch else '—'}"
            + (f" lane2 {extra}" if extra else "") + f" guard={'on' if _guard_on() else 'off'}"
            f" neg_cache hit={_neg_stats['hit']} put={_neg_stats['put']} size={len(_neg)}")


def stats() -> dict:
    with _lock:
        return dict(_stats, chain=dict(_chain), day=dict(_day), lanes={ln.name: dict(ln.chain) for ln in _EXTRA})


def _extra_loop(ln) -> None:
    """MV2L: поток второй полосы — тот же цикл tick на своей цепочке (перекат одной не задерживает другую)."""
    from core.kill_switch import KILL_EVENT
    while not KILL_EVENT.is_set():
        if enabled():
            ln.wake.clear()
            try:
                tick(ln)
            except Exception as e:                       # noqa: BLE001
                print(f"[MVT] tick error [{ln.name}]: {type(e).__name__}: {str(e)[:140]}")
            ln.wake.wait(float(getattr(config, "MW_VT_TICK_SEC", 1.0)))
        else:
            KILL_EVENT.wait(30.0)


def worker() -> None:
    from core.kill_switch import KILL_EVENT
    while not KILL_EVENT.is_set():
        if enabled():
            for ln in lanes()[1:]:
                if not ln.started:
                    ln.started = True
                    threading.Thread(target=_extra_loop, args=(ln,), daemon=True, name=f"mw_vt_{ln.addr[2:10]}").start()
                    print(f"[MVT] lane2 thread {ln.addr[:10]} ({ln.name}) exclude={sorted(ln.exclude or [])}; "
                          f"основная {_MAIN.addr[:10]} only={sorted(_MAIN.only or [])}")
            _wake.clear()
            try:
                tick()
            except Exception as e:                       # noqa: BLE001
                print(f"[MVT] tick error: {type(e).__name__}: {str(e)[:140]}")
            if time.time() - _status_at[0] >= float(getattr(config, "MW_VT_STATUS_SEC", 600.0)):
                _status_at[0] = time.time()
                print(status_line())
            _wake.wait(float(getattr(config, "MW_VT_TICK_SEC", 1.0)))
        else:
            KILL_EVENT.wait(30.0)
