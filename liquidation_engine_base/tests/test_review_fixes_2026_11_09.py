"""Ревью 09.11 (пролив 08.11 + ночные правки): VTW4 / VTC3 / SNC / MTG2."""
import config
from services import lane_unstick as lu
from services import validity_tx as vt
from workers import v6_batch as v6

from test_v6_vt_2026_11_05 import _Acct, _st, env  # noqa: F401  (фикстура)
from test_vts2_2026_11_07 import vts2_cfg  # noqa: F401
from test_vtm2_vtn_2026_11_08 import _mid_plan


# ── VTW4: планка слабой полосы ─────────────────────────────────────────────────
def test_weak_bar_abs_cap(monkeypatch):
    monkeypatch.setattr(config, "V6_VT_MIN_TIP_FRAC", 0.5, raising=False)
    monkeypatch.setattr(config, "V6_VT_WEAK_ABS_GWEI", 60.0, raising=False)
    assert v6.weak_bar_gwei(1733.0) == 60.0          # 2385 VTS2: «хочу» 1733 → планка 60, полоса 0.2 ETH (106) держит
    assert v6.weak_bar_gwei(57.9) == 28.95           # 2384 средние: 1.4 < 28.95 → слабая
    monkeypatch.setattr(config, "V6_VT_WEAK_ABS_GWEI", 0.0, raising=False)
    assert v6.weak_bar_gwei(1733.0) == 866.5         # 0 — как было (только доля)


def test_small_round_weak_extra_lane_falls_to_main(env, vts2_cfg, monkeypatch):
    # 04:55 cbXRP 2384: мелкий раунд (VTQ) — сначала запасная 0.0039 ETH; средние слабые → полоса отвергнута → главная
    from cache import price_cache
    weak, main = "0xEdbd00e52545161E682F92Bf1D0C81355F533C19", _Acct.address
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2080.0)
    monkeypatch.setattr(config, "V6_VT_MIN_TIP_FRAC", 0.5, raising=False)
    monkeypatch.setattr(config, "V6_VT_WEAK_ABS_GWEI", 60.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_MAIN_RESERVE_USD", 5000.0, raising=False)
    monkeypatch.setattr(v6, "_vt_lanes", lambda: [_Acct(main), _Acct(weak)])
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(0.0039e18) if a.lower() == weak.lower() else int(0.2e18))
    _Acct.signed.clear()
    st = _st(plans=0)
    st["prize"] = 2174.0
    st["vt_singles"], st["vt_dust"], st["vt_plans"], st["vt_prize"] = [], [], [], 0.0
    st["vt_mid"] = [_mid_plan(prize=1506.0, gas=2_437_000)]
    assert v6._vt_start(st) == "sent"
    assert len(_Acct.signed) == 1
    assert _Acct.signed[0]["maxPriorityFeePerGas"] > 20e9         # ставка главной, не 1.4 gwei запасной


# ── VTC3: несостоявшаяся отмена не глушит держателя ────────────────────────────
def test_cancel_failure_resets_flags(env, monkeypatch):
    holder = {"st": {"asset": "cbADA", "round": 1, "prize": 30.0}, "acct": _Acct(), "entries": [
        {"nonce": 60, "hs": [], "tip_sent": int(5e9), "max_fee": int(6e9)}],
        "ctx": {"released": True}}
    v6._vt_active[_Acct.address.lower()] = holder
    monkeypatch.setattr(vt, "chain_nonce", lambda a: None)         # RPC не ответил → отмена не ушла
    try:
        assert v6._vt_cancel_for({"asset": "WETH", "round": 2, "prize": 9000.0}, [_Acct()]) is False
        assert holder["ctx"]["cancel_requested"] is False
        assert not holder["ctx"].get("cancel_sent")
    finally:
        v6._vt_active.clear()


# ── SNC: застрявший nonce полосы пула ──────────────────────────────────────────
def test_unstick_triggers_only_on_standing_counter(monkeypatch):
    lu._state.clear()
    started = []
    monkeypatch.setattr(lu, "_run", lambda a, n: started.append((a, n)))
    monkeypatch.setattr(config, "LANE_UNSTICK_MIN_SEC", 60.0, raising=False)
    a = "0x1C1370931B3e893e13e03f3A50907db7c5024a64"
    assert lu.note_miss(a, 314, 314, now=1000.0) is False         # первая неудача
    assert lu.note_miss(a, 314, 314, now=1030.0) is False         # счётчик стоит 30 с — рано
    assert lu.note_miss(a, 315, 315, now=1040.0) is False         # цепь сдвинулась — новый отсчёт
    assert lu.note_miss(a, 315, 315, now=1101.0) is True          # стоит 61 с, 2 неудачи → снимаем
    import time
    time.sleep(0.05)
    assert started == [(a, 315)]
    assert lu.note_miss(a, 315, 315, now=1102.0) is False         # уже снимаем / пауза


def test_unstick_ignores_landed_and_disabled(monkeypatch):
    lu._state.clear()
    assert lu.note_miss("0xa", 10, 12) is False                   # цепь впереди tx — легла
    assert lu.note_miss("0xa", 10, None) is False                 # RPC не ответил — не вердикт
    monkeypatch.setattr(config, "LANE_UNSTICK_ENABLED", False, raising=False)
    assert lu.note_miss("0xa", 12, 12) is False


def test_unstick_fee_steps_capped(monkeypatch):
    monkeypatch.setattr(config, "LANE_UNSTICK_STEPS_GWEI", "1,3,8,20,50", raising=False)
    monkeypatch.setattr(config, "LANE_UNSTICK_MAX_USD", 1.0, raising=False)
    st = lu.fee_steps(int(0.000613e18), int(0.005e9), 2220.0)     # KEY_1 09.11: потолок баланса ≈29 gwei, $1 ≈21 gwei
    assert [s // 10**9 for s in st] == [1, 3, 8, 20]


# ── MTG2: наше платное взятие MVT по отправителю ───────────────────────────────
def test_mw_tx_from_ours(monkeypatch):
    from workers import moonwell_tg as tg

    class R:
        def __init__(self, frm):
            self.frm = frm

        def json(self):
            return {"result": {"from": self.frm}}
    import requests
    monkeypatch.setattr(config, "MW_VT_LANE", "0x3F41272bB1776dc9dCD10B097321eEea8366Cc0B", raising=False)
    monkeypatch.setattr(config, "RPC_PUBLICNODE", "http://x", raising=False)
    monkeypatch.setattr(requests, "post", lambda *a, **k: R("0x3f41272bb1776dc9dcd10b097321eeea8366cc0b"))
    assert tg._tx_from_ours("0xabc") is True
    monkeypatch.setattr(requests, "post", lambda *a, **k: R("0xb6af8c9a00000000000000000000000000000000"))
    assert tg._tx_from_ours("0xabc") is False


def test_cancel_holder_after_spare_rejected(env, vts2_cfg, monkeypatch):
    # VTC4 (SOL 2131): запасная отвергнута (слабая), главная занята отработавшим держателем → отмена держателя вызывается
    from cache import price_cache
    monkeypatch.setattr(config, "V6_VT_MIN_TIP_FRAC", 0.5, raising=False)
    monkeypatch.setattr(config, "V6_VT_WEAK_ABS_GWEI", 60.0, raising=False)
    weak, main = "0xEdbd00e52545161E682F92Bf1D0C81355F533C19", _Acct.address
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2080.0)
    monkeypatch.setattr(config, "V6_VT_MAIN_RESERVE_USD", 5000.0, raising=False)
    monkeypatch.setattr(v6, "_vt_lanes", lambda: [_Acct(main), _Acct(weak)])
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(0.0039e18) if a.lower() == weak.lower() else int(0.2e18))
    v6._vt_pending["0xhold"] = {"nonce": 49, "ub": 1100, "key": ("JitoSOL", 5810), "lane": main.lower()}
    calls = []

    def fake_cancel(st, lanes):
        calls.append(st["round"])
        v6._vt_pending.pop("0xhold", None)          # отмена освободила главную
        return True
    monkeypatch.setattr(v6, "_vt_cancel_for", fake_cancel)
    _Acct.signed.clear()
    st = _st(plans=0)
    st["prize"] = 1101.0
    st["vt_singles"], st["vt_dust"], st["vt_plans"], st["vt_prize"] = [], [], [], 0.0
    st["vt_mid"] = [_mid_plan(prize=1032.0, gas=1_862_000)]
    try:
        assert v6._vt_start(st) == "sent"
        assert calls == [12071] and len(_Acct.signed) == 1
    finally:
        v6._vt_pending.clear()


def test_short_first_window(env, monkeypatch):
    # VTW5: первое окно 25 блоков вместо окна секвенсера (65) — полоса свободна через ~5 с после разлока
    monkeypatch.setattr(config, "V6_VT_FIRST_WINDOW_BLOCKS", 25, raising=False)
    st = _st()
    assert v6._vt_start(st) == "sent"
    assert env["sent"][0][1] == vt.pred_block("<=", 1025)
    assert env["watch"][0][1]["ub"] == 1025


def test_short_window_expiry_parks_not_renews(env, monkeypatch, capsys):
    # VTW5: короткое окно кончается (cur ≥ ub − lead), разлока нет, до N* далеко → park сразу (а не продление ×1.2),
    # хотя с постановки прошло < V6_VT_UNLOCK_WAIT_SEC
    import time
    from test_v6_vt_2026_11_05 import AGG, _cycle_env
    monkeypatch.setattr(config, "V6_VT_FIRST_WINDOW_BLOCKS", 25, raising=False)
    monkeypatch.setattr(config, "V6_VT_UNLOCK_WAIT_SEC", 5.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_PARK_MIN_BLOCKS", 30, raising=False)
    st, calls = _cycle_env(monkeypatch, [1000, 1021])
    ctx = {"agg": AGG, "latest": 12071, "tip": int(1e9), "ub": 1025, "gas_total": 1_000_000,
           "bal": int(0.0046e18), "use": 0.9, "t_placed": time.time() - 1}
    v6._vt_cycle(st, _Acct(), [{"nonce": 50, "hs": ["0x1"], "landed": False}], ctx)
    assert ctx.get("parked") and calls == [] and "vt park" in capsys.readouterr().out


def test_warm_start_waits_for_scoping(monkeypatch):
    # WS2: карта scoping грузится 112 с — полоса тёплого старта ждёт (было: 60 с и скан при пустой карте → watchlist=0)
    import time
    from services import morpho_discovery as disc
    from workers import morpho_scan_worker as w
    monkeypatch.setattr(config, "MORPHO_WARM_START_WAIT_SEC", 300.0, raising=False)
    disc.preload_done.clear()
    w._seed_queue[:] = ["0xa", "0xb"]
    w._seed_stats.update(t0=time.time() - 100, loaded=2, scanned=0, done=False)
    try:
        assert w._seed_slice() == []                     # 100 с < 300 — ждём
        disc.preload_done.set()
        assert w._seed_slice() == ["0xa", "0xb"]         # карта готова — скан
    finally:
        w._seed_queue[:] = []
        disc.preload_done.set()


def test_ofs_feeds_snapshot_roundtrip(tmp_path, monkeypatch):
    # OFS: фиды оракулов переживают рестарт (WETH 12691: после рестарта LST/WETH-оракулы «неизвестны» → ложные цели)
    from services import warm_start as ws
    from workers import svr_shot as ss
    monkeypatch.setattr(config, "MORPHO_WARM_START_DIR", str(tmp_path), raising=False)
    monkeypatch.setattr(ss, "_oracle_feeds", {"0xorc": (("0xfeed", 1),)})
    ws.save(ss._FEEDS_SNAP, {k: [list(x) for x in v] for k, v in ss._oracle_feeds.items()})
    monkeypatch.setattr(ss, "_oracle_feeds", {})
    assert ss._load_feeds_snapshot() == 1
    assert ss.oracle_feeds("0xorc", fetch=False) == (("0xfeed", 1),)


def test_ofs_unknown_oracle_not_a_target(monkeypatch):
    from workers import svr_shot as ss
    monkeypatch.setattr(config, "SVR_SHOT_UNKNOWN_FEEDS_SKIP", True, raising=False)
    monkeypatch.setattr(ss, "feed_exponent", lambda o, syms, fetch=True: None)
    warmed = []
    monkeypatch.setattr(ss, "_warm_oracles", lambda o: warmed.append(set(o)))
    from cache import morpho_asset_index as aidx
    from cache import morpho_record_cache as rc
    monkeypatch.setattr(aidx, "borrowers_for", lambda s: ["0xb1"])
    monkeypatch.setattr(rc, "get", lambda b: {"oracle": "0xORC", "market_id": "0xm"})
    out, n, markets = ss.scan_candidates(["WETH"], 2093.0, prefilter=False)
    assert out == [] and markets == {"0xm": "0xORC"} and warmed == [{"0xorc"}]
