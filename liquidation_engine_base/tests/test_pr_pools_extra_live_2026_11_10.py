"""PR (ревью пролива 10.11, cbXRP 2459): к первым MORPHO_V5_POOLS_PER_PAIR пулам пары — самый глубокий из остальных
по живой глубине; только для пар с залогом вне магистрали (WETH/cbBTC/USDC/EURC — как было)."""
import config
from core.adapters import morpho_v5_router as R

Q96 = 2 ** 96


def _pools(pair, n):
    a, b = pair
    return [{"pool": f"0x{pair[0][:2]}{i:038x}", "venue": "uniswap", "t0": a, "t1": b, "fee_ppm": 500} for i in range(n)]


def _run(monkeypatch, pair, L_by_idx, extra):
    pools = _pools(pair, len(L_by_idx))
    monkeypatch.setattr(R, "pools_for_pair", lambda a, b: [p for p in pools if {p["t0"], p["t1"]} == {a, b}])
    monkeypatch.setattr(config, "MORPHO_V5_POOLS_PER_PAIR", 3, raising=False)
    monkeypatch.setattr(config, "MORPHO_V5_POOLS_EXTRA_LIVE", extra, raising=False)
    st = {p["pool"]: {"L": L, "sqrtP": Q96, "fee": 500, "bal0": 10 ** 30, "bal1": 10 ** 30, "tick": 0}
          for p, L in zip(pools, L_by_idx)}
    paths = R._paths(pair[0], pair[1], lambda addr, now: st.get(addr), 0.0)
    return [path[0][0].addr for path in paths if len(path) == 1], pools


def test_extra_adds_deepest_rest(monkeypatch):
    got, pools = _run(monkeypatch, ("cbXRP", "USDC"), [1e6, 1e6, 1e6, 5e6, 9e9], 1)
    assert got == [pools[0]["pool"], pools[1]["pool"], pools[2]["pool"], pools[4]["pool"]]


def test_extra_off_is_old_behaviour(monkeypatch):
    got, pools = _run(monkeypatch, ("cbXRP", "USDC"), [1e6, 1e6, 1e6, 5e6, 9e9], 0)
    assert got == [p["pool"] for p in pools[:3]]


def test_mid_pairs_unchanged(monkeypatch):
    got, pools = _run(monkeypatch, ("WETH", "USDC"), [1e6, 1e6, 1e6, 9e9], 1)
    assert got == [p["pool"] for p in pools[:3]]
