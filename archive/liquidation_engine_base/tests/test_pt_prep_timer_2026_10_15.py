"""PT (15.10): разбивка подготовки выстрела по шагам — wall против CPU потока (ожидание GIL/локов видно как разница)."""

import time

import workers.svr_shot as ss


def test_prep_timer_steps_and_wait_vs_cpu():
    pt = ss._PrepTimer()
    x = 0
    for i in range(200_000):
        x += i                              # CPU
    pt.mark("plan")
    time.sleep(0.03)                        # ожидание без CPU
    pt.mark("sign")
    s = pt.summary()
    assert list(s["steps"]) == ["plan", "sign"]
    assert s["steps"]["sign"] >= 25 and s["wall"] - s["cpu"] >= 25
    assert pt.line().startswith(f"{s['wall']:.0f}/") and "plan" in pt.line() and "sign" in pt.line()


def test_items_line():
    out = [{"item_ms": 12.4, "prep": {"wall": 10.2, "cpu": 8.9}}, {"item_ms": 51.0, "prep": {"wall": 49.6, "cpu": 9.1}}]
    assert ss._items_line(out) == "12/10/9,51/50/9"
    assert ss._items_line([]) == "—"
