"""S6 / S7: процесс ядра (main.Engine) — канарейка, трекер квитанций, сверка с рынком, сторож; TG-бот и команды.
Против локального HTTP-узла (conftest.FakeNode), без живой цепи."""
import time

import pytest
from eth_account import Account

import main as M
from adapters.aave_v3 import hf as H
from adapters.aave_v3 import liquidator as L
from commands import commands
from core import config
from core.journal import Journal, read
from core.rpc import FAIL, OK, Res
from core.tg_bot import Bot
from triggers.chainlink_ocr.decode import Transmit
from triggers.chainlink_ocr.detect import Detection

KEY = "0x" + "11" * 32
OP = Account.from_key(KEY).address
LIQ = "0x3175E4B2340E4b19dF0e28a810cB08D8c13c3D7A"
USER = "0x00000000000000000000000000000000000000aa"


class Chain:
    """Сценарий узла: receipts по хешу, nonce, баланс; sendRaw принимается и запоминается."""

    def __init__(self):
        self.receipts: dict[str, dict] = {}
        self.sent: list[str] = []
        self.nonce = 7

    def __call__(self, method, params):
        if method == "eth_sendRawTransaction":
            self.sent.append(params[0])
            return "result", "0x" + "00" * 32
        if method == "eth_getTransactionReceipt":
            return "result", self.receipts.get(params[0].lower())
        if method == "eth_getTransactionCount":
            return "result", hex(self.nonce)
        if method == "eth_getBalance":
            return "result", hex(10 ** 18)
        if method == "eth_chainId":
            return "result", "0x64"
        return "result", None


def rc(blk, idx, status=1, logs=None, gas=170_000):
    return {"blockNumber": hex(blk), "transactionIndex": hex(idx), "status": hex(status), "gasUsed": hex(gas),
            "effectiveGasPrice": hex(10 ** 9), "logs": logs or []}


def skipped_log(reason=1):
    return {"address": LIQ, "topics": [L.EV_SKIPPED], "data": "0x" + reason.to_bytes(32, "big").hex()}


@pytest.fixture
def eng(fake_node, tmp_path):
    ch = Chain()
    node = fake_node(ch)
    (tmp_path / ".env").write_text(f"MODE=live\nOPERATOR_KEY={KEY}\n")
    net = config.load("gnosis", env_path=tmp_path / ".env")
    net.rpc_read = net.rpc_send = net.rpc_logs = net.rpc_pending = [node.url]
    net.liquidator = LIQ
    e = M.Engine(net, Journal(tmp_path / "j.jsonl"), lambda m: None, None)
    e.stop_file = tmp_path / "STOP"
    e.op.sync_nonce(e.read)
    e.canary_user = L.cs(USER)
    e.chain = ch
    e.jpath = tmp_path / "j.jsonl"
    return e


def det(pn=100, price=3 * 10 ** 9, hits=()):
    tr = Transmit("0x" + "ab" * 32, "0x89baf01d6e78b1f76922096f711430db2defbba2", 1, 1, "ocr2", 0, price)
    d = Detection(pn, 1_000_005, [tr], n_cands=5, t_seen=time.time() - 0.2)
    d.hits = list(hits)
    return d


# ── канарейка ───────────────────────────────────────────────────────────────────────────────────
def test_canary_price_equals_transmit_and_no_stacking(eng):
    assert eng.live
    eng._canary(det(), 1_000_000)
    assert len(eng.chain.sent) == 1                      # один узел send в тесте
    rec = next(read(eng.jpath, "canary"))
    assert rec["price"] == 3 * 10 ** 9 and rec["nonce"] == 7 and rec["user"] == L.cs(USER)
    assert L.SEL_LIQUIDATE.hex() in eng.chain.sent[0]
    s = next(iter(eng.tracker.items.values()))
    assert s.kind == "canary" and s.price == 3 * 10 ** 9 and s.transmits == ["0x" + "ab" * 32]
    n_sent = len(eng.chain.sent)
    eng._canary(det(101), 1_000_005)                     # предыдущая не добыта → не громоздим
    assert len(eng.chain.sent) == n_sent
    assert next(read(eng.jpath, "canary_skip"))["why"] == "предыдущая tx не добыта"


def test_canary_respects_pause_budget_and_sim(eng):
    eng.paused_until = float("inf")
    eng._canary(det(), 1_000_000)
    assert not eng.chain.sent
    eng.paused_until = 0
    eng.stop_file.write_text("")
    eng._canary(det(), 1_000_000)
    assert not eng.chain.sent and eng.paused() == "файл data/STOP"
    eng.stop_file.unlink()
    eng.tracker.spent.append((time.time(), 1.0))
    eng._canary(det(), 1_000_000)
    assert not eng.chain.sent
    eng.tracker.spent.clear()
    eng.net.mode = "sim"
    eng._canary(det(), 1_000_000)
    assert not eng.chain.sent
    eng.net.mode = "live"
    eng._canary(det(), 1_000_000)
    assert eng.chain.sent


# ── трекер ──────────────────────────────────────────────────────────────────────────────────────
def test_tracker_places_canary_after_transmit_in_same_block(eng):
    eng._canary(det(), 1_000_000)
    s = next(iter(eng.tracker.items.values()))
    eng.chain.receipts[s.tx.lower()] = rc(100, 9, logs=[skipped_log(1)])
    eng.chain.receipts["0x" + "ab" * 32] = rc(100, 4)
    eng.tracker.step()
    assert not eng.tracker.items
    assert eng.tracker.canary["b0_after"] == 1
    e = eng.canaries[-1]
    assert e["place"] == "b0_after" and e["skipped"] == "healthy" and e["tr_idx"] == 4
    assert eng.tracker.spent_24h() == pytest.approx(170_000 / 1e9)


def test_tracker_flags_canary_before_transmit(eng):
    msgs, logs = [], []
    eng.alert = msgs.append
    eng.log = logs.append
    eng._canary(det(), 1_000_000)
    s = next(iter(eng.tracker.items.values()))
    eng.chain.receipts[s.tx.lower()] = rc(100, 2, logs=[skipped_log(1)])
    eng.chain.receipts["0x" + "ab" * 32] = rc(100, 4)
    eng.tracker.step()
    assert eng.tracker.canary["b0_before"] == 1 and any("ДО transmit" in m for m in logs)
    assert not msgs                                       # разовый b0_before — в лог; доля — тревога полноты


def test_tracker_cancels_stuck_nonce(eng):
    eng._canary(det(), 1_000_000)
    s = next(iter(eng.tracker.items.values()))
    s.t_send -= 120                                       # не добыта 2 мин
    n0 = len(eng.chain.sent)
    eng.tracker.step()
    assert len(eng.chain.sent) > n0
    c = next(read(eng.jpath, "cancel"))
    assert c["nonce"] == s.nonce and c["price"] == 2 * s.price
    left = list(eng.tracker.items.values())
    assert [x.kind for x in left] == ["cancel"] and left[0].nonce == s.nonce
    assert eng.tracker.outstanding() == 0                 # отмена не блокирует новую канарейку


def test_tracker_shot_profit_alert(eng):
    msgs = []
    eng.alert = msgs.append
    weth = eng.net.tokens["WETH"].address.lower()
    eng.book.reserves[weth] = H.Reserve(weth, "WETH", 0, "", "", 18, 0, 8000, 10500, True, False, False, True)
    eng.book.prices[weth] = 2000 * 10 ** 8
    ev = {"address": LIQ, "topics": [L.EV_LIQUIDATED],
          "data": "0x" + b"".join(x.to_bytes(32, "big") for x in (1, 2, 10 ** 16)).hex()}
    entry = {}
    eng.tracker.add(M.Sent("shot", "0x" + "cd" * 32, 7, 100, 10 ** 9, time.time(), 0, ["0x" + "ab" * 32], USER,
                           weth, entry))
    eng.chain.receipts["0x" + "cd" * 32] = rc(100, 6, logs=[ev], gas=700_000)
    eng.chain.receipts["0x" + "ab" * 32] = rc(100, 5)
    eng.tracker.step()
    assert entry["profit_usd"] == 20.0 and entry["place"] == "b0_after"
    assert any(m.startswith("🎯 ВЗЯЛИ") and "$20.00" in m for m in msgs)


# ── сверка (S7) ─────────────────────────────────────────────────────────────────────────────────
def test_why_not_us(eng):
    u = USER.lower()
    assert eng._why(100, u, False).startswith("без transmit в блоке")
    d = det(100)
    eng.dets[100] = d
    assert eng._why(100, u, True).startswith("не кандидат книги")
    d.hf_pred[u] = int(1.02 * H.WAD)
    assert eng._why(100, u, True) == "HF_прог 1.0200 ≥ 1"
    eng.dets[99] = eng.dets.pop(100)                     # transmit в N − 1, ликвидация в N (Δ = 1 — 85% премии R1y)
    assert eng._why(100, u, False) == "HF_прог 1.0200 ≥ 1 (transmit блок 99)"
    eng.dets[100] = eng.dets.pop(99)
    eng.shooter.fired[(99, u)] = "sim"
    assert eng._why(100, u, True) == "стреляли в блок 99 (sim)"
    eng.shooter.fired.clear()
    eng.paused_until = float("inf")
    assert eng._why(100, u, True).startswith("пауза")


def test_reconcile_effective_tip_and_tx_read_failure(eng, monkeypatch):
    """Ставка победителя — чаевые сверх базы (как R1y); сбой чтения tx — «?», а не пустой отправитель и −база."""
    weth, usdc = eng.net.tokens["WETH"].address.lower(), eng.net.tokens["USDCe"].address.lower()
    eng.book.reserves[weth] = H.Reserve(weth, "WETH", 0, "", "", 18, 0, 8000, 10500, True, False, False, True)
    eng.book.reserves[usdc] = H.Reserve(usdc, "USDCe", 1, "", "", 6, 0, 8000, 10500, True, False, False, True)
    monkeypatch.setattr(M, "aggregate", lambda *a, **k: [(2000 * 10 ** 8).to_bytes(32, "big"), (10 ** 8).to_bytes(32, "big")])
    from eth_abi import encode
    lg = {"topics": ["0x0", "0x" + weth[2:].rjust(64, "0"), "0x" + usdc[2:].rjust(64, "0"), "0x" + USER[2:].rjust(64, "0")],
          "data": "0x" + encode(["uint256", "uint256", "address", "bool"], [1000 * 10 ** 6, 525 * 10 ** 15, OP, False]).hex(),
          "transactionHash": "0x" + "ee" * 32, "transactionIndex": "0x1"}
    eng.alert = lambda m: None
    eng._liq_base = 10 ** 9
    tx2 = {"from": OP, "maxPriorityFeePerGas": hex(8000 * 10 ** 9), "maxFeePerGas": hex(8000 * 10 ** 9 + 5 * 10 ** 8)}
    calls = iter([Res(OK, tx2), Res(OK, {"from": OP, "gasPrice": hex(3 * 10 ** 9)}), Res(FAIL, None, "429")])
    monkeypatch.setattr(eng.read, "call", lambda *a, **k: next(calls))
    for _ in range(3):
        eng._reconcile(100, lg)
    a, b, c = list(eng.liqs)[-3:]
    assert a["gwei"] == 7999.5 and a["premium"] == 50.0 and a["sender"] == OP     # min(prio, maxFee − база)
    assert b["gwei"] == 2.0                                                        # type 0: gasPrice − база
    assert c["gwei"] is None and c["sender"] is None                               # сбой ≠ «пусто, −1 gwei»


# ── сторож ──────────────────────────────────────────────────────────────────────────────────────
def test_watchdog_detects_stalled_thread(eng):
    assert eng.watchdog() == ""
    name = "книга"
    t0, v = eng.prog[name]
    eng.prog[name] = (t0 - 500, v)
    assert eng.watchdog().startswith("книга стоит")
    eng.book.block += 1                                   # продвинулась → снова ок
    eng.prog["аудит"] = (time.monotonic(), eng.prog["аудит"][1])
    assert "книга" not in eng.watchdog()



def test_health_alerts_on_transition_only(eng):
    sent = []
    eng.alert = sent.append
    now = time.time()
    for i in range(20):                                   # все OCR увидели заранее 20/20, канарейка 6/6 за transmit
        eng.answers.append({"t": now - 60, "ours": False, "cls": "ocr", "found": True})
    for i in range(6):
        eng.canaries.append({"t": now - 60, "place": "b0_after"})
    eng.watch.heads = [eng.book.block]
    eng.check_health()
    assert sent == [] and eng.bad == {}
    for i in range(20):                                   # 20/40 = 50% < 80%
        eng.answers.append({"t": now - 60, "ours": False, "cls": "ocr", "found": False})
    for i in range(6):                                    # 6/12 = 50% < 60%
        eng.canaries.append({"t": now - 60, "place": "late+1"})
    eng.check_health()
    assert len(sent) == 2 and all(m.startswith("🔻") for m in sent) and set(eng.bad) == {"ocr", "canary"}
    eng.check_health()                                    # держится — молчим
    assert len(sent) == 2
    eng.answers.clear()
    eng.answers.extend({"t": now - 60, "ours": False, "cls": "ocr", "found": True} for _ in range(20))
    eng.canaries.clear()
    eng.check_health()
    assert len(sent) == 4 and all(m.startswith("✅") for m in sent[2:]) and eng.bad == {}
    eng.watch.heads = [eng.book.block + 50]               # книга отстала
    eng.check_health()
    assert "book" in eng.bad and sent[-1].startswith("🔻")


def test_health_ignores_small_samples(eng):
    now = time.time()
    eng.answers.extend([{"t": now - 60, "ours": False, "cls": "ocr", "found": False}] * 3)   # 0/3 — мало
    eng.canaries.extend([{"t": now - 60, "place": "late+1"}] * 2)                          # 0/2 — мало
    eng.canaries.append({"t": now - 60})                                                   # в полёте — не считаем
    eng.watch.heads = [eng.book.block]
    assert eng.health() == {}


def test_daily_heartbeat_text_does_not_write_journal(eng):
    eng.watch.heads = [eng.book.block]
    txt = eng.heartbeat(24, write=False)
    assert txt.startswith("💓 24 ч:")
    assert not list(read(eng.jpath, "heartbeat"))
    assert eng.heartbeat().startswith("💓 час:") and list(read(eng.jpath, "heartbeat"))

# ── TG ──────────────────────────────────────────────────────────────────────────────────────────
def test_all_commands_render(eng):
    eng.shots.append({"t": time.time(), "pn": 100, "user": USER, "verdict": "shot", "pair": "GNO/USDCe", "usd": 12.5,
                      "tx": "0x" + "cd" * 32, "sent": True, "live": True, "place": "b0_after", "profit_usd": 11.0})
    eng.liqs.append({"t": time.time(), "blk": 100, "idx": 3, "user": USER, "coll": "GNO", "debt": "USDCe",
                     "debt_usd": 1000.0, "premium": 80.0, "sender": OP, "gwei": 8000.0, "ours": False, "b0": False,
                     "why": "без transmit в блоке (N+1 / проценты)"})
    cmds = commands(eng)
    for name, (_, fn, danger) in cmds.items():
        if name in ("restart", "mode_live"):
            continue
        out = fn("")
        assert isinstance(out, str) and out, name
    eng.net.mode = "live"                                     # цикл выше прошёл /mode_sim
    assert "[LIVE]" in cmds["status"][1]("")
    assert cmds["mode_live"][1]("").startswith("🛑 LIVE недоступен: проверка контракта")   # нет кода → не live
    assert not eng.live
    assert "GNO→USDCe" in cmds["missed"][1]("")
    assert "профит $11.00" in cmds["shots"][1]("")


def test_pause_resume_and_mode(eng):
    cmds = commands(eng)
    cmds["pause"][1]("30")
    assert eng.paused().startswith("до ")
    cmds["resume"][1]("")
    assert eng.paused() == ""
    cmds["mode_sim"][1]("")
    assert not eng.live


def test_bot_access_and_confirmation():
    ran = []
    cmds = {"status": ("статус", lambda a: "ok", False),
            "restart": ("рестарт", lambda a: ran.append(a) or "♻️", True)}
    b = Bot(type("T", (), {"configured": False})(), cmds, {42})
    assert "/status" in b.handle(1, 7, "/start")
    assert b.handle(1, 7, "/status") == "⛔ Нет доступа"
    assert b.handle(1, 42, "/status@lec_bot") == "ok"
    assert b.handle(1, 42, "/nope").startswith("Неизвестная")
    assert "YES" in b.handle(1, 42, "/restart")
    assert b.handle(1, 42, "нет").startswith("Отменено") and not ran
    b.handle(1, 42, "/restart")
    assert b.handle(1, 42, "yes") == "♻️" and ran == [""]
    b.handle(1, 42, "/restart")
    b.confirm[42] = ("restart", "", time.time() - 1)        # истекло
    assert b.handle(1, 42, "YES").startswith("Отменено") and len(ran) == 1
    assert b.handle(1, 42, "просто текст") is None
