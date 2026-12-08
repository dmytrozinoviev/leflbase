"""PSW (06.11): профит owner → ETH → полосы le-base (cron). Подписывает ТОЛЬКО owner (`PRIVATE_KEY`): ключ owner в
Morpho/V6/Moonwell не подписывает — движок останавливать не нужно, nonce полос не трогаем (они только получают ETH).

Контракты v5/V6/MW V3 шлют прибыль owner'у в токене долга (почти всегда USDC). Шаги:
  1. USDC ≥ SWEEP_MIN_USD → WETH (Uniswap V3 SwapRouter02, пул 0.05%, minOut 99% котировки) → unwrap; WETH на owner — unwrap;
  2. свободный ETH owner'а (минус SWEEP_KEEP_ETH и газ) — по полосам по порядку, каждая ДО цели (SWEEP_TARGETS
     «адрес:цель,…»); переводы < SWEEP_MIN_XFER_ETH не делаем; остаток сверх целей — на SWEEP_SURPLUS_TO (по умолч. первая
     цель = V6; «off» — оставить на owner). На owner — только SWEEP_KEEP_ETH (0.0045 ≈ $10) на газ (SWS 07.11);
  3. TG — что сделано (и чужие токены на owner, которые не конвертируем).
MCV4 (16.11): ДО целей — кредиты полос MCV (data/sweep_credits.json, «адрес → $», пишет движок при посадке с
профитом): выигрыш возвращается на ту полосу, что его взяла (в ETH по котировке USDC→WETH, не больше свободного ETH;
остаток кредита ждёт следующего запуска).
usage: owner_profit_sweep.py <env> [--go] [--rpc URL]
"""
from __future__ import annotations

import fcntl
import json
import re
import sys
import time

import requests
from eth_account import Account
from web3 import Web3

USDC = Web3.to_checksum_address("0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913")
WETH = Web3.to_checksum_address("0x4200000000000000000000000000000000000006")
ROUTER = Web3.to_checksum_address("0x2626664c2603336E57B271c5C0b26F421741e481")
QUOTER = Web3.to_checksum_address("0x3d4e44Eb1374240CE5F1B871ab261CD16335B76a")
# по порядку ценности (06.11): V6 (VT6) → VT2 → пул KEY_1 (минимум) → вторая полоса VT6
DEFAULT_TARGETS = ("0x1cD78507094eD8F16221d82F3C039641f3BB9E9E:0.025,"
                   "0x3F41272bB1776dc9dCD10B097321eEea8366Cc0B:0.0125,"
                   "0x1C1370931B3e893e13e03f3A50907db7c5024a64:0.005,"
                   "0xEdbd00e52545161E682F92Bf1D0C81355F533C19:0.0025")
NAMES = {"0x1cd78507": "KEY_4 V6", "0x3f41272b": "KEY_2 MVT cbXRP", "0x1c137093": "KEY_1 MVT-2", "0xedbd00e5": "KEY_3 LEFT",
         "0x16a8bf8c": "KEY_5 VT2G", "0xa328cc63": "KEY_6 VT6 доп.", "0xb0a907ab": "KEY_7 MCV",
         "0x5f127c0c": "KEY_8 MCV cbBTC", "0x87f90c68": "KEY_9 MCV USDC"}
OTHER_TOKENS = {"EURC": "0x60a3E35Cc302bFA44Cb288Bc5a4F316Fdb1adb42",
                "cbBTC": "0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf"}

ERC = [{"name": "balanceOf", "type": "function", "stateMutability": "view", "inputs": [{"type": "address"}],
        "outputs": [{"type": "uint256"}]},
       {"name": "allowance", "type": "function", "stateMutability": "view",
        "inputs": [{"type": "address"}, {"type": "address"}], "outputs": [{"type": "uint256"}]},
       {"name": "approve", "type": "function", "stateMutability": "nonpayable",
        "inputs": [{"type": "address"}, {"type": "uint256"}], "outputs": [{"type": "bool"}]},
       {"name": "withdraw", "type": "function", "stateMutability": "nonpayable", "inputs": [{"type": "uint256"}],
        "outputs": []}]
ROUTER_ABI = [{"name": "multicall", "type": "function", "stateMutability": "payable",
               "inputs": [{"type": "bytes[]"}], "outputs": [{"type": "bytes[]"}]},
              {"name": "unwrapWETH9", "type": "function", "stateMutability": "payable",
               "inputs": [{"type": "uint256"}, {"type": "address"}], "outputs": []},
              {"name": "exactInputSingle", "type": "function", "stateMutability": "payable",
               "inputs": [{"type": "tuple", "components": [
                   {"name": "tokenIn", "type": "address"}, {"name": "tokenOut", "type": "address"},
                   {"name": "fee", "type": "uint24"}, {"name": "recipient", "type": "address"},
                   {"name": "amountIn", "type": "uint256"}, {"name": "amountOutMinimum", "type": "uint256"},
                   {"name": "sqrtPriceLimitX96", "type": "uint160"}]}], "outputs": [{"type": "uint256"}]}]
QUOTER_ABI = [{"name": "quoteExactInputSingle", "type": "function", "stateMutability": "nonpayable",
               "inputs": [{"type": "tuple", "components": [
                   {"name": "tokenIn", "type": "address"}, {"name": "tokenOut", "type": "address"},
                   {"name": "amountIn", "type": "uint256"}, {"name": "fee", "type": "uint24"},
                   {"name": "sqrtPriceLimitX96", "type": "uint160"}]}],
               "outputs": [{"type": "uint256"}, {"type": "uint160"}, {"type": "uint32"}, {"type": "uint256"}]}]
# SwapRouter02: recipient = address(2) — WETH остаётся на роутере и тут же unwrapWETH9 → ETH на owner (одна tx)
ADDRESS_THIS = "0x0000000000000000000000000000000000000002"
# SWG (07.11): газ, без которого owner не сможет ни свапнуть, ни разослать (approve+swap+4 перевода ≈ 330k с запасом)
SWEEP_GAS_UNITS = 400_000
GAS_ALERT_FILE = "/tmp/owner_profit_sweep.gas_alert"
GAS_ALERT_EVERY_SEC = 6 * 3600


def gas_short(eth_wei: int, base_fee_wei: int, units: int = SWEEP_GAS_UNITS) -> int:
    """Сколько wei не хватает owner'у на газ запуска (0 — хватает). Цена — как в send(): base×3 + 0.001 gwei."""
    need = units * (base_fee_wei * 3 + 1_000_000)
    return max(0, need - eth_wei)


def gas_alert_due(now: float, path: str = GAS_ALERT_FILE, every: float = GAS_ALERT_EVERY_SEC) -> bool:
    """Пуш «owner без газа» — не чаще раза в `every` с (cron */15 иначе спамит)."""
    try:
        with open(path) as f:
            if now - float(f.read().strip() or 0) < every:
                return False
    except (OSError, ValueError):
        pass
    try:
        with open(path, "w") as f:
            f.write(str(now))
    except OSError:
        pass
    return True


def read_env(path: str) -> dict:
    env = {}
    for line in open(path):
        m = re.match(r'^([A-Z0-9_]+)=\s*"?([^"#\n]*)"?', line.strip())
        if m:
            env[m[1]] = m[2].strip()
    return env


def parse_targets(spec: str) -> list:
    out = []
    for part in (spec or "").split(","):
        if ":" in part:
            a, v = part.split(":", 1)
            out.append((Web3.to_checksum_address(a.strip()), float(v)))
    return out


def plan_transfers(free_wei: int, balances: dict, targets: list, min_xfer_wei: int,
                   surplus_to: str | None = None) -> list:
    """[(адрес, сколько wei)] — по порядку целей, каждая до цели, пока есть свободный ETH; пыль не шлём.
    Полоса может стоять в списке дважды (ступени: KEY_3 до 0.5 → KEY_5 до 0.4 → KEY_3 до 1.0) — вторая ступень
    считает недостачу от баланса ПОСЛЕ первой, переводы на один адрес складываются.
    SWS (07.11, владелец): остаток сверх целей — целиком на `surplus_to` (по умолчанию V6), на owner остаётся
    только запас SWEEP_KEEP_ETH на газ; None — остаток остаётся на owner (как было)."""
    out = []
    bal = {k: int(v) for k, v in balances.items()}     # ступени (16.11): одна полоса дважды — «до 0.5 … до 1.0»
    for addr, target in targets:
        need = int(target * 1e18) - int(bal.get(addr, 0))
        give = min(need, free_wei)
        if give >= min_xfer_wei:
            for i, (a, v) in enumerate(out):          # тот же адрес — один перевод
                if a == addr:
                    out[i] = (a, v + give)
                    break
            else:
                out.append((addr, give))
            bal[addr] = int(bal.get(addr, 0)) + give
            free_wei -= give
        if free_wei < min_xfer_wei:
            break
    if surplus_to and free_wei >= min_xfer_wei:
        for i, (a, v) in enumerate(out):
            if a == surplus_to:
                out[i] = (a, v + free_wei)
                break
        else:
            out.append((surplus_to, free_wei))
    return out


def pay_credits(free_wei: int, credits: dict, eth_usd: float, min_xfer_wei: int) -> tuple:
    """MCV4: кредиты полос ($) → [(адрес, wei)] и остаток кредитов. По убыванию кредита, каждый не больше свободного
    ETH; перевод меньше min_xfer_wei не делаем (кредит ждёт). Нет цены ETH — ничего."""
    out, left = [], {a: float(v) for a, v in (credits or {}).items() if float(v) > 0}
    if eth_usd <= 0:
        return out, left
    for a, usd in sorted(left.items(), key=lambda kv: -kv[1]):
        give = min(int(usd / eth_usd * 1e18), int(free_wei))
        if give < min_xfer_wei:
            continue
        out.append((Web3.to_checksum_address(a), give))
        free_wei -= give
        left[a] = round(max(0.0, usd - give / 1e18 * eth_usd), 4)
    return out, {a: v for a, v in left.items() if v > 0.01}


def credits_file(env: dict, env_path: str) -> str:
    import os
    return env.get("SWEEP_CREDITS_FILE") or os.path.join(os.path.dirname(os.path.abspath(env_path)), "data",
                                                         "sweep_credits.json")


def load_credits(path: str) -> dict:
    try:
        return {k.lower(): float(v) for k, v in json.load(open(path)).items()}
    except Exception:
        return {}


def _save_credit_delta(path: str, before: dict, after: dict) -> None:
    """Списать погашенное: текущее − (было − осталось). Движок мог дописать кредит, пока мы платили — его не теряем.
    Тот же flock, что у движка (workers/mw_cash_vt.add_credit)."""
    import os
    with open(path + ".lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        cur = load_credits(path)
        out = {}
        for a in set(cur) | set(before):
            paid = float(before.get(a, 0.0)) - float(after.get(a, 0.0))
            v = round(float(cur.get(a, 0.0)) - max(0.0, paid), 4)
            if v > 0.01:
                out[a] = v
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(out, f)
        os.replace(tmp, path)


def tg(env: dict, text: str) -> None:
    tok, chat = env.get("TELEGRAM_BOT_TOKEN"), env.get("TELEGRAM_CHAT_ID")
    if not tok or not chat:
        return
    name = env.get("SERVER_NAME")
    try:
        requests.post(f"https://api.telegram.org/bot{tok}/sendMessage", timeout=10,
                      json={"chat_id": chat, "text": (f"[{name}] " if name else "") + text, "parse_mode": "HTML"})
    except Exception:
        pass


def main() -> int:
    env_path = sys.argv[1]
    go = "--go" in sys.argv
    rpc = sys.argv[sys.argv.index("--rpc") + 1] if "--rpc" in sys.argv else "https://mainnet.base.org"
    lock = open("/tmp/owner_profit_sweep.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("уже идёт другой запуск — выход")
        return 0
    env = read_env(env_path)
    key = re.sub(r"^0x", "", env.get("PRIVATE_KEY", ""))
    acc = Account.from_key(key)
    w = Web3(Web3.HTTPProvider(rpc, request_kwargs={"timeout": 20}))
    chain = w.eth.chain_id
    # SWS (07.11, владелец): запас газа на owner ≈ $10 (было 0.0001 — съедался ручным «макс»-переводом 06.11)
    keep = int(float(env.get("SWEEP_KEEP_ETH", "0.0045")) * 1e18)
    min_usd = float(env.get("SWEEP_MIN_USD", "5"))
    min_xfer = int(float(env.get("SWEEP_MIN_XFER_ETH", "0.0002")) * 1e18)
    targets = parse_targets(env.get("SWEEP_TARGETS", DEFAULT_TARGETS))
    usdc, weth = w.eth.contract(USDC, abi=ERC), w.eth.contract(WETH, abi=ERC)
    router, quoter = w.eth.contract(ROUTER, abi=ROUTER_ABI), w.eth.contract(QUOTER, abi=QUOTER_ABI)
    log: list = []

    nonce_box = [w.eth.get_transaction_count(acc.address, "pending")]

    def submit(fn=None, label="", to=None, value=0):
        """Подписать и отправить, не дожидаясь квитанции (nonce подряд). SWG: было по квитанции + sleep 2 на
        каждую tx — 06.11 07:08 approve→KEY_3 заняли 49 блоков (≈100 с)."""
        base = w.eth.get_block("latest")["baseFeePerGas"]
        txp = {"chainId": chain, "from": acc.address, "maxFeePerGas": base * 3 + 1_000_000,
               "maxPriorityFeePerGas": 1_000_000, "nonce": nonce_box[0], "type": 2}
        if fn is not None:
            txp["gas"] = int(fn.estimate_gas({"from": acc.address}) * 1.4)
            tx = fn.build_transaction(txp)
        else:
            tx = dict(txp, to=to, value=value, gas=int(w.eth.estimate_gas({"from": acc.address, "to": to,
                                                                          "value": value}) * 1.5))
        h = w.eth.send_raw_transaction(acc.sign_transaction(tx).raw_transaction)
        nonce_box[0] += 1
        return label, h

    def wait(*sent):
        for label, h in sent:
            r = w.eth.wait_for_transaction_receipt(h, timeout=120, poll_latency=0.2)
            hx = "0x" + h.hex().removeprefix("0x")
            print(f"  {label} tx {hx} status={r['status']} block={r['blockNumber']}", flush=True)
            if r["status"] != 1:
                raise RuntimeError(f"{label} failed {hx}")

    def send(fn=None, label="", to=None, value=0):
        wait(submit(fn, label, to, value))

    u_bal = usdc.functions.balanceOf(acc.address).call()
    w_bal = weth.functions.balanceOf(acc.address).call()
    eth0 = w.eth.get_balance(acc.address)
    others = {}
    for sym, a in OTHER_TOKENS.items():
        try:
            b = w.eth.contract(Web3.to_checksum_address(a), abi=ERC).functions.balanceOf(acc.address).call()
            if b:
                others[sym] = b
        except Exception:
            pass
    print(f"owner {acc.address} ETH {eth0 / 1e18:.6f} USDC {u_bal / 1e6:.4f} WETH {w_bal / 1e18:.6f} "
          f"other={others} go={go}")
    work = u_bal >= int(min_usd * 1e6) or w_bal > 0
    short = gas_short(eth0, w.eth.get_block("latest")["baseFeePerGas"]) if work else 0
    if go and short:
        # SWG (07.11): 06.11 07:38 owner обнулили вручную (запас SWEEP_KEEP_ETH ушёл) → 02:34–04:45 $181 USDC
        # не свапались, VT6 пропустил 3 раунда (полоса 0.029). Не падаем на каждом cron — один понятный пуш.
        msg = (f"owner без газа: ETH {eth0 / 1e18:.7f}, нужно ещё ≥{short / 1e18:.7f} — USDC {u_bal / 1e6:.2f} "
               f"не конвертируется; пополнить owner ≥{max(keep, short) / 1e18:.4f} ETH (не трогать запас "
               f"SWEEP_KEEP_ETH при ручных переводах)")
        print(msg)
        if gas_alert_due(time.time()):
            tg(env, "🔴 <b>Профит owner → полосы</b>: " + msg)
        return 1
    if u_bal >= int(min_usd * 1e6):
        q = quoter.functions.quoteExactInputSingle((USDC, WETH, u_bal, 500, 0)).call()[0]
        log.append(f"USDC {u_bal / 1e6:.2f} → ≈{q / 1e18:.6f} ETH")
        if go:
            if usdc.functions.allowance(acc.address, ROUTER).call() < u_bal:
                send(usdc.functions.approve(ROUTER, 2**256 - 1), "approve")   # SWG: один раз навсегда
            # SWG: свап + unwrap одной tx (WETH на роутере → ETH на owner)
            calls = [router.functions.exactInputSingle((USDC, WETH, 500, ADDRESS_THIS, u_bal, q * 99 // 100, 0))
                     ._encode_transaction_data(),
                     router.functions.unwrapWETH9(q * 99 // 100, acc.address)._encode_transaction_data()]
            send(router.functions.multicall(calls), "swap+unwrap")
    elif u_bal:
        print(f"USDC {u_bal / 1e6:.4f} < ${min_usd} — ждём накопления")
    w_bal = weth.functions.balanceOf(acc.address).call() if go else w_bal
    if w_bal and go:
        send(weth.functions.withdraw(w_bal), f"unwrap {w_bal / 1e18:.6f}")
    eth = w.eth.get_balance(acc.address)
    reserve = 21_000 * 3 * (w.eth.get_block("latest")["baseFeePerGas"] * 3 + 1_000_000) * max(1, len(targets))
    free = eth - keep - reserve
    if not go and u_bal >= int(min_usd * 1e6):
        free += q                                  # сухой прогон: как будто обмен прошёл
    balances = {a: w.eth.get_balance(a) for a, _ in targets}
    sur = env.get("SWEEP_SURPLUS_TO", "").strip()
    surplus_to = None if sur.lower() == "off" else (Web3.to_checksum_address(sur) if sur
                                                     else (targets[0][0] if targets else None))
    if surplus_to and surplus_to not in balances:     # 23.11: SURPLUS_TO вне SWEEP_TARGETS → KeyError в строке плана
        balances[surplus_to] = w.eth.get_balance(surplus_to)
    cpath = credits_file(env, env_path)
    credits0 = load_credits(cpath)
    c_plan, c_left = [], credits0
    if credits0:
        try:                                          # цена ETH: котировка 1000 USDC → WETH
            q1k = quoter.functions.quoteExactInputSingle((USDC, WETH, 1000 * 10**6, 500, 0)).call()[0]
            eth_usd = 1000.0 / (q1k / 1e18) if q1k else 0.0
        except Exception:
            eth_usd = 0.0
        c_plan, c_left = pay_credits(max(0, free), credits0, eth_usd, min_xfer)
        free -= sum(v for _a, v in c_plan)
        for a, _v in c_plan:
            balances.setdefault(a, w.eth.get_balance(a))
    plan = c_plan + plan_transfers(max(0, free), balances, targets, min_xfer, surplus_to)
    if c_plan:
        log.append("кредиты MCV: " + ", ".join(f"{NAMES.get(a.lower()[:10], a[:10])} ${credits0[a.lower()]:.2f}"
                                              for a, _v in c_plan))
    sent = []
    for a, v in plan:
        name = NAMES.get(a.lower()[:10], a[:10])
        line = f"{name}: {balances[a] / 1e18:.5f} → {(balances[a] + v) / 1e18:.5f} (+{v / 1e18:.6f})"
        print(("SEND " if go else "DRY  ") + line)
        if go:
            sent.append(submit(None, f"→ {name}", to=a, value=v))   # SWG: все переводы сразу, nonce подряд
        log.append(line)
    if go and c_plan:
        _save_credit_delta(cpath, credits0, c_left)   # переводы приняты — кредит списан (сбой ниже — недоплата, не дубль)
    if sent:
        wait(*sent)
    left = w.eth.get_balance(acc.address) if go else eth
    status = {"t": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()), "go": go, "usdc": u_bal / 1e6,
              "plan": [(a, v / 1e18) for a, v in plan], "owner_eth_left": left / 1e18}
    print(json.dumps(status, ensure_ascii=False))
    if go and log:                                # пыль чужих токенов сама по себе пуш не вызывает
        txt = "💸 <b>Профит owner → полосы</b>\n" + ("\n".join(log) if log else "нечего переводить")
        txt += f"\nНа owner осталось {left / 1e18:.5f} ETH"
        if others:
            txt += "\nНе конвертировано (вручную): " + ", ".join(f"{k} {v}" for k, v in others.items())
        tg(env, txt)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # noqa: BLE001
        print(f"ошибка: {type(e).__name__}: {str(e)[:200]}")
        try:
            tg(read_env(sys.argv[1]), f"🔴 Профит owner → полосы: ошибка {type(e).__name__}: {str(e)[:150]}")
        except Exception:
            pass
        sys.exit(1)
