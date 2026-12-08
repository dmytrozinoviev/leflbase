"""
Gas cache — stores latest gas price fetched from RPC.
Updated by oracle_tx_worker / sniper_loop. Falls back to Base minimum.
"""
import threading

_lock = threading.Lock()
_gas_price_gwei: float = 0.005  # Base effective minimum (config.BASE_MIN_GAS_PRICE_WEI)
# RAW baseFeePerGas последнего блока (wei), БЕЗ headroom-множителя, который зашит в
# _gas_price_gwei (sniper_loop пишет туда baseFee×1.15). Нужен отдельно, потому что
# type-2 ставка строится от чистого baseFee: maxFee = baseFee×headroom + tip.
_base_fee_wei: int = 0
# G5: телеметрия подрезки ставки под баланс подписанта (clamp_fee_to_balance).
_clamp_stats: dict = {"count": 0, "last_from_gwei": 0.0, "last_to_gwei": 0.0}


def get_gas_price() -> float:
    with _lock:
        return _gas_price_gwei


def update_gas_price(price_gwei: float) -> None:
    global _gas_price_gwei
    if price_gwei and price_gwei > 0:
        with _lock:
            _gas_price_gwei = price_gwei


def get_base_fee_wei() -> int:
    """Последний известный RAW baseFeePerGas (wei); 0 = ещё не читали ни одного блока."""
    with _lock:
        return _base_fee_wei


def update_base_fee_wei(wei: int) -> None:
    global _base_fee_wei
    try:
        wei = int(wei)
    except (TypeError, ValueError):
        return
    if wei > 0:
        with _lock:
            _base_fee_wei = wei


def get_fire_gas_price_wei(multiplier: float = 1.0) -> int:
    """FIX-1.8 (2026-06-10, Arbitrum, аудит пролива 06-05): gasPrice для ПОДПИСИ TX.

    Кэш обновляется раз в _GAS_UPDATE_INTERVAL (15s→5s) с headroom base×1.15;
    на Arbitrum на спайке base fee 14:04–14:06 этого не хватило — 23 fire отвергнуты
    sequencer'ом ("max fee per gas less than block base fee"), включая $3,067.

    На Arbitrum Nitro превышение gasPrice над actual base fee было бесплатным —
    поэтому там headroom (GAS_FIRE_HEADROOM) можно было задирать почти без риска.
    ⚠️ На Base (стандартный EIP-1559 OP-stack, БЕЗ Nitro-квирка) это НЕ так: движок
    шлёт legacy (type 0) tx (см. workers/decision_worker.py), и под EIP-1559 legacy-tx
    оплачивается по полной ставке gasPrice, а не по actual base fee — то есть
    headroom/floor/cap ниже РЕАЛЬНО тратятся на каждой подписанной tx, не только
    во время спайков. GAS_FIRE_FLOOR_WEI/GAS_FIRE_MAX_WEI пересчитаны под
    BASE_MIN_GAS_PRICE_WEI (та же кратность, что была на Arbitrum), но сама
    floor/cap-модель (а не tight proportional headroom) остаётся Arbitrum-калибровкой
    поверх недействующего на Base допущения — см. комментарий у GAS_FIRE_HEADROOM
    в config.py, отдельного пересмотра не делали в этой сессии.

    НЕ использовать для ОЦЕНКИ затрат (profit/dust) — там get_gas_price().

    FIX-S5c (2026-06-15, Arbitrum): добавлены абсолютный ПОЛ (GAS_FIRE_FLOOR_WEI) и
    ПОТОЛОК (GAS_FIRE_MAX_WEI). На Arbitrum пол переживал вертикальный спайк base fee
    без re-sign (presigned TX живёт до 25s) практически бесплатно; потолок ограничивал
    worst-case overpay при degenerate base. На Base оба параметра — реальные расходы
    (см. предупреждение выше), не просто defensive cap.
    """
    import config as _cfg
    headroom = getattr(_cfg, "GAS_FIRE_HEADROOM", 1.30)
    floor    = getattr(_cfg, "GAS_FIRE_FLOOR_WEI", 0)
    cap      = getattr(_cfg, "GAS_FIRE_MAX_WEI", 0)
    signed = max(
        int(get_gas_price() * 1e9 * multiplier * headroom),
        getattr(_cfg, "BASE_MIN_GAS_PRICE_WEI", int(0.005e9)),
        floor,
    )
    if cap:
        signed = min(signed, cap)
    return signed


def _tip_divisor(gas_limit: int, expected_gas: int = 0) -> int:
    """H2-5: на что делится процентный бюджет tip'а.

    Место в батче покупает ставка ЗА ЕДИНИЦУ ГАЗА, а платим мы `tip × gas_used`.
    `gas_limit` — потолок с запасом под OOG (1.4M), а не ожидаемый расход (~800k), и
    делить бюджет на него значит недоставить ставку ровно в gas_limit/gas_used раз.
    Делитель никогда не больше gas_limit: иначе `gas_limit × maxFee` (резерв ноды)
    считался бы от ставки, которой мы не собирались платить.
    """
    import config as _cfg
    # B5b: газ плана v5 (ноги × хопы по квитанциям форка) точнее глобальной константы.
    exp = int(expected_gas or 0) or int(getattr(_cfg, "GAS_TIP_EXPECTED_GAS", 0) or 0)
    if exp <= 0:
        return int(gas_limit)
    return max(1, min(exp, int(gas_limit)))


def get_fire_tip_wei(est_profit_usd: float = 0.0, gas_limit: int = 0,
                     multiplier: float = 1.0, *,
                     race: bool = False, tip_cap_wei: int | None = None,
                     expected_gas: int = 0, tip_pct: float | None = None) -> int:
    """PRIORITY FEE (tip) на единицу газа — PROFIT-ПРОПОРЦИОНАЛЬНЫЙ (fixplan C1б).

    Бюджет tip'а = GAS_TIP_PROFIT_PCT × est_profit_usd, размазанный по ОЖИДАЕМОМУ
    расходу газа (H2-5, см. _tip_divisor — раньше делился по gas_limit, то есть по
    потолку с запасом под OOG, и половина объявленного бюджета не доезжала до ставки):
    на пыли ставка падает к полу, на ликвидации за $10k мы можем перебить конкурента,
    оставаясь в известной доле от прибыли. Прибыль оценена ДО tip'а (в
    estimate_net_profit_usd газ считается по baseFee), поэтому процент — прямой
    вычет: при 0.15 на руках остаётся ≥85% оценки.

    Fail-safe = ПОЛ, а не потолок: без цены ETH / без оценки прибыли мы всё равно
    отправляем tx (пропустить ликвидацию хуже, чем недоплатить tip), просто по
    минимальной ставке.
    """
    import config as _cfg
    floor = int(getattr(_cfg, "GAS_TIP_FLOOR_WEI", int(0.002e9)))
    cap   = int(getattr(_cfg, "GAS_TIP_MAX_WEI", int(50e9)))
    pct   = float(getattr(_cfg, "GAS_TIP_PROFIT_PCT", 0.15))
    if tip_pct is not None:            # MW-FIX R5: свой процент бюджета протокола (MOONWELL_TIP_PROFIT_PCT)
        pct = float(tip_pct)
    # G5 (пролив 2026-09-02): мягкий АБСОЛЮТНЫЙ кап поверх процентного бюджета.
    # Замер того дня: наша tx с 0.2205 gwei встала на idx 1103, победитель с 0.0029 gwei —
    # на idx 171, Atlas с 0.0057 gwei — успешно. То есть порядок внутри блока на Base
    # определяется приходом на секвенсер, а не ставкой; 76-кратная переплата не купила
    # ничего, зато через `gasLimit × maxFeePerGas` подняла требуемый резерв и упёрла
    # потолок сделки. Кап оставляет запас над наблюдаемыми ставками, но убирает разгон.
    # ── H2-3 (разбор 2026-09-15): кап зависит от того, В КАКОЙ ГОНКЕ мы участвуем ──
    # `race=True` — применение цены НЕ зависит ни от какой чужой транзакции (apply по
    # cutoff: цена становится реальной по времени блока, транзакции за этим нет).
    # Тогда порядок внутри батча покупается ставкой, и мягкий кап только мешает: в
    # блоке 51347154 победитель отдал 158.55 gwei и взял idx 1 с премией $2 445.63,
    # остальные по 0.0015-0.0019 gwei разобрали крохи с idx 57/87/1588. Наш кап
    # 0.05 gwei ниже ставки победителя в 3 171 раз. Ограничивают процентный бюджет,
    # GAS_TIP_MAX_WEI и баланс — они и должны.
    # `tip_cap_wei` — обратный случай: посылка держится на чужой транзакции (разлок SVR),
    # и ставка обязана быть НИЖЕ её, иначе секвенсер поставит нас впереди разлока.
    # Жёсткий потолок важнее пола: смысл здесь именно в порядке, а не в размере ставки.
    soft = int(getattr(_cfg, "GAS_TIP_SOFT_CAP_WEI", 0) or 0)
    if race and bool(getattr(_cfg, "GAS_TIP_RACE_UNCAPPED", True)):
        soft = 0
    if soft > 0:
        cap = min(cap, max(soft, floor))
    if tip_cap_wei is not None and tip_cap_wei > 0:
        cap = min(cap, int(tip_cap_wei))
    # Пол ниже потолка не поднимаем: в зависимом файре `tip_cap_wei` может оказаться
    # НИЖЕ GAS_TIP_FLOOR_WEI (Atlas 15.09 платил 0.0097 gwei при нашем поле 0.002 —
    # запас есть, но чужая ставка нам не подконтрольна). Порядок важнее пола.
    _clamp = lambda t: max(0, min(int(t), cap))
    if est_profit_usd <= 0 or gas_limit <= 0 or pct <= 0:
        return _clamp(floor)
    try:
        from cache.price_cache import get_price as _get_price
        eth_usd = float(_get_price("WETH") or 0.0)
    except Exception:
        eth_usd = 0.0
    if eth_usd <= 0:
        return _clamp(floor)
    budget_wei = (est_profit_usd * pct / eth_usd) * 1e18
    tip = int(budget_wei * max(1.0, multiplier) / _tip_divisor(gas_limit, expected_gas))
    return _clamp(max(floor, tip))


def max_signable_profit_usd(balance_wei: int, gas_limit: int,
                            multiplier: float = 1.0, *, race: bool = False) -> float:
    """Максимальный est_profit_usd, который этот баланс ВООБЩЕ способен подписать (P0-3).

    Обратная функция к get_fire_fee_params_wei: под EIP-1559 нода проверяет баланс как
    `gasLimit × maxFeePerGas` (не по фактической цене включения), а maxFeePerGas =
    baseFee×headroom + tip, где tip ∝ est_profit_usd. Значит баланс задаёт ЖЁСТКИЙ потолок
    прибыли, выше которого tx отклоняется по insufficient funds — на всех путях broadcast'а
    сразу. Именно это (0.0004 ETH на операторах → потолок ~$6) сделало 9 суток боевого
    режима на Base безрезультатными: чем дороже шанс, тем надёжнее отказ.

    G5 (пролив 2026-09-02): с появлением мягкого капа tip'а (GAS_TIP_SOFT_CAP_WEI)
    ставка перестаёт расти вместе с прибылью — а значит потолок «сколько прибыли
    подписуемо» ПЕРЕСТАЁТ БЫТЬ КОНЕЧНЫМ, как только баланс покрывает капнутую ставку.
    Это не косметика: при базе 0.005 gwei, headroom 3 и капе 0.05 gwei резерв одной
    транзакции ≈0.000091 ETH, то есть кошелёк с 0.0004 ETH подписывает ЛЮБОЙ приз —
    ровно те $29.68 и $2 362, которые он раньше отклонял. Функция обязана это
    показывать, иначе алерт «подписывает ≤$6» врёт после фикса ровно так же, как
    молчал до него.

    B6 (2026-09-27): `race=True` — тот же вопрос для ЧЕСТНОЙ гонки (H2-3), где мягкий кап
    снят (`GAS_TIP_RACE_UNCAPPED`) и ставка снова растёт с призом. Без этого heartbeat
    печатал `≤$∞` для операторов с 0.0013 ETH, хотя в cutoff-гонке такой кошелёк
    подписывает ставку ~0.9 gwei — бюджет приза ≈$12, а не «любой».

    Возвращает: inf  — ставка капнута, прибыль потолок больше не задаёт;
                 0.0 — баланс не тянет даже минимальный tip (файр невозможен вообще);
                -1.0 — цена ETH неизвестна, судить нечем.
    """
    import config as _cfg
    if balance_wei <= 0 or gas_limit <= 0:
        return 0.0
    pct = float(getattr(_cfg, "GAS_TIP_PROFIT_PCT", 0.15))
    if pct <= 0:
        return -1.0
    try:
        from cache.price_cache import get_price as _get_price
        eth_usd = float(_get_price("WETH") or 0.0)
    except Exception:
        eth_usd = 0.0
    if eth_usd <= 0:
        return -1.0

    base = get_base_fee_wei()
    if base <= 0:
        base = int(get_gas_price() * 1e9 / 1.15)
    base = max(base, int(getattr(_cfg, "BASE_MIN_GAS_PRICE_WEI", int(0.005e9))))
    headroom = float(getattr(_cfg, "GAS_BASEFEE_HEADROOM", 3.0))
    floor = int(getattr(_cfg, "GAS_TIP_FLOOR_WEI", int(0.002e9)))
    cap   = int(getattr(_cfg, "GAS_TIP_MAX_WEI", int(50e9)))

    # Потолок maxFeePerGas, который нода согласится зарезервировать под этот баланс.
    per_gas = balance_wei / float(gas_limit)
    tip_room = per_gas - base * headroom
    soft = int(getattr(_cfg, "GAS_TIP_SOFT_CAP_WEI", 0) or 0)
    if race and bool(getattr(_cfg, "GAS_TIP_RACE_UNCAPPED", True)):
        soft = 0                        # как в get_fire_tip_wei: в честной гонке капа нет
    if soft > 0:
        cap = min(cap, max(soft, floor))
    if tip_room < floor:
        return 0.0                      # даже пол tip'а не подписывается
    if tip_room >= cap:
        return float("inf")             # ставка упирается в кап, а не в баланс
    tip = min(tip_room, float(cap))
    # tip = est_profit_usd × pct / eth_usd × 1e18 × multiplier / divisor  →  обратно.
    # H2-5: делитель тот же, что в get_fire_tip_wei (ожидаемый расход, не потолок), иначе
    # обратная функция перестаёт быть обратной и алерт по операторам врёт в 1.75 раза.
    return tip * _tip_divisor(gas_limit) * eth_usd / (pct * 1e18 * max(1.0, multiplier))


def clamp_fee_to_balance(fee_fields: dict, gas_limit: int, balance_wei: int,
                         reserve_pct: float | None = None, *,
                         tip_cap_wei: int | None = None) -> dict:
    """G5: урезать ставку до той, которую этот баланс ВООБЩЕ способен подписать.

    Под EIP-1559 нода резервирует `gasLimit × maxFeePerGas` целиком, независимо от
    фактической цены включения. Поэтому тонкий оператор не «платит меньше» — он не
    подписывает ВООБЩЕ: 02.09 транзакция на $29.68 умерла в `insufficient funds for gas`
    на кошельке с 0.0004 ETH, при том что три конкурента забрали ту же минуту ставками
    в 0.003–0.006 gwei, которые этот баланс потянул бы легко.

    Отправить по меньшей ставке ≫ не отправить: тот же пролив показал, что порядок в
    блоке Base ставку не покупает (0.2205 gwei → idx 1103 против 0.0029 gwei → idx 171).
    Урезаем tip, `maxFeePerGas` пересобираем как baseFee-часть + урезанный tip; если и
    базовая часть не влезает — режем и её, но НЕ ниже минимума сети (иначе транзакция
    будет отвергнута как underpriced, что бессмысленно).

    `balance_wei <= 0` (баланс неизвестен) → fail-OPEN, поля возвращаются как есть.
    """
    if balance_wei <= 0 or gas_limit <= 0 or "maxFeePerGas" not in fee_fields:
        return fee_fields
    import config as _cfg
    if reserve_pct is None:
        reserve_pct = float(getattr(_cfg, "GAS_BALANCE_RESERVE_PCT", 0.95))
    budget_per_gas = int(balance_wei * max(0.0, min(1.0, reserve_pct)) / gas_limit)
    max_fee = int(fee_fields["maxFeePerGas"])
    if max_fee <= budget_per_gas:
        return fee_fields
    tip = int(fee_fields.get("maxPriorityFeePerGas", 0))
    base_part = max(0, max_fee - tip)
    min_net = int(getattr(_cfg, "BASE_MIN_GAS_PRICE_WEI", int(0.005e9)))
    floor = int(getattr(_cfg, "GAS_TIP_FLOOR_WEI", int(0.002e9)))
    if budget_per_gas < min_net + floor:
        # Не тянет даже сетевой минимум + пол tip'а — подписать нельзя ничем,
        # возвращаем как есть, чтобы отказ был явным (и попал в gate-skip как раньше).
        return fee_fields
    new_tip = max(floor, budget_per_gas - base_part)
    new_base = budget_per_gas - new_tip
    if new_base < min_net:
        new_base = min_net
        new_tip = max(floor, budget_per_gas - new_base)
    # H2-3: подрезка под баланс не имеет права ПОДНЯТЬ ставку выше жёсткого потолка
    # зависимого файра — `max(floor, …)` выше как раз это и умеет, когда пол tip'а
    # оказался больше чужой ставки, под которую мы встаём.
    if tip_cap_wei is not None and tip_cap_wei > 0 and new_tip > tip_cap_wei:
        new_tip = int(tip_cap_wei)
        new_base = max(min_net, budget_per_gas - new_tip)
    out = dict(fee_fields)
    out["maxPriorityFeePerGas"] = int(new_tip)
    out["maxFeePerGas"] = int(new_base + new_tip)
    # Маркер НЕ кладём в возвращаемый dict: он идёт прямо в sign_transaction, а
    # незнакомое поле там — ошибка подписи. Считаем отдельно, читается в heartbeat.
    with _lock:
        _clamp_stats["count"] += 1
        _clamp_stats["last_from_gwei"] = round(max_fee / 1e9, 6)
        _clamp_stats["last_to_gwei"] = round(out["maxFeePerGas"] / 1e9, 6)
    return out


def get_clamp_stats() -> dict:
    """Сколько раз ставка урезалась под баланс оператора (G5) — виден в heartbeat.
    Ненулевой счётчик = операторы недофинансированы, а не «всё в порядке»."""
    with _lock:
        return dict(_clamp_stats)


def get_fire_fee_params_wei(multiplier: float = 1.0, est_profit_usd: float = 0.0,
                            gas_limit: int = 0, balance_wei: int = 0, *,
                            race: bool = False, tip_cap_wei: int | None = None,
                            expected_gas: int = 0, tip_pct: float | None = None) -> dict:
    """Поля комиссии для ПОДПИСИ файра — EIP-1559 type-2 по умолчанию (fixplan C1).

    Возвращает {"maxFeePerGas", "maxPriorityFeePerGas"} (type-2) либо
    {"gasPrice"} — legacy-фолбэк при GAS_TX_TYPE_2=0 (аварийный откат одной
    env-переменной, если провайдер откажется принимать typed tx).

    Почему type-2: на Base порядок внутри блока/флешблока — по priority fee
    (op-geth TransactionsByPriceAndNonce), а legacy-tx списывается по полному
    gasPrice. Под legacy поднять ставку = платить её всегда; под type-2 платим
    baseFee + tip, а maxFeePerGas — только потолок. Поэтому headroom над baseFee
    здесь щедрый (переживает спайк между подписью и включением, стоит 0), а вся
    конкурентная часть ставки живёт в tip'е.
    """
    import config as _cfg
    if not bool(getattr(_cfg, "GAS_TX_TYPE_2", True)):
        return {"gasPrice": get_fire_gas_price_wei(multiplier)}

    base = get_base_fee_wei()
    if base <= 0:
        # Фолбэк: в _gas_price_gwei лежит baseFee×1.15 (sniper_loop) — снимаем буфер,
        # чтобы не умножить headroom на headroom.
        base = int(get_gas_price() * 1e9 / 1.15)
    base = max(base, int(getattr(_cfg, "BASE_MIN_GAS_PRICE_WEI", int(0.005e9))))

    # H2-3: `race` / `tip_cap_wei` — см. get_fire_tip_wei. Ставку решает вызывающий,
    # потому что только он знает, держится ли его посылка на чужой транзакции.
    tip = get_fire_tip_wei(est_profit_usd, gas_limit, multiplier,
                           race=race, tip_cap_wei=tip_cap_wei, expected_gas=expected_gas, tip_pct=tip_pct)
    headroom = float(getattr(_cfg, "GAS_BASEFEE_HEADROOM", 3.0))
    max_fee = int(base * headroom) + tip
    # G5: последний шаг — подрезка под баланс подписанта (см. clamp_fee_to_balance).
    return clamp_fee_to_balance({"maxFeePerGas": max_fee, "maxPriorityFeePerGas": tip},
                                gas_limit, balance_wei, tip_cap_wei=tip_cap_wei)
