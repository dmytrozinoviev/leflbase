"""Бесплатная разовая проба отмены стоящей validity tx заменой (аудит перед M1 §9.4, R6; решение владельца 17.12).

Кошелёк роли probe. Tx — перевод 0 ETH самому себе (21000 газа), условие заведомо ложно: слот WETH, которого нет
(keccak метки, значение 0), «== 1». Ни одна tx не может включиться — газ не платится.
  A  — tip = пол (10 gwei), maxFee = base × mult + tip, условие «слот S1 == 1», block ≤ cur + окно;
  B  — тот же nonce, tip и maxFee × bump + 1, условие «слот S2 == 1» (отмена: ложное условие другим слотом);
  A′ — повтор сырой A после B: «underpriced / replacement» — в пуле стоит B (замена вытеснила A);
       «known» — A всё ещё в пуле (замена встала рядом или не встала);
  итог по цепи — после ub: счётчик nonce на блоке ub == N (ничего не легло), баланс не изменился.

    python -m tools.cancel_probe            сухо: кошелёк, баланс, nonce, что будет отправлено
    python -m tools.cancel_probe --go       отправить (только секвенсер: запасные узлы не нужны)

Запуск на le2-base (ключ пробы только там), nohup; итог — stdout, файл DONE рядом с отчётом, TG.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import time

from eth_utils import keccak

from chain.rpc import Pool
from chain.signer import Signer
from exec.validity import ValiditySender, pred_block, pred_storage
from ops import config as cfgmod
from ops.tg import TG, tr_time

WETH = "0x4200000000000000000000000000000000000006"
GWEI = 10**9


def _slot(tag: bytes) -> int:
    return int.from_bytes(keccak(b"le2.cancel_probe." + tag), "big")


async def run(a: argparse.Namespace) -> int:
    cfg = cfgmod.load(a.network, a.env)
    key = cfg.keys.get("probe")
    if not key:
        print("нет LE2_KEY_PROBE")
        return 2
    s = Signer(key, cfg.chain.id)
    rd = Pool(cfg.read_urls, "read", cfg.rpc.timeout_s)
    snd = ValiditySender(cfg.rpc.sequencer, [], 0, cfg.vt.send_timeout_s)
    out: dict = {"wallet": s.address}
    try:
        blk = await rd.get_block("latest")
        nn, bal = await rd.nonce(s.address), await rd.balance(s.address)
        if not (blk.ok and nn.ok and bal.ok):
            print("узел не ответил", blk.error, nn.error, bal.error)
            return 3
        base, head, n0, b0 = int(blk.value["baseFeePerGas"], 16), int(blk.value["number"], 16), nn.value, bal.value
        s1, s2 = _slot(b"A"), _slot(b"B")
        v1, v2 = await rd.storage(WETH, s1), await rd.storage(WETH, s2)
        if not (v1.ok and v2.ok) or v1.value or v2.value:
            print("слоты условий не нулевые или не прочитаны — стоп", v1, v2)
            return 3
        tip = int(cfg.vt.tip_floor_gwei * GWEI)
        fee_a = int(base * cfg.vt.basefee_mult) + tip
        tip_b, fee_b = int(tip * cfg.vt.replace_bump) + 1, int(fee_a * cfg.vt.replace_bump) + 1
        out.update(head=head, base_gwei=base / GWEI, nonce=n0, balance_eth=b0 / 1e18, tip_a=tip, tip_b=tip_b,
                   max_fee_a=fee_a, max_fee_b=fee_b, worst_check_eth=21000 * fee_b / 1e18)
        print(json.dumps(out, ensure_ascii=False))
        if 21000 * fee_b > b0:
            print("баланс меньше проверки maxFee × 21000 — стоп")
            return 3
        if not a.go:
            print("сухой прогон: --go — отправить")
            return 0
        ub = head + cfg.vt.window_blocks - 5
        ra, ha = s.sign(to=s.address, nonce=n0, gas=21000, max_fee=fee_a, max_prio=tip)
        rb, hb = s.sign(to=s.address, nonce=n0, gas=21000, max_fee=fee_b, max_prio=tip_b)
        pa = [pred_storage(WETH, s1, "=", 1), pred_block("<=", ub)]
        pb = [pred_storage(WETH, s2, "=", 1), pred_block("<=", ub)]
        res = {}
        r = await snd.send(ra, pa)
        res["A"] = {"hash": ha, "ok": r.ok, "kind": r.kind, "err": r.error[:200], "ms": round(r.ms, 1)}
        await asyncio.sleep(1.0)
        r = await snd.send(rb, pb)
        res["B"] = {"hash": hb, "ok": r.ok, "kind": r.kind, "err": r.error[:200], "ms": round(r.ms, 1)}
        await asyncio.sleep(1.0)
        r = await snd.send(ra, pa)
        res["A_again"] = {"ok": r.ok, "kind": r.kind, "err": r.error[:200]}
        print(json.dumps(res, ensure_ascii=False))
        # итог по цепи — после ub
        while True:
            b = await rd.block_number()
            if b.ok and b.value > ub + 5:
                break
            await asyncio.sleep(2)
        n_ub, n_now, bal2 = await rd.nonce(s.address, ub), await rd.nonce(s.address), await rd.balance(s.address)
        ra_, rb_ = await rd.receipt(ha), await rd.receipt(hb)
        fin = {"ub": ub, "nonce_at_ub": n_ub.value if n_ub.ok else None, "nonce_now": n_now.value if n_now.ok else None,
               "balance_eth": bal2.value / 1e18 if bal2.ok else None, "receipt_A": bool(ra_.ok and ra_.value),
               "receipt_B": bool(rb_.ok and rb_.value)}
        print(json.dumps(fin, ensure_ascii=False))
        landed = fin["nonce_at_ub"] != n0 or fin["receipt_A"] or fin["receipt_B"]
        accepted = res["B"]["ok"]
        evicted = res["A_again"]["kind"] == "err:underpriced"
        verdict = ("✅ отмена работает: замена с ложным условием принята, A вытеснена, ничего не легло"
                   if accepted and evicted and not landed else
                   "⚠ замена принята, но A ещё в пуле (повтор A — " + res["A_again"]["kind"] + ")"
                   if accepted and not landed else
                   "🔴 что-то легло — смотреть квитанции" if landed else
                   "🔴 замена с ложным условием НЕ принята: " + res["B"]["kind"] + " " + res["B"]["err"][:120])
        print(verdict)
        tg = TG(cfg.tg_token, cfg.tg_chat, "le2 ")
        await tg.send_now(f"проба отмены заменой {tr_time()}: {verdict}\nA {res['A']['kind']}, B {res['B']['kind']}, "
                          f"повтор A {res['A_again']['kind']}; nonce на ub {fin['nonce_at_ub']} (до {n0}); "
                          f"баланс {fin['balance_eth']} ETH")
        await tg.close()
        return 0 if (accepted and not landed) else 1
    finally:
        await snd.close()
        await rd.close()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--network", default="base")
    ap.add_argument("--env", default=None)
    ap.add_argument("--go", action="store_true")
    raise SystemExit(asyncio.run(run(ap.parse_args())))


if __name__ == "__main__":
    main()
