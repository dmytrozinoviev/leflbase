"""PSW (06.11): профит owner → полосы. Логика распределения: по порядку ценности, каждая полоса ДО цели, пыль не
шлём, остаток сверх целей — на owner."""
import importlib.util
import pathlib

_spec = importlib.util.spec_from_file_location(
    "owner_profit_sweep", pathlib.Path(__file__).resolve().parents[1] / "scripts" / "owner_profit_sweep.py")
ps = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ps)

V6, VT2, K1, K3 = (ps.Web3.to_checksum_address(a.split(":")[0]) for a in ps.DEFAULT_TARGETS.split(","))
E = 10 ** 18


def test_default_targets_order_and_levels():
    t = ps.parse_targets(ps.DEFAULT_TARGETS)
    assert [a for a, _ in t] == [V6, VT2, K1, K3]
    assert [v for _, v in t] == [0.025, 0.0125, 0.005, 0.0025]


def test_fills_in_order_up_to_target():
    t = ps.parse_targets(ps.DEFAULT_TARGETS)
    bal = {V6: int(0.007 * E), VT2: int(0.00325 * E), K1: int(0.0052 * E), K3: int(0.0025 * E)}
    plan = ps.plan_transfers(int(0.002266 * E), bal, t, int(0.0002 * E))
    assert plan == [(V6, int(0.002266 * E))]           # сегодняшний профит целиком — в V6 (до цели далеко)
    plan = ps.plan_transfers(int(0.03 * E), bal, t, int(0.0002 * E))
    assert plan[0][0] == V6 and abs(plan[0][1] - int(0.018 * E)) < 10
    assert plan[1][0] == VT2 and abs(plan[1][1] - int(0.00925 * E)) < 10
    assert sum(v for _, v in plan) <= int(0.03 * E)
    assert all(a != K1 for a, _ in plan)                # KEY_1 выше минимума 0.005 — не трогаем


def test_dust_and_surplus_stay_on_owner():
    t = ps.parse_targets(ps.DEFAULT_TARGETS)
    full = {V6: int(0.025 * E), VT2: int(0.0125 * E), K1: int(0.006 * E), K3: int(0.0025 * E)}
    assert ps.plan_transfers(int(0.05 * E), full, t, int(0.0002 * E)) == []     # все на цели — прибыль на owner
    assert ps.plan_transfers(int(0.0001 * E), {V6: 0}, t, int(0.0002 * E)) == []  # пыль не шлём


def test_read_env_parses_quotes_and_comments(tmp_path):
    p = tmp_path / ".env"
    p.write_text('PRIVATE_KEY="0xabc"\nSWEEP_MIN_USD=7\n# x\nSWEEP_TARGETS=0x1:0.1\n')
    env = ps.read_env(str(p))
    assert env["PRIVATE_KEY"] == "0xabc" and env["SWEEP_MIN_USD"] == "7"


# SWG (07.11): owner без газа — понятный отказ и пуш не чаще раза в 6 ч
def test_gas_short_zero_when_enough():
    base = 5_000_000  # 0.005 gwei
    need = ps.SWEEP_GAS_UNITS * (base * 3 + 1_000_000)
    assert ps.gas_short(need, base) == 0
    assert ps.gas_short(10**14, base) == 0          # запас 0.0001 ETH


def test_gas_short_night_2026_11_07():
    # 02:34 07.11: на owner 3.15e-7 ETH, swap просил 1.26e-6 → должно сказать «не хватает»
    assert ps.gas_short(314_996_766_000, 5_000_000) > 0


def test_gas_alert_throttled(tmp_path):
    f = str(tmp_path / "alert")
    assert ps.gas_alert_due(1000.0, f, 3600) is True
    assert ps.gas_alert_due(2000.0, f, 3600) is False
    assert ps.gas_alert_due(4700.0, f, 3600) is True


# SWS (07.11): весь остаток сверх целей — на V6 (surplus_to), на owner только запас газа
def test_surplus_goes_to_v6():
    t = ps.parse_targets(ps.DEFAULT_TARGETS)
    full = {V6: int(0.025 * E), VT2: int(0.0125 * E), K1: int(0.006 * E), K3: int(0.0025 * E)}
    assert ps.plan_transfers(int(0.05 * E), full, t, int(0.0002 * E), V6) == [(V6, int(0.05 * E))]


def test_surplus_merges_with_v6_fill():
    t = ps.parse_targets(ps.DEFAULT_TARGETS)
    bal = {V6: int(0.02 * E), VT2: int(0.0125 * E), K1: int(0.006 * E), K3: int(0.0025 * E)}
    plan = ps.plan_transfers(int(0.08 * E), bal, t, int(0.0002 * E), V6)
    assert plan == [(V6, int(0.08 * E))]               # 0.005 до цели + 0.075 остаток — одним переводом


def test_surplus_dust_not_sent():
    t = ps.parse_targets(ps.DEFAULT_TARGETS)
    full = {V6: int(0.025 * E), VT2: int(0.0125 * E), K1: int(0.006 * E), K3: int(0.0025 * E)}
    assert ps.plan_transfers(int(0.0001 * E), full, t, int(0.0002 * E), V6) == []



def test_tiered_targets_same_lane_twice_16_11():
    """Ступени (16.11): KEY_3 до 0.5 → KEY_5 до 0.4 → KEY_3 до 1.0 — вторая ступень KEY_3 от баланса после первой."""
    k3, k5 = "0x" + "33" * 20, "0x" + "55" * 20
    t = [(k3, 0.5), (k5, 0.4), (k3, 1.0)]
    b3, b5 = int(0.34 * E), int(0.05 * E)
    # 0.3 ETH свободно: KEY_3 → 0.5, остаток → KEY_5
    free = int(0.3 * E)
    out = ps.plan_transfers(free, {k3: b3, k5: b5}, t, 10 ** 14)
    assert out == [(k3, int(0.5 * E) - b3), (k5, free - (int(0.5 * E) - b3))]
    # 1.0 ETH: KEY_3 до 0.5, KEY_5 до 0.4, KEY_3 до 1.0 (от 0.5, не от 0.34) — один перевод на KEY_3
    free = int(1.0 * E)
    out = dict(ps.plan_transfers(free, {k3: b3, k5: b5}, t, 10 ** 14))
    first = int(0.5 * E) - b3
    assert out[k5] == int(0.4 * E) - b5
    assert out[k3] == first + (free - first - out[k5])       # 3-я ступень — остаток (0.49 < 0.5 недостачи)
    assert sum(out.values()) == free
    # с запасом: KEY_3 ровно до 1.0, без двойного счёта первой ступени
    out = dict(ps.plan_transfers(int(2.0 * E), {k3: b3, k5: b5}, t, 10 ** 14))
    assert b3 + out[k3] == int(1.0 * E) and b5 + out[k5] == int(0.4 * E)
