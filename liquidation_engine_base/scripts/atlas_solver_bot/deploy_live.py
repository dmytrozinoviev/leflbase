"""Go-live of the Atlas solver on Base — run ON THE SERVER from /opt/le-base. Plan only unless --go.

  venv/bin/python scripts/atlas_solver_bot/deploy_live.py plan
  venv/bin/python scripts/atlas_solver_bot/deploy_live.py deploy --go        1. AtlasSolverV1 from owner (PRIVATE_KEY)
  venv/bin/python scripts/atlas_solver_bot/deploy_live.py signers --go       2. setSigner(KEY_3), setSigner(KEY_4) from owner
                                                                                (signers = ATLAS_SIGNER_ENV, lane keys)
  venv/bin/python scripts/atlas_solver_bot/deploy_live.py move SRC DST ETH --go
                                                                             3. ETH between our keys (env names)
  venv/bin/python scripts/atlas_solver_bot/deploy_live.py bond ETH --go      4. each signer depositAndBond(ETH)
  venv/bin/python scripts/atlas_solver_bot/deploy_live.py live 1|0           5. ATLAS_SOLVER_LIVE in .env (restart the service)
  venv/bin/python scripts/atlas_solver_bot/deploy_live.py status             balances, bonds, signers, contract

AGG-LEG (16.11) — AtlasSolverV3 next to the live V1, then a switch (rollback = `v3 off`):
  venv/bin/python scripts/atlas_solver_bot/deploy_live.py v3deploy --go     a. deploy V3 from owner → .env ATLAS_SOLVER_V3_ADDR
  venv/bin/python scripts/atlas_solver_bot/deploy_live.py v3setup --go      b. setSigner(signers) + setRouter(ATLAS_AGG_ROUTERS)
  venv/bin/python scripts/atlas_solver_bot/deploy_live.py v3 on|off         c. .env: on → ATLAS_SOLVER_CONTRACT=V3,
       ATLAS_SOLVER_V3=1 (old V1 kept in ATLAS_SOLVER_V1_ADDR); off → back to V1, ATLAS_SOLVER_V3=0. Restart atlas-solver.
  The leg itself: ATLAS_AGG_ENABLED=1|0 in .env (restart). The bond is on the signers, not on the contract — no re-bond.

Keys are never printed. Every tx waits for its receipt and prints hash + status.
  venv/bin/python scripts/atlas_solver_bot/deploy_live.py unbond --go       UNB (20.11): each signer — Atlas.unbond(all
       bonded) → wait ESCROW_DURATION (64) blocks → redeem(all unbonding) → withdraw(atlETH balance) → ETH on the signer.
       Run with le-base AND atlas-solver stopped (signers are lanes KEY_3/KEY_4 — one nonce owner).
"""
import json, os, shutil, sys, time
from dotenv import dotenv_values
from eth_account import Account
from web3 import Web3

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "../.."))
ENVP = os.path.join(ROOT, ".env")
E = dotenv_values(ENVP)
W = Web3(Web3.HTTPProvider("https://mainnet.base.org", request_kwargs={"timeout": 30}))
MORPHO = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"
ATLAS = "0x583dcFef0D240DC80753F0F0B26513feE27D9B77"
WETH = "0x4200000000000000000000000000000000000006"
ART = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "atlas_solver_v1.json")))
ART3 = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "atlas_solver_v3.json")))
KYBER_ROUTER = "0x6131B5fae19EA4f9D964eAc0408E4408b66337b5"
ATLAS_ABI = [
    {"name": "depositAndBond", "type": "function", "stateMutability": "payable", "inputs": [{"type": "uint256"}], "outputs": []},
    {"name": "balanceOfBonded", "type": "function", "stateMutability": "view", "inputs": [{"type": "address"}], "outputs": [{"type": "uint256"}]},
    {"name": "balanceOfUnbonding", "type": "function", "stateMutability": "view", "inputs": [{"type": "address"}], "outputs": [{"type": "uint256"}]},
    {"name": "balanceOf", "type": "function", "stateMutability": "view", "inputs": [{"type": "address"}], "outputs": [{"type": "uint256"}]},
    {"name": "unbondingCompleteBlock", "type": "function", "stateMutability": "view", "inputs": [{"type": "address"}], "outputs": [{"type": "uint256"}]},
    {"name": "unbond", "type": "function", "stateMutability": "nonpayable", "inputs": [{"type": "uint256"}], "outputs": []},
    {"name": "redeem", "type": "function", "stateMutability": "nonpayable", "inputs": [{"type": "uint256"}], "outputs": []},
    {"name": "withdraw", "type": "function", "stateMutability": "nonpayable", "inputs": [{"type": "uint256"}], "outputs": []},
]
GAS_RESERVE = 0.0006   # ETH left on a signer after bonding (unbond + redeem later)
GO = "--go" in sys.argv
SIGNER_ENV = [x.strip() for x in (E.get("ATLAS_SIGNER_ENV") or "MORPHO_OPERATOR_KEY_3,MORPHO_OPERATOR_KEY_4").split(",")]


def acct(name):
    v = (E.get(name) or "").strip()
    return Account.from_key(v) if v else None


def send(a, tx):
    tx.setdefault("from", a.address)
    tx.setdefault("nonce", W.eth.get_transaction_count(a.address, "pending"))
    tx.setdefault("chainId", 8453)
    base = W.eth.get_block("latest")["baseFeePerGas"]
    tx.setdefault("maxPriorityFeePerGas", 1_000_000)          # 0.001 gwei
    tx.setdefault("maxFeePerGas", base * 3 + 1_000_000)
    if "gas" not in tx:
        tx["gas"] = int(W.eth.estimate_gas(tx) * 1.3)
    print("  tx", {k: v for k, v in tx.items() if k not in ("data",)}, "data", len(tx.get("data", "")) // 2, "B")
    if not GO:
        print("  (plan only — add --go)"); return None
    h = W.eth.send_raw_transaction(a.sign_transaction(tx).raw_transaction)
    r = W.eth.wait_for_transaction_receipt(h, timeout=120)
    print(f"  sent {h.hex()} status {r['status']} gas {r['gasUsed']}")
    if r["status"] != 1:
        sys.exit("tx failed")
    return r


def set_env(updates):
    shutil.copy(ENVP, os.path.join(ROOT, "backups", time.strftime(".env.pre_ATLAS_SOLVER_%Y%m%d_%H%M%S")))
    lines = open(ENVP).read().splitlines()
    keys = set(updates)
    out = [l for l in lines if l.split("=", 1)[0].strip() not in keys]
    out.append(f"# ATLAS-SOLVER {time.strftime('%d.%m %H:%M')} UTC (deploy_live.py)")
    out += [f"{k}={v}" for k, v in updates.items()]
    open(ENVP, "w").write("\n".join(out) + "\n")


def contract():
    a = (E.get("ATLAS_SOLVER_CONTRACT") or "").strip()
    return W.eth.contract(address=Web3.to_checksum_address(a), abi=ART["abi"]) if a else None


def status():
    owner = acct("PRIVATE_KEY")
    c = contract()
    atl = W.eth.contract(address=ATLAS, abi=ATLAS_ABI)
    print("owner", owner.address, f"{W.eth.get_balance(owner.address) / 1e18:.6f} ETH")
    print("contract", c.address if c else "-", "owner()", c.functions.owner().call() if c else "")
    a3 = (E.get("ATLAS_SOLVER_V3_ADDR") or "").strip()
    if a3:
        c3 = W.eth.contract(address=Web3.to_checksum_address(a3), abi=ART3["abi"])
        print("V3", a3, "routers(kyber)", c3.functions.routers(KYBER_ROUTER).call(),
              "ATLAS_SOLVER_V3", E.get("ATLAS_SOLVER_V3"), "ATLAS_AGG_ENABLED", E.get("ATLAS_AGG_ENABLED"))
    for k in SIGNER_ENV:
        a = acct(k)
        if a:
            print("signer", k, a.address, f"ETH {W.eth.get_balance(a.address) / 1e18:.6f}",
                  f"bonded {atl.functions.balanceOfBonded(a.address).call() / 1e18:.6f}",
                  "signer" if c and c.functions.signers(a.address).call() else "NOT signer")
    for k in ("MORPHO_OPERATOR_KEY_1", "MORPHO_OPERATOR_KEY_2", "MORPHO_OPERATOR_KEY_3", "MORPHO_OPERATOR_KEY_4"):
        a = acct(k)
        print(k, a.address, f"{W.eth.get_balance(a.address) / 1e18:.6f} ETH")
    print("ATLAS_SOLVER_LIVE", E.get("ATLAS_SOLVER_LIVE"))


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "plan"
    owner = acct("PRIVATE_KEY")
    if cmd in ("plan", "status"):
        status(); return
    if cmd == "deploy":
        if contract():
            sys.exit("ATLAS_SOLVER_CONTRACT already set")
        C = W.eth.contract(abi=ART["abi"], bytecode=ART["bytecode"])
        tx = C.constructor(MORPHO, ATLAS, WETH).build_transaction({"from": owner.address, "gas": 3_500_000,
                                                                   "maxFeePerGas": 1, "maxPriorityFeePerGas": 1})
        r = send(owner, {"data": tx["data"], "gas": 3_500_000})
        if r:
            set_env({"ATLAS_SOLVER_CONTRACT": r["contractAddress"], "ATLAS_SOLVER_LIVE": "0"})
            print("deployed", r["contractAddress"])
    elif cmd == "signers":
        c = contract()
        if not c:
            sys.exit("deploy first")
        for k in SIGNER_ENV:
            a = acct(k)
            print(k, a.address, "already signer" if c.functions.signers(a.address).call() else "→ setSigner")
            if not c.functions.signers(a.address).call():
                d = c.functions.setSigner(a.address, True).build_transaction({"from": owner.address, "gas": 80_000,
                                                                              "maxFeePerGas": 1, "maxPriorityFeePerGas": 1})["data"]
                send(owner, {"to": c.address, "data": d, "gas": 80_000})
        if GO and not E.get("ATLAS_SIGNER_ENV"):
            set_env({"ATLAS_SIGNER_ENV": ",".join(SIGNER_ENV)})
    elif cmd == "move":
        src, dst, amt = sys.argv[2], sys.argv[3], float(sys.argv[4])
        a, b = acct(src), acct(dst)
        print(f"{src} {a.address} ({W.eth.get_balance(a.address) / 1e18:.6f}) → {dst} {b.address}: {amt} ETH")
        send(a, {"to": b.address, "value": int(amt * 1e18), "gas": 21_000})
    elif cmd == "unbond":
        atl = W.eth.contract(address=ATLAS, abi=ATLAS_ABI)

        def call(a, fn, v):
            d = getattr(atl.functions, fn)(v).build_transaction({"from": a.address, "gas": 200_000,
                                                                 "maxFeePerGas": 1, "maxPriorityFeePerGas": 1})["data"]
            return send(a, {"to": ATLAS, "data": d})

        def show(k, a):
            print(f"{k} {a.address} ETH {W.eth.get_balance(a.address) / 1e18:.6f} "
                  f"bonded {atl.functions.balanceOfBonded(a.address).call() / 1e18:.6f} "
                  f"unbonding {atl.functions.balanceOfUnbonding(a.address).call() / 1e18:.6f} "
                  f"atlETH {atl.functions.balanceOf(a.address).call() / 1e18:.6f}")
        sig = [(k, acct(k)) for k in SIGNER_ENV]
        for k, a in sig:
            show(k, a)
            b = atl.functions.balanceOfBonded(a.address).call()
            if b:
                print(f"  unbond {b / 1e18:.6f}")
                call(a, "unbond", b)
        if not GO:
            return
        for k, a in sig:
            done = atl.functions.unbondingCompleteBlock(a.address).call()
            while W.eth.block_number <= done:
                print(f"  {k}: wait until block {done} (now {W.eth.block_number})"); time.sleep(4)
            u = atl.functions.balanceOfUnbonding(a.address).call()
            if u:
                print(f"  redeem {u / 1e18:.6f}")
                call(a, "redeem", u)
            bal = atl.functions.balanceOf(a.address).call()
            if bal:
                print(f"  withdraw {bal / 1e18:.6f}")
                call(a, "withdraw", bal)
            show(k, a)
    elif cmd == "bond":
        amt = float(sys.argv[2])
        atl = W.eth.contract(address=ATLAS, abi=ATLAS_ABI)
        for k in SIGNER_ENV:
            a = acct(k)
            v = int(amt * 1e18)
            if W.eth.get_balance(a.address) < v + int(GAS_RESERVE * 1e18):
                sys.exit(f"{k}: balance too low for {amt}")
            print(f"{k} {a.address} depositAndBond {amt} ETH")
            d = atl.functions.depositAndBond(v).build_transaction({"from": a.address, "value": v, "gas": 150_000,
                                                                  "maxFeePerGas": 1, "maxPriorityFeePerGas": 1})["data"]
            send(a, {"to": ATLAS, "data": d, "value": v, "gas": 150_000})
    elif cmd == "v3deploy":
        if (E.get("ATLAS_SOLVER_V3_ADDR") or "").strip():
            sys.exit("ATLAS_SOLVER_V3_ADDR already set")
        C = W.eth.contract(abi=ART3["abi"], bytecode=ART3["bytecode"])
        tx = C.constructor(MORPHO, ATLAS, WETH).build_transaction({"from": owner.address, "gas": 3_800_000,
                                                                   "maxFeePerGas": 1, "maxPriorityFeePerGas": 1})
        r = send(owner, {"data": tx["data"], "gas": 3_800_000})
        if r:
            set_env({"ATLAS_SOLVER_V3_ADDR": r["contractAddress"]})
            print("deployed V3", r["contractAddress"])
    elif cmd == "v3setup":
        a3 = (E.get("ATLAS_SOLVER_V3_ADDR") or "").strip()
        if not a3:
            sys.exit("v3deploy first")
        c = W.eth.contract(address=Web3.to_checksum_address(a3), abi=ART3["abi"])
        if c.functions.owner().call().lower() != owner.address.lower():
            sys.exit("V3 owner mismatch")
        for k in SIGNER_ENV:
            a = acct(k)
            if not c.functions.signers(a.address).call():
                print(k, a.address, "→ setSigner")
                d = c.functions.setSigner(a.address, True).build_transaction({"from": owner.address, "gas": 80_000,
                                                                              "maxFeePerGas": 1, "maxPriorityFeePerGas": 1})["data"]
                send(owner, {"to": c.address, "data": d, "gas": 80_000})
            else:
                print(k, a.address, "already signer")
        for r in [x.strip() for x in (E.get("ATLAS_AGG_ROUTERS") or KYBER_ROUTER).split(",") if x.strip()]:
            r = Web3.to_checksum_address(r)
            if not c.functions.routers(r).call():
                print("router", r, "→ setRouter")
                d = c.functions.setRouter(r, True).build_transaction({"from": owner.address, "gas": 80_000,
                                                                      "maxFeePerGas": 1, "maxPriorityFeePerGas": 1})["data"]
                send(owner, {"to": c.address, "data": d, "gas": 80_000})
            else:
                print("router", r, "already allowed")
    elif cmd == "v3":
        a3 = (E.get("ATLAS_SOLVER_V3_ADDR") or "").strip()
        v1 = (E.get("ATLAS_SOLVER_V1_ADDR") or E.get("ATLAS_SOLVER_CONTRACT") or "").strip()
        if sys.argv[2] == "on":
            if not a3:
                sys.exit("v3deploy first")
            set_env({"ATLAS_SOLVER_V1_ADDR": v1 if v1.lower() != a3.lower() else (E.get("ATLAS_SOLVER_V1_ADDR") or ""),
                     "ATLAS_SOLVER_CONTRACT": a3, "ATLAS_SOLVER_V3": "1"})
        else:
            if not (E.get("ATLAS_SOLVER_V1_ADDR") or "").strip():
                sys.exit("no ATLAS_SOLVER_V1_ADDR to roll back to")
            set_env({"ATLAS_SOLVER_CONTRACT": E["ATLAS_SOLVER_V1_ADDR"].strip(), "ATLAS_SOLVER_V3": "0"})
        print("→ sudo systemctl restart atlas-solver")
        return
    elif cmd == "live":
        if GO or True:
            set_env({"ATLAS_SOLVER_LIVE": sys.argv[2]})
            print("ATLAS_SOLVER_LIVE =", sys.argv[2], "→ sudo systemctl restart atlas-solver")
            return
    status()


if __name__ == "__main__":
    main()
