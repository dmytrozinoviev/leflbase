"""VS (02.11): V6_SKIP_TOP — пачка по всему раунду; `[V6] place` — место наших tx относительно metacall Atlas."""
import config
from workers import v6_batch as v6


def test_skip_top_legacy_and_explicit(monkeypatch):
    monkeypatch.setattr(config, "SVR_SHOT_JOINT_MAX", 12, raising=False)
    monkeypatch.setattr(v6, "_v5_live", lambda: True)
    monkeypatch.setattr(config, "V6_SKIP_TOP", -1, raising=False)
    assert v6._skip_top() == 12                      # как до 02.11
    monkeypatch.setattr(v6, "_v5_live", lambda: False)
    assert v6._skip_top() == 0
    monkeypatch.setattr(v6, "_v5_live", lambda: True)
    monkeypatch.setattr(config, "V6_SKIP_TOP", 0, raising=False)
    assert v6._skip_top() == 0                       # весь раунд, даже при боевом v5
    monkeypatch.setattr(config, "V6_SKIP_TOP", 7, raising=False)
    assert v6._skip_top() == 7


def test_place_verdict():
    assert v6.place_verdict(None, [3]) == "no_metacall"
    assert v6.place_verdict(85, []) == "not_in_block"
    assert v6.place_verdict(85, [40, 70]) == "before_meta_only"
    assert v6.place_verdict(85, [40, 86]) == "after_meta"


def test_placement_reads_metacall_and_our_hashes(monkeypatch):
    ours_s, ours_r, other = "0x" + "aa" * 32, "0x" + "bb" * 32, "0x" + "cc" * 32
    block = [other] * 85 + ["0x" + "dd" * 32, ours_s] + [other] * 18 + [ours_r]   # metacall 85, наша 86 и 105
    calls = []

    def fake(url, method, params):
        calls.append(method)
        if method == "eth_getLogs":
            assert params[0]["address"].lower() == config.ATLAS_ENTRYPOINT_BASE.lower()
            return [{"transactionIndex": hex(85)}, {"transactionIndex": hex(85)}]
        return {"transactions": block}

    monkeypatch.setattr(v6, "_rpc", fake)
    st = {"unlock_block": 53406625, "sent": [(ours_s, "standing", 0.0), (ours_r, "race", 0.0)]}
    p = v6._placement(st, "http://x")
    assert calls == ["eth_getLogs", "eth_getBlockByNumber"]
    assert p["meta"] == 85 and p["verdict"] == "after_meta" and p["delta"] == 1
    assert "ours=[86s,105r]" in p["line"]
    assert v6._placement({"unlock_block": 0, "sent": []}, "http://x") is None


def test_on_unlock_records_block(monkeypatch):
    from cache import price_cache as pc
    pc.mark_svr_unlock_landed("cbHYPE", 53406625, 0.99)
    st = {"syms": {"cbHYPE"}, "unlocked_at": 0.0, "t_star": 9e12, "planned_at": 0.0}
    monkeypatch.setattr(v6, "_rounds", {("cbHYPE", 1): st})
    v6.on_unlock("cbHYPE")
    assert st["unlocked_at"] > 0 and st["unlock_block"] == 53406625
