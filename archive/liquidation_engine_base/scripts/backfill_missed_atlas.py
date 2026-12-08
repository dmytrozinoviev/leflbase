"""BR5 (2026-10-04, порт E1 Arbitrum) — бэкфилл `is_atlas` в `missed_liquidations` по цепи.

Зачем. До G4 (02.09) признак Atlas сравнивался с арбитрумовским EntryPoint и на Base был 0 всегда;
после G4 сбой `get_transaction` тоже давал 0 (F6). Строка с ложным 0 = «наш промах» вместо рекаптура
Atlas: сумма «мы упустили $X» врёт вверх.

Что делает (только чтение — БД и RPC):
  1. SELECT строк с `is_atlas` ≠ 1 (0 и NULL);
  2. по каждой — `Morpho.Liquidate` на `liq_block` с topic3 = заёмщик (узел с историей, RPC_INFURA);
     нет — `LiquidationCall` Aave (строки августа писал Aave-монитор);
  3. tx → `to`/селектор → вердикт тем же правилом, что движок (`ATLAS_ENTRYPOINTS`, `metacall`,
     `ATLAS_LIQUIDATORS`); три исхода: atlas / open / unknown (сбой узла, лога нет);
  4. jsonl по строке на запись + `backfill.sql` рядом: `UPDATE … WHERE id=N AND <старое значение>` —
     не перетирает изменённое после выгрузки. Метка только поднимается (0/NULL → 1, NULL → 0);
     попутно — роутер в `competitor`, солвер в `solver`, газ (до G4 их не было).
SQL НЕ применяется: применение — отдельный шаг владельца с бэкапом (правила 9, 11 BR0 §6.1).

Запуск — на сервере через раннер (правило 12), разбор — scripts/backfill_missed_atlas_report.py:
  K=~/.ssh/id_ed25519_le_base_lightsail; H=ubuntu@100.60.101.139
  scp -i $K scripts/prod_probe_run.sh scripts/backfill_missed_atlas.py scripts/backfill_missed_atlas_report.py $H:probes/bin/
  ssh -i $K $H 'nohup bash probes/bin/prod_probe_run.sh br5_backfill probes/bin/backfill_missed_atlas.py \
       probes/bin/backfill_missed_atlas_report.py </dev/null >/dev/null 2>&1 &'
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, ".")
import requests  # noqa: E402
from eth_utils import keccak  # noqa: E402

import config  # noqa: E402

LIQUIDATE_TOPIC = "0x" + keccak(
    text="Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)").hex()
# Строки августа (до 03.09) писал Aave-монитор: на Base тогда шёл Aave. user — topic3,
# ликвидатор — третье слово data.
AAVE_LIQ_TOPIC = "0x" + keccak(
    text="LiquidationCall(address,address,address,uint256,uint256,address,bool)").hex()


class Rpc:
    """Ротация архивных узлов. Разбор 05.10: первый прогон потерял 57 строк из 1 049 — Infura
    отвечал без `result` (лимит) дольше, чем 4 повтора по одному узлу; та же строка через минуту
    и на blastapi / dRPC-key / Tenderly отвечала. publicnode архив без токена не отдаёт (403)."""

    def __init__(self, urls: list):
        self.urls, self.i, self.s, self.n = list(urls), 0, requests.Session(), 0

    def __call__(self, method: str, params: list):
        err = None
        for i in range(8):
            url = self.urls[self.i % len(self.urls)]
            try:
                self.n += 1
                r = self.s.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method,
                                           "params": params}, timeout=20).json()
                if "result" in r:
                    return r["result"]
                raise RuntimeError(str(r.get("error") or r)[:120])
            except Exception as e:      # noqa: BLE001
                err = e
                self.i += 1
                time.sleep(min(8.0, 1.0 * (i + 1)))
        raise RuntimeError(f"{method}: {err}")


def verdict(caller: str | None, to: str | None, inp: str | None) -> bool:
    """То же правило, что `analysis.liquidation_call_monitor.is_atlas_capture`."""
    if caller and caller.lower() in config.ATLAS_LIQUIDATORS:
        return True
    if to and to.lower() in config.ATLAS_ENTRYPOINTS:
        return True
    return bool(inp) and inp[:10].lower() == config.ATLAS_METACALL_SELECTOR


def sql_lit(v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, (int, float)):
        return repr(v)
    return "'" + str(v).replace("'", "''") + "'"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="jsonl; backfill.sql пишется рядом")
    ap.add_argument("--since", default="2000-01-01", help="timestamp строк от (UTC)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--sleep", type=float, default=0.05, help="пауза между вызовами RPC, с")
    a = ap.parse_args()

    if os.environ.get("BACKFILL_RPC"):
        urls = [u.strip() for u in os.environ["BACKFILL_RPC"].split(",") if u.strip()]
    else:
        urls = [u for u in (getattr(config, n, "") for n in
                            ("RPC_INFURA", "RPC_BLASTAPI", "RPC_DRPC_KEY", "RPC_TENDERLY")) if u]
    if not urls:
        sys.exit("нет RPC_INFURA / BACKFILL_RPC — нужен узел с историческим getLogs")
    rpc = Rpc(urls)

    import db.database as db
    q = ("SELECT id, timestamp, borrower, liq_block, is_atlas, competitor, solver, "
         "competitor_gas_gwei, estimated_profit_usd, collateral_symbol, debt_symbol, filter_reason "
         "FROM missed_liquidations WHERE (is_atlas IS NULL OR is_atlas <> 1) AND timestamp >= ? "
         "ORDER BY id")
    with db.get_connection() as conn:
        rows = [dict(r) for r in conn.execute(q, (a.since,)).fetchall()]
    if a.limit:
        rows = rows[:a.limit]
    print(f"[BR5_BACKFILL] строк к проверке: {len(rows)}", flush=True)

    logs_cache: dict = {}
    tx_cache: dict = {}
    sql: list = []
    with open(a.out, "w") as out:
        for i, r in enumerate(rows):
            rec = {"k": "row", "id": r["id"], "ts": str(r["timestamp"])[:19], "borrower": r["borrower"],
                   "block": r["liq_block"], "old": r["is_atlas"], "prem": r["estimated_profit_usd"],
                   "pair": f"{r['collateral_symbol']}/{r['debt_symbol']}",
                   "filter": r["filter_reason"], "new": None, "status": "unknown"}
            try:
                blk = int(r["liq_block"] or 0)
                topic3 = "0x" + "00" * 12 + r["borrower"].lower().removeprefix("0x")
                key = (blk, topic3)
                if key not in logs_cache:
                    logs_cache[key] = rpc("eth_getLogs", [{
                        "address": config.MORPHO_BLUE_ADDRESS, "fromBlock": hex(blk), "toBlock": hex(blk),
                        "topics": [LIQUIDATE_TOPIC, None, None, topic3]}])
                    time.sleep(a.sleep)
                logs = logs_cache[key]
                proto = "morpho"
                if not logs:
                    akey = ("aave",) + key
                    if akey not in logs_cache:
                        logs_cache[akey] = rpc("eth_getLogs", [{
                            "fromBlock": hex(blk), "toBlock": hex(blk),
                            "topics": [AAVE_LIQ_TOPIC, None, None, topic3]}])
                        time.sleep(a.sleep)
                    logs, proto = logs_cache[akey], "aave"
                if not logs:
                    rec["status"] = "no_log"
                else:
                    lg = logs[0]
                    h = lg["transactionHash"]
                    caller = ("0x" + lg["topics"][2][-40:] if proto == "morpho"
                              else "0x" + lg["data"][2 + 64 * 2 + 24: 2 + 64 * 3])
                    rec["proto"] = proto
                    if h not in tx_cache:
                        tx_cache[h] = rpc("eth_getTransactionByHash", [h])
                        time.sleep(a.sleep)
                    tx = tx_cache[h] or {}
                    to, inp = tx.get("to"), tx.get("input") or ""
                    gp = int(tx.get("gasPrice") or tx.get("maxFeePerGas") or "0x0", 16)
                    v = verdict(caller, to, inp)
                    rec.update(new=1 if v else 0, status="atlas" if v else "open", tx=h, router=to,
                               caller=caller, gas_gwei=round(gp / 1e9, 6) if gp else None)
            except Exception as e:      # noqa: BLE001
                rec["status"], rec["err"] = "rpc_fail", str(e)[:120]
            out.write(json.dumps(rec, default=str) + "\n")

            # SQL: метка только вверх (0/NULL → 1, NULL → 0) + заполнение роутера/солвера/газа.
            if rec["new"] is not None:
                old = r["is_atlas"]
                sets = []
                if old is None or (rec["new"] == 1 and old != 1):
                    sets.append(f"is_atlas = {rec['new']}")
                if rec.get("router") and (r["competitor"] or "").lower() != rec["router"].lower():
                    sets.append(f"competitor = {sql_lit(rec['router'])}")
                if not r["solver"]:
                    sets.append(f"solver = {sql_lit(rec['caller'])}")
                if r["competitor_gas_gwei"] is None and rec.get("gas_gwei") is not None:
                    sets.append(f"competitor_gas_gwei = {rec['gas_gwei']}")
                if sets:
                    cond = "is_atlas IS NULL" if old is None else f"is_atlas = {int(old)}"
                    sql.append(f"UPDATE missed_liquidations SET {', '.join(sets)} "
                               f"WHERE id = {int(r['id'])} AND {cond};")
            if (i + 1) % 100 == 0:
                print(f"[BR5_BACKFILL] {i + 1}/{len(rows)} rpc={rpc.n}", flush=True)
        out.write(json.dumps({"k": "meta", "rows": len(rows), "rpc_calls": rpc.n,
                              "sql_updates": len(sql)}) + "\n")

    sql_path = os.path.join(os.path.dirname(os.path.abspath(a.out)), "backfill.sql")
    with open(sql_path, "w") as f:
        f.write("-- BR5 бэкфилл is_atlas; применять с бэкапом БД, отдельным шагом владельца\n"
                "BEGIN;\n" + "\n".join(sql) + "\nCOMMIT;\n")
    print(f"[BR5_BACKFILL] готово: {len(rows)} строк, rpc={rpc.n}, UPDATE={len(sql)} → {sql_path}")


if __name__ == "__main__":
    main()
