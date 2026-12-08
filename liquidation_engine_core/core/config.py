"""Конфиг ядра: networks/<net>/network.toml + .env → объект Net (S1, 15.10.2026).

Сеть — только из toml (адреса, узлы, пулы); секреты и режим — только из .env / окружения.
.env разбирается сами (без python-dotenv): `KEY=value   # комментарий` → `value`. Урок 2026-09: systemd
EnvironmentFile хвостовой комментарий НЕ срезает, dotenv срезает — читаем один файл одним разбором везде,
юнит systemd .env не подключает (main.py читает его сам).
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from eth_utils import to_checksum_address

ROOT = Path(__file__).resolve().parent.parent
MODES = ("live", "sim")


def parse_env(text: str) -> dict[str, str]:
    """KEY=value построчно. Кавычки снимаются (внутри них `#` — часть значения), хвост ` # …` срезается."""
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, val = line.partition("=")
        if not sep:
            continue
        key, val = key.strip(), val.strip()
        if val[:1] in ("'", '"'):
            q = val[0]
            end = val.find(q, 1)
            val = val[1:end] if end > 0 else val[1:]
        else:
            # комментарий — только `#` после пробела (`abc#1` — значение целиком, как у dotenv)
            for i, ch in enumerate(val):
                if ch == "#" and (i == 0 or val[i - 1] in " \t"):
                    val = val[:i].rstrip()
                    break
        out[key] = val
    return out


def load_env(path: Path | None) -> dict[str, str]:
    """Файл .env (если есть) поверх — окружение процесса (окружение главнее: так удобно в тестах и для отката)."""
    env: dict[str, str] = {}
    if path is not None and path.exists():
        env.update(parse_env(path.read_text()))
    for k, v in os.environ.items():
        if k in env or k.startswith(("OPERATOR_", "TELEGRAM_", "LEC_")) or k in ("MODE", "NETWORK", "SERVER_NAME"):
            env[k] = v
    return env


def _cs(addr: str) -> str:
    return to_checksum_address(addr)


@dataclass(frozen=True)
class Token:
    symbol: str
    address: str
    decimals: int


@dataclass(frozen=True)
class Asset:
    """Резерв Aave → как AaveOracle получает цену (G10): direct / ratio / stable, адаптер, агрегатор фида."""
    symbol: str
    kind: str
    adapter: str
    aggregator: str


@dataclass(frozen=True)
class PoolHop:
    """Шаг выхода из [pools] (S4): вид v3 / curve / erc4626, адрес, токены A / B (символы [tokens]); curve — индексы i / j
    монет A / B в пуле; erc4626 — A = vault (shares), B = его asset."""
    name: str
    kind: str
    address: str
    a: str
    b: str
    i: int = 0
    j: int = 1


HOP_KINDS = ("v3", "curve", "erc4626")


@dataclass
class Net:
    name: str
    chain_id: int
    block_s: float
    native: str
    rpc_pending: list[str]
    rpc_send: list[str]
    rpc_read: list[str]
    rpc_logs: list[str]
    pending_poll_s: float
    aave_pool: str
    aave_oracle: str
    multicall3: str
    aave_deploy_block: int
    flash_default: str
    balancer_vault: str
    balancer_tokens: list[str]
    liquidator: str                       # "" до деплоя (S5)
    gas_limit: int
    tokens: dict[str, Token]
    feeds: dict[str, str]                 # агрегатор (lower) → пара
    assets: dict[str, Asset]
    pools: dict[str, PoolHop]
    competitors: dict[str, str]
    book: dict                            # [book] как есть (S2)
    shot: dict = field(default_factory=dict)   # [shot] как есть (S4)
    detect: dict = field(default_factory=dict) # [detect] как есть (S8: локальный HF)
    # из .env
    mode: str = "sim"
    operator_key: str = field(default="", repr=False)
    tg_token: str = field(default="", repr=False)
    tg_chat: str = ""
    server_name: str = ""
    env: dict[str, str] = field(default_factory=dict, repr=False)

    @property
    def tag(self) -> str:
        """Префикс TG / журнала: [lec-gnosis]."""
        return f"lec-{self.name}"

    def token_by_addr(self, addr: str) -> Token | None:
        a = addr.lower()
        for t in self.tokens.values():
            if t.address.lower() == a:
                return t
        return None


def load(network: str, env_path: Path | str | None = None, root: Path = ROOT) -> Net:
    toml_path = root / "networks" / network / "network.toml"
    with open(toml_path, "rb") as f:
        t = tomllib.load(f)
    env = load_env(Path(env_path) if env_path is not None else root / ".env")

    chain, rpc, aave = t["chain"], t["rpc"], t["aave"]
    flash, contract = t.get("flash", {}), t.get("contract", {})
    if chain["name"] != network:
        raise ValueError(f"{toml_path}: chain.name={chain['name']!r} ≠ папке {network!r}")
    for k in ("pending", "send", "read"):
        if not rpc.get(k):
            raise ValueError(f"{toml_path}: rpc.{k} пуст")

    tokens = {s: Token(s, _cs(a), int(d)) for s, (a, d) in t.get("tokens", {}).items()}
    feeds = {a.lower(): p for a, p in t.get("feeds", {}).items()}
    assets = {}
    for s, (kind, adapter, agg) in t.get("assets", {}).items():
        if s not in tokens:
            raise ValueError(f"assets.{s}: нет в [tokens]")
        if agg.lower() not in feeds:
            raise ValueError(f"assets.{s}: агрегатор {agg} нет в [feeds]")
        if kind not in ("direct", "ratio", "stable"):
            raise ValueError(f"assets.{s}: вид {kind!r}")
        assets[s] = Asset(s, kind, _cs(adapter), _cs(agg))
    for s in flash.get("balancer_tokens", []):
        if s not in tokens:
            raise ValueError(f"flash.balancer_tokens: {s} нет в [tokens]")
    pools = {}
    for name, spec in t.get("pools", {}).items():
        if not isinstance(spec, list) or len(spec) < 4 or spec[0] not in HOP_KINDS:
            raise ValueError(f"pools.{name}: ожидается [вид ∈ {HOP_KINDS}, адрес, A, B (, i, j)], дано {spec!r}")
        kind, addr, a, b = spec[:4]
        for sym in (a, b):
            if sym not in tokens:
                raise ValueError(f"pools.{name}: токен {sym} нет в [tokens]")
        if kind == "erc4626" and tokens[a].address != _cs(addr):
            raise ValueError(f"pools.{name}: erc4626 — A должен быть самим vault")
        ij = (int(spec[4]), int(spec[5])) if kind == "curve" and len(spec) >= 6 else (0, 1)
        pools[name] = PoolHop(name, kind, _cs(addr), a, b, *ij)
    # конкуренты бывают префиксом (журнал сверки сравнивает по startswith) — checksum только полному адресу
    comp = {k: (_cs(v) if len(v) == 42 else v.lower()) for k, v in t.get("competitors", {}).items()}

    mode = env.get("MODE", "sim").strip().lower()
    if mode not in MODES:
        raise ValueError(f"MODE={mode!r}, допустимо {MODES}")
    if env.get("NETWORK") and env["NETWORK"] != network:
        raise ValueError(f".env NETWORK={env['NETWORK']!r} ≠ --network {network!r}")

    return Net(
        name=network,
        chain_id=int(chain["id"]),
        block_s=float(chain.get("block_s", 5)),
        native=chain.get("native", "ETH"),
        rpc_pending=list(rpc["pending"]),
        rpc_send=list(rpc["send"]),
        rpc_read=list(rpc["read"]),
        rpc_logs=list(rpc.get("logs") or rpc["read"]),
        pending_poll_s=float(rpc.get("pending_poll_s", 0.4)),
        aave_pool=_cs(aave["pool"]),
        aave_oracle=_cs(aave["oracle"]),
        multicall3=_cs(aave["multicall3"]),
        aave_deploy_block=int(aave.get("deploy_block", 0)),
        flash_default=flash.get("default", "pool"),
        balancer_vault=_cs(flash["balancer"]) if flash.get("balancer") else "",
        balancer_tokens=list(flash.get("balancer_tokens", [])),
        liquidator=_cs(contract["liquidator"]) if contract.get("liquidator") else "",
        gas_limit=int(contract.get("gas_limit", 1_300_000)),
        tokens=tokens,
        feeds=feeds,
        assets=assets,
        pools=pools,
        competitors=comp,
        book=dict(t.get("book", {})),
        shot=dict(t.get("shot", {})),
        detect=dict(t.get("detect", {})),
        mode=mode,
        operator_key=env.get("OPERATOR_KEY", ""),
        tg_token=env.get("TELEGRAM_BOT_TOKEN", ""),
        tg_chat=env.get("TELEGRAM_CHAT_ID", ""),
        server_name=env.get("SERVER_NAME", ""),
        env=env,
    )
