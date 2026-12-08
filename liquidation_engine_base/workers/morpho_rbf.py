"""
Замена транзакции (RBF) для Morpho-файра — readiness №10 (fixplan 2026-08-14).

**Проблема пункта.** Ставка считается ОДИН раз, при подписи. Если между подписью и
включением кто-то перебил tip, у нас нет ни повторной отправки с большей ставкой, ни
отмены: транзакция висит с занятым nonce и в лучшем случае включается проигравшей —
то есть ревертит `position is healthy` и платит за газ (на Base это $30–60 при
конкурентном tip'е, а не арбитрумовские $0.05 — см. `docs/2026-08-14_BASE_MORPHO_
LIQUIDATION_GAS_AND_RACE_MODEL.md`).

**Что здесь сделано.** После broadcast'а планируется одна фоновая корутина, которая через
`MORPHO_RBF_DELAY_SEC` (≈ блок Base) смотрит, съеден ли nonce оператора:

  • nonce съеден  → мы включились, делать нечего;
  • не съеден и позиция ВСЁ ЕЩЁ ликвидируема → переподписываем ТУ ЖЕ calldata тем же
    nonce с поднятой ставкой (bump ≥12.5%, требование geth к замене — 10% и по tip'у, и
    по maxFee) и шлём заново;
  • не съеден и позиция УЖЕ здорова (гонку проиграли) → шлём ОТМЕНУ: пустой self-transfer
    на 21000 газа тем же nonce. Наша ликвидация в этом случае гарантированно ревертнёт,
    и разница в цене — это разница между 21k и 200–600k газа по одной и той же ставке,
    то есть ~$3 против $30–60.

**Безопасность.** Замена не может привести к двойному исполнению: у обеих транзакций ОДИН
nonce, в цепочку попадёт ровно одна. Nonce у операторского пула уже выделен и не
трогается. Всё остальное — best-effort: любая ошибка оставляет исходную транзакцию жить
своей жизнью, ровно как до фикса.

**Дефолт — ВЫКЛЮЧЕНО (`MORPHO_RBF_ENABLED=false`).** Это осознанно: механизм имеет смысл
только когда операторские кошельки в состоянии подписать ПОДНЯТУЮ ставку (readiness №2 —
сейчас на них 0.0004 ETH, чего не хватает даже на первую), и включать его следует после
первых боевых файров, по их телеметрии, а не вслепую.
"""

from __future__ import annotations

import asyncio
import time

import config
from cache import operator_pool as _op_pool
from core.execution_paths import EXEC_PATH_PROTOCOL_MORPHO

# geth принимает замену при бампе ≥10% И по maxFeePerGas, И по maxPriorityFeePerGas.
# Берём с запасом — округление вниз на целочисленном умножении уже стоило бы отказа.
_MIN_BUMP = 1.125


def _enabled() -> bool:
    return bool(getattr(config, "MORPHO_RBF_ENABLED", False))


def bump_fees(fee_fields: dict, mult: float | None = None) -> dict:
    """Поднять ставку под правила замены. Legacy-поля (`gasPrice`) поддержаны для случая
    GAS_TX_TYPE_2=0. Потолок tip'а — тот же GAS_TIP_MAX_WEI, что и у первой подписи:
    замена не повод выходить за аварийный cap."""
    mult = max(_MIN_BUMP, float(mult or getattr(config, "MORPHO_RBF_BUMP_MULT", 1.25)))
    cap = int(getattr(config, "GAS_TIP_MAX_WEI", int(50e9)))
    out = dict(fee_fields)
    if "maxPriorityFeePerGas" in out:
        old_tip = int(out["maxPriorityFeePerGas"])
        new_tip = min(cap, max(int(old_tip * mult), old_tip + 1))
        # Если tip уже упёрся в cap, бампить нечего — замену делать бессмысленно.
        if new_tip < int(old_tip * _MIN_BUMP):
            return {}
        out["maxPriorityFeePerGas"] = new_tip
        out["maxFeePerGas"] = max(int(int(out.get("maxFeePerGas", 0)) * mult),
                                  int(out.get("maxFeePerGas", 0)) + new_tip - old_tip,
                                  new_tip)
    elif "gasPrice" in out:
        out["gasPrice"] = int(int(out["gasPrice"]) * mult)
    return out


def _nonce_consumed(operator, nonce: int) -> bool | None:
    """True = наш nonce уже в цепочке (включились). None = спросить не удалось."""
    # R4 (27.09): было `RPC_RECEIPT or RPC_NATIVE` — первым шёл Alchemy (квота кончилась
    # 04.09), и вопрос «включились ли мы» получал None вместо ответа. Теперь — та же
    # измеренная цепочка, что у receipt-пути (Chainstack → publicnode → blastapi → …),
    # две попытки: один отказ узла не должен превращаться в «не знаю».
    from web3 import Web3
    from services.receipt_collector import _receipt_urls
    for url in _receipt_urls()[:2]:
        try:
            from services.web3_factory import make_w3   # BR2b (F9): без повторов под WEB3_NO_RETRY
            w3 = make_w3(url, timeout=2.0)
            return int(w3.eth.get_transaction_count(operator.address, "latest")) > nonce
        except Exception:
            continue
    return None


def _cancel_tx(operator, nonce: int, fee_fields: dict) -> dict:
    """Пустой self-transfer тем же nonce — вытесняет обречённую ликвидацию за 21k газа."""
    tx = {"to": operator.address, "value": 0, "data": b"",
          "gas": 21_000, "nonce": nonce, "chainId": config.CHAIN_ID, **fee_fields}
    if "maxFeePerGas" in fee_fields:
        tx["type"] = 2
    return tx


async def schedule_replacement(*, operator, nonce: int, tx: dict, borrower: str,
                               record: dict, confirm_fn, est_profit: float,
                               broadcast_fn) -> str:
    """Одна попытка замены. Возвращает исход строкой (для логов/тестов):
    "disabled" | "included" | "replaced" | "cancelled" | "skipped:<причина>".

    `confirm_fn(borrower, record) -> (verdict, oracle_price, state, src)` — тот же авторитетный
    on-chain confirm, что и у гейта (синхронный, зовётся через to_thread).
    `broadcast_fn(raw_tx) -> awaitable` — тот же multi-path broadcast, что и у файра.
    """
    if not _enabled():
        return "disabled"
    try:
        delay = float(getattr(config, "MORPHO_RBF_DELAY_SEC", 2.5))
        await asyncio.sleep(delay)

        consumed = await asyncio.to_thread(_nonce_consumed, operator, nonce)
        if consumed is not False:
            # True — включились; None — спросить не смогли, и тогда замена опаснее
            # бездействия (можем перебить собственную успешную ликвидацию отменой).
            return "included" if consumed else "skipped:nonce_unknown"

        _res = await asyncio.to_thread(confirm_fn, borrower, record)
        verdict = _res[0] if _res else None

        new_fees = bump_fees({k: v for k, v in tx.items()
                              if k in ("maxFeePerGas", "maxPriorityFeePerGas", "gasPrice")})
        if not new_fees:
            return "skipped:tip_at_cap"

        if verdict is True:
            new_tx = dict(tx)
            new_tx.update(new_fees)
            outcome = "replaced"
        elif verdict is False and bool(getattr(config, "MORPHO_RBF_CANCEL", True)):
            # Гонку проиграли: наша ликвидация теперь гарантированно ревертит. Отмена
            # стоит 21k газа вместо 200–600k по той же ставке.
            new_tx = _cancel_tx(operator, nonce, new_fees)
            outcome = "cancelled"
        else:
            return "skipped:undecided"

        signed = operator.sign_transaction(new_tx)
        await broadcast_fn(bytes(signed.raw_transaction))
        _tip = new_fees.get("maxPriorityFeePerGas", new_fees.get("gasPrice", 0)) / 1e9
        print(f"[MORPHO_RBF] {outcome} {borrower[:10]}... nonce={nonce} "
              f"tip→{_tip:.4f}gwei est_profit=${est_profit:.2f} "
              f"[{EXEC_PATH_PROTOCOL_MORPHO}] t={time.time():.0f}")
        return outcome
    except Exception as e:
        print(f"[MORPHO_RBF] skipped {borrower[:10]}...: {e}")
        return f"skipped:{type(e).__name__}"
