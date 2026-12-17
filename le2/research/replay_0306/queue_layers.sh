#!/bin/bash
# 17.12 вечер: повтор реплея ×1 со слоями защиты от откатов — слой 2 (условия на ликвидность зоны, `[gate] l2`), R11
# (второй фид Dual с ожидающим разлоком), потолки ставок сняты (`[bid] *_cap_gwei` = 0). Регрессия к 16.12 (feed2):
# откатов 0, «условие истинно, а минус» 0; сколько целей потеряли условия слоя 2; ставка против победителя без потолков.
cd ~/research/le2_fork || exit 1
cp research/replay_0306/result.json research/replay_0306/prev/result_feed2_20261216.json || exit 1
(cd contracts && ~/.foundry/bin/forge build > /dev/null) || exit 1
GASM=1 DATA=research/pour_0306_s2/data N=30 research/replay_0306/run.sh > research/replay_0306/run_layers.log 2>&1; rc=$?
echo "Реплей M1 N=30, лимит ×1, слои 2 + R11 + без потолков ставок (rc=$rc): $(grep ИТОГ research/replay_0306/run_layers.log)"
python3 - <<PY
import json
rows = json.load(open("research/replay_0306/result.json"))["rows"]
old = {r["tx"]: r for r in json.load(open("research/replay_0306/prev/result_feed2_20261216.json"))["rows"]}
took = [r for r in rows if r.get("what") == "взяли"]
rev = [r for r in rows if r.get("what") == "ОТКАТ"]
print(f"взяли {len(took)} (было {sum(1 for v in old.values() if v.get('what') == 'взяли')}), ОТКАТОВ {len(rev)}, "
      f"ошибок стенда {sum(1 for r in rows if r.get('skip') == 'ошибка')}")
diff = [(r["tx"][:10], (old.get(r["tx"]) or {}).get("what"), r.get("what")) for r in rows
        if (old.get(r["tx"]) or {}).get("what") != r.get("what")]
print("исход изменился:", diff or "нет")
for k in ("net_eth", "profit_eth", "net"):
    a = sum(float(r.get(k) or 0) for r in took)
    b = sum(float(v.get(k) or 0) for v in old.values() if v.get("what") == "взяли")
    if a or b:
        print(f"сумма {k}: {a:.4f} (было {b:.4f})")
rat = sorted(r["gas"] / r["gas_exp"] for r in took if r.get("gas") and r.get("gas_exp"))
if rat:
    print(f"газ ÷ модель: min {rat[0]:.2f}, p50 {rat[len(rat) // 2]:.2f}, max {rat[-1]:.2f} (n={len(rat)})")
print("limit_ok ложно:", sum(1 for r in took + rev if r.get("limit_ok") is False), "balance_ok ложно:",
      sum(1 for r in took + rev if r.get("balance_ok") is False))
PY
exit $rc
