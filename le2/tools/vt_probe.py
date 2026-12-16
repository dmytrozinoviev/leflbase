"""Приёмка фазы 1: полный цикл стоящей validity tx на mainnet — постановка → перекат → посадка → решение по nonce.

Tx — перевод 0 ETH самому себе (21000 газа) с кошелька роли probe. Предикат `block ≥ cur + window + 10` заведомо
ложен в первом окне: первая tx обязана истечь, перекатиться тем же nonce и лечь во втором окне. Проверяются:
отправка в секвенсер, истечение без следа, перекат, посадка в блок допустимости, settle по счётчику на блоке ub,
квитанция, учёт стоимости.

    python -m tools.vt_probe                  сухо: кошелёк, баланс, сколько стоит, что будет отправлено
    python -m tools.vt_probe --go             отправить (LE2_MODE игнорируется: только эта проба идёт live)
    python -m tools.vt_probe --go --count 2   две пробы подряд

Запускать на сервере (правило «пробы — на сервере»), итог — в журнал и TG.
"""
from __future__ import annotations

import argparse
import asyncio
import time

from exec.validity import pred_block
from exec.vt_lane import Plan
from engines.morpho import MorphoEngine as Engine
from ops import config as cfgmod
from ops.tg import tr_time

GWEI = 10**9


async def run(args: argparse.Namespace) -> int:
    cfg = cfgmod.load(args.network, args.env)
    eng = Engine(cfg, echo=True)
    try:
        pre = await eng.preflight()
        ws = eng.fleet.by_role("probe")
        if not ws:
            print("нет кошелька роли probe: [fleet.wallets] probe = \"probe\" и LE2_KEY_PROBE в .env")
            return 2
        w = ws[0]
        tip = int(args.tip_gwei * GWEI)
        base = eng.gas.base_wei
        max_fee = int(base * cfg.vt.basefee_mult) + tip
        worst = 21000 * max_fee
        expect = 21000 * (base + tip)
        print(f"кошелёк {w.name} {w.address}: баланс {w.balance / 1e18:.6f} ETH, nonce {w.nonce.chain}")
        print(f"голова {pre['head']}, base {base / 1e9:.4f} gwei, tip {args.tip_gwei} gwei, проб {args.count}")
        print(f"стоимость посадки ≈ {expect / 1e18:.8f} ETH (+ L1 fee), проверка баланса ≤ {worst / 1e18:.8f} ETH")
        if not args.go:
            print("сухой прогон: --go — отправить")
            return 0
        eng.lane.mode = "live"
        tasks = eng.feed.tasks()
        await eng.feed.wait_head(10)
        results: list[tuple[str, dict]] = []
        for i in range(args.count):
            done = asyncio.Event()
            cur = eng.clock.block_at_ms(time.time() * 1000)
            valid_from = cur + cfg.vt.window_blocks + 10

            def on_done(outcome: str, rec: dict, ev: asyncio.Event = done) -> None:
                results.append((outcome, rec))
                ev.set()

            plan = Plan(key=f"vt_probe:{i}", role="probe", to=w.address, data=b"", gas_limit=21000, tip_wei=tip,
                        preds=lambda ub, v=valid_from: [pred_block(">=", v)], max_rolls=3,
                        meta={"valid_from": valid_from}, on_done=on_done)
            st = await eng.lane.submit(plan)
            if st is None:
                print(f"проба {i}: постановка не удалась (см. журнал)")
                break
            print(f"проба {i}: nonce {st.nonce}, ub {st.ub}, допустима с {valid_from}")
            await asyncio.wait_for(done.wait(), timeout=60)
            outcome, rec = results[-1]
            print(f"проба {i}: {outcome} {rec}")
        for t in tasks:
            t.cancel()
        ok = sum(1 for o, r in results if o == "landed" and r.get("status") == 1 and r.get("rolls", 0) >= 1)
        txt = (f"🧪 vt_probe {tr_time()}: {ok}/{args.count} полный цикл (перекат → посадка); "
               + "; ".join(f"{o} блок {r.get('block')} idx {r.get('idx')} перекатов {r.get('rolls')} "
                           f"цена {r.get('cost_wei', 0) / 1e18:.8f} ETH" for o, r in results))
        eng.j("vt_probe_result", ok=ok, count=args.count, results=results)
        print(txt)
        await eng.tg.send_now(txt)
        return 0 if ok == args.count else 1
    finally:
        await eng.close()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--network", default="base")
    ap.add_argument("--env", default=None)
    ap.add_argument("--go", action="store_true")
    ap.add_argument("--count", type=int, default=1)
    ap.add_argument("--tip-gwei", type=float, default=2.0)
    raise SystemExit(asyncio.run(run(ap.parse_args())))


if __name__ == "__main__":
    main()
