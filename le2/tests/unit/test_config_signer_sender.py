"""Конфиг (≤100 параметров, даты флагов, запрет Ankr/Alchemy), подпись (coincurve), отправка с хеджем."""
import asyncio
import datetime as dt
import shutil
from pathlib import Path

import pytest
from eth_account import Account

from chain.rpc import FAIL, NEG, OK, Res
from chain.signer import Signer, require_coincurve
from exec.validity import ValiditySender, pred_block
from ops import config as cfgmod
from tests.unit.fakes import KEY

ROOT = Path(__file__).resolve().parents[2]


def test_real_config_loads_within_param_budget(tmp_path):
    cfg = cfgmod.load("base", env_path=tmp_path / "нет.env")
    assert cfg.chain.id == 8453 and cfg.mode == "shadow"
    assert cfgmod.param_count(cfg) <= cfgmod.MAX_PARAMS
    assert cfg.read_urls[0].startswith("https://base-rpc.publicnode.com")


def _copy(tmp_path: Path, extra: str = "", env: str = "") -> Path:
    (tmp_path / "networks" / "base").mkdir(parents=True)
    shutil.copy(ROOT / "networks/base/network.toml", tmp_path / "networks/base/network.toml")
    with open(tmp_path / "networks/base/network.toml", "a") as f:
        f.write(extra)
    (tmp_path / ".env").write_text(env)
    return tmp_path


def test_expired_flag_refuses_start(tmp_path):
    past = (dt.date.today() - dt.timedelta(days=1)).isoformat()
    root = _copy(tmp_path, f'old_path = {{ on = true, remove_by = "{past}", why = "тест" }}\n')
    with pytest.raises(ValueError, match="просроченные флаги"):
        cfgmod.load("base", root=root)


def test_live_flag_counts_and_reads(tmp_path):
    fut = (dt.date.today() + dt.timedelta(days=30)).isoformat()
    root = _copy(tmp_path, f'x = {{ on = true, remove_by = "{fut}" }}\n')
    cfg = cfgmod.load("base", root=root)
    assert cfg.flag("x") and not cfg.flag("y")


def test_banned_rpc_hosts(tmp_path):
    root = _copy(tmp_path)
    p = root / "networks/base/network.toml"
    p.write_text(p.read_text().replace('read = [', 'read = ["https://rpc.ankr.com/base", ', 1))
    with pytest.raises(ValueError, match="Ankr"):
        cfgmod.load("base", root=root)
    p.write_text(p.read_text().replace('read = ["https://rpc.ankr.com/base", ', 'read = [', 1)
                 .replace('hot = [', 'hot = ["https://base-mainnet.g.alchemy.com/v2/x", ', 1))
    with pytest.raises(ValueError, match="Alchemy"):                     # и горячий список (ревью 17.12)
        cfgmod.load("base", root=root)


def test_env_parse_and_keys(tmp_path):
    env = "LE2_MODE=live   # коммент\nLE2_KEY_GHOST=0xabc\n"
    root = _copy(tmp_path, env=env)
    with pytest.raises(ValueError, match="без кошелька"):
        cfgmod.load("base", root=root)
    assert cfgmod.parse_env('A="x # y"  # c\nB=v#1\nexport C=3')["A"] == "x # y"
    assert cfgmod.parse_env("B=v#1")["B"] == "v#1"


def test_signer_coincurve_and_recover():
    assert require_coincurve() == "CoinCurveECCBackend"
    s = Signer(KEY, 8453)
    raw, h = s.sign(to=s.address, nonce=3, gas=21000, max_fee=2 * 10**9, max_prio=10**9)
    assert Account.recover_transaction(raw) == s.address and h.startswith("0x") and len(h) == 66
    assert KEY[2:] not in repr(s)
    assert s.bench(50) < 5.0
    with pytest.raises(ValueError):
        s.sign(to=s.address, nonce=0, gas=21000, max_fee=1, max_prio=2)


class N:
    def __init__(self, res: Res, delay: float = 0.0, host: str = "n"):
        self.res, self.delay, self.host, self.calls = res, delay, host, 0

    async def call(self, method, params, timeout=None):
        self.calls += 1
        await asyncio.sleep(self.delay)
        return self.res

    async def close(self):
        pass


def sender(seq: N, fbs: list[N], hedge_ms=50):
    s = ValiditySender("https://seq", [], hedge_ms=hedge_ms, timeout_s=0.5)
    s.seq, s.fallback = seq, fbs
    return s


PREDS = [pred_block("<=", 100)]


async def test_sender_fast_sequencer_no_hedge():
    fb = N(Res(OK, "0x"))
    s = sender(N(Res(OK, "0xh")), [fb])
    r = await s.send(b"\x01", PREDS)
    assert r.ok and r.via == "seq" and fb.calls == 0


async def test_sender_hedges_when_sequencer_silent():
    s = sender(N(Res(OK, "0x"), delay=0.4), [N(Res(NEG, error="already known"), host="fb")])
    r = await s.send(b"\x01", PREDS)
    assert r.ok and r.kind == "known" and r.via == "fb" and s.stats["hedged"] == 1


async def test_sender_verdict_from_sequencer():
    s = sender(N(Res(NEG, error="replacement transaction underpriced")), [N(Res(OK, "0x"))])
    r = await s.send(b"\x01", PREDS)
    assert not r.ok and r.kind == "err:underpriced"


async def test_sender_all_down_is_net():
    s = sender(N(Res(FAIL, error="timeout")), [N(Res(FAIL, error="503"))])
    r = await s.send(b"\x01", PREDS)
    assert not r.ok and r.kind == "net"


async def test_sender_refuses_without_upper_bound():
    s = sender(N(Res(OK, "0x")), [])
    with pytest.raises(ValueError):
        await s.send(b"\x01", [pred_block(">=", 5)])


def test_keyed_rpc_only_for_engine(monkeypatch):
    """15.12 владелец: ключевые узлы — только движку; пробы/стенды/инструменты их не берут (квоты другого проекта)."""
    monkeypatch.setenv("LE2_RPC_KEYED", "https://keyed.example/abc")
    probe = cfgmod.load("base", "/nonexistent")
    assert probe.rpc_keyed == [] and "https://keyed.example/abc" not in probe.read_urls + probe.hot_urls
    eng = cfgmod.load("base", "/nonexistent", keyed=True)
    assert eng.rpc_keyed == ["https://keyed.example/abc"] and eng.hot_urls[0] == "https://keyed.example/abc"
    assert "https://keyed.example/abc" not in eng.read_urls                     # холодный круг — без ключей (запас пула)
