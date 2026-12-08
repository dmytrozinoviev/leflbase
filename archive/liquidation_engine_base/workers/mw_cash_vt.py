"""MCV (17.11.2026): Moonwell — стоящие validity tx на пополнение «сухого» рынка залога.

Повод — 16.11 21:51 UTC VIRTUAL: позиции под водой (HF 0.95), но в mVIRTUAL нет кэша — redeem залога невозможен,
ликвидировать нечем. Mint в mVIRTUAL (блок 58377657, ERC-4337) → бот 0x20f63594 забрал все 8 позиций ($1.6k долга,
≈$110 премии) в N+1; наш cash push (CRP, логи Denim → предпроверка → выстрел) лёг в N+3 — пустой, газ $0.23.
13–16.11 таких событий ≈14 (cbBTC, cbETH, USDC, VIRTUAL), конкуренты 0x20f63594 / 0x5ac9bc14 / 0xe0502f78 — N+1.
Условная tx секвенсера (validity tx, проба VT 05.11: 23/23 в том же блоке за триггером) встаёт в БЛОК ТРИГГЕРА —
сразу за Mint, на блок раньше всех.

Устройство (MCV4 16.11: полоса на рынок — MW_CV_PINNED «адрес:СИМВОЛ», плюс плавающая MW_CV_LANE на лучший из
остальных; у каждой свой кошелёк/nonce и свой поток, вне всех пулов; скан книги общий):
  • скан книги Moonwell без RPC: счета с HF < 1, пары, где залог в рынке, кэша которого меньше нужного redeem
    (сухой / частично сухой — реактивный путь их не берёт или режет под кэш); план по пулам (best_plan), оценка ≥
    MW_CV_MIN_USD;
  • лучший рынок залога (сумма оценок топ-MW_CV_MAX_TXS) → цепочка условных `liquidate` (тот же calldata, что у
    реактивного: границы V4 redeem / V5 долга, дедлайн), nonce по ВОЗРАСТАНИЮ нужного кэша (любое пополнение
    открывает цепочку снизу; крупное — всю);
  • условия каждой tx (AND, проверяются секвенсером перед исполнением, внутри блока):
      кэш:   balanceOf(mColl) в storage базового токена ≥ redeem × MW_CV_CASH_MULT (маска 255 бит — FiatToken);
      страж: accountBorrows[borrower].principal в mToken долга == текущему (взяли / погасил / дозанял — tx не
             включается, газ 0: проба VTG-P 16.11);
      срок:  block ≤ ub (окно секвенсера 15 с);
    позиция здорова по цене к моменту пополнения — страж контракта (MoonwellSkipped, ≈60k газа);
  • ставка — MW_CV_TIP_PCT × оценка / ожидаемый газ в [пол 0.5 gwei — ниже пул секвенсера вытесняет; потолок],
    дальше баланс полосы (секвенсер проверяет gas × maxFee каждой tx отдельно); MPB — окупаемость газа;
  • ПЕРЕКАТ без дыры (MCV3): окно секвенсера ≤ 15 с; за MW_CV_PREP_LEAD_SEC до истечения — новый скан и подпись на
    ТЕХ ЖЕ nonce с новым ub, отправка в блок ub+1 (время блока детерминировано, 200 мс); пока секвенсер держит старую —
    «underpriced», повтор каждые 100 мс (замена тем же nonce раньше срока требовала бы ×1.2 к ставке). Не вышло /
    целей нет / часть цепочки легла — старая истекает, nonce с цепи (settle), свободные — откат сверху вниз, заново.
    «Легла» — по счётчику nonce, разбор квитанции → строка + TG (как MVT).
Слоты балансов базовых токенов — найдены подменой состояния (eth_call stateDiff → balanceOf) 17.11 по всем рынкам
Comptroller; на старте каждый проверяется по цепи (значение слота == balanceOf(mToken)), несовпадение — рынок вне MCV.
Профит посадки → кредит полосы (data/sweep_credits.json): owner_profit_sweep гасит кредиты первыми — выигрыш
возвращается на тот кошелёк, что его взял (MW_CV_PROFIT_BACK=0 — выкл.).
Строки `[MCV] placed|landed|credit|expired|status|skip`; откат — MW_CV_ENABLED=0 + restart.
"""
from __future__ import annotations

import threading
import time

import config

U255 = (1 << 255) - 1
ACCOUNT_BORROWS_SLOT = 16              # MToken (MErc20Delegate Moonwell): mapping accountBorrows → {principal, index}
OZ5_ERC20 = 0x52c63247e1f47db19d5ce0460030c497f067ca4cebf71ba98eeadabe20bace00   # ERC20Storage (OZ v5, namespaced)
# Базовый токен → слот mapping balances (проба 17.11, scripts/mw_cash_slots.py). wrsETH — не найден (вне MCV).
BAL_SLOTS = {
    "0xd9aaec86b65d86f6a7b5b1b0c42ffa531710b6ca": 51,          # USDbC
    "0x4200000000000000000000000000000000000006": 3,           # WETH
    "0x2ae3f1ec7f1f5012cfeab0185bfc7aa3cf0dec22": 51,          # cbETH
    "0x50c5725949a6f0c72e6c4a641f24049a917db0cb": 0,           # DAI
    "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913": 9,           # USDC (FiatToken: бит 255 — blacklist)
    "0xc1cba3fcea344f92d9239c08c0568f6f2f0ee452": 1,           # wstETH
    "0xb6fe221fe9eef5aba221c348ba20a1bf5e73624c": 0,           # rETH
    "0x940181a94a35a4569e4529a3cdfb74e38fd98631": 0,           # AERO
    "0x04c0599ae5a44757c0af6f9ec3b93da8976c150a": OZ5_ERC20,   # weETH
    "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf": 9,           # cbBTC
    "0x60a3e35cc302bfa44cb288bc5a4f316fdb1adb42": 9,           # EURC
    "0xa88594d404727625a9437c3f886c7643872296ae": 52,          # WELL
    "0x820c137fa70c8691f0e44dc420a5e53c168921dc": 2,           # USDS
    "0x236aa50979d5f3de3bd1eeb40e81137f22ab794b": 51,          # tBTC
    "0xecac9c5f704e954931349da37f60e39f515c11c1": OZ5_ERC20,   # LBTC
    "0x0b3e328455c4059eeb9e3f84b5543f74e24e7e1b": 5,           # VIRTUAL
    "0xbaa5cc21fd487b8fcc2f632f3f4e8d37262a0842": OZ5_ERC20,   # MORPHO
    "0xcb585250f852c6c6bf90434ab21a00f02833a4af": 9,           # cbXRP
    "0x7300b37dfdfab110d83290a29dfb31b1740219fe": 0,           # MAMO
    "0xacfe6019ed1a7dc6f7b508c02d1b04ec88cc21bf": 3,           # VVV
}

_lock = threading.Lock()
_reg_lock = threading.Lock()
_slot_ok: dict = {}                    # (token, mToken) → True / False (проверка слота по цепи)
_status_at = [0.0]
_day = {"date": "", "gas_usd": 0.0, "profit_usd": 0.0, "stopped": False}
_stats = {"placed": 0, "landed": 0, "won": 0, "expired": 0, "skips": {}}
_last_scan: dict = {}                  # итог последнего скана для строки status: короткие пары / без плана / ниже порога


class Lane:
    """Полоса MCV: свой кошелёк (свой nonce), своя цепочка, свой поток. only — закреплённые рынки (символы залога),
    exclude — рынки, закреплённые за другими полосами (для плавающей)."""

    def __init__(self, addr: str, only=None, exclude=None, name: str = ""):
        self.addr = addr.strip().lower()
        self.only = set(only or ()) or None
        self.exclude = set(exclude or ()) or None
        self.name = name or self.addr[:10]
        self.acct = None
        self.chain: dict = {}          # {"m_coll","sym","entries":[...],"t","ub","roll_failed"?}
        self.scan_at = 0.0
        self.wake = threading.Event()
        self.started = False


_LANES: list = []


def parse_pinned(spec: str) -> list:
    """MW_CV_PINNED «адрес:СИМВОЛ[|СИМВОЛ],…» → [(адрес, {символы})]."""
    out = []
    for part in (spec or "").split(","):
        if ":" in part:
            a, syms = part.split(":", 1)
            out.append((a.strip().lower(), {x.strip() for x in syms.split("|") if x.strip()}))
    return out


def lanes() -> list:
    """Полосы из конфига (один раз): закреплённые MW_CV_PINNED + плавающая MW_CV_LANE (кроме закреплённых рынков)."""
    with _reg_lock:
        if _LANES:
            return _LANES
        pinned = parse_pinned(getattr(config, "MW_CV_PINNED", "") or "")
        taken = set()
        for a, syms in pinned:
            _LANES.append(Lane(a, only=syms, name="/".join(sorted(syms))))
            taken |= syms
        fl = (getattr(config, "MW_CV_LANE", "") or "").strip().lower()
        if fl and fl not in {ln.addr for ln in _LANES}:
            _LANES.append(Lane(fl, exclude=taken, name="плав."))
        return _LANES


def _foreign_lanes() -> set:
    others = {str(getattr(config, k, "") or "").strip().lower() for k in ("MW_VT_LANE", "VT2_LANE", "V6_LANE",
                                                                          "V6_VT_LEFT_LANE")}
    others |= {a.lower() for a in (getattr(config, "V6_VT_EXTRA_LANES", ()) or ())}
    others |= {a.lower() for a in (getattr(config, "MOONWELL_OWN_LANES", ()) or ())}
    others |= {a.lower() for a in (getattr(config, "MW_VT_ALL_LANES", ()) or ())}      # MV2L: вторая полоса MVT
    return {a for a in others if a}


def enabled() -> bool:
    if not bool(getattr(config, "MW_CV_ENABLED", False)) or not lanes():
        return False
    if config.moonwell_mode() != "live" or not getattr(config, "MOONWELL_CONTRACT_ADDRESS", ""):
        return False
    try:
        from services import base_time as _bt
        return _bt.denim_on()
    except Exception:
        return False


def lane_ok(ln: Lane) -> bool:
    return ln.addr not in _foreign_lanes()          # одна полоса — один хозяин nonce


def _skip(why: str) -> None:
    with _lock:
        _stats["skips"][why] = _stats["skips"].get(why, 0) + 1


def _rpc(method: str, params: list):
    from workers import mw_vt
    return mw_vt._rpc(method, params)


# ── слоты ────────────────────────────────────────────────────────────────────

def map_slot(key: str, slot: int) -> int:
    from eth_utils import keccak
    return int.from_bytes(keccak(bytes.fromhex(key[2:].lower().rjust(64, "0") + hex(slot)[2:].rjust(64, "0"))),
                          "big")


def cash_slot(token: str, m_coll: str) -> int | None:
    s = BAL_SLOTS.get((token or "").lower())
    return None if s is None else map_slot(m_coll, s)


def slot_verified(token: str, m_coll: str) -> bool:
    """Слот баланса совпадает с balanceOf(mToken) по цепи (один раз на рынок). Сбой RPC — не кэшируем."""
    k = ((token or "").lower(), (m_coll or "").lower())
    if k in _slot_ok:
        return _slot_ok[k]
    key = cash_slot(*k)
    if key is None:
        _slot_ok[k] = False
        return False
    try:
        st = int(_rpc("eth_getStorageAt", [k[0], hex(key), "latest"]), 16) & U255
        bal = int(_rpc("eth_call", [{"to": k[0], "data": "0x70a08231" + k[1][2:].rjust(64, "0")}, "latest"]), 16)
    except Exception:
        return False
    _slot_ok[k] = st == bal
    if st != bal:
        print(f"[MCV] slot mismatch {k[0][:10]} m={k[1][:10]} storage={st} balanceOf={bal} — рынок вне MCV")
    return _slot_ok[k]


def predicates(token: str, m_coll: str, need: int, m_loan: str, borrower: str, principal: int, ub: int) -> list:
    from services import validity_tx as _vt
    return [_vt.pred_storage(token, cash_slot(token, m_coll), ">=", int(need), U255),
            _vt.pred_storage(m_loan, map_slot(borrower, ACCOUNT_BORROWS_SLOT), "=", int(principal)),
            _vt.pred_block("<=", int(ub))]


# ── полоса ───────────────────────────────────────────────────────────────────

def _lane_acct(ln: Lane):
    if ln.acct is not None:
        return ln.acct
    with _reg_lock:
        if ln.acct is not None:
            return ln.acct
        from cache import operator_pool as _op_pool
        from core.adapters.registry import get_adapter
        acct = next((a for a in get_adapter("morpho")._operators if a.address.lower() == ln.addr), None)
        if acct is None:
            print(f"[MCV] lane {ln.addr[:10]} не среди ключей Morpho — выключено")
            return None
        if not _op_pool.is_registered(acct):
            from services.receipt_collector import chain_pending_nonce
            n = chain_pending_nonce(acct.address)
            if n is None:
                n = int(_rpc("eth_getTransactionCount", [acct.address, "pending"]), 16)
            _op_pool.register(acct, int(n))
            print(f"[MCV] lane {acct.address[:10]} ({ln.name}) registered nonce={n}")
        ln.acct = acct
        return acct


# ── скан книги ─────────────────────────────────────────────────────────────────

def order_chain(items: list, max_txs: int) -> list:
    """Топ max_txs по оценке → nonce по возрастанию нужного кэша (мелкое пополнение открывает цепочку снизу)."""
    top = sorted(items, key=lambda it: -float(it["value"]))[:max(1, int(max_txs))]
    return sorted(top, key=lambda it: int(it["need"]))


def uncapped_markets(markets: dict, ts: int) -> dict:
    """Рынки, начисленные к ts, с неограниченным кэшем: liquidation_quote режет redeem под кэш, а при кэше 0 отдаёт
    repay=0 — rank_pairs выбрасывает пару (16.11 22:2x: скан MCV видел 0 сухих позиций). Начисление — ДО подмены:
    accrued() считает exchange_rate из кэша; при accrual_ts = ts повторное начисление внутри rank_pairs — no-op."""
    from dataclasses import replace
    return {m: replace(mk.accrued(ts), cash=1 << 200) for m, mk in markets.items()}


# MCN (20.11): кэш ОТРИЦАТЕЛЬНОГО ответа скана (как MVN в mw_vt). Проба 20.11 14:2x: скан 525 мс CPU, ≈15/мин =
# ≈9 с/мин (29% CPU бота, кредиты Lightsail −0.8%/ч); 75 «сухих» позиций на скан, из них ≈60 каждый раз «нет плана /
# ниже MW_CV_MIN_USD», а best_plan+race_legs — ≈75% времени скана. Помним только отрицательный исход по отпечатку
# квот пар (корзины 5% repay/redeem — moonwell_worker._sv_key: сдвиг цены/долга → пересчёт сразу; пулы → не позже
# MW_CV_NEG_TTL_SEC). Положительный НЕ кэшируется: план, ноги и газ цели — всегда свежие. 0 — выкл.
_neg: dict = {}
_neg_lock = threading.Lock()
_neg_stats = {"hit": 0, "put": 0}


def _neg_key(borrower: str, pairs: list):
    if float(getattr(config, "MW_CV_NEG_TTL_SEC", 0.0) or 0.0) <= 0:
        return None
    from workers import moonwell_worker as mw
    k = mw._sv_key(pairs)
    return None if k is None else (str(borrower).lower(), k)


def _neg_get(key):
    """Исход из кэша ("no_plan" | "low") или None."""
    if key is None:
        return None
    ttl = float(getattr(config, "MW_CV_NEG_TTL_SEC", 0.0) or 0.0)
    with _neg_lock:
        v = _neg.get(key)
        if v is not None and time.monotonic() - v[0] < ttl:
            _neg_stats["hit"] += 1
            return v[1]
    return None


def _neg_put(key, kind: str) -> None:
    if key is None:
        return
    now = time.monotonic()
    ttl = float(getattr(config, "MW_CV_NEG_TTL_SEC", 0.0) or 0.0)
    with _neg_lock:
        _neg_stats["put"] += 1
        _neg[key] = (now, kind)
        if len(_neg) > 20_000:
            for k in [k for k, v in _neg.items() if now - v[0] >= ttl]:
                del _neg[k]


def _scan_markets() -> dict | None:
    """Все рынки залога с целями: {m_coll: {"sym","token","items","value","cash"}} (цепочка — order_chain).
    Без RPC (план — пулы книги, слоты — один раз на рынок). Общий для полос, кэш MW_CV_SCAN_CACHE_SEC."""
    from analysis.moonwell_hf import hf
    from services import hot_prep as _hot_prep
    from workers import moonwell_shot as shot
    from workers import moonwell_worker as mw
    book = mw.get_book()
    if book is None:
        return None
    accounts, markets, cf, li = mw._snapshot(book)
    ts = int(time.time()) + 2
    accrued = {m: mk.accrued(ts) for m, mk in markets.items()}
    min_usd = float(getattr(config, "MW_CV_MIN_USD", 3.0))
    mult = float(getattr(config, "MW_CV_CASH_MULT", 1.0))
    cash = {m: mw.cash_now(book, m) for m in markets}
    unc = uncapped_markets(markets, ts)
    by_m: dict = {}
    n_short, n_noplan, n_low, best_noplan = 0, 0, 0, (0.0, "")
    for i, (borrower, acc) in enumerate(accounts.items()):
        if not i & 127:
            _hot_prep.wait_if_hot(bg=True)
        if not acc.borrow:
            continue
        try:
            if hf(acc, accrued) >= 1.0:
                continue
            ranked = shot.rank_pairs(acc, unc, close_factor=cf, liquidation_incentive=li, ts=ts)
        except (KeyError, ValueError, ZeroDivisionError):
            continue
        pairs = []
        for p in ranked:
            mc, ml = p["m_coll"].lower(), p["m_loan"].lower()
            mk = markets.get(mc)
            if mc == ml or mk is None or cash_slot(mk.underlying, mc) is None:
                continue
            red = int((p.get("quote") or {}).get("redeem") or 0)
            if red <= 0 or (cash.get(mc) or 0) >= red * mult:
                continue                                 # кэша хватает — это работа реактивного пути
            pairs.append(p)
        if not pairs:
            continue
        n_short += 1
        nkey = _neg_key(borrower, pairs)
        hit = _neg_get(nkey)
        if hit is not None:                              # MCN: тот же отрицательный исход при тех же квотах
            if hit == "no_plan":
                n_noplan += 1
            else:
                n_low += 1
            continue
        try:
            pl, pair, _err = shot.best_plan(pairs, markets)
        except (KeyError, ValueError, ZeroDivisionError):
            pl, _err = None, None
        if pl is None:
            n_noplan += 1
            _neg_put(nkey, "no_plan")
            g = float(pairs[0].get("gross_usd") or 0.0)
            if g > best_noplan[0]:
                best_noplan = (g, f"{borrower[:10]} {pairs[0]['coll_sym']}/{pairs[0]['loan_sym']} {str(_err)[:60]}")
            continue
        if pl["est_usd"] < min_usd or not pair.get("p_loan"):
            n_low += 1
            _neg_put(nkey, "low")
            continue
        # MW_CV_LITE: прямой путь лайта без предпроверки — отказ (здорова к посадке) ≈873k газа против ≈350k у V6
        lite = shot.lite_address() if getattr(config, "MW_CV_LITE", False) else ""
        save = int(getattr(config, "MOONWELL_LITE_GAS_SAVE_DIRECT", 200_000)) if lite else 0
        if getattr(config, "MW_CV_LEG_RACE", False):
            # MW-RL: ноги по ставке гонки (MW_CV_TIP_PCT × оценка / ожидаемый газ) — меньше свопов, выше ставка
            pl = shot.race_legs(pl, pair, markets, pct=float(getattr(config, "MW_CV_TIP_PCT", 0.1)), extra=-save,
                                max_loss=float(getattr(config, "MW_VT_LEG_RACE_MAX_LOSS", 0.15)), tag="MCV",
                                borrower=borrower)
            if pl["est_usd"] < min_usd:
                n_low += 1
                _neg_put(nkey, "low")
                continue
        need = int(int(pl.get("redeem") or 0) * mult)
        if need <= 0:
            continue
        mc = pair["m_coll"].lower()
        exp_gas = int(pl["gas"]) - save
        by_m.setdefault(mc, []).append({
            "borrower": borrower, "need": need, "value": float(pl["est_usd"]), "pl": pl, "pair": pair,
            "m_loan": pair["m_loan"].lower(), "label": f"{pair['coll_sym']}/{pair['loan_sym']}",
            "to": lite or str(config.MOONWELL_CONTRACT_ADDRESS), "lite": bool(lite),
            "exp_gas": exp_gas, "gas": min(int(config.MOONWELL_GAS_LIMIT_MAX), int(exp_gas * 1.3)),
            "usd_raw": int(1e36 / pair["p_loan"]), "hf": hf(acc, accrued)})
    with _lock:
        _last_scan.update(short=n_short, no_plan=n_noplan, low=n_low, ok=sum(len(v) for v in by_m.values()),
                          markets=sorted(markets[m].symbol for m in by_m),
                          top_no_plan=f"${best_noplan[0]:,.0f} {best_noplan[1]}" if best_noplan[1] else "")
    out = {}
    max_txs = int(getattr(config, "MW_CV_MAX_TXS", 6))
    for mc, items in by_m.items():
        mk = markets[mc]
        if not slot_verified(mk.underlying, mc):
            continue
        chain = order_chain(items, max_txs)
        out[mc] = {"m_coll": mc, "sym": mk.symbol or mc[:10], "token": mk.underlying.lower(), "items": chain,
                   "value": sum(it["value"] for it in chain), "cash": int(cash.get(mc) or 0)}
    return out


_scan_cache = {"t": 0.0, "res": None}
_scan_lock = threading.Lock()
# MC1 (20.11): скан книги — ОДИН поток-сканер (раз в MW_CV_SCAN_SEC или сразу по событию кэша), полосы только читают
# готовый итог. Было: кэш 1 с, и каждый из трёх потоков полос (свой таймер 3 с + перекаты) пересчитывал всю книгу, как
# только заставал кэш просроченным — ≈1 скан/с; проба CPU 20.11: потоки mw_cv_* 9.9 с/мин, из них 6.9 — один поток.
_scanner = {"alive": False, "n": 0, "sec": 0.0, "wake_lanes": False}
_scan_wake = threading.Event()


def _scan_refresh() -> None:
    t0 = time.thread_time()
    res = _scan_markets() or {}
    with _scan_lock:
        _scan_cache.update(t=time.time(), res=res)
        _scanner["n"] += 1
        _scanner["sec"] += time.thread_time() - t0


def scan(only=None, exclude=None) -> dict | None:
    """Лучший рынок залога для полосы: only — только эти символы (закреплённая полоса), exclude — кроме этих
    (плавающая полоса не лезет на закреплённые рынки: один рынок — одна полоса). Итог берётся у сканера; итог старше
    MW_CV_SCAN_MAX_AGE_SEC (сканер встал) — целей нет. Без сканера (тесты, разовый вызов) — скан на месте, кэш 1 с."""
    if _scanner["alive"]:
        with _scan_lock:
            res, t = _scan_cache["res"], _scan_cache["t"]
        max_age = max(float(getattr(config, "MW_CV_SCAN_MAX_AGE_SEC", 10.0)),
                      2.0 * float(getattr(config, "MW_CV_SCAN_SEC", 3.0)) + 2.0)   # MCN: реже скан ≠ «сканер встал»
        if res is None or time.time() - t > max_age:
            _skip("scan_stale")
            return None
    else:
        with _scan_lock:
            now = time.time()
            if _scan_cache["res"] is None or now - _scan_cache["t"] > float(getattr(config, "MW_CV_SCAN_CACHE_SEC", 1.0)):
                _scan_cache.update(t=now, res=_scan_markets() or {})
            res = _scan_cache["res"]
    best = None
    for v in res.values():
        if only and v["sym"] not in only:
            continue
        if exclude and v["sym"] in exclude:
            continue
        if best is None or v["value"] > best["value"]:
            best = v
    return best


# ── отправка ──────────────────────────────────────────────────────────────────

def _base_wei() -> int:
    from workers import mw_vt
    return mw_vt._base_wei()


def _eth_usd() -> float:
    from workers import mw_vt
    return mw_vt._eth_usd()


def tip_wei(value_usd: float, exp_gas: int, gas: int, eth_usd: float, bal_wei: int, base_wei: int) -> int:
    from workers import v6_batch as v6
    want = v6.value_tip_gwei(value_usd, int(exp_gas), eth_usd, float(getattr(config, "MW_CV_TIP_PCT", 0.1)),
                             float(getattr(config, "MW_CV_TIP_FLOOR_GWEI", 0.5)),
                             float(getattr(config, "MW_CV_TIP_CAP_GWEI", 50.0)))
    return v6.vt_tip_wei(want, float(getattr(config, "MW_CV_TIP_MIN_GWEI", 0.45)), base_wei, int(gas), int(bal_wei),
                         float(getattr(config, "V6_VT_BALANCE_USE", 0.9)))


def _day_ok() -> bool:
    today = time.strftime("%Y-%m-%d", time.gmtime())
    with _lock:
        if _day["date"] != today:
            _day.update(date=today, gas_usd=0.0, profit_usd=0.0, stopped=False)
        cap = float(getattr(config, "MW_CV_DAILY_NET_LOSS_USD", 10.0) or 0.0)
        if cap > 0 and _day["gas_usd"] - _day["profit_usd"] > cap:
            if not _day["stopped"]:
                _day["stopped"] = True
                print(f"[MCV] стоп до конца суток: чистый убыток ${_day['gas_usd'] - _day['profit_usd']:.2f} > ${cap:g}")
            return False
    return True


def _calldata(it: dict, deadline: int) -> bytes:
    from workers import moonwell_shot as shot
    from workers import moonwell_worker as mw
    pair, pl = it["pair"], it["pl"]
    book = mw.get_book()
    with book._lock:
        markets = dict(book.markets)
    min_profit_raw = int(float(config.MOONWELL_MIN_PROFIT_ONCHAIN_USD) / (pair["p_loan"] / 1e36))
    enc = shot.encode_lite_liquidate if it.get("lite") else shot.encode_liquidate
    return enc(pair["m_loan"], pair["m_coll"], it["borrower"], pl["repay"], min_profit_raw, deadline, pl["legs"],
               markets, shot.floor_redeem(pl), shot.floor_debt(pair))


def _guards_ok() -> bool:
    import core.kill_switch as _ks
    if _ks.KILL_EVENT.is_set() or time.time() < _ks.EXEC_PAUSED_UNTIL or _ks.mw_paused():
        _skip("kill_switch")
        return False
    if not _day_ok():
        _skip("daily_stop")
        return False
    return True


def _principals(items: list) -> dict:
    """Страж: principal долга каждой цели по цепи (не по книге), параллельно — подготовка переката укладывается в
    запас до истечения. Сбой чтения — None (цель не ставим: дыра в nonce остановила бы цепочку выше)."""
    from concurrent.futures import ThreadPoolExecutor

    def one(it):
        try:
            return it["borrower"], int(_rpc("eth_getStorageAt", [it["m_loan"], hex(map_slot(it["borrower"],
                                                                         ACCOUNT_BORROWS_SLOT)), "latest"]), 16)
        except Exception:
            return it["borrower"], None
    with ThreadPoolExecutor(max_workers=max(1, min(8, len(items)))) as ex:
        return dict(ex.map(one, items))


def _sign(acct, x: dict, nonce: int, deadline: int) -> bytes:
    from services import validity_tx as _vt
    from web3 import Web3
    tx = {"to": Web3.to_checksum_address(x["it"].get("to") or config.MOONWELL_CONTRACT_ADDRESS),
          "data": _calldata(x["it"], deadline),
          "gas": int(x["it"]["gas"]), "nonce": int(nonce), "chainId": config.CHAIN_ID, "type": 2,
          "maxPriorityFeePerGas": int(x["tip"]), "maxFeePerGas": int(_vt.max_fee_wei(x["base"], x["tip"]))}
    return bytes(acct.sign_transaction(tx).raw_transaction)


def build(acct, ub: int, reuse: list | None = None, ln: Lane | None = None) -> dict | None:
    """План → подписанные условные tx (без отправки). reuse — nonce стоящей цепочки (перекат): k-я цель берёт
    k-й из них и подписывается сразу; цели сверх — nonce выдаётся при отправке. None — целей нет / RPC."""
    from services import base_time as _bt
    from workers import moonwell_shot as shot
    plan = scan(ln.only, ln.exclude) if ln is not None else scan()
    if plan is None:
        _skip("no_target")
        return None
    try:
        bal = int(_rpc("eth_getBalance", [acct.address, "latest"]), 16)
    except Exception:
        _skip("rpc")
        return None
    base, eth = _base_wei(), _eth_usd()
    deadline = int(_bt.ts(ub)) + int(config.MOONWELL_DEADLINE_SEC)
    reuse = sorted(reuse or [])
    pr = _principals(plan["items"])
    out = []
    for it in plan["items"]:
        principal = pr.get(it["borrower"])
        if principal is None:
            _skip("rpc_principal")
            break                                        # над дырой следующие не лягут
        if principal <= 0:
            _skip("no_principal")
            continue
        tip = tip_wei(it["value"], it["exp_gas"], it["gas"], eth, bal, base)
        if tip <= 0:
            _skip("balance")
            break
        ok_pb, cost = shot.payback(it["value"], it["exp_gas"], tip, base, eth)
        if not ok_pb:
            _skip("gas_payback")
            print(f"[MCV] gas_payback {it['label']} {it['borrower'][:10]} ${it['value']:.2f} < "
                  f"{float(config.MOONWELL_PAYBACK_MULT):g}×газ ${cost:.2f}")
            continue
        x = {"it": it, "tip": tip, "base": base, "principal": principal,
             "preds": predicates(plan["token"], plan["m_coll"], it["need"], it["m_loan"], it["borrower"], principal, ub)}
        if len(out) < len(reuse):
            x["nonce"] = reuse[len(out)]
            x["raw"] = _sign(acct, x, x["nonce"], deadline)
        out.append(x)
    if not out:
        return None
    return {"plan": plan, "items": out, "ub": ub, "deadline": deadline, "bal": bal, "reuse": reuse}


def send_built(acct, b: dict, retry_until: float = 0.0) -> tuple:
    """Отправка подписанной цепочки по порядку nonce → (записи, исход, время первого приёма). Перекат: старая tx
    того же nonce ещё в пуле (до её ub) → «underpriced» — повтор каждые MW_CV_ROLL_STEP_SEC до retry_until."""
    from cache import operator_pool as _op_pool
    from services import validity_tx as _vt
    from web3 import Web3
    entries, status, t_first = [], "ok", 0.0
    step = float(getattr(config, "MW_CV_ROLL_STEP_SEC", 0.1))
    for x in b["items"]:
        fresh = "nonce" not in x
        if fresh:
            nonce = _op_pool.allocate_nonce_for(acct)
            if nonce < 0:
                _skip("no_nonce")
                status = "no_nonce"
                break
            x["nonce"] = nonce
            x["raw"] = _sign(acct, x, nonce, b["deadline"])
        while True:
            ok, res = _vt.send(x["raw"], x["preds"])
            if ok or _vt.classify(res) not in ("underpriced", "known") or time.time() >= retry_until:
                break
            time.sleep(step)
        if not ok:
            if fresh:
                _op_pool.reset_nonce_for(acct, x["nonce"])
            status = _vt.classify(res)
            _skip("send_" + status)
            print(f"[MCV] send error {b['plan']['sym']} nonce={x['nonce']}: {str(res)[:160]}")
            break
        if not t_first:
            t_first = time.time()
        it = x["it"]
        entries.append({"borrower": it["borrower"], "need": it["need"], "value": it["value"], "pair": it["label"],
                        "usd_raw": it["usd_raw"], "nonce": x["nonce"], "tip": x["tip"],
                        "hs": ["0x" + Web3.keccak(primitive=x["raw"]).hex().removeprefix("0x")], "ub": b["ub"],
                        "principal": x["principal"], "lite": bool(it.get("lite")), "gas": int(it.get("gas") or 0),
                        "legs": len((it.get("pl") or {}).get("legs") or [])})
    return entries, status, t_first


def _install(ln: Lane, b: dict, entries: list, verb: str, extra: str = "") -> None:
    plan = b["plan"]
    with _lock:
        ln.chain = {"m_coll": plan["m_coll"], "sym": plan["sym"], "entries": entries, "t": time.time(), "ub": b["ub"]}
        _stats["placed" if verb == "placed" else "rolled"] = _stats.get("placed" if verb == "placed" else "rolled", 0) + 1
    if verb == "rolled" and not bool(getattr(config, "MW_CV_LOG_ROLLS", False)):
        return                                           # перекат каждые 13 с — строка только в сводке
    print(f"[MCV] {verb} [{ln.name}] {plan['sym']} m={plan['m_coll'][:10]} cash={plan['cash']} ub={b['ub']}{extra} "
          f"≈${sum(e['value'] for e in entries):,.2f} цепочка=[" + ", ".join(
              f"{e['pair']} {e['borrower'][:10]} ${e['value']:.2f} need≥{e['need']} {e['tip'] / 1e9:.2f}gw n{e['nonce']}"
              f" g{e.get('gas', 0) / 1e6:.2f}M/{e.get('legs', 0)}н{'·lite' if e.get('lite') else ''}"
              for e in entries) + f"] bal={b['bal'] / 1e18:.5f}")


def place_new(ln: Lane, acct) -> bool:
    from services import base_time as _bt
    if not _guards_ok():
        return False
    ub = _bt.first_block_at(time.time()) + int(getattr(config, "VT_MAX_LIFETIME_BLOCKS", 65))
    b = build(acct, ub, ln=ln)
    if b is None:
        return False
    if config.SNIPER_DRY_RUN:
        print(f"[DRY_RUN] MCV [{ln.name}] {b['plan']['sym']} txs={len(b['items'])} ≈${b['plan']['value']:,.2f}")
        return False
    entries, _st, _t = send_built(acct, b)
    if not entries:
        return False
    _install(ln, b, entries, "placed")
    return True


def roll(ln: Lane, acct, ch: dict, remaining: list) -> str:
    """Перекат без дыры: за MW_CV_PREP_LEAD_SEC до истечения — новая цепочка на тех же nonce (ub + окно), отправка
    в блок ub+1 (время блока детерминировано), повтор, пока секвенсер держит старую. → rolled | wait | skip | fail."""
    from cache import operator_pool as _op_pool
    from services import base_time as _bt
    max_ub = max(int(e["ub"]) for e in remaining)
    t_exp = _bt.ts_ms(max_ub + 1) / 1000.0
    now = time.time()
    if now < t_exp - float(getattr(config, "MW_CV_PREP_LEAD_SEC", 2.5)):
        return "wait"
    if config.SNIPER_DRY_RUN or not _guards_ok():
        return "skip"
    ub_new = max_ub + 1 + int(getattr(config, "VT_MAX_LIFETIME_BLOCKS", 65))
    reuse = sorted(e["nonce"] for e in remaining)
    b = build(acct, ub_new, reuse=reuse, ln=ln)
    if b is None:
        return "skip"                                    # целей нет — старая истечёт, nonce вернёт settle
    pause = t_exp + float(getattr(config, "MW_CV_ROLL_DELAY_SEC", 0.0)) - time.time()
    if pause > 0:
        time.sleep(pause)
    entries, status, t_first = send_built(acct, b, retry_until=t_exp + float(getattr(config, "MW_CV_ROLL_RETRY_SEC", 2.0)))
    if not entries:
        print(f"[MCV] roll fail [{ln.name}] {b['plan']['sym']} ub={max_ub}: {status} — старая истечёт, затем заново")
        return "fail"
    used = {e["nonce"] for e in entries}
    for nn in sorted((n for n in reuse if n not in used), reverse=True):
        _op_pool.reset_nonce_for(acct, nn)              # новая цепочка короче — свободные сверху вниз (старые истекли)
    gap_ms = (t_first - t_exp) * 1000.0
    with _lock:
        _stats["gap_ms"] = (_stats.get("gap_ms") or [])[-49:] + [round(gap_ms)]
    _install(ln, b, entries, "rolled", f" gap={gap_ms:+.0f}ms")
    return "rolled"


# ── кредит профита: выигрыш полосы → обратно на неё (owner_profit_sweep гасит первым) ─────────────────────────

def credits_path() -> str:
    import os
    p = getattr(config, "SWEEP_CREDITS_FILE", "") or ""
    return p or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "sweep_credits.json")


def add_credit(addr: str, usd: float, path: str | None = None) -> None:
    """+usd к кредиту полосы (атомарно, под flock — тот же файл читает и гасит scripts/owner_profit_sweep.py)."""
    import fcntl
    import json
    import os
    if usd <= 0:
        return
    path = path or credits_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            d = json.load(open(path))
        except Exception:
            d = {}
        a = addr.lower()
        d[a] = round(float(d.get(a, 0.0)) + float(usd), 4)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(d, f)
        os.replace(tmp, path)


def _report(ln: Lane, ch: dict, e: dict) -> None:
    """Посадка — строка + TG + batch_results (как MVT), профит/газ — в дневной счёт; взятый — метка для путей;
    профит — кредит полосы (вернётся на неё со следующим SWEEP)."""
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
    profit = float(res.get("profit_usd", 0.0) or 0.0)
    with _lock:
        _stats["landed"] += 1
        _stats["won"] += int(bool(res.get("ok")))
        _day["gas_usd"] += gas_usd
        _day["profit_usd"] += profit
    print(f"[MCV] landed [{ln.name}] {ch['sym']} {e['pair']} {e['borrower'][:10]}{' ·lite' if e.get('lite') else ''} "
          f"gas={int((rc or {}).get('gasUsed', '0x0'), 16)}/{e.get('gas', 0)} blk={blk} idx={idx} status={st} "
          f"ok={int(bool(res.get('ok')))} profit≈${profit:.2f} gas≈${gas_usd:.2f} "
          f"nonce={e['nonce']} tx={(rc or {}).get('transactionHash', e['hs'][-1])[:12]}"
          + (f" skip={res.get('skip')}" if res.get("skip") else ""))
    if res.get("ok") and profit > 0 and bool(getattr(config, "MW_CV_PROFIT_BACK", True)):
        try:
            add_credit(ln.addr, profit)
            print(f"[MCV] credit +${profit:.2f} → {ln.addr[:10]} ({ln.name}) — вернётся со SWEEP")
        except Exception as ex:                          # noqa: BLE001
            print(f"[MCV] credit error: {type(ex).__name__}: {str(ex)[:120]}")
    if res.get("ok") and blk:
        try:
            from workers import moonwell_shot as shot
            shot.mark_taken(e["borrower"], blk)
        except Exception:
            pass
    p = {"asset": ch["sym"], "pair": e["pair"], "round": "кэш", "agg": "", "src": "mw",
         "borrowers": [e["borrower"]], "usd_raw": e["usd_raw"], "hs": e["hs"], "nonce": e["nonce"], "path": "mw_cv"}
    try:
        _vt2._tg_landed(p, rc, blk, idx)                 # профит > 0 → owner_sweep_trigger.kick
    except Exception as ex:                              # noqa: BLE001
        print(f"[MCV] tg error: {type(ex).__name__}: {str(ex)[:120]}")


def tick(ln: Lane) -> None:
    """Нет цепочки → скан (не чаще MW_CV_SCAN_SEC); есть → посадки по счётчику nonce; перекат; истекла → заново."""
    from cache import operator_pool as _op_pool
    from services import base_time as _bt
    from services import validity_tx as _vt
    if not lane_ok(ln):
        return
    acct = _lane_acct(ln)
    if acct is None:
        return
    with _lock:
        ch = dict(ln.chain)
        ents = list(ch.get("entries") or [])
    if not ch:
        if time.time() - ln.scan_at < float(getattr(config, "MW_CV_SCAN_SEC", 3.0)):
            return
        ln.scan_at = time.time()
        place_new(ln, acct)
        return
    n = _vt.chain_nonce(acct.address)
    if n is None:
        _skip("nonce_read")
        return
    for e in [e for e in ents if e["nonce"] < n]:
        _report(ln, ch, e)
    remaining = [e for e in ents if e["nonce"] >= n]
    with _lock:
        ln.chain["entries"] = remaining
    if not remaining:
        with _lock:
            ln.chain = {}
        ln.scan_at = time.time()
        place_new(ln, acct)
        return
    if bool(getattr(config, "MW_CV_ROLL", True)) and len(remaining) == len(ents) and not ch.get("roll_failed"):
        r = roll(ln, acct, ch, remaining)
        if r in ("rolled", "wait"):
            return
        with _lock:                                      # skip/fail — эта цепочка истекает, дальше обычный путь
            ln.chain["roll_failed"] = True
    max_ub = max(int(e["ub"]) for e in remaining)
    if _bt.first_block_at(time.time()) <= max_ub + 2:
        return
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
            _report(ln, ch, e)
    for nn in free:                                      # сверху вниз
        _op_pool.reset_nonce_for(acct, nn)
    with _lock:
        ln.chain = {}
        _stats["expired"] += 1
    ln.scan_at = time.time()
    place_new(ln, acct)                                  # сразу — окно без условной минимально


def on_cash_event(m: str) -> None:
    """Хук moonwell_worker.on_cash_push: кэш рынка изменился — пересчитать скан и после него разбудить полосы (MC1:
    полосы работают на свежем итоге). Без сканера — будим полосы сразу, как раньше."""
    if _scanner["alive"]:
        _scanner["wake_lanes"] = True
        _scan_wake.set()
        return
    for ln in list(_LANES):
        ln.wake.set()


def _scanner_loop() -> None:
    from core.kill_switch import KILL_EVENT
    _scanner["alive"] = True
    try:
        while not KILL_EVENT.is_set():
            if not enabled():
                KILL_EVENT.wait(30.0)
                continue
            wake = _scanner["wake_lanes"]               # событие во время скана — флаг и Event останутся: пересчёт сразу
            _scanner["wake_lanes"] = False
            _scan_wake.clear()
            try:
                _scan_refresh()
            except Exception as e:                       # noqa: BLE001
                print(f"[MCV] scan error: {type(e).__name__}: {str(e)[:140]}")
            if wake:
                for ln in list(_LANES):
                    ln.wake.set()
            _scan_wake.wait(float(getattr(config, "MW_CV_SCAN_SEC", 3.0)))
    finally:
        _scanner["alive"] = False


def status_line() -> str:
    with _lock:
        st, day, sc = dict(_stats), dict(_day), dict(_last_scan)
        chains = " ".join(f"{ln.name}:{ln.chain.get('sym', '—')}×{len(ln.chain.get('entries') or [])}"
                          for ln in _LANES)
    gaps = sorted(st.get("gap_ms") or [])
    gap = f" gap p50={gaps[len(gaps) // 2]}ms max={gaps[-1]}ms" if gaps else ""
    n_sc, s_sc = _scanner["n"], _scanner["sec"]
    scn = f" scans={n_sc} cpu/scan={s_sc / n_sc * 1000:.0f}ms" if n_sc else ""
    return (f"[MCV] status placed={st['placed']} rolled={st.get('rolled', 0)}{gap}{scn} landed={st['landed']} "
            f"won={st['won']} expired={st['expired']} skips={st['skips']} day gas=${day['gas_usd']:.2f} "
            f"profit=${day['profit_usd']:.2f} lanes=[{chains}] | scan short={sc.get('short')} "
            f"no_plan={sc.get('no_plan')} low={sc.get('low')} ok={sc.get('ok')} {sc.get('markets')} "
            f"top_no_plan={sc.get('top_no_plan') or '—'} neg_cache hit={_neg_stats['hit']} put={_neg_stats['put']} "
            f"size={len(_neg)}")


def stats() -> dict:
    with _lock:
        return dict(_stats, lanes={ln.name: dict(ln.chain) for ln in _LANES}, day=dict(_day))


def _lane_loop(ln: Lane) -> None:
    from core.kill_switch import KILL_EVENT
    while not KILL_EVENT.is_set():
        if enabled():
            ln.wake.clear()
            try:
                tick(ln)
            except Exception as e:                       # noqa: BLE001
                print(f"[MCV] tick error [{ln.name}]: {type(e).__name__}: {str(e)[:140]}")
            ln.wake.wait(float(getattr(config, "MW_CV_TICK_SEC", 1.0)))
        else:
            KILL_EVENT.wait(30.0)


def worker() -> None:
    """Поток на полосу (перекат одной — пауза до 2.5 с — не задерживает другие) + сводка."""
    from core.kill_switch import KILL_EVENT
    scanner_started = False
    while not KILL_EVENT.is_set():
        if enabled():
            if not scanner_started:
                scanner_started = True
                threading.Thread(target=_scanner_loop, daemon=True, name="mw_cv_scan").start()
                print(f"[MCV] scanner thread: один скан на все полосы, раз в "
                      f"{float(getattr(config, 'MW_CV_SCAN_SEC', 3.0)):g} с / по событию кэша")
            for ln in lanes():
                if not ln.started:
                    ln.started = True
                    threading.Thread(target=_lane_loop, args=(ln,), daemon=True, name=f"mw_cv_{ln.addr[:8]}").start()
                    print(f"[MCV] lane thread {ln.addr[:10]} ({ln.name}) only={sorted(ln.only or [])} "
                          f"exclude={sorted(ln.exclude or [])}")
            if time.time() - _status_at[0] >= float(getattr(config, "MW_CV_STATUS_SEC", 600.0)):
                _status_at[0] = time.time()
                print(status_line())
            KILL_EVENT.wait(5.0)
        else:
            KILL_EVENT.wait(30.0)
