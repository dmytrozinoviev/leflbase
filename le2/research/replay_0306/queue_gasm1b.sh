#!/bin/bash
# 16.12 (2): повтор реплея ×1 на Lite V3 с переводом прибыли owner (решение владельца), gas_base 158k, модель газа ног G18 (dex/router.py),
# Lite V3 «размер от ядра». Проверка: limit_short (лимит плана мал — откат gauge «GL»), balance_short, откаты, впереди.
cd ~/research/le2_fork || exit 1
cp research/replay_0306/result.json research/replay_0306/prev/result_gasm1_keep_20261216.json || exit 1
(cd contracts && ~/.foundry/bin/forge build > /dev/null) || exit 1
GASM=1 DATA=research/pour_0306_s2/data N=30 research/replay_0306/run.sh > research/replay_0306/run_gasm1b.log 2>&1; rc=$?
echo "Реплей M1 N=30, лимит ×1, модель газа G18 (rc=$rc): $(grep ИТОГ research/replay_0306/run_gasm1b.log)"
python3 - <<PY
import json
rows = json.load(open("research/replay_0306/result.json"))["rows"]
took = [r for r in rows if r.get("what") == "взяли"]
rev = [r for r in rows if r.get("what") == "ОТКАТ"]
print(f"взяли {len(took)}, ОТКАТОВ {len(rev)}, ошибок стенда {sum(1 for r in rows if r.get('skip') == 'ошибка')}")
for r in rev:
    print("  откат", r["tx"][:10], "газ", r.get("gas"), "лимит", r.get("limit"), (r.get("why") or "")[:160])
rat = sorted(r["gas"] / r["gas_exp"] for r in took if r.get("gas") and r.get("gas_exp"))
if rat:
    print(f"газ ÷ модель: min {rat[0]:.2f}, p50 {rat[len(rat) // 2]:.2f}, max {rat[-1]:.2f} (n={len(rat)})")
print("limit_ok ложно:", sum(1 for r in took + rev if r.get("limit_ok") is False), "balance_ok ложно:", sum(1 for r in took + rev if r.get("balance_ok") is False))
for r in took + rev:
    print(r["tx"][:10], r.get("klass"), r.get("what"), "газ", r.get("gas"), "модель", r.get("gas_exp"), "лимит", r.get("limit"),
          "limit_ok", r.get("limit_ok"), "balance_ok", r.get("balance_ok"), "впереди", r.get("ahead"), "net", r.get("net_eth"))
PY
exit $rc
