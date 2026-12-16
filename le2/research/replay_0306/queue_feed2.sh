#!/bin/bash
# 16.12 (3): повтор реплея ×1 после (а) — предикат «раунд второго фида не сменился» (strategies/morpho_unlock.py, коммит 1bc4ecc).
# Проверка регрессии: откаты 0, взяли столько же, limit_ok/balance_ok, газ ÷ модель; сколько планов несут условие второго фида.
cd ~/research/le2_fork || exit 1
cp research/replay_0306/result.json research/replay_0306/prev/result_gasm1b_20261216.json || exit 1
(cd contracts && ~/.foundry/bin/forge build > /dev/null) || exit 1
GASM=1 DATA=research/pour_0306_s2/data N=30 research/replay_0306/run.sh > research/replay_0306/run_feed2.log 2>&1; rc=$?
echo "Реплей M1 N=30, лимит ×1, предикат второго фида (rc=$rc): $(grep ИТОГ research/replay_0306/run_feed2.log)"
python3 - <<PY
import json
rows = json.load(open("research/replay_0306/result.json"))["rows"]
old = {r["tx"]: r.get("what") for r in json.load(open("research/replay_0306/prev/result_gasm1b_20261216.json"))["rows"]}
took = [r for r in rows if r.get("what") == "взяли"]
rev = [r for r in rows if r.get("what") == "ОТКАТ"]
print(f"взяли {len(took)} (было {sum(1 for v in old.values() if v == 'взяли')}), ОТКАТОВ {len(rev)}, ошибок стенда {sum(1 for r in rows if r.get('skip') == 'ошибка')}")
diff = [(r["tx"][:10], old.get(r["tx"]), r.get("what")) for r in rows if old.get(r["tx"]) != r.get("what")]
print("исход изменился:", diff or "нет")
rat = sorted(r["gas"] / r["gas_exp"] for r in took if r.get("gas") and r.get("gas_exp"))
if rat:
    print(f"газ ÷ модель: min {rat[0]:.2f}, p50 {rat[len(rat) // 2]:.2f}, max {rat[-1]:.2f} (n={len(rat)})")
print("limit_ok ложно:", sum(1 for r in took + rev if r.get("limit_ok") is False), "balance_ok ложно:", sum(1 for r in took + rev if r.get("balance_ok") is False))
PY
exit $rc
