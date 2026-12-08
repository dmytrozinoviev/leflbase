"""Математика Aave V3 для книги (S2, 15.10.2026; ← v3 services/aave_hf_fetcher.py, переписано без web3).

- разбор битмапа конфигурации резерва (ltv / LT / бонус / decimals / флаги) и конфигурации пользователя;
- e-mode 3.2+ (`getEModeCategoryCollateralConfig` + битмапы, пул Gnosis — ревизия 11);
- HF позиции локально — целочисленно по GenericLogic.calculateUserAccountData. Нужен не в горячем пути (там HF
  считает сам пул под override агрегатора, S3), а как сверка модели книги: тот же HF из балансов × цен × LT
  значит, что размер и бонус S4 мы считаем по той же модели, что пул.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from eth_abi import decode

from core.codec import make_call_encoder

WAD = 10 ** 18
MAX_U256 = 2 ** 256 - 1

enc_account = make_call_encoder("getUserAccountData(address)")
enc_user_cfg = make_call_encoder("getUserConfiguration(address)")
enc_user_emode = make_call_encoder("getUserEMode(address)")
enc_balance = make_call_encoder("balanceOf(address)")
enc_price = make_call_encoder("getAssetPrice(address)")
enc_reserve_data = make_call_encoder("getReserveData(address)")
enc_reserves_list = make_call_encoder("getReservesList()")
enc_emode_cfg = make_call_encoder("getEModeCategoryCollateralConfig(uint8)")
enc_emode_coll = make_call_encoder("getEModeCategoryCollateralBitmap(uint8)")
enc_emode_borr = make_call_encoder("getEModeCategoryBorrowableBitmap(uint8)")
enc_symbol = make_call_encoder("symbol()")
enc_base_unit = make_call_encoder("BASE_CURRENCY_UNIT()")
enc_configurator = make_call_encoder("getPoolConfigurator()")
enc_provider = make_call_encoder("ADDRESSES_PROVIDER()")
enc_revision = make_call_encoder("POOL_REVISION()")


@dataclass
class Reserve:
    asset: str
    symbol: str
    id: int
    a_token: str
    v_debt: str
    decimals: int
    ltv: int          # bps
    lt: int           # bps
    bonus: int        # bps, 10500 = +5%
    active: bool
    frozen: bool
    paused: bool
    borrowing: bool
    liq_fee: int = 0  # bps: доля БОНУСА, которую пул забирает в казну (S4: seized ликвидатора = залог − она)


@dataclass
class EMode:
    id: int
    ltv: int
    lt: int
    bonus: int
    coll_bitmap: int       # бит = id резерва
    borr_bitmap: int

    def is_coll(self, rid: int) -> bool:
        return bool((self.coll_bitmap >> rid) & 1)


@dataclass
class Position:
    """Позиция на блоке `block`. Суммы — сырые (единицы токена), стоимость — в базе оракула (1e8 = $1)."""
    user: str
    block: int
    hf: int                            # wad, из getUserAccountData (истина пула)
    coll_base: int
    debt_base: int
    user_cfg: int
    emode: int
    coll: dict[str, int] = field(default_factory=dict)   # asset → баланс aToken (только включённые залогом)
    debt: dict[str, int] = field(default_factory=dict)   # asset → баланс vDebt

    @property
    def hf_f(self) -> float:
        return self.hf / WAD if self.hf < MAX_U256 else float("inf")


def parse_reserve_config(cfg: int) -> dict:
    """ReserveConfiguration (DataTypes): биты 0–15 ltv, 16–31 LT, 32–47 бонус, 48–55 decimals, 56 active,
    57 frozen, 58 borrowing, 60 paused, 152–167 liquidationProtocolFee."""
    return {
        "ltv": cfg & 0xFFFF,
        "lt": (cfg >> 16) & 0xFFFF,
        "bonus": (cfg >> 32) & 0xFFFF,
        "decimals": (cfg >> 48) & 0xFF,
        "active": bool((cfg >> 56) & 1),
        "frozen": bool((cfg >> 57) & 1),
        "borrowing": bool((cfg >> 58) & 1),
        "paused": bool((cfg >> 60) & 1),
        "liq_fee": (cfg >> 152) & 0xFFFF,
    }


def parse_reserve_data(raw: bytes) -> dict:
    """getReserveData 3.2+ (ReserveDataLegacy, 15 слов): [0]config … [7]id [8]aToken [9]stDebt [10]vDebt."""
    if len(raw) < 11 * 32:
        raise ValueError(f"getReserveData: {len(raw)} байт")
    w = [raw[i * 32:(i + 1) * 32] for i in range(11)]
    return {"config": int.from_bytes(w[0], "big"), "id": int.from_bytes(w[7], "big"),
            "a_token": "0x" + w[8][12:].hex(), "v_debt": "0x" + w[10][12:].hex()}


def decode_account(raw: bytes) -> tuple[int, int, int, int, int, int]:
    """getUserAccountData → (collBase, debtBase, availBorrows, LT, ltv, hf)."""
    return decode(["uint256"] * 6, raw)


def u256(raw: bytes | None) -> int:
    return int.from_bytes(raw[:32], "big") if raw else 0


def is_collateral(user_cfg: int, rid: int) -> bool:
    return bool((user_cfg >> (2 * rid + 1)) & 1)


def is_borrowing(user_cfg: int, rid: int) -> bool:
    return bool((user_cfg >> (2 * rid)) & 1)


def percent_mul(a: int, bps: int) -> int:
    return (a * bps + 5000) // 10000


def wad_div(a: int, b: int) -> int:
    return (a * WAD + b // 2) // b


def local_account(pos: Position, reserves: dict[str, Reserve], emodes: dict[int, EMode],
                  prices: dict[str, int]) -> tuple[int, int, int]:
    """(collBase, debtBase, hf) по балансам и ценам — как GenericLogic ревизии 11 (Gnosis): средний LT НЕ
    округляется до bps (3.0–3.3 делили Σ(v·lt) / Σv нацело — ошибка до 1.3e-4), HF = Σ(v·lt)·WAD // (1e4·долг).
    Сверка 15.10 на 286 позициях: Δ = 0; вариант с целым средним LT — 71 позиция с Δ > 1e-9."""
    em = emodes.get(pos.emode) if pos.emode else None
    coll_base = debt_base = lt_acc = 0
    for asset, bal in pos.coll.items():
        r = reserves[asset]
        if r.lt == 0:
            continue
        v = bal * prices[asset] // 10 ** r.decimals
        lt = em.lt if em and em.is_coll(r.id) else r.lt
        coll_base += v
        lt_acc += v * lt
    for asset, bal in pos.debt.items():
        r = reserves[asset]
        debt_base += -(-bal * prices[asset] // 10 ** r.decimals)   # долг — вверх
    if debt_base == 0:
        return coll_base, 0, MAX_U256
    return coll_base, debt_base, lt_acc * WAD // (10000 * debt_base)


def liq_bonus(pos: Position, asset: str, reserves: dict[str, Reserve], emodes: dict[int, EMode]) -> int:
    """Бонус ликвидации залога `asset` для этой позиции (bps): e-mode-бонус, если залог в категории пользователя."""
    r = reserves[asset]
    em = emodes.get(pos.emode) if pos.emode else None
    return em.bonus if em and em.is_coll(r.id) else r.bonus
