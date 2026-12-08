"""Moonwell (Compound v2) — модель ликвидности/HF, целочисленная копия Comptroller (L2 MW-L, 13.10.2026).

Источник формул — moonwell-fi/moonwell-contracts-v2@main (MW-R7, docs/2026-10_MOONWELL/2026-10-12_MW_R_RESEARCH.md §8):

  Comptroller.getHypotheticalAccountLiquidityInternal (без redeem/borrow-эффектов), по каждому рынку из getAssetsIn:
      tokensToDenom = mul_(mul_(CF, exchangeRate), price)                 — Exp·Exp = a·b / 1e18, усечение
      sumCollateral += tokensToDenom · mTokenBalance / 1e18               — mul_ScalarTruncateAddUInt
      sumBorrow     += price · borrowBalance / 1e18
      → (liquidity, shortfall) = (sumC − sumB, 0) | (0, sumB − sumC)

  MToken.accrueInterest:   sif = rate · Δt;  interest = sif · borrows / 1e18;  borrows += interest;
                           reserves += RF · interest / 1e18;  borrowIndex += sif · borrowIndex / 1e18
  MToken.exchangeRateStoredInternal:  (cash + borrows − reserves) · 1e18 / totalSupply  (0 supply → initial)
  Comptroller.liquidateCalculateSeizeTokens:
      ratio = div_(mul_(LI, pBorrowed), mul_(pCollateral, exchangeRate));  seize = ratio · repay / 1e18

Почему целые, а не float: правило M2 — модель принимается сверкой с ончейн getAccountLiquidity; на одном блоке
она обязана совпасть до единицы (L2-приёмка), а не «по знаку ±1e-4», как в R4. Проценты вперёд — только для двух рынков
пары (liquidateBorrow начисляет долг и залог, остальные рынки — stored, R7), остальные рынки не трогаем.

Цена — `price` рынка (getUnderlyingPrice, масштаб 1e(36 − dec)). Для OCR2-обёрток L3 подставит «ожидающую»
цену (раунд, который станет публичным в N*) через `prices=`; модель о классах фидов ничего не знает.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Dict, Iterable, Mapping, Optional, Tuple

EXP = 10 ** 18


@dataclass
class MarketState:
    """Состояние mToken на блоке (всё — сырые целые, как в контракте)."""
    m: str                         # адрес mToken, lower
    underlying: str = ""
    symbol: str = ""               # символ underlying (ключ getFeed оракула)
    decimals: int = 18             # underlying
    cf: int = 0                    # collateralFactorMantissa
    price: int = 0                 # oracle.getUnderlyingPrice(m) — «применённая» цена
    exchange_rate: int = 0         # exchangeRateStored
    borrow_index: int = 0
    accrual_ts: int = 0            # accrualBlockTimestamp
    borrow_rate: int = 0           # borrowRatePerTimestamp (на момент чтения)
    total_borrows: int = 0
    total_reserves: int = 0
    reserve_factor: int = 0
    cash: int = 0
    total_supply: int = 0
    protocol_seize_share: int = 3 * 10 ** 16

    def accrued(self, ts: int) -> "MarketState":
        """Копия рынка после accrueInterest() в момент ts (ставка — прочитанная: модель IRM зависит от
        cash/borrows, но внутри accrue Compound берёт ставку ДО начисления — ровно её мы и прочитали)."""
        dt = ts - self.accrual_ts
        if dt <= 0 or self.borrow_rate == 0:
            return self
        sif = self.borrow_rate * dt
        interest = sif * self.total_borrows // EXP
        tb = self.total_borrows + interest
        tr = self.reserve_factor * interest // EXP + self.total_reserves
        bi = sif * self.borrow_index // EXP + self.borrow_index
        er = ((self.cash + tb - tr) * EXP // self.total_supply) if self.total_supply else self.exchange_rate
        return replace(self, total_borrows=tb, total_reserves=tr, borrow_index=bi, exchange_rate=er, accrual_ts=ts)


@dataclass
class AccountState:
    """Позиция заёмщика: рынки getAssetsIn и getAccountSnapshot по ним."""
    a: str                                        # адрес, lower
    assets_in: Tuple[str, ...] = ()
    m_balance: Dict[str, int] = field(default_factory=dict)       # mToken
    borrow: Dict[str, int] = field(default_factory=dict)          # borrowBalanceStored
    borrow_index_at: Dict[str, int] = field(default_factory=dict) # borrowIndex рынка при чтении borrow
    block: int = 0


def _config():
    """Ленивый config (модуль чистый: тесты/скрипты без .env). Нет — пустышка с умолчаниями."""
    try:
        import config
        return config
    except Exception:                              # noqa: BLE001
        return object()


def borrow_at(acc: AccountState, mk: MarketState) -> int:
    """borrowBalanceStored после начисления рынка mk. Compound хранит principal/interestIndex, наружу их не
    отдаёт; пересчёт от stored даёт ошибку ≤ 1 ед. на шаг (floor(P·I0/i)·I1/I0 vs floor(P·I1/i))."""
    b = acc.borrow.get(mk.m, 0)
    i0 = acc.borrow_index_at.get(mk.m, 0)
    if not b or not i0 or mk.borrow_index == i0:
        return b
    return b * mk.borrow_index // i0


def liquidity(acc: AccountState, markets: Mapping[str, MarketState],
              prices: Optional[Mapping[str, int]] = None,
              accrue: Iterable[str] = (), ts: int = 0) -> Tuple[int, int]:
    """(liquidity, shortfall) в USD·1e18 — как Comptroller.getAccountLiquidity.

    prices — подмена цены по рынку (ожидающая цена OCR2-обёртки); accrue — рынки, начисляемые до ts
    (для liquidateBorrow: рынок долга и рынок залога пары)."""
    acc_set = set(accrue)
    sum_c = 0
    sum_b = 0
    for m in acc.assets_in:
        mk = markets[m]
        if m in acc_set and ts:
            mk = mk.accrued(ts)
        price = prices.get(m, mk.price) if prices else mk.price
        if price == 0:
            raise ValueError(f"PRICE_ERROR {m}")       # Comptroller вернул бы ошибку — не гадаем
        tokens_to_denom = (mk.cf * mk.exchange_rate // EXP) * price // EXP
        sum_c += tokens_to_denom * acc.m_balance.get(m, 0) // EXP
        sum_b += price * borrow_at(acc, mk) // EXP
    return (sum_c - sum_b, 0) if sum_c > sum_b else (0, sum_b - sum_c)


def hf(acc: AccountState, markets: Mapping[str, MarketState], **kw) -> float:
    """Σ залог·CF / Σ долг (по тем же целым) — для порогов и ранжирования; решение — по shortfall."""
    sum_c = sum_b = 0
    prices = kw.get("prices") or {}
    acc_set, ts = set(kw.get("accrue", ())), kw.get("ts", 0)
    for m in acc.assets_in:
        mk = markets[m]
        if m in acc_set and ts:
            mk = mk.accrued(ts)
        price = prices.get(m, mk.price)
        sum_c += (mk.cf * mk.exchange_rate // EXP) * price // EXP * acc.m_balance.get(m, 0) // EXP
        sum_b += price * borrow_at(acc, mk) // EXP
    return sum_c / sum_b if sum_b else float("inf")


def usd(amount_raw: int, price: int) -> float:
    """Сырые единицы underlying × цена оракула (1e(36−dec)) → USD."""
    return amount_raw * price / 1e36


def seize_tokens(repay: int, m_loan: MarketState, m_coll: MarketState, liquidation_incentive: int,
                 prices: Optional[Mapping[str, int]] = None) -> int:
    """Comptroller.liquidateCalculateSeizeTokens (всего mToken залога, до доли протокола)."""
    pb = prices.get(m_loan.m, m_loan.price) if prices else m_loan.price
    pc = prices.get(m_coll.m, m_coll.price) if prices else m_coll.price
    num = liquidation_incentive * pb // EXP
    den = pc * m_coll.exchange_rate // EXP
    if den == 0:
        return 0
    return (num * EXP // den) * repay // EXP


def liquidation_quote(acc: AccountState, m_loan: MarketState, m_coll: MarketState, *, close_factor: int,
                      liquidation_incentive: int, ts: int = 0, repay: int = 0,
                      prices: Optional[Mapping[str, int]] = None) -> Dict[str, int]:
    """Размер, который даст MoonwellLiquidatorV1._size: close factor → залог заёмщика → кэш рынка залога.

    Возвращает {repay, seize, ours, redeem, limit} (limit: 0 — close factor, 1 — залог, 2 — кэш, 3 — нечего).
    ts — момент выстрела (оба рынка начисляются до него, как в контракте)."""
    ml = m_loan.accrued(ts) if ts else m_loan
    mc = m_coll.accrued(ts) if ts else m_coll
    if mc.m == ml.m:
        mc = ml
    max_close = close_factor * borrow_at(acc, ml) // EXP
    r = max_close if (repay == 0 or repay > max_close) else repay
    limit = 0
    bal = acc.m_balance.get(mc.m, 0)

    def q(x):
        s = seize_tokens(x, ml, mc, liquidation_incentive, prices)
        ours = s - s * mc.protocol_seize_share // EXP
        return s, ours, mc.exchange_rate * ours // EXP

    if r == 0 or bal == 0:
        return {"repay": 0, "seize": 0, "ours": 0, "redeem": 0, "limit": 3}
    s, ours, red = q(r)
    if s > bal:
        r, limit = r * bal // (s + 1), 1
        s, ours, red = q(r)
    cash = mc.cash + (r if mc.m == ml.m else 0)
    if red > cash and mc.m == ml.m and getattr(_config(), "MOONWELL_CONTRACT_V6", False):
        # MWV6 (15.11): контракт V6 не режет один рынок по кэшу — redeem = кэш (наше погашение в нём), остаток
        # mTokens держит; ценность для плана = полный redeem (премия в mTokens). limit 4 = «часть держим».
        return {"repay": r, "seize": s, "ours": ours, "redeem": red, "limit": 4}
    if red > cash and mc.m == ml.m and mc.cash > 0 and red > r:
        # MWC (13.11, USDC→USDC 0x57a3: рынок занят на 99.99–100%, кэш $0–424 → «нулевой размер», конкуренты брали
        # своим капиталом): один рынок — наше погашение входит в кэш до redeem, вывод red = k·r (k = LI·(1−доля)) →
        # влезает при r ≤ кэш/(k−1). Контракт берёт repay из calldata и проверяет то же (_size (c)) — урезаем здесь.
        # Прибыль ≈ кэш рынка; запас MOONWELL_SAME_MARKET_CASH_FRAC — кэш меняется до исполнения.
        frac = float(getattr(_config(), "MOONWELL_SAME_MARKET_CASH_FRAC", 0.98))
        r2 = int(mc.cash * frac) * r // (red - r)
        if r2 > 0:
            s2, ours2, red2 = q(r2)
            if red2 <= mc.cash + r2:
                return {"repay": r2, "seize": s2, "ours": ours2, "redeem": red2, "limit": 2}
        return {"repay": 0, "seize": 0, "ours": 0, "redeem": 0, "limit": 3}
    if red > cash:
        if mc.m == ml.m or cash == 0:
            return {"repay": 0, "seize": 0, "ours": 0, "redeem": 0, "limit": 3}
        r, limit = r * cash // (red + 1), 2
        s, ours, red = q(r)
    return {"repay": r, "seize": s, "ours": ours, "redeem": red, "limit": limit}
