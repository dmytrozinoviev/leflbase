"""Разбор BR15c-cold: br15c_cold_report.py probe.jsonl → таблица «узел × пауза»: after_idle / warm / fresh, мс.

after_idle с ошибкой печатается как `X+retry` (цена повтора = мс отказа + мс повтора на новой сессии)."""
from __future__ import annotations

import json
import sys
from collections import defaultdict

rows = [json.loads(x) for x in open(sys.argv[1]) if x.strip()]
st = next((r for r in rows if r.get("k") == "start"), {})
idles = st.get("idles", [])
nodes = st.get("nodes", [])
d: dict = defaultdict(dict)
for r in rows:
    if r.get("k") == "ans":
        d[(r["node"], r["idle"])][r["kind"]] = r

print(f"BR15c-cold: узлов {len(nodes)}, паузы {idles} мин; ячейка = after_idle / warm / fresh, мс "
      f"(✗ — отказ after_idle, +N — повтор на новой сессии)")
print(f"{'узел':<12}" + "".join(f"{str(i) + ' мин':>24}" for i in idles))
for n in nodes:
    line = f"{n:<12}"
    for i in idles:
        c = d.get((n, i), {})
        a, w, f, rt = c.get("after_idle"), c.get("warm"), c.get("fresh"), c.get("retry")

        def _v(x):
            return "—" if not x else ("✗" if x.get("err") else f"{x['ms']:.0f}")
        ai = _v(a) if not (a and a.get("err")) else f"✗{a['ms']:.0f}+{_v(rt)}"
        line += f"{ai + ' / ' + _v(w) + ' / ' + _v(f):>24}"
    print(line)
errs = [r for r in rows if r.get("k") == "ans" and r.get("err")]
if errs:
    print("\nотказы:")
    for r in errs:
        print(f"  {r['node']:<12} пауза {r['idle']} мин {r['kind']:<10} {r['ms']:.0f} мс  {r['err']}")
