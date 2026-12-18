"""Конфиг le2: networks/<сеть>/network.toml (данные сети) + .env (секреты и режим) → объект Config.

Правила (README le2): не больше 100 параметров (тест считает `param_count`); у флага — дата удаления, просроченный
флаг не даёт стартовать; рынки, фиды и пулы — данными в toml, а не параметрами.
.env разбираем сами одним парсером (урок 26: systemd EnvironmentFile не срезает хвостовой `# комментарий`).
"""
from __future__ import annotations

import datetime as dt
import os
import tomllib
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ROOT = Path(__file__).resolve().parent.parent
MODES = ("live", "shadow")          # shadow — всё, кроме отправки tx
MAX_PARAMS = 100


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Chain(_M):
    id: int
    name: str
    block_ms: int = 200
    denim_block: int
    denim_ms: int
    multicall3: str
    gas_oracle: str


class Rpc(_M):
    read: list[str]
    logs: list[str]
    ws_heads: list[str]
    ws_logs: list[str] = []
    hot: list[str] = []
    sequencer: str
    vt_fallback: list[str] = []
    sim: list[str] = []                         # eth_simulateV1 — симуляция плана M1 в худшей точке (слой 1, 17.12)
    timeout_s: float = 3.0
    rate_cooldown_s: float = 30.0
    logs_limits: dict[str, tuple[int, int]] = {}
    logs_reconcile_blocks: int = 5
    max_head_jump: int = 300
    ws_pause_s: float = 300.0
    http_heads_s: float = 1.0

    @field_validator("read", "logs", "ws_heads")
    @classmethod
    def _nonempty(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("пустой список узлов")
        return v

    @model_validator(mode="after")
    def _no_banned(self) -> "Rpc":
        for u in [*self.read, *self.logs, *self.ws_heads, *self.ws_logs, *self.hot, *self.vt_fallback, *self.sim, self.sequencer]:
            if any(b in u for b in ("ankr.com", "alchemy.com")):
                raise ValueError(f"узел {u.split('//')[-1][:40]}: Ankr и Alchemy запрещены (правило владельца)")
        return self


class Vt(_M):
    window_blocks: int = 65
    basefee_mult: float = 4.0
    replace_bump: float = 1.2
    hedge_ms: float = 300
    send_timeout_s: float = 3.0
    reserve_pct: float = 5.0
    nonce_poll_blocks: int = 10
    tip_floor_gwei: float = 10.0
    max_fee_floor_gwei: float = 1.3

    @field_validator("window_blocks")
    @classmethod
    def _window(cls, v: int) -> int:
        if not 1 <= v <= 75:
            raise ValueError("окно validity tx на mainnet ≤ 75 блоков (15 с)")
        return v


class Fleet(_M):
    wallets: dict[str, str] = {}      # имя → роль


class Probe(_M):
    enabled: bool = False
    interval_s: float = 3600
    tip_gwei: float = 2.0
    max_tip_gwei: float = 20.0
    lead_blocks: int = 5


class Ops(_M):
    watchdog_stall_s: float = 30.0
    heartbeat_s: float = 3600.0


class Morpho(_M):
    address: str


class Moonwell(_M):
    comptroller: str
    oracle: str
    min_debt_usd: float = 10.0


class Books(_M):
    tick_s: float = 30.0
    refresh_s: float = 3.0
    refresh_max: int = 3000
    verify_per_tick: int = 1500
    snapshot_s: float = 300.0
    feeds_resolve_s: float = 3600.0
    backfill_max_blocks: int = 500_000
    stale_alarm_s: float = 180.0
    census_h: float = 24.0


class Dex(_M):
    mids: list[str] = []
    refresh_s: float = 60.0
    window_ticks: int = 4000
    live_lag_blocks: int = 15


class Audit(_M):
    atlas: str
    window_blocks: int = 300


class Gate(_M):
    mid_move: float = 0.003
    buf: float = 0.01
    max_move: float = 0.15
    l_min_frac: float = 0.0
    max_pools: int = 4
    l2: bool = False                            # слой 2 (аудит §9.2): условия на ликвидность зоны пулов
    l2_drop: float = 0.1
    up_move: float = 0.01
    l2_max_preds: int = 40

    @field_validator("mid_move", "max_move", "l_min_frac", "l2_drop", "up_move")
    @classmethod
    def _frac(cls, v: float) -> float:
        if not 0.0 <= v < 1.0:
            raise ValueError("доля должна быть в [0, 1)")
        return v


class Bid(_M):
    b0_share: float = 0.6
    b0_cap_gwei: float = 860.0
    tail_share: float = 0.6
    tail_cap_gwei: float = 180.0

    @field_validator("b0_cap_gwei", "tail_cap_gwei")
    @classmethod
    def _cap(cls, v: float) -> float:
        if v < 0:
            raise ValueError("потолок класса ≥ 0 (0 — без потолка)")
        return v

    @field_validator("b0_share", "tail_share")
    @classmethod
    def _share(cls, v: float) -> float:
        if not 0.0 < v <= 1.0:
            raise ValueError("доля маржи в ставку — в (0, 1]")
        return v


class M1(_M):
    """M1 «Morpho за разлоком» (strategies/morpho_unlock.py); consume — по сессии 2, газ — до G18 (…_POUR_CHECKS.md §5)."""
    consume: float = 0.22                       # по умолчанию для залога без своей доли
    consume_by: dict[str, float] = {}           # {адрес залога: доля} — решение владельца 16.12 (WETH 0.39 ≠ 0.22)
    min_move: float = 0.04
    max_blocks: int = 150
    gas_base: int = 158_000
    limit_mult: float = 1.35
    min_net_eth: float = 0.0005
    adv_band: float = 0.02
    adv_min_eth: float = 0.01
    adv_max_blocks: int = 1500
    second_move: float = 0.06
    budget_ms: float = 100.0                    # потолок расчёта плана в цикле событий (лучшая цель — всегда)
    lite: str = ""                              # адрес Lite V3 (не развёрнут — решение владельца); пусто — в бою M1 молчит
    sim_limit_mult: float = 1.5                 # слой 3: лимит газа ≥ худший газ симуляции × k
    sim_timeout_s: float = 2.0                  # слой 1: потолок всей проверки плана (чтение + две симуляции)
    shadow_lanes_eth: list[float] = [1.4, 1.4, 0.15]   # тень без кошельков m1: балансы полос (старт 3 ETH, §6.1)

    @field_validator("lite")
    @classmethod
    def _addr(cls, v: str) -> str:
        if v and not (len(v) == 42 and v[:2] == "0x" and all(c in "0123456789abcdefABCDEF" for c in v[2:])):
            raise ValueError("[m1] lite — адрес 0x + 40 hex или пусто")
        return v.lower()

    @field_validator("consume_by")
    @classmethod
    def _fracs(cls, v: dict[str, float]) -> dict[str, float]:
        if any(not 0.0 <= x < 1.0 for x in v.values()):
            raise ValueError("consume_by: доли должны быть в [0, 1)")
        return {k.lower(): x for k, x in v.items()}

    @field_validator("consume", "min_move", "adv_band", "second_move")
    @classmethod
    def _frac(cls, v: float) -> float:
        if not 0.0 <= v < 1.0:
            raise ValueError("доля должна быть в [0, 1)")
        return v


class Tg(_M):
    zone_min_usd: float = 50.0                  # пуш 🌡 «зона»: премия в периметре, которую откроет следующий раунд (17.12)


class Flag(_M):
    on: bool
    remove_by: dt.date
    why: str = ""


class Config(_M):
    chain: Chain
    rpc: Rpc
    vt: Vt = Vt()
    fleet: Fleet = Fleet()
    probe: Probe = Probe()
    ops: Ops = Ops()
    morpho: Morpho
    moonwell: Moonwell
    books: Books = Books()
    dex: Dex = Dex()
    audit: Audit
    gate: Gate = Gate()
    bid: Bid = Bid()
    m1: M1 = M1()
    tg: Tg = Tg()
    flags: dict[str, Flag] = {}
    # из .env
    mode: str = "shadow"
    keys: dict[str, str] = Field(default_factory=dict, repr=False)      # имя кошелька → приватный ключ
    rpc_keyed: list[str] = Field(default_factory=list, repr=False)      # ключевые узлы: хвост холодных, голова горячих
    tg_token: str = Field(default="", repr=False)
    tg_chat: str = ""
    tg_users: list[int] = []                                            # кому доступны TG-команды (пусто — чату владельца)
    tg_names: dict[int, str] = {}                                       # имена в пушах «👤 кто: что» (LE2_TG_NAMES=id=Имя,…)
    server: str = ""
    root: Path = ROOT

    @model_validator(mode="after")
    def _check(self) -> "Config":
        if self.mode not in MODES:
            raise ValueError(f"MODE={self.mode!r}, допустимо {MODES}")
        today = dt.datetime.now(dt.UTC).date()
        late = [f"{k} (до {f.remove_by})" for k, f in self.flags.items() if f.remove_by < today]
        if late:
            raise ValueError(f"просроченные флаги: {', '.join(late)} — удалить из кода и toml")
        return self

    def flag(self, name: str) -> bool:
        f = self.flags.get(name)
        return bool(f and f.on)

    @property
    def tag(self) -> str:
        return f"le2-{self.chain.name}"

    @property
    def data_dir(self) -> Path:
        return self.root / "data"

    @property
    def read_urls(self) -> list[str]:
        """Холодное чтение — только бесключевые; ключевые — запасом пула (`rpc.Pool(reserve=rpc_keyed)`, правило 02.11)."""
        return list(self.rpc.read)

    @property
    def hot_urls(self) -> list[str]:
        """Горячее чтение (решение перед отправкой, квитанция, nonce): ключевые первыми, затем проверенные бесключевые
        `[rpc] hot` по порядку (узлы без SLA — не сюда; ревью 17.12); нет списка — `read`."""
        return [*self.rpc_keyed, *(self.rpc.hot or self.rpc.read)]


def param_count(cfg: Config) -> int:
    """Число настраиваемых параметров: скаляры разделов + записи словарей лимитов. Списки узлов, кошельки и флаги —
    данные, не параметры (флаги считаются отдельно правилом даты удаления)."""
    n = 0
    for sec in (cfg.chain, cfg.rpc, cfg.vt, cfg.probe, cfg.ops, cfg.morpho, cfg.moonwell, cfg.books, cfg.dex, cfg.audit,
                cfg.gate, cfg.bid, cfg.m1, cfg.tg):
        for name, v in sec:
            if isinstance(v, (int, float, bool)) or (isinstance(v, str) and name not in ("name", "sequencer")):
                n += 1
            elif isinstance(v, dict):
                n += len(v)
    return n + len(cfg.flags)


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
            for i, ch in enumerate(val):
                if ch == "#" and (i == 0 or val[i - 1] in " \t"):
                    val = val[:i].rstrip()
                    break
        out[key] = val
    return out


def load_env(path: Path | None) -> dict[str, str]:
    """Файл .env, поверх — окружение процесса с префиксом LE2_ (удобно в тестах и для отката)."""
    env: dict[str, str] = {}
    if path is not None and path.exists():
        env.update(parse_env(path.read_text()))
    env.update({k: v for k, v in os.environ.items() if k.startswith("LE2_")})
    return env


def _keyed(raw: str) -> list[str]:
    """LE2_RPC_KEYED: «имя=URL» или просто URL через запятую. Имя (как в арб-движке: infura-a, lb-chainstack-1) — для
    учёта суточной квоты ключа в боте (`rpc.KEY_NAMES`); в URL ключ, имя — нет. Без имени — «хост#номер»."""
    from chain import rpc
    out = []
    for i, x in enumerate(y.strip() for y in raw.split(",")):
        if not x:
            continue
        name, sep, url = x.partition("=") if "=" in x.split("//", 1)[0] else ("", "", x)
        url = url.strip() if sep else x
        out.append(url)
        rpc.KEY_NAMES[url] = name.strip() or f"{rpc.host(url)}#{i + 1}"
    return out


def load(network: str = "base", env_path: Path | str | None = None, root: Path = ROOT, keyed: bool = False) -> Config:
    """keyed=True — только движок (main.py): пробы, стенды и инструменты ключевые узлы не берут (квоты; владелец 15.12)."""
    with open(root / "networks" / network / "network.toml", "rb") as f:
        t = tomllib.load(f)
    if t.get("chain", {}).get("name") != network:
        raise ValueError(f"network.toml: chain.name ≠ {network!r}")
    env = load_env(Path(env_path) if env_path is not None else root / ".env")
    keys = {k.removeprefix("LE2_KEY_").lower(): v for k, v in env.items() if k.startswith("LE2_KEY_") and v}
    unknown = sorted(set(keys) - set(t.get("fleet", {}).get("wallets", {})))
    if unknown:
        raise ValueError(f".env: ключи без кошелька в [fleet.wallets]: {unknown}")
    return Config(
        **t,
        mode=env.get("LE2_MODE", "shadow").strip().lower(),
        keys=keys,
        rpc_keyed=_keyed(env.get("LE2_RPC_KEYED", "")) if keyed else [],
        tg_token=env.get("LE2_TG_TOKEN", ""),
        tg_chat=env.get("LE2_TG_CHAT", ""),
        tg_users=[int(x) for x in env.get("LE2_TG_USERS", "").replace(" ", "").split(",") if x.lstrip("-").isdigit()],
        tg_names={int(k): v.strip() for k, _, v in (x.strip().partition("=") for x in env.get("LE2_TG_NAMES", "").split(","))
                  if k.strip().lstrip("-").isdigit() and v.strip()},
        server=env.get("LE2_SERVER", ""),
        root=root,
    )
