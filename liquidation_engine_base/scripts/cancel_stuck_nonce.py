"""SNC (09.11): снять застрявшую в пуле секвенсера tx полосы — пустой перевод 0 себе тем же nonce, ставка ступенями.

KEY_1 08.11 21:57: tx nonce 314 (выстрел пролива) осталась в пуле — баланс 0.0006 не покрывает её лимит × maxFee; каждый
новый выстрел полосы получал `replacement transaction underpriced`. Пополнять нельзя: исполнится старый выстрел.
Ставка неизвестна (выстрелы пролива 0.002…38 gwei) — пробуем maxFee по ступеням до потолка баланса (21k газа);
отказ секвенсера бесплатен, принятая замена стоит 21k × (base + tip).

usage: cancel_stuck_nonce.py <env> <ADDR> [--go] [--steps 2,5,12,20,28]
Движок можно не останавливать: nonce полосы движок берёт со счётчика цепи; после посадки замены счётчик пройдёт 314.
"""
from __future__ import annotations

import sys
import time

from eth_account import Account
from web3 import Web3

SEQ = "https://mainnet-sequencer.base.org"
READ = "https://mainnet.base.org"


def env_keys(path: str) -> list:
    out = []
    for ln in open(path):
        ln = ln.strip()
        if "=" in ln and not ln.startswith("#"):
            k, v = ln.split("=", 1)
            if k.startswith("MORPHO_OPERATOR_KEY_") or k == "PRIVATE_KEY":
                out.append(v.split("#")[0].strip().strip('"').strip("'"))
    return out


def main() -> int:
    env, addr = sys.argv[1], Web3.to_checksum_address(sys.argv[2])
    go = "--go" in sys.argv
    steps = [2.0, 5.0, 12.0, 20.0, 28.0]
    if "--steps" in sys.argv:
        steps = [float(x) for x in sys.argv[sys.argv.index("--steps") + 1].split(",")]
    acct = next((a for a in (Account.from_key(k) for k in env_keys(env) if k) if a.address == addr), None)
    if acct is None:
        print("ключ полосы в env не найден")
        return 2
    r = Web3(Web3.HTTPProvider(READ, request_kwargs={"timeout": 10}))
    s = Web3(Web3.HTTPProvider(SEQ, request_kwargs={"timeout": 10}))
    n = r.eth.get_transaction_count(addr, "latest")
    bal = r.eth.get_balance(addr)
    base = int(r.eth.get_block("latest")["baseFeePerGas"])
    cap = bal // 21_000
    print(f"{addr} nonce(цепь)={n} bal={bal / 1e18:.6f} base={base / 1e9:.4f} gwei потолок maxFee={cap / 1e9:.1f} gwei go={go}")
    for g in steps:
        mf = int(g * 1e9)
        if mf > cap:
            print(f"  {g} gwei > потолка баланса — стоп")
            break
        tx = {"to": addr, "value": 0, "data": b"", "gas": 21_000, "nonce": n, "chainId": 8453, "type": 2,
              "maxPriorityFeePerGas": mf - base * 2 if mf > base * 2 else mf // 2, "maxFeePerGas": mf}
        raw = acct.sign_transaction(tx).raw_transaction
        if not go:
            print(f"  [сухо] maxFee={g} gwei tip={tx['maxPriorityFeePerGas'] / 1e9:.4f}")
            continue
        try:
            h = s.eth.send_raw_transaction(raw)
        except Exception as e:  # noqa: BLE001
            print(f"  maxFee={g} gwei → отказ: {str(e)[:140]}")
            continue
        print(f"  maxFee={g} gwei → принято {h.hex()}")
        for _ in range(30):
            time.sleep(1)
            if r.eth.get_transaction_count(addr, "latest") > n:
                print(f"  ✅ счётчик цепи {r.eth.get_transaction_count(addr, 'latest')} — nonce {n} снят")
                return 0
        print("  ⚠️ за 30 с не легла — проверить вручную")
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
