"""AaveLiquidatorV5 со стороны ядра (S4, 16.10.2026): calldata `liquidate`, разбор ревертов и событий, виртуальный контракт.

Виртуальный контракт: рантайм-код из артефакта (`contracts/artifacts/AaveLiquidatorV5.json`) с вписанными immutables
(POOL, MORPHO, BALANCER, owner) + слоты `operators[оператор]` / `swapTargets[шаг]` — подставляется state override'ом
в eth_call. Так симуляция выстрела работает до деплоя (S5), на любом историческом блоке (реплей S4) и на стенде anvil.

Профит одним eth_call: minProfit = PROBE (2^200) → контракт всегда ревертит `ProfitTooLow(got, owed + PROBE)` и
отдаёт в данных реверта, сколько выстрел произвёл: профит = got − owed (в единицах долга, после флеша и выхода).
Успех без реверта = precheck вернул SKIP (позиция здорова / нет долга / нет залога) — не выстрел.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from eth_abi import decode, encode
from eth_utils import keccak, to_checksum_address

from core import config

ARTIFACT = config.ROOT / "contracts" / "artifacts" / "AaveLiquidatorV5.json"
VIRTUAL = "0x1ec0000000000000000000000000000000000005"   # адрес виртуального контракта (симуляция до деплоя)
VIRTUAL_OWNER = "0x1ec0000000000000000000000000000000000001"
PROBE = 2 ** 200                                          # minProfit симуляции: реверт ProfitTooLow всегда

HOP_V3, HOP_AGG, HOP_BALANCER, HOP_CURVE, HOP_ERC4626 = 0, 1, 2, 3, 4
FLASH_MORPHO, FLASH_BALANCER, FLASH_POOL, FLASH_NONE = 0, 1, 2, 3
SKIP = {1: "healthy", 2: "no_debt", 4: "expired", 5: "no_coll", 6: "no_debt_res"}
MAX = 2 ** 256 - 1

_SHOT_T = "(address,address,address,uint256,uint256,uint8,uint256,uint256)"
_LEGS_T = "(uint256,(uint8,address,address,bytes)[])[]"
SEL_LIQUIDATE = keccak(text=f"liquidate({_SHOT_T},{_LEGS_T})")[:4]
SEL_CHECK = keccak(text="checkLiquidatable(address,address,address)")[:4]
SEL_SET_OPERATOR = keccak(text="setOperator(address,bool)")[:4]
SEL_SET_TARGET = keccak(text="setSwapTarget(address,bool)")[:4]
EV_LIQUIDATED = "0x" + keccak(text="AaveLiquidated(address,address,address,uint256,uint256,uint256)").hex()
EV_SKIPPED = "0x" + keccak(text="AaveSkipped(address,address,address,uint8)").hex()

_ERRORS = {keccak(text=s)[:4]: s for s in (
    "NotOwner()", "NotOperator()", "BadCallback()", "BadHop()", "BadFlash()", "TargetNotAllowed()", "SwapFailed()",
    "ProfitTooLow(uint256,uint256)", "TokenCallFailed()", "Error(string)", "Panic(uint256)")}
SEL_PROFIT_TOO_LOW = keccak(text="ProfitTooLow(uint256,uint256)")[:4]


@dataclass(frozen=True)
class Hop:
    kind: int
    target: str
    token_out: str
    data: bytes = b""

    def abi(self) -> tuple:
        return (self.kind, self.target, self.token_out, self.data)


@dataclass
class Shot:
    collateral: str
    debt: str
    user: str
    debt_to_cover: int
    flash_amount: int
    flash_source: int
    min_profit: int
    deadline: int
    legs: list[list[Hop]] = field(default_factory=list)   # один лег на путь; amountIn 0 = весь захваченный залог

    def abi(self) -> tuple:
        return (self.collateral, self.debt, self.user, self.debt_to_cover, self.flash_amount, self.flash_source,
                self.min_profit, self.deadline)

    def calldata(self, min_profit: int | None = None) -> bytes:
        s = list(self.abi())
        if min_profit is not None:
            s[6] = min_profit
        legs = [(0, [h.abi() for h in leg]) for leg in self.legs if leg]
        return SEL_LIQUIDATE + encode([_SHOT_T, _LEGS_T], [tuple(s), legs])


def decode_liquidate(data: bytes) -> tuple[tuple, list]:
    """calldata liquidate → (shot, legs) — для тестов и журнала."""
    if data[:4] != SEL_LIQUIDATE:
        raise ValueError("не liquidate")
    return tuple(decode([_SHOT_T, _LEGS_T], data[4:]))


# ── артефакт и виртуальный контракт ──────────────────────────────────────────────────────────────
_ART: dict | None = None


def artifact() -> dict:
    global _ART
    if _ART is None:
        _ART = json.loads(ARTIFACT.read_text())
    return _ART


def runtime_code(pool: str, morpho: str, balancer: str, owner: str) -> str:
    """Рантайм-код развёрнутого контракта с этими immutables (= eth_getCode после деплоя, проверка — стенд S4)."""
    a = artifact()
    code = bytearray(bytes.fromhex(a["deployed"].removeprefix("0x")))
    vals = {"POOL": pool, "MORPHO": morpho, "BALANCER": balancer, "owner": owner}
    for name, starts in a["immutables"].items():
        word = int(vals[name] or "0x0", 16).to_bytes(32, "big")
        for st in starts:
            code[st:st + 32] = word
    return "0x" + code.hex()


def creation_code(pool: str, morpho: str, balancer: str) -> bytes:
    a = artifact()
    return bytes.fromhex(a["bytecode"].removeprefix("0x")) + encode(
        ["address", "address", "address"], [pool, morpho or "0x" + "00" * 20, balancer or "0x" + "00" * 20])


def map_slot(key: str, slot: int) -> str:
    """Слот mapping(address => …) в slot: keccak(pad(key) . pad(slot))."""
    return "0x" + keccak(bytes.fromhex(key[2:].lower().rjust(64, "0")) + slot.to_bytes(32, "big")).hex()


def virtual_state(net: config.Net, operator: str, targets: list[str], address: str = VIRTUAL,
                  owner: str = VIRTUAL_OWNER) -> dict:
    """state override: код контракта по адресу + operators[оператор] = swapTargets[цели] = true."""
    one = "0x" + "00" * 31 + "01"
    diff = {map_slot(operator, artifact()["slots"]["operators"]): one}
    for t in targets:
        diff[map_slot(t, artifact()["slots"]["swapTargets"])] = one
    return {address: {"code": runtime_code(net.aave_pool, "", net.balancer_vault, owner), "stateDiff": diff}}


# ── разбор ───────────────────────────────────────────────────────────────────────────────────────
def revert_data(err) -> bytes:
    """Данные реверта из ошибки JSON-RPC (Nethermind / Erigon / anvil кладут их в error.data, иногда «Reverted 0x…»)."""
    d = err.get("data") if isinstance(err, dict) else None
    if isinstance(d, dict):                         # {"data": {"data": "0x…"}} у части узлов
        d = d.get("data") or d.get("result")
    if isinstance(d, str):
        h = d.strip()
        if h.lower().startswith("reverted "):
            h = h.split()[-1]
        if h.startswith("0x"):
            try:
                return bytes.fromhex(h[2:])
            except ValueError:
                return b""
    return b""


def describe_revert(data: bytes) -> str:
    sel = data[:4]
    name = _ERRORS.get(sel)
    if not name:
        return f"revert 0x{data[:4].hex()}" if data else "revert (без данных)"
    if name == "Error(string)":
        try:
            return "Error: " + decode(["string"], data[4:])[0]
        except Exception:                           # noqa: BLE001
            return name
    if name == "Panic(uint256)":
        return f"Panic 0x{int.from_bytes(data[4:36], 'big'):x}"
    if name.startswith("ProfitTooLow"):
        got, need = decode(["uint256", "uint256"], data[4:68])
        return f"ProfitTooLow(got {got}, need {need})"
    return name.split("(")[0]


def probe_profit(data: bytes) -> int | None:
    """ProfitTooLow(got, owed + PROBE) → got − owed (может быть < 0: выход не окупил флеш); иначе None."""
    if data[:4] != SEL_PROFIT_TOO_LOW or len(data) < 68:
        return None
    got, need = decode(["uint256", "uint256"], data[4:68])
    if need < PROBE:
        return None
    return got - (need - PROBE)


def parse_logs(logs: list[dict], liquidator: str) -> dict:
    """Логи квитанции → {"liquidated": (seized, repaid, profit)} / {"skipped": причина}."""
    out: dict = {}
    for lg in logs:
        if lg["address"].lower() != liquidator.lower():
            continue
        t0 = lg["topics"][0]
        raw = bytes.fromhex(lg["data"][2:])
        if t0 == EV_LIQUIDATED:
            out["liquidated"] = decode(["uint256", "uint256", "uint256"], raw)
        elif t0 == EV_SKIPPED:
            out["skipped"] = SKIP.get(decode(["uint8"], raw)[0], "?")
    return out


def cs(a: str) -> str:
    return to_checksum_address(a)
