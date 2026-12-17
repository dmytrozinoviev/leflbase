"""Математика Morpho Blue — целочисленная копия контракта (Morpho.sol, MathLib, SharesMathLib, ConstantsLib).

Перенос v1: `morpho_positions_fetcher.accrue_borrow_assets`, `_bonus_from_lltv`, `morpho_adapter.inv_lif_wad` —
здесь одним модулем чистых функций. Всё в сырых единицах; цена оракула — залог в единицах займа × 1e36.

  здоровье:    borrowed = toAssetsUp(borrowShares);  maxBorrow = collateral·price/1e36 · lltv   (оба вниз)
               позиция здорова ⇔ maxBorrow ≥ borrowed
  проценты:    interest = totalBorrowAssets · wTaylorCompounded(rate, Δt)   (3 члена ряда, не exp)
  LIF:         min(1.15, 1 / (1 − 0.3·(1 − lltv)))
  ликвидация:  по долям  seized = toAssetsDown(repaidShares) · LIF · 1e36 / price        (вниз)
               по залогу repaidShares = toSharesUp(seized · price / 1e36 / LIF)          (вверх)
"""
from __future__ import annotations

WAD = 10 ** 18
ORACLE_SCALE = 10 ** 36
VIRTUAL_SHARES = 10 ** 6
VIRTUAL_ASSETS = 1
LIQUIDATION_CURSOR = 3 * 10 ** 17
MAX_LIF = 115 * 10 ** 16
MAX_ELAPSED = 90 * 24 * 3600        # рынок, не тронутый дольше, — битый lastUpdate, а не история


def mul_div_down(x: int, y: int, d: int) -> int:
    return x * y // d


def mul_div_up(x: int, y: int, d: int) -> int:
    return (x * y + d - 1) // d


def to_assets_down(shares: int, total_assets: int, total_shares: int) -> int:
    return mul_div_down(shares, total_assets + VIRTUAL_ASSETS, total_shares + VIRTUAL_SHARES)


def to_assets_up(shares: int, total_assets: int, total_shares: int) -> int:
    return mul_div_up(shares, total_assets + VIRTUAL_ASSETS, total_shares + VIRTUAL_SHARES)


def to_shares_up(assets: int, total_assets: int, total_shares: int) -> int:
    return mul_div_up(assets, total_shares + VIRTUAL_SHARES, total_assets + VIRTUAL_ASSETS)


def w_taylor_compounded(rate: int, elapsed: int) -> int:
    first = rate * elapsed
    second = mul_div_down(first, first, 2 * WAD)
    third = mul_div_down(second, first, 3 * WAD)
    return first + second + third


def accrue(total_borrow_assets: int, rate: int, elapsed: int) -> int:
    """totalBorrowAssets после _accrueInterest (доли долга не меняются — долг позиции растёт на свою часть)."""
    if total_borrow_assets <= 0 or rate <= 0 or elapsed <= 0:
        return total_borrow_assets
    return total_borrow_assets + mul_div_down(total_borrow_assets, w_taylor_compounded(rate, min(elapsed, MAX_ELAPSED)),
                                              WAD)


def lif(lltv: int) -> int:
    """liquidationIncentiveFactor (WAD): 0.86 → 1.0438…, 0.945 → 1.0168…"""
    return min(MAX_LIF, WAD * WAD // (WAD - LIQUIDATION_CURSOR * (WAD - lltv) // WAD))


def borrowed(shares: int, tba: int, tbs: int) -> int:
    return to_assets_up(shares, tba, tbs)


def max_borrow(collateral: int, price: int, lltv: int) -> int:
    return mul_div_down(mul_div_down(collateral, price, ORACLE_SCALE), lltv, WAD)


def healthy(collateral: int, shares: int, tba: int, tbs: int, price: int, lltv: int) -> bool:
    return max_borrow(collateral, price, lltv) >= borrowed(shares, tba, tbs)


def hf(collateral: int, shares: int, tba: int, tbs: int, price: int, lltv: int) -> float:
    b = borrowed(shares, tba, tbs)
    return max_borrow(collateral, price, lltv) / b if b else float("inf")


def min_liq_shares(collateral: int, tba: int, tbs: int, price: int, lltv: int) -> int:
    """Наименьшее число долей долга, при котором позиция с залогом `collateral` ликвидируема по цене `price`
    (borrowed > maxBorrow). Страж M1 (17.12): долей у цели ≥ этого при залоге ≤ нашего — позиция ликвидируема и после
    частичного погашения, пред-ликвидации или чужого куска (проценты долг только растят — в безопасную сторону)."""
    mb = max_borrow(collateral, price, lltv)
    return mb * (tbs + VIRTUAL_SHARES) // (tba + VIRTUAL_ASSETS) + 1


def liq_price(collateral: int, shares: int, tba: int, tbs: int, lltv: int) -> int:
    """Цена оракула, на которой позиция заведомо здорова, а чуть ниже — уже нет (верхняя оценка границы с точностью
    до округлений; служит ключом сортировки, вердикт — `healthy`). 0 — долга нет; без залога — «бесконечность»."""
    b = borrowed(shares, tba, tbs)
    if b == 0:
        return 0
    if collateral == 0 or lltv == 0:
        return 1 << 255
    return mul_div_up(mul_div_up(b, WAD, lltv), ORACLE_SCALE, collateral)


def quote(collateral: int, shares: int, tba: int, tbs: int, price: int, lltv: int) -> dict:
    """Полная ликвидация, как её размерит контракт: гасим все доли, если залога хватает, иначе берём весь залог
    (остаток долга — плохой долг). {seized, repaid_shares, repaid_assets, bonus} — bonus в единицах займа:
    стоимость залога по оракулу − погашение (премия ДО продажи на DEX и газа)."""
    if shares <= 0 or collateral <= 0 or price <= 0:
        return {"seized": 0, "repaid_shares": 0, "repaid_assets": 0, "bonus": 0}
    f = lif(lltv)
    seized = mul_div_down(mul_div_down(to_assets_down(shares, tba, tbs), f, WAD), ORACLE_SCALE, price)
    repaid_shares = shares
    if seized > collateral:
        seized = collateral
        repaid_shares = min(shares, to_shares_up(mul_div_up(mul_div_up(seized, price, ORACLE_SCALE), WAD, f), tba, tbs))
    repaid = to_assets_up(repaid_shares, tba, tbs)
    return {"seized": seized, "repaid_shares": repaid_shares, "repaid_assets": repaid,
            "bonus": mul_div_down(seized, price, ORACLE_SCALE) - repaid}


SHOT_SAFETY = 2 * 10 ** 15          # 0.2% (= SAFETY Lite V3): проценты внутри Morpho между планом и исполнением


def shot_seized(full_seized: int, part: int, collateral: int) -> int:
    """`seizedAssets` выстрела Lite V3 (16.12, размер от ядра — контракт позицию не читает): кусок роутера, но не больше
    полного изъятия и залога за вычетом 0.2%. Всегда «по залогу», а не «по долям»: при цене исполнения ниже цены
    размера (заранее) и при процентах долей на это изъятие нужно МЕНЬШЕ — Morpho не уходит в переполнение долей;
    залог ≥ изъятия держит страж validity (`collateral_min_predicate`). Цена — 0.2% долга-пыли у заёмщика."""
    cap = mul_div_down(min(full_seized, collateral), WAD - SHOT_SAFETY, WAD)
    return max(0, min(part, cap))
